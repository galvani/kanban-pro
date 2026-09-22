"""`@Name` -> Jira mention token, resolved against the people on the issue (pure).

A comment a reader wrote as "@Ivo" is words to Jira and notifies nobody; the token
`[~accountid:<id>]` is what `text_to_adf` turns into a mention node. Resolution is
bounded to two pools the adapter consults in turn — the issue's own reporter, assignee
and commenters, then the project's assignable users — never a site-wide search — and a
name that matches nobody, or more than one person, stays as written, because a wrong
person notified is worse than nobody.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_NAME_MENTION_RE = re.compile(r"(?<![\w.@/-])@([^\W\d_][\w'-]*)(?: ([^\W\d_][\w'-]*))?")


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def people_on_issue(raw: dict[str, Any]) -> list[tuple[str, str]]:
    """(accountId, displayName) for everyone a comment on this issue could address:
    reporter, assignee and every comment author, in that order, each once."""
    fields = raw.get("fields") or {}
    seen: dict[str, str] = {}
    people = [fields.get("reporter"), fields.get("assignee")]
    people.extend(c.get("author") for c in (fields.get("comment") or {}).get("comments") or [])
    for person in people:
        account_id = str((person or {}).get("accountId") or "")
        if account_id and account_id not in seen:
            seen[account_id] = str((person or {}).get("displayName") or "")
    return list(seen.items())


def _match(query: str, people: list[tuple[str, str]]) -> list[tuple[str, str]]:
    q = _fold(query)
    hits = []
    for account_id, name in people:
        parts = _fold(name).split()
        if not parts:
            continue
        forms = {" ".join(parts), parts[0], parts[-1], f"{parts[0]} {parts[-1]}"}
        if q in forms:
            hits.append((account_id, name))
    return hits


def resolve_mentions(text: str, people: list[tuple[str, str]]) -> tuple[str, list[str], list[str]]:
    """`@Ivo` / `@Ivo Polasek` -> `[~accountid:<id>]` when exactly one person on the
    issue matches, diacritics and case ignored. Returns (text, names mentioned, tokens
    left literal). An existing `[~accountid:…]` token never starts with `@` and passes
    untouched; an e-mail address is excluded by the look-behind."""
    mentioned: list[str] = []
    unresolved: list[str] = []

    def swap(m: re.Match[str]) -> str:
        first, second = m.group(1), m.group(2)
        tail = ""
        hits = _match(f"{first} {second}", people) if second and second[0].isupper() else []
        if not hits:
            hits = _match(first, people)
            tail = f" {second}" if second else ""
        if len(hits) == 1:
            mentioned.append(hits[0][1])
            return f"[~accountid:{hits[0][0]}]{tail}"
        unresolved.append(m.group(0) if not tail else f"@{first}")
        return m.group(0)

    return _NAME_MENTION_RE.sub(swap, text), mentioned, unresolved


def ambiguous_mentions(
    unresolved: list[str], people: list[tuple[str, str]]
) -> dict[str, list[str]]:
    """Of the tokens `resolve_mentions` left literal, the ones that matched MORE than
    one person, with the names that collided — the caller's line to whoever wrote
    `@Ivo` on a site with two Ivos, since "matched nobody" sends them looking for a
    typo. A token that matched nobody is absent."""
    out: dict[str, list[str]] = {}
    for token in unresolved:
        hits = _match(token.lstrip("@"), people)
        if len(hits) > 1:
            out[token] = [name for _, name in hits]
    return out


__all__ = ["ambiguous_mentions", "people_on_issue", "resolve_mentions"]
