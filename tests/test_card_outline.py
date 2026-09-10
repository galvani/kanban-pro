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
            Check(
                key="regression",
                text="the repro is green",
                status=CheckStatus.PASSED,
                evidence=blob,
            ),
            Check(key="static", text="phpstan clean", status=CheckStatus.PASSED, evidence=blob),
            Check(key="suite", text="full suite", status=CheckStatus.FAILED, evidence=blob),
        ],
        ext={
            "work_report": {
                "findings": [{"id": "f1", "text": blob}],
                "verdict": {"status": "APPROVE"},
            }
        },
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


# ── PROJECTION: the same bulk, stripped from a whole board ────────────────────────────
#
# THE INCIDENT (2026-08-27). A 21-card board stopped being listable. An MCP response travels
# as ONE server-sent event and the SSE client refuses an event over 1 MiB; that board
# serialized past it, so `list_cards` failed for every caller — and the SDK swallows the real
# error at debug level, reporting only "SSE stream ended without a response". It read as a
# flaky connection for hours. The orchestrator's dispatch sweep ran on that call and stopped,
# silently, every two minutes.
#
# The board was 486 KB, of which `ext` (work reports, findings, session records) was 387 KB —
# 80% — and every title together was 1.6 KB. The callers that broke read `id`, `title`,
# `placements` and `assignees`: about 2 KB of the 486. Nothing was wrong with the data; the
# calls simply asked for all of it.


def _card(cid: str, title: str, *, ext_kb: int = 0) -> Card:
    return Card(
        id=cid,
        title=title,
        description="a spec nobody listing a board needs",
        placements=[Placement(board_id="vlm", column_id="vlm:done", position=0)],
        ext={"work_report": {"body": "x" * (ext_kb * 1024)}} if ext_kb else {},
    )


def test_a_projection_returns_only_the_named_fields():
    from kanban_pro.core.outline import project_cards

    got = project_cards([_card("c1", "VLM-1: a thing")], ["title"])

    assert got == [{"id": "c1", "title": "VLM-1: a thing"}]


def test_id_is_always_included_even_when_not_asked_for():
    """A projection you cannot act on is not worth returning. A caller that lists a board to
    find a card and forgets `id` would get a list it can only count."""
    from kanban_pro.core.outline import project_cards

    got = project_cards([_card("c1", "t")], ["title"])
    assert got[0]["id"] == "c1"

    only_placements = project_cards([_card("c1", "t")], ["placements"])
    assert set(only_placements[0]) == {"id", "placements"}


def test_the_bulk_is_what_a_projection_actually_removes():
    """Not a micro-optimisation: `ext` is the field that grows without bound as a board ages,
    and it is the one no caller filtering a board ever reads."""
    from kanban_pro.core.outline import project_cards

    board = [_card(f"c{i}", f"VLM-{i}: something", ext_kb=40) for i in range(21)]
    full = len(json.dumps([c.model_dump(mode="json") for c in board]))
    slim = len(json.dumps(project_cards(board, ["title", "placements", "assignees"])))

    assert full > 800_000, "the fixture must actually be over the 1 MiB-class payload"
    assert slim < 5_000
    assert slim * 100 < full, "a projection has to be a different order of magnitude"


def test_an_unknown_field_raises_and_names_the_real_ones():
    """Same rule as `card_part`: a typo silently dropped would return cards missing the very
    field the caller is about to branch on, and "the field is empty" must never look the same
    as "you asked for something that does not exist"."""
    from kanban_pro.core.outline import project_cards

    with pytest.raises(KeyError) as e:
        project_cards([_card("c1", "t")], ["title", "titel", "assignee"])

    msg = e.value.args[0]
    assert "titel" in msg and "assignee" in msg
    assert "title" in msg and "placements" in msg, "it must name what IS available"


def test_every_canonical_card_field_is_selectable():
    """CARD_FIELDS is read off the model rather than kept by hand, so a field added to `Card`
    is selectable the same day and one removed stops being accepted."""
    from kanban_pro.core.outline import CARD_FIELDS, project_cards

    assert {"id", "title", "placements", "assignees", "ext", "checks"} <= CARD_FIELDS
    got = project_cards([_card("c1", "t")], sorted(CARD_FIELDS))
    assert set(got[0]) == CARD_FIELDS


def test_an_empty_field_list_still_yields_identifiable_cards():
    """Degenerate but reachable — a caller counting cards per board. It must not explode, and
    it must not silently become "all fields"."""
    from kanban_pro.core.outline import project_cards

    got = project_cards([_card("c1", "t"), _card("c2", "u")], [])
    assert got == [{"id": "c1"}, {"id": "c2"}]


