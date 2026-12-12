# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Build a pull-request body with a changelog-managed section.

render --changelog FILE --existing-body FILE --output FILE
    write the body with its managed block replaced or appended.
sync --changelog FILE
    in the PR metadata workflow: read the body of the event's same-repository
    pull request, render it, re-read the body, and write only when nobody
    edited it meanwhile.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

START_MARKER = "<!-- remote-ssh-mcp-changelog:start -->"
END_MARKER = "<!-- remote-ssh-mcp-changelog:end -->"
MAX_CHANGELOG_BYTES = 1_000_000
MAX_PR_BODY_BYTES = 65_536
SECTION_HEADING = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)


class PullRequestBodyError(ValueError):
    """Raised when changelog or PR body content is unsafe to synchronize."""


def _read_text(path: Path, *, label: str, maximum_bytes: int) -> str:
    if path.stat().st_size > maximum_bytes:
        raise PullRequestBodyError(f"{label} exceeds the supported size limit")
    return path.read_text(encoding="utf-8")


def latest_changelog_section(changelog: str) -> str:
    """Return the newest level-two section containing a bullet entry."""

    normalized = changelog.replace("\r\n", "\n").replace("\r", "\n")
    matches = list(SECTION_HEADING.finditer(normalized))
    if not matches:
        raise PullRequestBodyError("CHANGELOG.md has no level-two section")
    for index, match in enumerate(matches):
        end = (
            matches[index + 1].start() if index + 1 < len(matches) else len(normalized)
        )
        content = normalized[match.end() : end].strip()
        if content and re.search(r"^- ", content, re.MULTILINE) is not None:
            section = f"## {match.group(1).strip()}\n\n{content}"
            if START_MARKER in section or END_MARKER in section:
                raise PullRequestBodyError(
                    "CHANGELOG.md section contains a reserved marker"
                )
            return section
    raise PullRequestBodyError("CHANGELOG.md has no section containing a bullet entry")


def updated_body(existing_body: str, section: str) -> str:
    """Replace only the single managed block while preserving manual text."""

    normalized = existing_body.replace("\r\n", "\n").replace("\r", "\n")
    start_count = normalized.count(START_MARKER)
    end_count = normalized.count(END_MARKER)
    if start_count != end_count or start_count > 1:
        raise PullRequestBodyError("pull-request body has invalid managed markers")
    block = f"{START_MARKER}\n{section}\n{END_MARKER}"
    if start_count == 0:
        parts = [normalized.strip(), block]
    else:
        start = normalized.index(START_MARKER)
        end = normalized.index(END_MARKER)
        if end < start:
            raise PullRequestBodyError("pull-request body has invalid managed markers")
        end += len(END_MARKER)
        parts = [normalized[:start].strip(), block, normalized[end:].strip()]
    updated = "\n\n".join(part for part in parts if part) + "\n"
    if len(updated.encode("utf-8")) > MAX_PR_BODY_BYTES:
        raise PullRequestBodyError(
            "updated body exceeds the GitHub pull-request body limit"
        )
    return updated


def _github_api() -> ModuleType:
    path = Path(__file__).resolve().parent / "github_api.py"
    existing = sys.modules.get("github_api")
    if existing is not None and getattr(existing, "__file__", None) == str(path):
        return existing
    spec = importlib.util.spec_from_file_location("github_api", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["github_api"] = module
    spec.loader.exec_module(module)
    return module


def _body(pull: object) -> str:
    if not isinstance(pull, dict):
        raise PullRequestBodyError("GitHub returned an invalid pull request")
    body = pull.get("body")
    if body is None:
        return ""
    if not isinstance(body, str):
        raise PullRequestBodyError("GitHub returned an invalid pull-request body")
    if len(body.encode("utf-8")) > MAX_PR_BODY_BYTES:
        raise PullRequestBodyError("pull-request body exceeds the supported size limit")
    return body


def same_repository_pull_request(event: object, repository: str) -> int:
    """Return the event's pull-request number only for a branch of this repository."""
    pull = event.get("pull_request") if isinstance(event, dict) else None
    head = pull.get("head") if isinstance(pull, dict) else None
    head_repository = head.get("repo") if isinstance(head, dict) else None
    number = pull.get("number") if isinstance(pull, dict) else None
    if (
        not isinstance(head_repository, dict)
        or head_repository.get("full_name") != repository
    ):
        raise PullRequestBodyError("refusing to update a pull request from a fork")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise PullRequestBodyError("the event has no pull-request number")
    return number


def synchronize(github: Any, number: int, changelog: str) -> bool:
    """Write the managed block unless the body changed since it was read."""
    path = github.path(f"/pulls/{number}")
    previous = _body(github.json("GET", path))
    updated = updated_body(previous, latest_changelog_section(changelog))
    current = _body(github.json("GET", path))
    if current != previous:
        raise PullRequestBodyError(
            "pull-request body changed; refusing concurrent overwrite"
        )
    if updated == current:
        return False
    github.json("PATCH", path, payload={"body": updated})
    return True


def _render(arguments: argparse.Namespace) -> None:
    changelog = _read_text(
        arguments.changelog,
        label="CHANGELOG.md",
        maximum_bytes=MAX_CHANGELOG_BYTES,
    )
    existing = _read_text(
        arguments.existing_body,
        label="pull-request body",
        maximum_bytes=MAX_PR_BODY_BYTES,
    )
    arguments.output.write_text(
        updated_body(existing, latest_changelog_section(changelog)),
        encoding="utf-8",
    )


def _sync(arguments: argparse.Namespace) -> None:
    api = _github_api()
    changelog = _read_text(
        arguments.changelog,
        label="CHANGELOG.md",
        maximum_bytes=MAX_CHANGELOG_BYTES,
    )
    github = api.GitHub.from_environment()
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not event_path:
        raise PullRequestBodyError("GITHUB_EVENT_PATH is required")
    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    number = same_repository_pull_request(event, github.repository)
    if synchronize(github, number, changelog):
        api.annotate("notice", f"Pull request #{number}: changelog section written")
    else:
        api.annotate("notice", "Pull-request body already matches")


def main(argv: list[str] | None = None) -> int:
    """Render or synchronize the managed body."""

    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    render = commands.add_parser("render")
    render.add_argument("--changelog", type=Path, required=True)
    render.add_argument("--existing-body", type=Path, required=True)
    render.add_argument("--output", type=Path, required=True)
    render.set_defaults(run=_render)
    sync = commands.add_parser("sync")
    sync.add_argument("--changelog", type=Path, required=True)
    sync.set_defaults(run=_sync)
    arguments = parser.parse_args(argv)
    try:
        arguments.run(arguments)
    except (OSError, UnicodeError, ValueError, RuntimeError) as error:
        print(f"PR body error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
