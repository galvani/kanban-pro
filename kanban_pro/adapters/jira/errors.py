"""Jira/httpx status -> the canonical `kanban_pro.ports` error taxonomy.

A translated message never echoes a header, a token, or a response body — only the
status code and, for 429, the `Retry-After` value, which Jira already exposes in the
response headers of any client, authenticated or not.
"""

from __future__ import annotations

import httpx

from kanban_pro.ports import BackendUnavailable, Conflict, KanbanError, NotFound, Unauthorized


def translate_status(resp: httpx.Response) -> KanbanError:
    status = resp.status_code
    if status in (401, 403):
        return Unauthorized(f"jira refused the request (HTTP {status})")
    if status == 404:
        return NotFound("jira: not found")
    if status == 409:
        return Conflict("jira: conflict")
    if status == 429:
        retry_after = resp.headers.get("Retry-After", "unknown")
        return BackendUnavailable(f"jira rate limit hit (429); retry after {retry_after}")
    return BackendUnavailable(f"jira backend error (HTTP {status})")


def check_response(resp: httpx.Response) -> None:
    if not resp.is_success:
        raise translate_status(resp)


def translate_transport(exc: httpx.TransportError) -> KanbanError:
    return BackendUnavailable(f"jira unreachable ({type(exc).__name__})")


__all__ = ["check_response", "translate_status", "translate_transport"]
