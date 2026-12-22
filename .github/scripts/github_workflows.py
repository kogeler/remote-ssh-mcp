# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Decisions and GitHub API work of the CI and release workflows.

Each subcommand backs exactly one ``make github-*`` target:

  version-gate        compare .version with the exact base and publication state
  ci-result           fail the required check unless every CI job succeeded
  release-state       inspect GitHub, PyPI, and MCP Registry state of .version
  release-publish     stage, verify, and publish the exact GitHub release
  pypi-distributions  stage the release's own verified wheel and sdist for PyPI

GitHub values arrive through the Actions environment (``GITHUB_REPOSITORY``,
``GITHUB_SHA``, ``GITHUB_TOKEN``, ``GITHUB_OUTPUT``), never through Make text.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[1]


def _load(name: str, path: Path) -> ModuleType:
    """Load a sibling module by exact path, independent of sys.path."""
    existing = sys.modules.get(name)
    if existing is not None and getattr(existing, "__file__", None) == str(path):
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


github_api = _load("github_api", SCRIPTS / "github_api.py")
version_policy = _load("version", SCRIPTS / "version.py")
mcp_registry = _load("mcp_registry", SCRIPTS / "mcp_registry.py")
checksums = _load("checksums", ROOT / "tools" / "checksums.py")

WorkflowError = github_api.WorkflowError
ZERO_SHA = "0" * 40
PYPI_PROJECT = "remote-ssh-mcp"
PYPI_VERSION_URL = "https://pypi.org/pypi/{project}/{version}/json"
CHECKSUM_FILE = checksums.CHECKSUM_FILE
CI_RESULTS = frozenset({"success", "failure", "cancelled", "skipped"})


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _commit(value: str, *, source: str) -> str:
    if github_api.COMMIT_SHA.fullmatch(value) is None:
        raise WorkflowError(f"{source} is not a full commit SHA")
    return value


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _parse_version(value: str, *, source: str) -> Any:
    try:
        return version_policy.Version.parse(value, source=source)
    except version_policy.VersionError as error:
        raise WorkflowError(str(error)) from None


# Version progression ---------------------------------------------------------


def version_gate(github: Any, root: Path, base_ref: str) -> str:
    """Require a published unchanged version or a strictly increasing one."""
    try:
        current = version_policy.read_version(root)
    except version_policy.VersionError as error:
        raise WorkflowError(str(error)) from None
    base = _parse_version("0.0.0", source="base version")
    if base_ref and base_ref != ZERO_SHA:
        base = _parse_version(github.file(".version", base_ref), source="base .version")

    release = github.optional(
        github.path(f"/releases/tags/{urllib.parse.quote(str(current))}")
    )
    published_current = (
        isinstance(release, dict)
        and release.get("tag_name") == str(current)
        and release.get("draft") is False
        and release.get("prerelease") is False
    )
    unpublished = None
    if not published_current:
        latest = github.optional(github.path("/releases/latest"))
        tag = latest.get("tag_name") if isinstance(latest, dict) else "0.0.0"
        unpublished = _parse_version(str(tag), source="latest release")

    try:
        if current != base:
            checked = version_policy.check_progression(root, base)
        elif not published_current:
            checked = version_policy.check_progression(root, base, unpublished)
        else:
            checked = version_policy.check_progression(root)
    except version_policy.VersionError as error:
        raise WorkflowError(str(error)) from None
    return str(checked)


# Required CI check -----------------------------------------------------------


def ci_failures(needs: object, event_name: str) -> list[str]:
    """Return every reason the aggregate CI result must fail."""
    if not isinstance(needs, dict) or not needs:
        return ["no CI job results were provided"]
    failures: list[str] = []
    for job, state in sorted(needs.items()):
        result = state.get("result") if isinstance(state, dict) else None
        if result not in CI_RESULTS:
            failures.append(f"{job} reported an unknown result")
        elif result in {"failure", "cancelled"}:
            failures.append(f"{job} {result}")
        elif result == "skipped" and event_name == "pull_request":
            # Every job runs for a pull request; a skipped required job would
            # otherwise count as passing.
            failures.append(f"{job} was skipped")
    return failures


# Release inventory -----------------------------------------------------------


def _release_for(github: Any, version: str) -> dict[str, Any] | None:
    releases = github.paginate(github.path("/releases"))
    matches = [item for item in releases if item.get("tag_name") == version]
    if len(matches) > 1:
        raise WorkflowError(f"multiple releases use {version}")
    return matches[0] if matches else None


