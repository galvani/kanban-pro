"""Attachments — links and stored files on a card, as one list.

`add_link`, `add_file` and `remove_attachment` are the only writers of `Card.attachments`
(core/protected.py refuses the list on any other patch). Each is a read-modify-write of one
entry and records `attachment.added` / `attachment.removed`.

A file's bytes go to the stack's `BlobStore` by sha256; the card carries the entry, whose `url`
is the server's own download route. A PDF, plain-text or Markdown upload also gets a text
rendition, so an agent that cannot open the file can still read it (`read_attachment_text`).
The rendition is best-effort and never a substitute for the file.

Removing an entry never deletes its blob: blobs are shared by copies and by identical uploads.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import mimetypes
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, urlsplit

from kanban_pro.core.blobs import BlobStore
from kanban_pro.core.changelog import ChangeEvent
from kanban_pro.core.protected import internal_write
from kanban_pro.domain import Attachment, AttachmentFile, Card, CardPatch
from kanban_pro.ports import Capability, Conflict, KanbanBackend, NotFound, NotSupported

from .actor_policy import unwrap
from .recording import RecordingBackend

MAX_BYTES_ENV = "KANBAN_PRO_ATTACHMENT_MAX_BYTES"
TEXT_MAX_ENV = "KANBAN_PRO_ATTACHMENT_TEXT_MAX"
ROOTS_ENV = "KANBAN_PRO_ATTACHMENT_ROOTS"

DEFAULT_MAX_BYTES = 25 * 1024 * 1024
DEFAULT_TEXT_MAX = 100_000
LINK_SCHEMES = frozenset({"http", "https", "mailto", "ftp", "file"})
_TEXT_SUFFIXES = frozenset({".txt", ".md", ".markdown"})
_EXTRACT_TIMEOUT_S = 60


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        return default
    return value if value > 0 else default


def max_upload_bytes() -> int:
    return _env_int(MAX_BYTES_ENV, DEFAULT_MAX_BYTES)


def text_cap() -> int:
    return _env_int(TEXT_MAX_ENV, DEFAULT_TEXT_MAX)


def readable_roots() -> list[Path]:
    """Directories `add_attachment(file_path=…)` may read from. Unset = none."""
    raw = os.environ.get(ROOTS_ENV, "")
    return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


def download_url(card_id: str, attachment_id: str) -> str:
    return f"/api/cards/{quote(card_id, safe='')}/attachments/{quote(attachment_id, safe='')}"


def _blobs(backend: KanbanBackend) -> BlobStore:
    rec = unwrap(backend, RecordingBackend)
    if rec is None:
        raise NotSupported("file attachments need the core stack (no blob store here)")
    return rec.blobs


async def _require(backend: KanbanBackend, card: Card, capability: Capability) -> None:
    caps = backend.capabilities
    board_id = card.placements[0].board_id if card.placements else None
    capabilities_for = getattr(backend, "capabilities_for", None)
    if board_id and capabilities_for is not None:
        try:
            caps = await capabilities_for(board_id)
        except NotSupported:
            pass
    if capability not in caps:
        what = "file" if capability is Capability.ATTACHMENTS_FILES else "link"
        raise NotSupported(f"this card's backend cannot store {what} attachments")


async def _save(backend: KanbanBackend, card_id: str, attachments: list[Attachment]) -> Card:
    with internal_write():
        return await backend.update_card(card_id, CardPatch(attachments=attachments))


def _event_data(card_id: str, att: Attachment) -> dict[str, object]:
    data: dict[str, object] = {
        "card_id": card_id,
        "attachment_id": att.id,
        "kind": "file" if att.file else "link",
        "url": att.url,
        "title": att.title,
    }
    if att.file:
        data.update(name=att.file.name, size=att.file.size, sha256=att.file.sha256)
    return data


async def _record(backend: KanbanBackend, op: str, card_id: str, att: Attachment) -> None:
    if rec := unwrap(backend, RecordingBackend):
        await rec.changelog.append(
            ChangeEvent(
                actor=rec.actor,
                entity="attachment",
                entity_id=att.id,
                op=op,
                data=_event_data(card_id, att),
            )
        )


def _clean_title(title: str | None) -> str | None:
    return (title or "").strip() or None


async def add_link(
    backend: KanbanBackend, card_id: str, url: str, title: str | None = None
) -> Attachment:
    """Attach a link. The same url attached twice returns the existing entry unchanged."""
    url = (url or "").strip()
    if not url:
        raise Conflict("a link attachment needs a url")
    scheme = urlsplit(url).scheme.lower()
    if scheme not in LINK_SCHEMES:
        raise Conflict(
            f"refused link {url[:80]!r}: the url must start with one of "
            f"{', '.join(sorted(s + ':' for s in LINK_SCHEMES))}"
        )
    card = await backend.get_card(card_id)
    await _require(backend, card, Capability.ATTACHMENTS)
    if existing := next((a for a in card.attachments if a.file is None and a.url == url), None):
        return existing
    att = Attachment(url=url, title=_clean_title(title))
    await _save(backend, card.id, [*card.attachments, att])
    await _record(backend, "added", card.id, att)
    return att


def _is_pdf(data: bytes, name: str, content_type: str | None) -> bool:
    return (
        content_type == "application/pdf"
        or name.lower().endswith(".pdf")
        or data.startswith(b"%PDF-")
    )


def _is_plain(name: str, content_type: str | None) -> bool:
    return bool(content_type and content_type.startswith("text/")) or (
        Path(name).suffix.lower() in _TEXT_SUFFIXES
    )


def _pdftotext(data: bytes) -> str | None:
    binary = shutil.which("pdftotext")
    if binary is None:
        return None
    try:
        done = subprocess.run(
            [binary, "-layout", "-", "-"],
            input=data,
            capture_output=True,
            timeout=_EXTRACT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", errors="replace")


def _pypdf(data: bytes) -> str | None:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        return None


def extract_text(data: bytes, name: str, content_type: str | None) -> tuple[str | None, str | None]:
    """(rendition, extractor). extractor is None when the type is not one text comes from, and
    `none` when extraction ran and produced nothing (a scanned PDF, a binary named .txt)."""
    if _is_pdf(data, name, content_type):
        for extractor, run in (("pdftotext", _pdftotext), ("pypdf", _pypdf)):
            text = run(data)
            if text and text.strip():
                return text, extractor
        return None, "none"
    if _is_plain(name, content_type):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None, "none"
        return (text, "plain") if text.strip() else (None, "none")
    return None, None


def _safe_name(name: str | None) -> str:
    base = Path((name or "").replace("\\", "/")).name.strip()
    return base or "file"


def _content_type(name: str, content_type: str | None) -> str | None:
    if content_type and content_type != "application/octet-stream":
        return content_type
    return mimetypes.guess_type(name)[0] or content_type


def _too_big(size: int) -> Conflict:
    cap = max_upload_bytes()
    return Conflict(
        f"file is {size} bytes; the attachment limit is {cap} bytes ({MAX_BYTES_ENV} sets it)"
    )


async def add_file(
    backend: KanbanBackend,
    card_id: str,
    data: bytes,
    name: str | None,
    content_type: str | None = None,
    title: str | None = None,
) -> Attachment:
    """Store `data` and attach it. The same bytes under the same name return the existing entry."""
    if len(data) > max_upload_bytes():
        raise _too_big(len(data))
    card = await backend.get_card(card_id)
    await _require(backend, card, Capability.ATTACHMENTS_FILES)
    blobs = _blobs(backend)
    filename = _safe_name(name)
    ctype = _content_type(filename, content_type)
    sha = hashlib.sha256(data).hexdigest()
    for a in card.attachments:
        if a.file and a.file.sha256 == sha and a.file.name == filename:
            return a
    fresh = not await asyncio.to_thread(blobs.has, sha)
    await asyncio.to_thread(blobs.put, data)
    text, extractor = await asyncio.to_thread(extract_text, data, filename, ctype)
    if text is not None:
        await asyncio.to_thread(blobs.put_text, sha, text)
    att = Attachment(url="", title=_clean_title(title) or filename)
    att.url = download_url(card.id, att.id)
    att.file = AttachmentFile(
        name=filename,
        size=len(data),
        content_type=ctype,
        sha256=sha,
        text=text is not None,
        extractor=extractor,
    )
    try:
        await _save(backend, card.id, [*card.attachments, att])
    except BaseException:
        if fresh:
            await asyncio.to_thread(blobs.discard, sha)
        raise
    await _record(backend, "added", card.id, att)
    return att


async def add_file_from_path(
    backend: KanbanBackend, card_id: str, file_path: str, title: str | None = None
) -> Attachment:
    """`add_file` with bytes this process reads from a path under `KANBAN_PRO_ATTACHMENT_ROOTS`."""
    roots = readable_roots()
    if not roots:
        raise Conflict(
            f"file_path attachments are off on this server: {ROOTS_ENV} names no directory it "
            "may read from. Upload the file through the board UI instead, or ask for the "
            "directory to be added."
        )
    try:
        path = Path(file_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise NotFound(f"no readable file at {file_path!r}") from None
    if not any(path.is_relative_to(root) for root in roots):
        raise Conflict(
            f"refused {file_path!r}: this server reads attachments only from "
            f"{', '.join(str(r) for r in roots)}"
        )
    if not path.is_file():
        raise NotFound(f"{file_path!r} is not a regular file")
    try:
        size = path.stat().st_size
        if size > max_upload_bytes():
            raise _too_big(size)
        data = await asyncio.to_thread(path.read_bytes)
    except PermissionError:
        raise Conflict(f"this server cannot read {file_path!r} (permission denied)") from None
    return await add_file(backend, card_id, data, path.name, None, title)


def _find(card: Card, attachment_id: str) -> Attachment:
    att = next((a for a in card.attachments if a.id == attachment_id), None)
    if att is None:
        have = ", ".join(a.id for a in card.attachments) or "none"
        raise NotFound(f"card {card.id!r} has no attachment {attachment_id!r} (has: {have})")
    return att


async def remove_attachment(backend: KanbanBackend, card_id: str, attachment_id: str) -> Attachment:
    """Detach one entry by id. A file's stored bytes stay in the blob store."""
    card = await backend.get_card(card_id)
    att = _find(card, attachment_id)
    await _save(backend, card.id, [a for a in card.attachments if a.id != attachment_id])
    await _record(backend, "removed", card.id, att)
    return att


