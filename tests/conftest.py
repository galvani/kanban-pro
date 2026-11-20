"""Suite-wide fixtures.

`no_routes_by_default` exists for exactly one reason: `config.routes_path()`'s ON SWITCH
is "a file exists at $KANBAN_PRO_ROUTES" (SPEC §5), and this repo has already been burned
once by a feature shaped that way — `state/signals.yaml`'s mere presence turned a test
suite into a live writer on the day someone created it (verde's journal, 2026-09).
`open_stack()` must never see a developer's real `routes.toml` by accident, so every test
process gets `$KANBAN_PRO_ROUTES` pointed at an empty tmp path before a single test runs.

`empty_registry_by_default` does the same for `$KANBAN_PROJECTS_REGISTRY`: the developer's real
projects registry decides which boards agents may write, so no test may read it. A test that
needs an agent to write registers its boards in a registry of its own.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True, scope="session")
def no_routes_by_default(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    missing = tmp_path_factory.mktemp("kanban-pro-routes") / "routes.toml"
    old = os.environ.get("KANBAN_PRO_ROUTES")
    os.environ["KANBAN_PRO_ROUTES"] = str(missing)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("KANBAN_PRO_ROUTES", None)
        else:
            os.environ["KANBAN_PRO_ROUTES"] = old


@pytest.fixture(autouse=True, scope="session")
def empty_registry_by_default(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    missing = tmp_path_factory.mktemp("kanban-pro-registry") / "projects.json"
    old = os.environ.get("KANBAN_PROJECTS_REGISTRY")
    os.environ["KANBAN_PROJECTS_REGISTRY"] = str(missing)
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("KANBAN_PROJECTS_REGISTRY", None)
        else:
            os.environ["KANBAN_PROJECTS_REGISTRY"] = old
