from pathlib import Path

from kanban_pro.config import load_jira_sites


def test_reads_tables_widen_the_worklog_sites_and_merge_by_host(tmp_path: Path) -> None:
    routes = tmp_path / "routes.toml"
    routes.write_text(
        """
[routes.VLM]
adapter = "jira"
base_url = "https://a.example"
project_keys = ["VLM"]
writes = ["comments"]

[routes.OTHER]
adapter = "jira"
base_url = "https://b.example"
project_keys = ["DD"]

[reads.a]
base_url = "https://a.example"
project_keys = ["AIR", "LETU", "VLM"]
"""
    )
    sites = {s.base_url: s for s in load_jira_sites(routes)}
    assert sites["https://a.example"].project_keys == ["VLM", "AIR", "LETU"]
    assert sites["https://a.example"].writes == []
    assert sites["https://b.example"].project_keys == ["DD"]
    assert len(sites) == 2