async def file_of(
    backend: KanbanBackend, card_id: str, attachment_id: str
) -> tuple[AttachmentFile, bytes]:
    """A stored file's entry and bytes, read through the caller's own card access."""
    card = await backend.get_card(card_id)
    att = _find(card, attachment_id)
    if att.file is None:
        raise Conflict(f"attachment {attachment_id!r} is a link, not a stored file: {att.url}")
    return att.file, await asyncio.to_thread(_blobs(backend).get, att.file.sha256)


async def read_attachment_text(
    backend: KanbanBackend, card_id: str, attachment_id: str, max_chars: int | None = None
) -> str:
    """The text rendition of a stored file, cut at `max_chars` (default `text_cap()`)."""
    card = await backend.get_card(card_id)
    att = _find(card, attachment_id)
    if att.file is None:
        raise Conflict(f"attachment {attachment_id!r} is a link, not a stored file: {att.url}")
    if not att.file.text:
        why = (
            "text extraction found none (a scanned or image-only file)"
            if att.file.extractor == "none"
            else f"no text is extracted from {att.file.content_type or 'this file type'}"
        )
        raise NotFound(f"{att.file.name!r} has no text rendition: {why}")
    text = await asyncio.to_thread(_blobs(backend).get_text, att.file.sha256)
    if text is None:
        raise NotFound(f"the text rendition of {att.file.name!r} is missing from the blob store")
    cap = max_chars if max_chars and max_chars > 0 else text_cap()
    if len(text) <= cap:
        return text
    return (
        f"{text[:cap]}\n\n[truncated: showing {cap} of {len(text)} characters, "
        f"{len(text) - cap} cut]"
    )


__all__ = [
    "MAX_BYTES_ENV",
    "ROOTS_ENV",
    "TEXT_MAX_ENV",
    "add_file",
    "add_file_from_path",
    "add_link",
    "download_url",
    "extract_text",
    "file_of",
    "max_upload_bytes",
    "read_attachment_text",
    "remove_attachment",
    "text_cap",
]
