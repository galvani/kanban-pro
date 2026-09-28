"""Jira Cloud REST v3 client, plus the JQL/ADF helpers it depends on.

Lifted from `~/code/gitlab-pro/gitlab_pro/adapters/jira.py` (gitlab-pro is local-only,
unpublished, with no git remote, so kanban-pro cannot depend on it as a package — this
is a copy, not an import). The read surface came across whole: `fetch_issues`, `search`,
`issue`, `myself`, `aclose`, the two JQL builders and `adf_to_text`. The writes are
`add_comment` and `create_issue`, each reached only through a route whose `writes` names
it; transitions and worklogs stay behind, since a method that exists but must never be
called is a method someone eventually calls.

Two field projections exist because an MCP response is one SSE event capped at 1 MiB:
a project with hundreds of tickets blows that limit if every card in a list carries a
full description. `LIST_FIELDS` feeds `search`; `ISSUE_FIELDS` adds `reporter` and
`description` for a single-issue fetch.

Worklog and time-tracking READS live here too (`worklogs`, `build_worklog_jql`) — the
worklog view's own fetch, replacing what used to be a shell-out to codehost-pro's CLI for
every page load. Worklog WRITES stay in codehost-pro's `log-work`, never here: transitions
and worklog writes stay behind for the same reason `add_comment`/`create_issue` are gated
by `site.writes` — a method that exists but must never be called is a method someone
eventually calls.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from pydantic import BaseModel, Field

from kanban_pro.adapters.jira.errors import check_response, translate_transport

LIST_FIELDS = "summary,status,assignee,priority,issuetype,updated,created,labels"
ISSUE_FIELDS = LIST_FIELDS + ",reporter,description"
_CHUNK = 50  # keys per JQL "key in (...)" query
_PAGE = 100
#: the worklog window JQL will search in one query; matches codehost-pro's own bound
MAX_WORKLOG_WINDOW_DAYS = 62
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# A backlog/delta query is assembled from fixed fragments, never from caller text:
# every value is looked up in these maps, and the project key is regex-validated
# before it reaches the string. Raw JQL would let a caller widen its own query past
# the site's whitelist, which the adapter enforces separately (see __init__.py).
_STATUS_CLAUSES = {
    "open": 'statusCategory IN ("To Do", "In Progress")',
    "todo": 'statusCategory = "To Do"',
    "in_progress": 'statusCategory = "In Progress"',
    "done": "statusCategory = Done",
    "any": "",
}
_ASSIGNEE_CLAUSES = {
    "any": "",
    "me": "assignee = currentUser()",
    "unassigned": "assignee IS EMPTY",
}
_ORDER_CLAUSES = {
    "rank": "Rank ASC",
    "priority": "priority DESC, Rank ASC",
    "updated": "updated DESC",
    "created": "created DESC",
}
_PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")
_ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}-\d+$")

STATUS_FILTERS = tuple(_STATUS_CLAUSES)
ASSIGNEE_FILTERS = tuple(_ASSIGNEE_CLAUSES)
ORDERS = tuple(_ORDER_CLAUSES)
WRITES = frozenset({"comments", "issues"})


def build_backlog_jql(
    project: str, status: str = "open", assignee: str = "any", order: str = "rank"
) -> str:
    """Pure JQL builder for one project's backlog. Raises ValueError on anything it
    cannot express from its fixed vocabulary."""
    if not _PROJECT_KEY_RE.match(project):
        raise ValueError(f"{project!r} is not a Jira project key")
    for label, value, table in (
        ("status", status, _STATUS_CLAUSES),
        ("assignee", assignee, _ASSIGNEE_CLAUSES),
        ("order", order, _ORDER_CLAUSES),
    ):
        if value not in table:
            raise ValueError(f"unknown {label} {value!r}; expected one of {', '.join(table)}")
    clauses = [f"project = {project}", _STATUS_CLAUSES[status], _ASSIGNEE_CLAUSES[assignee]]
    return " AND ".join(c for c in clauses if c) + f" ORDER BY {_ORDER_CLAUSES[order]}"


def build_worklog_jql(project_keys: list[str], date_from: str, date_to: str) -> str:
    """Pure JQL builder for "what did I log, in these projects, between two local
    calendar dates (inclusive)". Same fixed-fragment discipline as `build_backlog_jql`:
    every project key is regex-validated and both dates are checked as strict
    YYYY-MM-DD before they reach the string. Raises ValueError on anything it cannot
    express."""
    if not project_keys:
        raise ValueError("no Jira project to search (whitelist is empty)")
    for key in project_keys:
        if not _PROJECT_KEY_RE.match(key):
            raise ValueError(f"{key!r} is not a Jira project key")
    for label, value in (("date_from", date_from), ("date_to", date_to)):
        if not _DATE_RE.match(value):
            raise ValueError(f"{label} {value!r} is not a date (YYYY-MM-DD)")
    if date_from > date_to:
        raise ValueError(f"date_from {date_from!r} is after date_to {date_to!r}")
    span = (datetime.strptime(date_to, "%Y-%m-%d") - datetime.strptime(date_from, "%Y-%m-%d")).days
    if span > MAX_WORKLOG_WINDOW_DAYS:
        raise ValueError(
            f"window is {span} days; max is {MAX_WORKLOG_WINDOW_DAYS} — narrow date_from/date_to"
        )
    projects = ", ".join(project_keys)
    return (
        f'worklogAuthor = currentUser() AND worklogDate >= "{date_from}"'
        f' AND worklogDate <= "{date_to}" AND project in ({projects})'
    )


def build_delta_jql(project: str, minutes: int) -> str:
    """Everything in one project touched in the last `minutes` minutes, oldest change
    first. The window is RELATIVE on purpose: a JQL datetime literal is interpreted in
    the Jira user's own timezone and is only minute-granular, so an absolute watermark
    silently shifts by whatever account authenticates; `-7m` means the same thing on
    every site."""
    if not _PROJECT_KEY_RE.match(project):
        raise ValueError(f"{project!r} is not a Jira project key")
    return f"project = {project} AND updated >= -{max(1, int(minutes))}m ORDER BY updated ASC"


def adf_to_text(node: Any) -> str:
    """Flatten an Atlassian Document Format tree to plain text. Tolerant by design:
    unknown node types contribute their children's text and nothing else."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_to_text(n) for n in node)
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return str(node.get("text", ""))
    if node.get("type") == "hardBreak":
        return "\n"
    inner = adf_to_text(node.get("content"))
    if node.get("type") in {"paragraph", "heading", "listItem", "codeBlock", "blockquote"}:
        return inner + "\n"
    return inner