def _tag(github: Any, version: str) -> dict[str, Any] | None:
    reference = github.optional(
        github.path(f"/git/ref/tags/{urllib.parse.quote(version)}")
    )
    if reference is None:
        return None
    if not isinstance(reference, dict) or not isinstance(reference.get("object"), dict):
        raise WorkflowError(f"tag {version} has an unexpected reference")
    return reference


def _tag_target(tag: dict[str, Any]) -> tuple[str, str]:
    target = tag["object"]
    return str(target.get("type")), str(target.get("sha"))


def _asset_list(github: Any, release_id: object) -> list[dict[str, Any]]:
    if not _positive_int(release_id):
        raise WorkflowError("release has no valid identifier")
    return list(github.paginate(github.path(f"/releases/{release_id}/assets")))


def _verify_published_assets(
    github: Any, release: dict[str, Any], version: str
) -> dict[str, str]:
    """Download a published inventory and bind it to its checksum file."""
    expected = checksums.expected_names(version) | {CHECKSUM_FILE}
    assets = _asset_list(github, release.get("id"))
    if len(assets) != len(expected):
        raise WorkflowError(
            f"published release {version} has an incomplete asset inventory"
        )
    downloaded: dict[str, bytes] = {}
    for asset in assets:
        name = asset.get("name")
        size = asset.get("size")
        if (
            name not in expected
            or name in downloaded
            or asset.get("state") != "uploaded"
            or not _positive_int(size)
        ):
            raise WorkflowError(f"published release has invalid asset {name}")
        data = github.download_asset(asset.get("id"))
        if len(data) != size:
            raise WorkflowError(f"published asset size changed for {name}")
        downloaded[str(name)] = data
    digests = {
        name: _sha256(data)
        for name, data in downloaded.items()
        if name != CHECKSUM_FILE
    }
    try:
        recorded = downloaded[CHECKSUM_FILE].decode("ascii")
    except UnicodeDecodeError:
        recorded = ""
    if recorded != checksums.render(digests):
        raise WorkflowError(f"published release {version} has conflicting checksums")
    return digests


def pypi_files(
    version: str,
    *,
    transport: Callable[..., Any] = github_api.urllib_transport,
) -> dict[str, str]:
    """Return the files PyPI already has for a version: filename to SHA-256."""
    url = PYPI_VERSION_URL.format(
        project=PYPI_PROJECT, version=urllib.parse.quote(version)
    )
    status, document = github_api.public_json(url, transport=transport)
    if status == 404:
        return {}
    if status != 200:
        raise WorkflowError(f"PyPI answered HTTP {status} for {PYPI_PROJECT} {version}")
    info = document.get("info") if isinstance(document, dict) else None
    files = document.get("urls") if isinstance(document, dict) else None
    if (
        not isinstance(info, dict)
        or info.get("version") != version
        or not isinstance(files, list)
    ):
        raise WorkflowError(f"PyPI returned unexpected metadata for {version}")
    expected = checksums.distribution_names(version)
    result: dict[str, str] = {}
    for item in files:
        name = item.get("filename") if isinstance(item, dict) else None
        digests = item.get("digests") if isinstance(item, dict) else None
        digest = digests.get("sha256") if isinstance(digests, dict) else None
        if name not in expected or name in result or not isinstance(digest, str):
            raise WorkflowError(f"PyPI has an unexpected file for {version}: {name}")
        result[str(name)] = digest
    return result


def _require_pypi_consistency(
    published: Mapping[str, str], digests: Mapping[str, str]
) -> None:
    for name, digest in published.items():
        if digests.get(name) != digest:
            raise WorkflowError(f"PyPI already has a different {name}")


def registry_listed(
    version: str,
    *,
    transport: Callable[..., Any] = github_api.urllib_transport,
) -> bool | None:
    """Whether the MCP Registry lists a version; None when it does not say."""
    try:
        status, document = github_api.public_json(
            mcp_registry.entry_url(version), transport=transport
        )
    except WorkflowError:
        return None
    if status == 404:
        return False
    if status != 200:
        return None
    server = document.get("server") if isinstance(document, dict) else None
    return (
        isinstance(server, dict)
        and server.get("name") == mcp_registry.NAME
        and server.get("version") == version
    )


# Release state ---------------------------------------------------------------


