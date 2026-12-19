"""Every agent-facing text that says how to attach a subtask says kind `parent` from the parent.

`child` from A to B stores "A is the child of B", so a text telling an agent to attach a subtask
with kind `child` from the parent makes the parent a child of every subtask.
"""

from __future__ import annotations

import re
from pathlib import Path

from kanban_pro import mcp as server

ROOT = Path(__file__).resolve().parent.parent
WRONG = re.compile(r"kind\s*[`'\"]child[`'\"]\s*from\s*(the\s*)?parent", re.IGNORECASE)


def _texts() -> dict[str, str]:
    texts = {
        "INSTRUCTIONS": server.INSTRUCTIONS,
        "WORKER_INSTRUCTIONS": server.WORKER_INSTRUCTIONS,
        "PLANNER_INSTRUCTIONS": server.PLANNER_INSTRUCTIONS,
        "add_relation": server.add_relation.__doc__ or "",
    }
    for path in sorted((ROOT / "examples" / "skills").glob("*/SKILL.md")):
        texts[str(path.relative_to(ROOT))] = path.read_text(encoding="utf-8")
    for name in ("README.md", "llms.txt", "SPEC.md"):
        path = ROOT / name
        if path.exists():
            texts[name] = path.read_text(encoding="utf-8")
    return texts


def test_no_text_attaches_a_subtask_with_kind_child_from_the_parent() -> None:
    wrong = {name: m.group(0) for name, text in _texts().items() if (m := WRONG.search(text))}
    assert not wrong, wrong


def test_planner_instructions_name_kind_parent_for_a_minted_card() -> None:
    assert "kind `parent`, from_card = the parent" in server.PLANNER_INSTRUCTIONS


def test_add_relation_doc_names_kind_parent_from_the_parent() -> None:
    doc = server.add_relation.__doc__ or ""
    assert "kind 'parent', from_card = PARENT, to_card = CHILD" in doc