def text_to_adf(text: str) -> dict[str, Any]:
    """Plain text -> minimal ADF: one paragraph per non-empty line, blank lines dropped.
    Jira Cloud v3 refuses a string body, so this is the only shape a comment or an issue
    description may take.
    A `[~accountid:<id>]` token becomes a mention node — the kind that notifies; plain
    "@Name" text stays literal and pings nobody."""
    content = [
        {"type": "paragraph", "content": _line_nodes(line)}
        for line in (raw.strip("\r") for raw in text.split("\n"))
        if line.strip()
    ]
    if not content:
        raise ValueError("comment body is empty")
    return {"type": "doc", "version": 1, "content": content}


_MENTION_RE = re.compile(r"\[~accountid:([0-9A-Za-z:_-]+)\]")


def _line_nodes(line: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    pos = 0
    for m in _MENTION_RE.finditer(line):
        if m.start() > pos:
            nodes.append({"type": "text", "text": line[pos : m.start()]})
        nodes.append({"type": "mention", "attrs": {"id": m.group(1)}})
        pos = m.end()
    if pos < len(line):
        nodes.append({"type": "text", "text": line[pos:]})
    return nodes or [{"type": "text", "text": line}]


class JiraSite(BaseModel):
    """Which Jira site this adapter talks to, and the whitelist that bounds it.

    `project_keys` is the whitelist enforced by `JiraAdapter._project` — empty refuses
    every project, which is the required default. `writes` names what may reach the
    site (`WRITES`): `"comments"` posts an agent's comment on a routed card to the
    ticket instead of kanban-pro's own store, `"issues"` creates an issue from
    `create_card`; the empty default is read-only. The env var names default to
    gitlab-pro's own (`GILAB_PRO_JIRA_EMAIL`/`GITLAB_PRO_JIRA_TOKEN` — see below) so one
    keys-pro-held credential can serve both processes; they stay overridable fields so
    that sharing is a choice, not an accident.
    """

    base_url: str
    project_keys: list[str] = Field(default_factory=list)
    email_env: str = "GITLAB_PRO_JIRA_EMAIL"
    token_env: str = "GITLAB_PRO_JIRA_TOKEN"
    poll_minutes: int = 5
    writes: list[str] = Field(default_factory=list)

    def credentials(self) -> tuple[str, str]:
        import os

        email = os.environ.get(self.email_env, "")
        token = os.environ.get(self.token_env, "")
        if not email or not token:
            raise RuntimeError(
                f"Jira credentials missing: set {self.email_env} and {self.token_env}"
            )
        return email, token


@dataclass(frozen=True)
class RateLimit:
    """Where the core's retry layer (SPEC decision 8, not built yet) should read Jira's
    rate-limit signal from once it exists. A pure declaration: nothing in this adapter
    retries or backs off today — every method here makes one request and raises."""

    status_codes: frozenset[int]
    retry_after_header: str | None = None


RATE_LIMIT = RateLimit(status_codes=frozenset({429}), retry_after_header="Retry-After")


class JiraClient:
    """Async httpx client over Jira Cloud REST v3."""

    def __init__(self, site: JiraSite) -> None:
        email, token = site.credentials()
        self._client = httpx.AsyncClient(
            base_url=site.base_url.rstrip("/"),
            auth=(email, token),
            headers={"User-Agent": "kanban-pro-jira-adapter"},
            timeout=30.0,
        )
        self.site = site
        self._account_id: str = ""

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._client.request(method, url, **kwargs)
        except httpx.TransportError as exc:
            raise translate_transport(exc) from None

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        resp = await self._call(method, url, **kwargs)
        check_response(resp)
        return resp

    async def fetch_issues(self, keys: list[str]) -> list[dict[str, Any]]:
        """Batched fetch. A single unknown key 400s the whole `key in (...)` query, so
        a failing chunk degrades to per-key GETs with 404s skipped."""
        out: list[dict[str, Any]] = []
        for i in range(0, len(keys), _CHUNK):
            chunk = keys[i : i + _CHUNK]
            jql = f"key in ({', '.join(chunk)})"
            resp = await self._call(
                "POST",
                "/rest/api/3/search/jql",
                json={"jql": jql, "fields": LIST_FIELDS.split(","), "maxResults": _PAGE},
            )
            if resp.status_code == 400:
                for key in chunk:
                    issue = await self.issue(key, fields=LIST_FIELDS)
                    if issue is not None:
                        out.append(issue)
                continue
            check_response(resp)
            out.extend(resp.json().get("issues", []))
        return out

    async def search(
        self, jql: str, limit: int | None = None, *, fields: str = LIST_FIELDS
    ) -> list[dict[str, Any]]:
        """Run one JQL query, paging until exhausted or `limit` issues are in hand.
        Callers never pass agent text — see `build_backlog_jql`/`build_delta_jql`."""
        issues: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            page = _PAGE if limit is None else min(_PAGE, limit - len(issues))
            body: dict[str, Any] = {"jql": jql, "fields": fields.split(","), "maxResults": page}
            if token:
                body["nextPageToken"] = token
            resp = await self._request("POST", "/rest/api/3/search/jql", json=body)
            data = resp.json()
            issues.extend(data.get("issues", []))
            token = data.get("nextPageToken")
            if not token or (limit is not None and len(issues) >= limit):
                return issues[:limit] if limit is not None else issues

    async def issue(self, key: str, *, fields: str = ISSUE_FIELDS) -> dict[str, Any] | None:
        resp = await self._call("GET", f"/rest/api/3/issue/{key}", params={"fields": fields})
        if resp.status_code == 404:
            return None
        check_response(resp)
        return dict(resp.json())

    async def myself(self) -> str:
        """The accountId this client authenticates as, cached for the client's life."""
        if not self._account_id:
            resp = await self._request("GET", "/rest/api/3/myself")
            self._account_id = str(resp.json().get("accountId") or "")
        return self._account_id

    async def worklogs(self, key: str) -> list[dict[str, Any]]:
        """Every worklog entry on `key`, paginated off the dedicated endpoint — never
        the search response's own `worklog` field, which Jira truncates at 20 entries."""
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            resp = await self._request(
                "GET",
                f"/rest/api/3/issue/{key}/worklog",
                params={"startAt": start, "maxResults": 1000},
            )
            data = resp.json()
            page = list(data.get("worklogs", []))
            out.extend(page)
            start += len(page)
            if not page or start >= int(data.get("total", 0)):
                return out

    async def list_comments(self, key: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            resp = await self._request(
                "GET",
                f"/rest/api/3/issue/{key}/comment",
                params={"startAt": start, "maxResults": 100},
            )
            data = resp.json()
            page = list(data.get("comments", []))
            out.extend(page)
            start += len(page)
            if not page or start >= int(data.get("total", 0)):
                return out

    async def assignable_users(self, project_key: str, query: str) -> list[tuple[str, str]]:
        """(accountId, displayName) of the users Jira would let a caller assign an issue
        to in this project whose name or e-mail starts with `query` — the people on the
        project, as opposed to the people on one ticket. Jira matches the prefix
        itself, so a bare first name is the right query and `_match` narrows it."""
        resp = await self._request(
            "GET",
            "/rest/api/3/user/assignable/search",
            params={"project": project_key, "query": query, "maxResults": 50},
        )
        return [
            (str(u.get("accountId") or ""), str(u.get("displayName") or ""))
            for u in resp.json()
            if u.get("accountId") and u.get("active", True)
        ]

    async def add_comment(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST one comment; `body` is an ADF document (see `text_to_adf`)."""
        resp = await self._request("POST", f"/rest/api/3/issue/{key}/comment", json={"body": body})
        return dict(resp.json())

    async def create_issue(self, project_key: str, fields: dict[str, Any]) -> dict[str, Any]:
        """POST one issue into `project_key`; `fields` is Jira's own `fields` object minus
        `project`, a `description` in ADF (see `text_to_adf`)."""
        resp = await self._request(
            "POST",
            "/rest/api/3/issue",
            json={"fields": {"project": {"key": project_key}, **fields}},
        )
        return dict(resp.json())

    async def project_statuses(self, key: str) -> list[dict[str, Any]]:
        """`GET /project/{key}/statuses` answers PER ISSUE TYPE (bug statuses, story
        statuses, ...); this returns their union, deduplicated by status id, since
        kanban-pro models one column set per board, not per issue type."""
        resp = await self._request("GET", f"/rest/api/3/project/{key}/statuses")
        seen: dict[str, dict[str, Any]] = {}
        for issue_type in resp.json():
            for status in issue_type.get("statuses", []):
                seen[str(status["id"])] = status
        return list(seen.values())


__all__ = [
    "ASSIGNEE_FILTERS",
    "ISSUE_FIELDS",
    "LIST_FIELDS",
    "ORDERS",
    "RATE_LIMIT",
    "STATUS_FILTERS",
    "WRITES",
    "JiraClient",
    "JiraSite",
    "RateLimit",
    "MAX_WORKLOG_WINDOW_DAYS",
    "adf_to_text",
    "build_backlog_jql",
    "build_delta_jql",
    "build_worklog_jql",
    "text_to_adf",
]