@dataclass(frozen=True)
class ReleaseState:
    """What of the current version still needs publication."""

    version: str
    release_required: bool
    pypi_required: bool
    registry_required: bool

    def outputs(self) -> dict[str, str]:
        """Render step outputs."""
        return {
            "version": self.version,
            "release_required": str(self.release_required).lower(),
            "pypi_required": str(self.pypi_required).lower(),
            "registry_required": str(self.registry_required).lower(),
        }


def release_state(
    github: Any,
    sha: str,
    *,
    transport: Callable[..., Any] = github_api.urllib_transport,
    notice: Callable[[str, str], None] = github_api.annotate,
) -> ReleaseState:
    """Inspect only the current version; a complete release is verified, not redone."""
    _commit(sha, source="GITHUB_SHA")
    version = github_api.stable_version(github.file(".version", sha), source=".version")
    existing = _release_for(github, version)
    tag = _tag(github, version)
    if tag is not None and (
        tag.get("ref") != f"refs/tags/{version}" or _tag_target(tag)[0] != "commit"
    ):
        raise WorkflowError(f"release {version} has a conflicting tag or target")
    if existing is None and tag is not None:
        raise WorkflowError(f"tag {version} exists without a recoverable release")
    published = existing is not None and existing.get("draft") is False
    if published and tag is None:
        raise WorkflowError(f"published release {version} has no matching Git tag")
    if not published and tag is not None and _tag_target(tag)[1] != sha:
        raise WorkflowError(
            f"unpublished release {version} has a conflicting tag target"
        )
    release_commit = _tag_target(tag)[1] if published and tag is not None else sha
    release_version = github.file(".version", release_commit).strip()
    if release_version != version:
        raise WorkflowError(
            f"release source {release_commit} contains .version {release_version}"
        )
    try:
        expected_body = version_policy.release_notes(
            github.file("CHANGELOG.md", release_commit),
            version_policy.Version.parse(version, source=".version"),
            github.file("pyproject.toml", release_commit),
        )
    except version_policy.VersionError as error:
        raise WorkflowError(str(error)) from None

    digests: dict[str, str] | None = None
    if existing is None:
        notice("notice", f"No release exists for {version}; running release gates")
        release_required = True
    else:
        if (
            existing.get("tag_name") != version
            or existing.get("name") != version
            or existing.get("body") != expected_body
            or existing.get("target_commitish") != release_commit
            or existing.get("prerelease") is not False
        ):
            raise WorkflowError(f"existing release {version} metadata is not exact")
        if existing.get("draft") is not False:
            notice("notice", f"Recovering exact draft release {version}")
            release_required = True
        else:
            digests = _verify_published_assets(github, existing, version)
            notice(
                "notice",
                f"Release {existing.get('html_url')} matches its tagged source",
            )
            release_required = False

    # PyPI files are immutable: a version PyPI has completely is never sent again,
    # and a file it has must be the release's own byte-identical file.
    published_files = pypi_files(version, transport=transport)
    if digests is not None:
        _require_pypi_consistency(published_files, digests)
    pypi_required = set(published_files) != checksums.distribution_names(version)
    if not pypi_required:
        notice("notice", f"PyPI {PYPI_PROJECT} {version} is complete")

    listed = registry_listed(version, transport=transport)
    if listed is None:
        # An unavailable registry is no verdict: a version that goes to PyPI now
        # is tried, and one already there is left to the next push.
        notice("warning", f"the MCP Registry did not report {version}")
        registry_required = pypi_required
    else:
        registry_required = not listed
        if listed:
            notice("notice", f"{mcp_registry.NAME} {version} is in the MCP Registry")
    return ReleaseState(version, release_required, pypi_required, registry_required)


# GitHub release publication -------------------------------------------------


def _local_assets(directory: Path, version: str) -> dict[str, bytes]:
    expected = checksums.expected_names(version) | {CHECKSUM_FILE}
    actual = {path.name for path in directory.iterdir()}
    if actual != expected:
        raise WorkflowError(f"release inventory {sorted(actual)} != {sorted(expected)}")
    assets: dict[str, bytes] = {}
    for name in sorted(expected):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise WorkflowError(f"release asset is not a regular file: {name}")
        data = path.read_bytes()
        if not data:
            raise WorkflowError(f"release asset is empty: {name}")
        assets[name] = data
    digests = {
        name: _sha256(data) for name, data in assets.items() if name != CHECKSUM_FILE
    }
    if assets[CHECKSUM_FILE] != checksums.render(digests).encode("ascii"):
        raise WorkflowError("local SHA256SUMS.txt does not match the release assets")
    return assets


