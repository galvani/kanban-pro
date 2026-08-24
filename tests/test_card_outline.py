"""Reading a card that does not fit — the blindness that let an unsound APPROVE through.

THE INCIDENT (2026-08-24, VLM-103). `get_card` on that card returned ~52KB. The agent bridge
persists a result that size to a file and shows the agent a 2KB preview; that file lives on a
path the worker's permission set denies and which does not exist inside its container at all.
So the REVIEWER could not read its own card. It said so plainly and then returned APPROVE:

    "I could not enumerate the card's full declared check contract ... I recorded results only
     against keys I had positive evidence were declared ... please treat that as an unknown
     rather than as a claim of completeness."

It happened to verify all five checks, by recording against keys and seeing them accepted. That
is luck, not method — it had no way to know whether a sixth existed.

WHAT MAKES A CARD BIG IS EVIDENCE, and evidence is the one part nobody needs in order to
enumerate. A check's key, text and status are a line each; its evidence is kilobytes of pasted
command output. Same for the work report. So the outline keeps every field an agent must reason
about and replaces the bulk with a MANIFEST that names what was dropped and how to fetch it.

The property that matters is not "smaller" — it is that the contract is ALWAYS complete and
ALWAYS legible, whatever the evidence weighs.
"""

from __future__ import annotations

import json

import pytest

from kanban_pro.core.outline import card_outline, card_part
from kanban_pro.domain import Card, Check, CheckStatus, Placement


def _big(evidence_kb: int = 12) -> Card:
    blob = "x" * (evidence_kb * 1024)
    return Card(
        id="c1",
        title="VLM-103: something",
        description="the spec, which a worker genuinely needs",
        placements=[Placement(board_id="vlm", column_id="vlm:review", position=0)],
        checks=[
            Check(key="regression", text="the repro is green", status=CheckStatus.PASSED, evidence=blob),
            Check(key="static", text="phpstan clean", status=CheckStatus.PASSED, evidence=blob),
            Check(key="suite", text="full suite", status=CheckStatus.FAILED, evidence=blob),
        ],
        ext={"work_report": {"findings": [{"id": "f1", "text": blob}], "verdict": {"status": "APPROVE"}}},
    )


def test_the_contract_survives_whatever_the_evidence_weighs():
    """The whole point. Three checks in, three checks out, with key, text and status intact —
    that is what "enumerate the contract" means, and it must never depend on size."""
    out = card_outline(_big(evidence_kb=64))
    assert [c["key"] for c in out["checks"]] == ["regression", "static", "suite"]
    assert [c["status"] for c in out["checks"]] == ["passed", "passed", "failed"]
    assert all(c["text"] for c in out["checks"])


def test_the_outline_fits_where_the_card_did_not():
    card = _big(evidence_kb=64)
    full = len(json.dumps(card.model_dump(mode="json")))
    small = len(json.dumps(card_outline(card)))
    assert full > 150_000, "fixture is not actually big; the test would prove nothing"
    assert small < 4_000, f"outline is {small} bytes — it has to fit in a preview"


def test_what_was_dropped_is_named_not_silently_missing():
    """A truncation an agent cannot SEE is the defect. The outline says what it removed and
    exactly how to ask for each piece — otherwise the agent reasons over a partial card
    believing it is whole, which is what happened."""
    out = card_outline(_big())
    om = out["_omitted"]
    assert om["why"]
    for c in out["checks"]:
        assert c["evidence_bytes"] > 0
        assert c["fetch"] == f"card_part(card_id, 'check:{c['key']}')"
    assert sorted(om["work_report_sections"]) == ["findings", "verdict"]
    assert om["work_report_fetch"] == "card_part(card_id, 'work_report:<section>')"


def test_fields_an_agent_reasons_about_are_kept_whole():
    """Trimming the description or the placements would trade one blindness for another."""
    card = _big()
    out = card_outline(card)
    assert out["description"] == card.description
    assert out["title"] == card.title
    assert out["placements"][0]["column_id"] == "vlm:review"


def test_a_part_returns_the_evidence_the_outline_withheld():
    card = _big(evidence_kb=3)
    got = card_part(card, "check:suite")
    assert got["key"] == "suite"
    assert got["status"] == "failed"
    assert len(got["evidence"]) == 3 * 1024


def test_a_part_returns_one_work_report_section():
    card = _big(evidence_kb=3)
    got = card_part(card, "work_report:verdict")
    assert got["verdict"]["status"] == "APPROVE"


def test_an_unknown_part_names_what_is_available():
    """A wrong part must not answer empty — an empty answer reads as "there is nothing there",
    which is the same lie the truncation told."""
    with pytest.raises(KeyError) as e:
        card_part(_big(), "check:nope")
    assert "regression" in str(e.value) and "static" in str(e.value)


def test_a_card_with_no_checks_says_so_rather_than_omitting_the_key():
    """An absent `checks` key and an empty contract must not look alike to a reader."""
    card = Card(id="c2", title="t", placements=[Placement(board_id="b", column_id="c", position=0)])
    out = card_outline(card)
    assert out["checks"] == []
    assert out["_omitted"]["work_report_sections"] == []
