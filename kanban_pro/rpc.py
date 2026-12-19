"""The wire between a kanban-pro client and the server that owns the database.

One endpoint, one method name, one round trip. The surface is the **service** — the same
operations the MCP tools expose — not the port (`KanbanBackend`), and that distinction is the
whole design:

    `declare_checks` is get_card -> mutate -> save. Exposed as port primitives it would be two
    round trips with a read-modify-write race spanning the network (audit §2.1, now distributed).
    Exposed as ONE service call it executes server-side, inside the core stack, under the server's
    write lock. The port stays an internal seam between core and adapters; it never crosses.

**The allowlist is derived from the MCP tool registry, not hand-written.** A name that was never
registered as a tool is not callable, so `_get_backend`, `configure` and `main` are unreachable by
construction — and the list cannot drift from the real surface the way a duplicated tuple would.

Errors keep their taxonomy across the wire. `NotFound` raised in the server is `NotFound` in the
client, not a generic HTTP failure, because every interface layer above already reports `e.code`
and that contract must not change just because a process boundary appeared.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, validate_call

from kanban_pro.ports import (
    BackendUnavailable,
    Conflict,
    KanbanError,
    NotFound,
    NotSupported,
    Unauthorized,
)

#: taxonomy code -> the exception the client re-raises. The server sends the code; the client
#: rebuilds the same type, so `except NotFound` keeps working across the boundary.
ERROR_BY_CODE: dict[str, type[KanbanError]] = {
    NotFound.code: NotFound,
    Conflict.code: Conflict,
    Unauthorized.code: Unauthorized,
    NotSupported.code: NotSupported,
    BackendUnavailable.code: BackendUnavailable,
}

#: taxonomy code -> HTTP status, for every HTTP surface (the UI routes and /rpc alike).
#: Clients dispatch on the CODE in the body, never on the status, so a proxy that rewrites a
#: status cannot silently change which exception a caller sees.
STATUS_BY_CODE: dict[str, int] = {
    NotFound.code: 404,
    Conflict.code: 409,
    Unauthorized.code: 401,
    NotSupported.code: 501,
    BackendUnavailable.code: 503,
    KanbanError.code: 500,
}


class RpcRequest(BaseModel):
    method: str
    params: dict[str, Any] = {}


async def service_operations() -> dict[str, Callable[..., Awaitable[Any]]]:
    """name -> the callable that performs it, for every REGISTERED MCP tool.

    Derived from the registry rather than declared here: a tool that exists is callable, a
    module function that is not a tool is not, and neither can drift from the other.
    """
    import kanban_pro.mcp as mcp_module

    ops: dict[str, Callable[..., Awaitable[Any]]] = {}
    for tool in await mcp_module.mcp.list_tools():
        fn = getattr(mcp_module, tool.name, None)
        if fn is not None and callable(fn):
            ops[tool.name] = fn
    return ops


def encode_result(value: Any) -> Any:
    """Domain models -> JSON-safe. Everything crossing the wire is a model, a list of them, or
    already plain (str/dict/None), so this stays deliberately small."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [encode_result(v) for v in value]
    if isinstance(value, dict):
        return {k: encode_result(v) for k, v in value.items()}
    return value


async def invoke(
    ops: dict[str, Callable[..., Awaitable[Any]]], method: str, params: dict[str, Any]
) -> Any:
    """Run one service operation. Raises the canonical taxonomy; the caller maps it to the wire.

    `validate_call` coerces params against the operation's real annotations, so a `Card` arrives
    as a `Card` and a bad shape fails at the edge with the same error a local call would raise —
    the server never sees a half-validated request.
    """
    fn = ops.get(method)
    if fn is None:
        raise NotFound(f"no such method {method!r}")
    try:
        return await validate_call(fn)(**params)
    except ToolError as exc:
        # The service functions are the MCP tool functions, and those translate the canonical
        # taxonomy into ToolError for their own protocol (`raise ToolError(...) from e`). Over
        # the wire that would flatten every not_found/conflict into an opaque 500, so recover
        # the original from __cause__ — the exception itself, not a parse of its message.
        if isinstance(exc.__cause__, KanbanError):
            raise exc.__cause__ from exc
        raise
