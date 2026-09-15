"""Jira's declared native Capability set — and what is deliberately absent, and why.

`LABELS` and `ASSIGNEES` are declared: a Jira issue carries a flat label list and a
single assignee natively, and both map straight across in `mapping.card`.

`COMMENTS` is NOT declared. This is the load-bearing decision of this package.
Declaring it would make the augmenting layer treat Jira as the system of record for
comments, so every agent's `add_comment` on a Jira-backed card would write to Jira
whatever the site was configured for. Leaving it undeclared makes the augmenting layer
polyfill comments into kanban-pro's own store, which is what a site whose `writes` is
empty (the default) wants — Jira's own comments still reach a reader, through the
separate `ContributesComments` protocol this package exports from `__init__.py`. A site
whose `writes` names `"comments"` takes the write per card through the `AcceptsComments`
protocol instead, which the augmenting layer probes before the store; one whose `writes`
names `"issues"` creates an issue from `create_card`, which is a port write and needs no
capability of its own.

`CUSTOM_FIELDS` is NOT declared. Jira does have custom fields, but declaring this
capability tells `config.open_stack()` the backend can store kanban-pro's `ext`, and it
cannot. Left undeclared, the Tier-2 overlay store holds our `ext`, and `card.ext["jira"]`
still rides along on every read regardless.

`WORKFLOW` is NOT declared, so the core's own state machine governs the board rather
than Jira's transition graph. This adapter cannot transition anything; declaring
Jira's workflow as native would advertise a capability nothing here fulfils.
"""

from __future__ import annotations

from kanban_pro.ports import Capability

CAPABILITIES = frozenset({Capability.LABELS, Capability.ASSIGNEES})

__all__ = ["CAPABILITIES"]
