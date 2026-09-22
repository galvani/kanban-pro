"""Every tool answers with exactly one text block that parses back to the value it returned."""

from __future__ import annotations

import asyncio
import json

from kanban_pro.mcp import mcp


def _call(name, args):
    return asyncio.run(mcp.call_tool(name, args))


def test_a_list_return_is_one_json_array_not_a_block_per_item():
    blocks = _call("list_boards", {})
    assert isinstance(blocks, list) and len(blocks) == 1 and blocks[0].type == "text"
    assert isinstance(json.loads(blocks[0].text), list)


def test_no_tool_declares_structured_output():
    tools = asyncio.run(mcp.list_tools())
    assert tools and all(t.outputSchema is None for t in tools)
