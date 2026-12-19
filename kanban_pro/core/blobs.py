"""The blob store behind file attachments: bytes by sha256, plus an optional text rendition.

Content-addressed, so the same file attached twice (or carried by a copied card) is one blob,
and a stored blob never changes. `root=None` keeps everything in memory (the memory profile).
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

from kanban_pro.ports import NotFound

_SHA = re.compile(r"^[0-9a-f]{64}$")


def _checked(sha256: str) -> str:
    if not _SHA.match(sha256 or ""):
        raise NotFound(f"no stored file {sha256!r}")
    return sha256


class BlobStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root) if root is not None else None
        self._bytes: dict[str, bytes] = {}
        self._text: dict[str, str] = {}

    def _write(self, name: str, data: bytes) -> None:
        assert self.root is not None
        self.root.mkdir(parents=True, exist_ok=True)
        target = self.root / name
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".upload-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def put(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        if self.root is None:
            self._bytes[sha] = data
        elif not (self.root / sha).exists():
            self._write(sha, data)
        return sha

    def has(self, sha256: str) -> bool:
        sha = _checked(sha256)
        return sha in self._bytes if self.root is None else (self.root / sha).is_file()

    def discard(self, sha256: str) -> None:
        sha = _checked(sha256)
        if self.root is None:
            self._bytes.pop(sha, None)
            self._text.pop(sha, None)
        else:
            (self.root / sha).unlink(missing_ok=True)
            (self.root / f"{sha}.txt").unlink(missing_ok=True)

    def get(self, sha256: str) -> bytes:
        sha = _checked(sha256)
        if self.root is None:
            if sha not in self._bytes:
                raise NotFound(f"stored file {sha} is missing from the blob store")
            return self._bytes[sha]
        path = self.root / sha
        if not path.is_file():
            raise NotFound(f"stored file {sha} is missing from the blob store")
        return path.read_bytes()

    def put_text(self, sha256: str, text: str) -> None:
        sha = _checked(sha256)
        if self.root is None:
            self._text[sha] = text
        else:
            self._write(f"{sha}.txt", text.encode("utf-8"))

    def get_text(self, sha256: str) -> str | None:
        sha = _checked(sha256)
        if self.root is None:
            return self._text.get(sha)
        path = self.root / f"{sha}.txt"
        return path.read_text("utf-8") if path.is_file() else None


__all__ = ["BlobStore"]
