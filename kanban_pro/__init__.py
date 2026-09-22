"""kanban-pro: a backend-agnostic kanban proxy (ports & adapters).

One canonical kanban model + a KanbanBackend port; each backend is a swappable
adapter. See SPEC.md for the authoritative design.
"""

#: THE single source of the version — `pyproject.toml` reads it from here (hatchling
#: `[tool.hatch.version]`), so the two cannot drift.
#:
#: Every long-lived surface reports it (`--version`, `/api/meta`, `kanban://capabilities`)
#: for one specific reason: a server serves the board with the classes it imported at
#: STARTUP, so an edited file and a running process routinely disagree. A version nobody can
#: read from the outside makes that indistinguishable from a bug in the code you are reading.
__version__ = "0.11.1"

__all__ = ["__version__"]
