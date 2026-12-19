"""Per-actor UI preferences: small settings the browser used to keep in `localStorage`
— favorite boards today, whatever else needs to survive a device change tomorrow.

A pref belongs to the ACTOR, not the browser, so it follows Jan across tabs and
machines the same way a claim or a comment does. Storage mirrors ClaimStore: SQLite
per profile, in-memory when `db_path=None`.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS prefs (
    actor TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (actor, key)
);
"""

_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
MAX_VALUE_BYTES = 64 * 1024


class InvalidPrefKey(ValueError):
    """A pref key outside `[A-Za-z0-9._:-]{1,200}`."""


class PrefValueTooLarge(ValueError):
    """A pref value whose JSON encoding exceeds `MAX_VALUE_BYTES`."""


def _validate_key(key: str) -> None:
    if not _KEY_RE.match(key):
        raise InvalidPrefKey(
            f"invalid pref key {key!r} — letters, digits, '._-:' only, 1-200 chars"
        )


class PrefsStore:
    """Per-actor key/value settings. `db_path=None` -> in-memory (ephemeral)."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._path = str(db_path) if db_path else None
        self._mem: dict[tuple[str, str], object] = {}

    async def get_all(self, actor: str) -> dict[str, object]:
        if self._path is None:
            return {k: v for (a, k), v in self._mem.items() if a == actor}
        async with aiosqlite.connect(self._path) as db:
            await db.executescript(_SCHEMA)
            async with db.execute("SELECT key, value FROM prefs WHERE actor=?", (actor,)) as cur:
                rows = await cur.fetchall()
        return {str(k): json.loads(str(v)) for k, v in rows}

    async def set(self, actor: str, key: str, value: object) -> None:
        _validate_key(key)
        encoded = json.dumps(value)
        if len(encoded.encode()) > MAX_VALUE_BYTES:
            raise PrefValueTooLarge(f"pref {key!r} value exceeds {MAX_VALUE_BYTES} bytes")
        if self._path is None:
            self._mem[(actor, key)] = value
            return
        async with aiosqlite.connect(self._path) as db:
            await db.executescript(_SCHEMA)
            await db.execute(
                "INSERT INTO prefs (actor, key, value, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(actor, key) DO UPDATE"
                " SET value=excluded.value, updated_at=excluded.updated_at",
                (actor, key, encoded, datetime.now(UTC).isoformat()),
            )
            await db.commit()

    async def delete(self, actor: str, key: str) -> None:
        _validate_key(key)
        if self._path is None:
            self._mem.pop((actor, key), None)
            return
        async with aiosqlite.connect(self._path) as db:
            await db.executescript(_SCHEMA)
            await db.execute("DELETE FROM prefs WHERE actor=? AND key=?", (actor, key))
            await db.commit()