def publish_release(
    github: Any,
    *,
    version: str,
    body: str,
    target: str,
    assets: Mapping[str, bytes],
    transport: Callable[..., Any] = github_api.urllib_transport,
) -> str:
    """Create or recover one exact draft, verify every byte, then publish it."""
    github_api.stable_version(version, source=".version")
    _commit(target, source="GITHUB_SHA")
    if not body.strip():
        raise WorkflowError("release notes are empty")
    local = {name: (data, _sha256(data)) for name, data in assets.items()}
    _require_pypi_consistency(
        pypi_files(version, transport=transport),
        {name: digest for name, (_, digest) in local.items()},
    )

    tag = _tag(github, version)
    if tag is not None and _tag_target(tag) != ("commit", target):
        raise WorkflowError(f"tag {version} already points to another object")
    release = _release_for(github, version)
    if release is None and tag is not None:
        raise WorkflowError(f"tag {version} exists without a recoverable draft")
    if release is not None:
        if (
            release.get("draft") is not True
            or release.get("name") != version
            or release.get("body") != body
            or release.get("target_commitish") != target
            or release.get("prerelease") is not False
        ):
            raise WorkflowError(f"existing release {version} is not an exact draft")
    else:
        release = github.json(
            "POST",
            github.path("/releases"),
            payload={
                "tag_name": version,
                "target_commitish": target,
                "name": version,
                "body": body,
                "draft": True,
                "prerelease": False,
            },
            expected=(201,),
        )
        if not isinstance(release, dict):
            raise WorkflowError("GitHub returned an invalid draft release")
    release_id = release.get("id")

    present: set[str] = set()
    for asset in _asset_list(github, release_id):
        name = asset.get("name")
        expected = local.get(str(name))
        if expected is None or name in present or asset.get("state") != "uploaded":
            raise WorkflowError(f"unexpected or duplicate draft asset {name}")
        data = github.download_asset(asset.get("id"))
        if len(data) != len(expected[0]) or _sha256(data) != expected[1]:
            raise WorkflowError(f"draft asset {name} conflicts with gated bytes")
        present.add(str(name))
    # The checksum file goes last, after every file it describes.
    for name in sorted(local, key=lambda item: (item == CHECKSUM_FILE, item)):
        if name in present:
            continue
        uploaded = github.upload_asset(release_id, name, local[name][0])
        if (
            not isinstance(uploaded, dict)
            or uploaded.get("name") != name
            or uploaded.get("state") != "uploaded"
            or uploaded.get("size") != len(local[name][0])
        ):
            raise WorkflowError(f"release upload was not verified: {name}")

    final = _asset_list(github, release_id)
    if len(final) != len(local):
        raise WorkflowError("final draft asset inventory is incomplete")
    for asset in final:
        name = asset.get("name")
        expected = local.get(str(name))
        if (
            expected is None
            or asset.get("state") != "uploaded"
            or asset.get("size") != len(expected[0])
        ):
            raise WorkflowError(f"final draft asset metadata conflicts: {name}")
        if _sha256(github.download_asset(asset.get("id"))) != expected[1]:
            raise WorkflowError(f"final draft asset hash conflicts: {name}")

    published = github.json(
        "PATCH",
        github.path(f"/releases/{release_id}"),
        payload={
            "tag_name": version,
            "target_commitish": target,
            "name": version,
            "body": body,
            "draft": False,
            "prerelease": False,
        },
    )
    if (
        not isinstance(published, dict)
        or published.get("tag_name") != version
        or published.get("name") != version
        or published.get("body") != body
        or published.get("target_commitish") != target
        or published.get("draft") is not False
        or published.get("prerelease") is not False
    ):
        raise WorkflowError(f"published release {version} failed exact verification")
    return str(published.get("html_url", version))


# PyPI staging ----------------------------------------------------------------