def _watched(cid: str, *, branch: str, mr_state: str, ext_kb: int = 40) -> Card:
    """A card shaped the way `verde-mr-watch` meets one: two short strings it needs, buried
    under a work report that is three orders of magnitude bigger."""
    return Card(
        id=cid,
        title=f"[BUILD] VLM-{cid}: something",
        placements=[Placement(board_id="vlm", column_id="vlm:running", position=0)],
        ext={
            "work_report": {
                "handoff": {"branch": branch, "mr_state": mr_state},
                "findings": [{"body": "x" * (ext_kb * 1024)}],
            },
            "session": {"log": "y" * 4096},
        },
    )


def test_a_dotted_path_narrows_ext_to_one_subtree():
    from kanban_pro.core.outline import project_cards

    got = project_cards(
        [_watched("c1", branch="chore/LETU-371/x", mr_state="open")],
        ["title", "placements", "ext.work_report.handoff"],
    )

    assert got[0]["ext"] == {"work_report": {"handoff": {"branch": "chore/LETU-371/x",
                                                        "mr_state": "open"}}}


def test_naming_ext_alone_narrows_nothing_and_a_path_is_the_difference():
    """The regression this exists for. `verde-mr-watch` listed ["title", "placements", "ext"]
    to read two strings per card, which LOOKS projected and ships the whole board: past 1 MiB
    the SSE client refuses the event, the call fails as "SSE stream ended without a response",
    and the pass stops arming MR subscriptions on every board that has grown."""
    from kanban_pro.core.outline import project_cards

    board = [_watched(f"c{i}", branch=f"b{i}", mr_state="open", ext_kb=50) for i in range(21)]
    named_whole = len(json.dumps(project_cards(board, ["title", "placements", "ext"])))
    by_path = len(json.dumps(
        project_cards(board, ["title", "placements", "ext.work_report.handoff"])))

    assert named_whole > 1024 * 1024, "the fixture must reach the ceiling that broke mr-watch"
    assert by_path < 5_000


def test_a_path_that_does_not_resolve_is_absent_rather_than_an_error():
    """`ext` has no schema and most cards carry no work report at all, so refusing an
    unresolved path would refuse the ordinary card rather than the typo. The opposite rule
    holds one level up, where the root IS a model field and a typo is checkable."""
    from kanban_pro.core.outline import project_cards

    got = project_cards([_card("c1", "t")], ["ext.work_report.handoff"])

    assert got == [{"id": "c1", "ext": {}}]


def test_a_path_into_a_field_that_is_not_a_mapping_raises():
    from kanban_pro.core.outline import project_cards

    with pytest.raises(KeyError) as e:
        project_cards([_card("c1", "t")], ["checks.key"])

    assert "checks" in e.value.args[0] and "ext" in e.value.args[0]


def test_an_unknown_root_still_raises_when_it_carries_a_path():
    from kanban_pro.core.outline import project_cards

    with pytest.raises(KeyError) as e:
        project_cards([_card("c1", "t")], ["exts.work_report"])

    assert "exts" in e.value.args[0]


def test_the_whole_field_wins_over_a_path_into_it():
    """Order must not decide it: a caller that asks for both wants everything, whichever way
    round it named them."""
    from kanban_pro.core.outline import project_cards

    card = _watched("c1", branch="b", mr_state="open", ext_kb=0)
    first = project_cards([card], ["ext", "ext.work_report.handoff"])
    second = project_cards([card], ["ext.work_report.handoff", "ext"])

    assert first == second
    assert "session" in first[0]["ext"], "the whole field means the whole field"


def test_a_malformed_path_raises_rather_than_silently_meaning_something_else():
    from kanban_pro.core.outline import project_cards

    for bad in ("ext.", ".ext", "ext..work_report"):
        with pytest.raises(KeyError):
            project_cards([_card("c1", "t")], [bad])


def test_a_dotted_key_inside_ext_is_matched_whole():
    """`ext`'s own top-level keys are namespaced and carry dots — `verde.project`,
    `estes.signal` — so a dot in a path is not reliably a descent. The longest literal key at
    each level wins, which reads the stamp as the one key it is with no escaping syntax."""
    from kanban_pro.core.outline import project_cards

    card = Card(
        id="c1",
        title="t",
        placements=[Placement(board_id="vlm", column_id="vlm:running", position=0)],
        ext={
            "verde.project": {"name": "letuska-crew", "gitlab": "web/letuska-crew"},
            "work_report": {"handoff": {"branch": "b"}, "findings": ["x" * 4096]},
        },
    )

    got = project_cards([card], ["ext.verde.project", "ext.work_report.handoff"])

    assert got[0]["ext"] == {
        "verde.project": {"name": "letuska-crew", "gitlab": "web/letuska-crew"},
        "work_report": {"handoff": {"branch": "b"}},
    }
