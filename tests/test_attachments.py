"""Attachments: links and stored files in one list, their text renditions, and their guards."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import httpx
import pytest
from PIL import Image

import kanban_pro.mcp as kmcp
from kanban_pro.adapters.memory import MemoryBackend
from kanban_pro.adapters.native import NativeStore
from kanban_pro.api import create_app
from kanban_pro.config import attachments_dir
from kanban_pro.core import (
    AugmentingBackend,
    BlobStore,
    BoardScopeBackend,
    ChangeLog,
    RecordingBackend,
    ScopeViolation,
)
from kanban_pro.core import attachments as att
from kanban_pro.core.copy import copy_card
from kanban_pro.domain import Attachment, AttachmentFile, Board, Card, CardPatch, Column, Placement
from kanban_pro.ports import Conflict, NotFound

JIRA = "https://designdev.atlassian.net/browse/AIR-3097"


def _pdf(text: str) -> bytes:
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def _scanned_pdf() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), "white").save(buf, format="PDF")
    return buf.getvalue()


def _stack(log: ChangeLog | None = None) -> RecordingBackend:
    return RecordingBackend(
        AugmentingBackend(MemoryBackend()), log or ChangeLog(), "human:test", blobs=BlobStore()
    )


async def _seed(backend: RecordingBackend | BoardScopeBackend, board_id: str = "b") -> Card:
    board = await backend.create_board(
        Board(id=board_id, name=board_id, columns=[Column(name="todo")])
    )
    return await backend.create_card(
        Card(
            title="T",
            attachments=[Attachment(url=JIRA, title="AIR-3097")],
            placements=[Placement(board_id=board.id, column_id=board.columns[0].id)],
        )
    )


def test_attachment_shape_keeps_link_entries_and_adds_files() -> None:
    link = Attachment.model_validate({"id": "a1", "url": JIRA, "title": "AIR-3097"})
    assert link.file is None and link.url == JIRA
    stored = Attachment(
        url="/api/cards/c/attachments/x",
        file=AttachmentFile(
            name="spec.pdf", size=3, sha256="0" * 64, text=True, extractor="pdftotext"
        ),
    )
    again = Attachment.model_validate_json(stored.model_dump_json())
    assert again.file is not None and again.file.extractor == "pdftotext"
    future = Attachment.model_validate({"url": JIRA, "preview": {"w": 1}})
    assert future.model_dump()["preview"] == {"w": 1}


def test_links_add_idempotently_and_remove_with_events() -> None:
    async def run() -> None:
        log = ChangeLog()
        be = _stack(log)
        card = await _seed(be)
        cursor = await log.head()
        link = await att.add_link(be, card.id, " https://example.com/pr/1 ", "PR")
        assert (await att.add_link(be, card.id, "https://example.com/pr/1")).id == link.id
        card = await be.get_card(card.id)
        assert [a.url for a in card.attachments] == [JIRA, "https://example.com/pr/1"]
        await att.remove_attachment(be, card.id, link.id)
        assert [a.url for a in (await be.get_card(card.id)).attachments] == [JIRA]
        rows = [e for e in (await log.since(cursor)) if e.entity == "attachment"]
        assert [(e.op, e.data["kind"], e.actor) for e in rows] == [
            ("added", "link", "human:test"),
            ("removed", "link", "human:test"),
        ]
        assert rows[0].data["card_id"] == card.id
        with pytest.raises(Conflict, match="must start with"):
            await att.add_link(be, card.id, "javascript:alert(1)")
        with pytest.raises(NotFound):
            await att.remove_attachment(be, card.id, "nope")

    asyncio.run(run())


def test_update_card_and_create_card_cannot_write_the_list() -> None:
    async def run() -> None:
        be = _stack()
        card = await _seed(be)
        with pytest.raises(Conflict, match="add_attachment"):
            await be.update_card(card.id, CardPatch(attachments=[]))
        assert [a.url for a in (await be.get_card(card.id)).attachments] == [JIRA]
        forged = Attachment(url="/x", file=AttachmentFile(name="a", size=1, sha256="0" * 64))
        with pytest.raises(Conflict, match="stored-file"):
            await be.create_card(Card(title="F", attachments=[forged], placements=card.placements))

    asyncio.run(run())


def test_pdf_gets_a_text_rendition_and_a_scanned_pdf_says_it_has_none() -> None:
    async def run() -> None:
        be = _stack()
        card = await _seed(be)
        pdf = await att.add_file(be, card.id, _pdf("Hello attachment"), "spec.pdf", None)
        assert pdf.file is not None
        assert (pdf.file.text, pdf.file.extractor) == (True, "pdftotext")
        assert pdf.file.content_type == "application/pdf"
        assert "Hello attachment" in await att.read_attachment_text(be, card.id, pdf.id)

        scan = await att.add_file(be, card.id, _scanned_pdf(), "scan.pdf", "application/pdf")
        assert scan.file is not None and (scan.file.text, scan.file.extractor) == (False, "none")
        with pytest.raises(NotFound, match="found none"):
            await att.read_attachment_text(be, card.id, scan.id)

        png = await att.add_file(be, card.id, b"\x89PNG....", "shot.png", "image/png")
        assert png.file is not None and (png.file.text, png.file.extractor) == (False, None)

    asyncio.run(run())


def test_pypdf_extracts_when_pdftotext_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(att.shutil, "which", lambda _name: None)
    text, extractor = att.extract_text(_pdf("Fallback works"), "x.pdf", "application/pdf")
    assert extractor == "pypdf" and text is not None and "Fallback works" in text


def test_text_cap_truncates_with_a_note(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        be = _stack()
        card = await _seed(be)
        md = await att.add_file(be, card.id, ("x" * 50).encode(), "notes.md", None)
        assert md.file is not None and md.file.extractor == "plain"
        cut = await att.read_attachment_text(be, card.id, md.id)
        assert cut.startswith("x" * 20) and "x" * 21 not in cut
        assert "[truncated: showing 20 of 50 characters, 30 cut]" in cut
        assert await att.read_attachment_text(be, card.id, md.id, max_chars=100) == "x" * 50

    monkeypatch.setenv(att.TEXT_MAX_ENV, "20")
    asyncio.run(run())


def test_size_cap_refuses_before_storing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        be = _stack()
        card = await _seed(be)
        with pytest.raises(Conflict, match="limit is 10 bytes"):
            await att.add_file(be, card.id, b"x" * 11, "big.txt", None)
        assert not be.blobs._bytes

    monkeypatch.setenv(att.MAX_BYTES_ENV, "10")
    asyncio.run(run())


def test_confined_key_cannot_attach_on_another_board() -> None:
    async def run() -> None:
        stack = _stack()
        other = await _seed(stack, "default")
        await stack.create_board(Board(id="verde", name="verde", columns=[Column(name="todo")]))
        scoped = BoardScopeBackend(stack, frozenset({"verde"}), frozenset({"default"}))
        with pytest.raises(ScopeViolation):
            await att.add_link(scoped, other.id, "https://example.com")
        with pytest.raises(ScopeViolation):
            await att.add_file(scoped, other.id, b"secret", "a.txt", None)
        with pytest.raises(ScopeViolation):
            await att.remove_attachment(scoped, other.id, other.attachments[0].id)
        assert not stack.blobs._bytes
        assert [a.url for a in (await stack.get_card(other.id)).attachments] == [JIRA]

    asyncio.run(run())


def test_copy_shares_the_blob_and_points_the_url_at_the_copy() -> None:
    async def run() -> None:
        be = _stack()
        card = await _seed(be)
        board = await be.get_board("b")
        stored = await att.add_file(be, card.id, b"hello", "hi.txt", None)
        copied = await copy_card(be, card.id, "b", board.columns[0].id)
        link, file = copied.attachments
        assert link.url == JIRA and link.file is None
        assert file.file is not None and file.file.sha256 == stored.file.sha256  # type: ignore[union-attr]
        assert file.id != stored.id
        assert file.url == att.download_url(copied.id, file.id)
        meta, data = await att.file_of(be, copied.id, file.id)
        assert data == b"hello" and meta.name == "hi.txt"

    asyncio.run(run())


def test_file_path_needs_an_allowed_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "work"
    allowed.mkdir()
    (allowed / "spec.md").write_text("# Spec\nbody")
    outside = tmp_path / "secret.txt"
    outside.write_text("no")

    async def run() -> None:
        be = _stack()
        card = await _seed(be)
        monkeypatch.delenv(att.ROOTS_ENV, raising=False)
        with pytest.raises(Conflict, match="off on this server"):
            await att.add_file_from_path(be, card.id, str(allowed / "spec.md"))
        monkeypatch.setenv(att.ROOTS_ENV, str(allowed))
        with pytest.raises(Conflict, match="reads attachments only from"):
            await att.add_file_from_path(be, card.id, str(outside))
        (allowed / "link.txt").symlink_to(outside)
        with pytest.raises(Conflict, match="reads attachments only from"):
            await att.add_file_from_path(be, card.id, str(allowed / "link.txt"))
        with pytest.raises(NotFound, match="no readable file"):
            await att.add_file_from_path(be, card.id, str(allowed / "missing.pdf"))
        added = await att.add_file_from_path(be, card.id, str(allowed / "spec.md"), "the spec")
        assert added.title == "the spec" and added.file is not None and added.file.text

    asyncio.run(run())


def test_mcp_tools_add_read_remove() -> None:
    async def run() -> None:
        be = _stack()
        card = await _seed(be)
        kmcp.configure(be, "memory")
        with pytest.raises(Exception, match="exactly one"):
            await kmcp.add_attachment(card.id)
        link = await kmcp.add_attachment(card.id, url="https://example.com/doc", title="doc")
        stored = await att.add_file(be, card.id, b"plain words", "n.txt", "text/plain")
        assert await kmcp.read_attachment(card.id, stored.id) == "plain words"
        removed = await kmcp.remove_attachment(card.id, link.id)
        assert removed.id == link.id
        tools = {t.name: t for t in await kmcp.mcp.list_tools()}
        assert {"add_attachment", "remove_attachment", "read_attachment"} <= set(tools)
        assert all(tools[n].outputSchema is None for n in ("add_attachment", "read_attachment"))

    asyncio.run(run())


def test_rest_link_upload_download_text_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        be = _stack()
        card = await _seed(be)
        app = create_app(backend=be, profile="memory", actor="human:test")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            base = f"/api/cards/{card.id}/attachments"
            link = await client.post(base, json={"url": "https://example.com/x", "title": "x"})
            assert link.status_code == 200 and link.json()["file"] is None

            pdf = _pdf("Roundtrip text")
            up = await client.post(
                f"{base}/upload",
                files={"file": ("brief.pdf", pdf, "application/pdf")},
                data={"title": "Brief"},
            )
            assert up.status_code == 200, up.text
            entry = up.json()
            assert entry["title"] == "Brief" and entry["file"]["size"] == len(pdf)
            assert entry["url"] == f"{base}/{entry['id']}"

            down = await client.get(entry["url"])
            assert down.content == pdf
            assert down.headers["content-type"] == "application/pdf"
            assert down.headers["content-security-policy"] == "sandbox"
            assert "inline" in down.headers["content-disposition"]

            html = await client.post(
                f"{base}/upload", files={"file": ("x.html", b"<script>", "text/html")}
            )
            got = await client.get(html.json()["url"])
            assert got.headers["content-disposition"].startswith("attachment")

            text = await client.get(f"{entry['url']}/text")
            assert "Roundtrip text" in text.text

            monkeypatch.setenv(att.MAX_BYTES_ENV, "5")
            big = await client.post(f"{base}/upload", files={"file": ("b.txt", b"123456")})
            assert big.status_code == 413

            gone = await client.delete(f"{base}/{entry['id']}")
            assert gone.status_code == 200
            detail = (await client.get(f"/api/cards/{card.id}")).json()
            assert [a["url"] for a in detail["card"]["attachments"]] == [
                JIRA,
                "https://example.com/x",
                html.json()["url"],
            ]

    asyncio.run(run())


def test_native_store_keeps_files_beside_the_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "board.db"
    monkeypatch.setenv("KANBAN_PRO_DB", str(db))
    assert attachments_dir("default") == tmp_path / "board-attachments"
    assert attachments_dir("memory") is None

    async def run() -> None:
        blobs = BlobStore(attachments_dir("default"))
        be = RecordingBackend(
            AugmentingBackend(await NativeStore.open(db)), ChangeLog(), "human:t", blobs=blobs
        )
        card = await _seed(be)
        stored = await att.add_file(be, card.id, b"# hi", "a.md", None)
        assert stored.file is not None
        assert (tmp_path / "board-attachments" / stored.file.sha256).read_bytes() == b"# hi"
        assert (tmp_path / "board-attachments" / f"{stored.file.sha256}.txt").is_file()
        reopened = await NativeStore.open(db)
        assert (await reopened.get_card(card.id)).attachments[1].file == stored.file

    asyncio.run(run())