def stage_pypi_distributions(
    github: Any,
    *,
    version: str,
    output: Path,
    transport: Callable[..., Any] = github_api.urllib_transport,
) -> list[str]:
    """Stage the release's own wheel and sdist that PyPI does not have yet."""
    github_api.stable_version(version, source=".version")
    release = github.optional(
        github.path(f"/releases/tags/{urllib.parse.quote(version)}")
    )
    if (
        not isinstance(release, dict)
        or release.get("tag_name") != version
        or release.get("draft") is not False
        or release.get("prerelease") is not False
    ):
        raise WorkflowError(f"no published GitHub release {version} to take files from")
    names = checksums.distribution_names(version)
    wanted = names | {CHECKSUM_FILE}
    selected: dict[str, dict[str, Any]] = {}
    for asset in _asset_list(github, release.get("id")):
        name = asset.get("name")
        if name not in wanted:
            continue
        if name in selected or asset.get("state") != "uploaded":
            raise WorkflowError(f"release asset {name} is duplicate or incomplete")
        selected[str(name)] = asset
    if set(selected) != wanted:
        raise WorkflowError(f"release {version} lacks its Python distributions")
    data: dict[str, bytes] = {}
    for name, asset in selected.items():
        content = github.download_asset(asset.get("id"))
        if len(content) != asset.get("size"):
            raise WorkflowError(f"release asset size changed for {name}")
        data[name] = content
    try:
        recorded = checksums.parse(data[CHECKSUM_FILE].decode("ascii"))
    except (UnicodeDecodeError, checksums.ChecksumError) as error:
        raise WorkflowError(
            f"release {version} has an invalid checksum file"
        ) from error
    if set(recorded) != checksums.expected_names(version):
        raise WorkflowError(f"release {version} checksums cover another inventory")
    for name in names:
        if _sha256(data[name]) != recorded[name]:
            raise WorkflowError(f"release asset {name} does not match SHA256SUMS.txt")

    published = pypi_files(version, transport=transport)
    _require_pypi_consistency(published, recorded)
    missing = sorted(names - set(published))
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise WorkflowError("the PyPI staging directory must be new or empty")
    output.mkdir(parents=True, exist_ok=True)
    for name in missing:
        (output / name).write_bytes(data[name])
    return missing


# Command line ----------------------------------------------------------------


def _environment(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise WorkflowError(f"{name} is required")
    return value


def _client() -> Any:
    return github_api.GitHub.from_environment()


def _command_version_gate(arguments: argparse.Namespace) -> None:
    checked = version_gate(_client(), arguments.root, os.environ.get("BASE_REF", ""))
    print(checked)


def _command_ci_result(_arguments: argparse.Namespace) -> None:
    try:
        needs = json.loads(_environment("CI_NEEDS"))
    except json.JSONDecodeError as error:
        raise WorkflowError("CI_NEEDS is not JSON") from error
    failures = ci_failures(needs, os.environ.get("GITHUB_EVENT_NAME", ""))
    for failure in failures:
        github_api.annotate("error", failure)
    if failures:
        raise WorkflowError("at least one CI job did not succeed")
    print(f"every CI job succeeded: {', '.join(sorted(needs))}")


def _command_release_state(_arguments: argparse.Namespace) -> None:
    state = release_state(_client(), _environment("GITHUB_SHA"))
    github_api.write_outputs(state.outputs())


def _command_release_publish(arguments: argparse.Namespace) -> None:
    version = github_api.stable_version(
        (arguments.root / ".version").read_text(encoding="utf-8"), source=".version"
    )
    url = publish_release(
        _client(),
        version=version,
        body=arguments.notes.read_text(encoding="utf-8"),
        target=_environment("GITHUB_SHA"),
        assets=_local_assets(arguments.dist, version),
    )
    github_api.annotate("notice", f"Published {url}")


def _command_pypi_distributions(arguments: argparse.Namespace) -> None:
    version = github_api.stable_version(
        (arguments.root / ".version").read_text(encoding="utf-8"), source=".version"
    )
    missing = stage_pypi_distributions(
        _client(), version=version, output=arguments.output
    )
    if missing:
        github_api.annotate("notice", f"PyPI receives {', '.join(missing)}")
    else:
        github_api.annotate("notice", f"PyPI already has {PYPI_PROJECT} {version}")
    github_api.write_outputs({"upload": str(bool(missing)).lower()})


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version-gate").set_defaults(run=_command_version_gate)
    commands.add_parser("ci-result").set_defaults(run=_command_ci_result)
    commands.add_parser("release-state").set_defaults(run=_command_release_state)
    publish = commands.add_parser("release-publish")
    publish.add_argument("--dist", type=Path, required=True)
    publish.add_argument("--notes", type=Path, required=True)
    publish.set_defaults(run=_command_release_publish)
    pypi = commands.add_parser("pypi-distributions")
    pypi.add_argument("--output", type=Path, required=True)
    pypi.set_defaults(run=_command_pypi_distributions)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one workflow adapter and return its exit status."""
    arguments = _parser().parse_args(argv)
    arguments.root = arguments.root.resolve()
    try:
        arguments.run(arguments)
    except (WorkflowError, OSError, checksums.ChecksumError) as error:
        github_api.annotate("error", str(error))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
