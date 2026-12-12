# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Regression tests for changelog-managed pull-request bodies."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.workflow_scripts import load_script

pr_body = load_script("pr_body")
github_api = load_script("github_api")
ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "pr_body.py"
START = "<!-- remote-ssh-mcp-changelog:start -->"
END = "<!-- remote-ssh-mcp-changelog:end -->"


def _run(tmp_path: Path, changelog: str, body: str = "") -> tuple[int, str, str]:
    changelog_path = tmp_path / "CHANGELOG.md"
    body_path = tmp_path / "body.md"
    output = tmp_path / "output.md"
    changelog_path.write_text(changelog, encoding="utf-8")
    body_path.write_text(body, encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "render",
            "--changelog",
            str(changelog_path),
            "--existing-body",
            str(body_path),
            "--output",
            str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    return (
        result.returncode,
        output.read_text(encoding="utf-8") if output.exists() else "",
        result.stderr,
    )


def test_prefers_populated_unreleased_without_a_version_change(tmp_path: Path) -> None:
    code, output, error = _run(
        tmp_path,
        (
            "# Changelog\n\n## Unreleased\n\n### Changed\n\n- Pending change.\n\n"
            "## 0.2.0 - 2026-08-29\n\n- Published change.\n"
        ),
        "Manual context.\n",
    )

    assert code == 0, error
    assert output == (
        f"Manual context.\n\n{START}\n## Unreleased\n\n### Changed\n\n"
        f"- Pending change.\n{END}\n"
    )


def test_skips_empty_unreleased_and_preserves_manual_body(tmp_path: Path) -> None:
    code, output, error = _run(
        tmp_path,
        "# Changelog\n\n## Unreleased\n\n## 0.2.0 - 2026-08-29\n\n- Exact change.\n",
        "Manual context.\n",
    )

    assert code == 0, error
    assert output == (
        f"Manual context.\n\n{START}\n## 0.2.0 - 2026-08-29\n\n- Exact change.\n{END}\n"
    )


def test_replaces_only_the_managed_block(tmp_path: Path) -> None:
    existing = f"Before.\n\n{START}\n## Old\n\n- Old.\n{END}\n\nAfter.\n"
    code, output, error = _run(
        tmp_path,
        "# Changelog\r\n\r\n## 0.2.1 - 2026-09-01\r\n\r\n- Fresh.\r\n",
        existing,
    )

    assert code == 0, error
    assert output == (
        f"Before.\n\n{START}\n## 0.2.1 - 2026-09-01\n\n- Fresh.\n{END}\n\nAfter.\n"
    )


def test_rejects_missing_release_entries(tmp_path: Path) -> None:
    code, output, error = _run(tmp_path, "# Changelog\n\n## Unreleased\n")

    assert code == 1
    assert output == ""
    assert "bullet entry" in error


def test_rejects_malformed_or_reserved_markers(tmp_path: Path) -> None:
    code, output, error = _run(
        tmp_path,
        "# Changelog\n\n## 0.2.1 - 2026-09-01\n\n- Fresh.\n",
        f"Manual.\n\n{START}\n",
    )
    assert code == 1
    assert output == ""
    assert "invalid managed markers" in error

    code, output, error = _run(
        tmp_path,
        f"# Changelog\n\n## 0.2.1 - 2026-09-01\n\n- {START}\n",
    )
    assert code == 1
    assert output == ""
    assert "reserved marker" in error


def test_rejects_an_oversized_existing_body(tmp_path: Path) -> None:
    code, output, error = _run(
        tmp_path,
        "# Changelog\n\n## 0.2.1 - 2026-09-01\n\n- Fresh.\n",
        "x" * 65_537,
    )

    assert code == 1
    assert output == ""
    assert "size limit" in error


class PullRequests:
    """A pull request whose successive body reads are scripted."""

    repository = "kogeler/remote-ssh-mcp-server"

    def __init__(self, *bodies: str | None) -> None:
        self.bodies = list(bodies)
        self.updates: list[str] = []

    def path(self, suffix: str) -> str:
        return f"/repos/{self.repository}{suffix}"

    def json(self, method: str, path: str, *, payload: Any = None) -> Any:
        assert path == self.path("/pulls/7")
        if method == "GET":
            return {"body": self.bodies.pop(0)}
        assert method == "PATCH"
        self.updates.append(payload["body"])
        return {"body": payload["body"]}


CHANGELOG = "# Changelog\n\n## Unreleased\n\n- Pending.\n"
MANAGED = f"Manual.\n\n{START}\n## Unreleased\n\n- Pending.\n{END}\n"


def test_sync_writes_only_the_managed_block_of_an_unchanged_body() -> None:
    github = PullRequests("Manual.\n", "Manual.\n")

    assert pr_body.synchronize(github, 7, CHANGELOG) is True
    assert github.updates == [MANAGED]


def test_sync_refuses_a_concurrent_edit_and_skips_a_matching_body() -> None:
    racing = PullRequests("Manual.\n", "Edited meanwhile.\n")
    with pytest.raises(pr_body.PullRequestBodyError, match="concurrent overwrite"):
        pr_body.synchronize(racing, 7, CHANGELOG)
    assert racing.updates == []

    current = PullRequests(MANAGED, MANAGED)
    assert pr_body.synchronize(current, 7, CHANGELOG) is False
    assert current.updates == []

    empty = PullRequests(None, None)
    assert pr_body.synchronize(empty, 7, CHANGELOG) is True
    assert empty.updates == [f"{START}\n## Unreleased\n\n- Pending.\n{END}\n"]

    oversized = PullRequests("x" * 65_537)
    with pytest.raises(pr_body.PullRequestBodyError, match="size limit"):
        pr_body.synchronize(oversized, 7, CHANGELOG)


@pytest.mark.parametrize(
    ("event", "message"),
    [
        (
            {"pull_request": {"number": 7, "head": {"repo": {"full_name": "fork/x"}}}},
            "fork",
        ),
        ({"pull_request": {"number": 7, "head": {"repo": None}}}, "fork"),
        ({}, "fork"),
        (
            {
                "pull_request": {
                    "number": 0,
                    "head": {"repo": {"full_name": PullRequests.repository}},
                }
            },
            "number",
        ),
    ],
)
def test_sync_accepts_only_same_repository_pull_requests(
    event: dict[str, Any], message: str
) -> None:
    with pytest.raises(pr_body.PullRequestBodyError, match=message):
        pr_body.same_repository_pull_request(event, PullRequests.repository)


def test_sync_command_reads_the_event_and_uses_the_job_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG, encoding="utf-8")
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "pull_request": {
                    "number": 7,
                    "head": {"repo": {"full_name": PullRequests.repository}},
                }
            }
        ),
        encoding="utf-8",
    )
    github = PullRequests("Manual.\n", "Manual.\n")
    monkeypatch.setattr(
        github_api.GitHub, "from_environment", classmethod(lambda cls: github)
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    assert pr_body.main(["sync", "--changelog", str(changelog)]) == 0
    assert github.updates == [MANAGED]
    assert "changelog section written" in capsys.readouterr().out
    monkeypatch.delenv("GITHUB_EVENT_PATH")
    assert pr_body.main(["sync", "--changelog", str(changelog)]) == 1
    assert "GITHUB_EVENT_PATH is required" in capsys.readouterr().err
