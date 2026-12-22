# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Version gate, CI result, release state, and publication without the network."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.workflow_scripts import load_script

workflows = load_script("github_workflows")
github_api = load_script("github_api")
WorkflowError = github_api.WorkflowError
REPOSITORY = "kogeler/remote-ssh-mcp"
PREFIX = f"/repos/{REPOSITORY}"
SHA = "a" * 40
OLD_SHA = "b" * 40
VERSION = "1.2.3"
CHANGELOG = f"# Changelog\n\n## Unreleased\n\n## {VERSION} - 2026-12-12\n\n- Entry.\n"
NOTES = (
    "- Entry.\n\nFull changelog: "
    f"https://github.com/{REPOSITORY}/blob/{VERSION}/CHANGELOG.md\n"
)
PYPROJECT = (
    '[project]\nname = "remote-ssh-mcp"\n'
    f'[project.urls]\nRepository = "https://github.com/{REPOSITORY}"\n'
)
WHEEL = f"remote_ssh_mcp-{VERSION}-py3-none-any.whl"
SDIST = f"remote_ssh_mcp-{VERSION}.tar.gz"


def assets_for(version: str = VERSION, *, tweak: str = "") -> dict[str, bytes]:
    files = {
        name: f"{name}{tweak}".encode()
        for name in workflows.checksums.expected_names(version)
    }
    files["SHA256SUMS.txt"] = workflows.checksums.render(
        {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    ).encode()
    return files


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeGitHub:
    """An in-memory repository with releases, tags, files, and pull requests."""

    repository = REPOSITORY

    def __init__(self) -> None:
        self.files: dict[tuple[str, str], str] = {}
        self.releases: list[dict[str, Any]] = []
        self.assets: dict[int, list[dict[str, Any]]] = {}
        self.data: dict[int, bytes] = {}
        self.tags: dict[str, dict[str, Any]] = {}
        self.latest: dict[str, Any] | None = None
        self.pulls: dict[int, list[str | None]] = {}
        self.writes: list[tuple[str, str]] = []
        self.next_id = 1

    def path(self, suffix: str) -> str:
        return f"{PREFIX}{suffix}"

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def source(
        self, ref: str, version: str = VERSION, changelog: str = CHANGELOG
    ) -> None:
        self.files[(ref, ".version")] = f"{version}\n"
        self.files[(ref, "CHANGELOG.md")] = changelog
        self.files[(ref, "pyproject.toml")] = PYPROJECT

    def release(
        self,
        *,
        version: str = VERSION,
        target: str = SHA,
        draft: bool = False,
        body: str = NOTES,
        files: dict[str, bytes] | None = None,
        tag: bool | None = None,
    ) -> dict[str, Any]:
        release = {
            "id": self._id(),
            "tag_name": version,
            "name": version,
            "body": body,
            "target_commitish": target,
            "draft": draft,
            "prerelease": False,
            "html_url": f"https://github.com/{REPOSITORY}/releases/{version}",
        }
        self.releases.append(release)
        self.assets[release["id"]] = []
        for name, data in (files or {}).items():
            self._add_asset(release["id"], name, data)
        if tag if tag is not None else not draft:
            self.tag(version, target)
        return release

    def tag(self, version: str, target: str, kind: str = "commit") -> None:
        self.tags[version] = {
            "ref": f"refs/tags/{version}",
            "object": {"type": kind, "sha": target},
        }

    def _add_asset(self, release_id: int, name: str, data: bytes) -> dict[str, Any]:
        asset = {"id": self._id(), "name": name, "size": len(data), "state": "uploaded"}
        self.assets[release_id].append(asset)
        self.data[asset["id"]] = data
        return asset

    def file(self, path: str, ref: str) -> str:
        try:
            return self.files[(ref, path)]
        except KeyError:
            raise WorkflowError(f"missing {path} at {ref}") from None

    def optional(self, path: str) -> Any:
        suffix = path.removeprefix(PREFIX)
        if suffix.startswith("/git/ref/tags/"):
            return self.tags.get(suffix.removeprefix("/git/ref/tags/"))
        if suffix.startswith("/releases/tags/"):
            tag = suffix.removeprefix("/releases/tags/")
            return next(
                (
                    dict(item)
                    for item in self.releases
                    if item["tag_name"] == tag and not item["draft"]
                ),
                None,
            )
        if suffix == "/releases/latest":
            return self.latest
        raise AssertionError(path)

    def paginate(self, path: str) -> list[dict[str, Any]]:
        suffix = path.removeprefix(PREFIX)
        if suffix == "/releases":
            return [dict(item) for item in self.releases]
        release_id = int(suffix.split("/")[2])
        return [dict(item) for item in self.assets[release_id]]

    def json(
        self,
        method: str,
        path: str,
        *,
        payload: Any = None,
        expected: tuple[int, ...] = (200,),
    ) -> Any:
        suffix = path.removeprefix(PREFIX)
        self.writes.append((method, suffix)) if method != "GET" else None
        if method == "POST" and suffix == "/releases":
            assert expected == (201,)
            release = self.release(
                version=payload["tag_name"],
                target=payload["target_commitish"],
                draft=payload["draft"],
                body=payload["body"],
                tag=False,
            )
            return dict(release)
        if method == "PATCH" and suffix.startswith("/releases/"):
            release = next(
                r for r in self.releases if r["id"] == int(suffix.split("/")[2])
            )
            release.update(payload)
            if not payload["draft"]:
                self.tag(payload["tag_name"], payload["target_commitish"])
            return dict(release)
        if suffix.startswith("/pulls/"):
            number = int(suffix.split("/")[2])
            if method == "GET":
                return {"number": number, "body": self.pulls[number].pop(0)}
            self.pulls[number].append(payload["body"])
            return {"number": number, "body": payload["body"]}
        raise AssertionError((method, path))

    def download_asset(self, asset_id: int) -> bytes:
        return self.data[asset_id]

    def upload_asset(self, release_id: int, name: str, data: bytes) -> dict[str, Any]:
        self.writes.append(("UPLOAD", name))
        return dict(self._add_asset(release_id, name, data))


class Endpoints:
    """Fake public transport for PyPI and the MCP Registry."""

    def __init__(self, *, pypi: Any = 404, registry: Any = 404) -> None:
        self.pypi = pypi
        self.registry = registry
        self.urls: list[str] = []

    def __call__(self, request: Any) -> Any:
        self.urls.append(request.url)
        assert "Authorization" not in request.headers
        host = urlsplit(request.url).hostname
        if host == "pypi.org":
            answer = self.pypi
        else:
            assert host == "registry.modelcontextprotocol.io", host
            answer = self.registry
        if isinstance(answer, int):
            return github_api.Response(answer, {}, b"{}")
        return github_api.Response(200, {}, json.dumps(answer).encode())


def pypi_document(files: dict[str, bytes], version: str = VERSION) -> dict[str, Any]:
    return {
        "info": {"version": version},
        "urls": [
            {"filename": name, "digests": {"sha256": digest(data)}}
            for name, data in files.items()
        ],
    }


def registry_document(version: str = VERSION) -> dict[str, Any]:
    return {"server": {"name": workflows.mcp_registry.NAME, "version": version}}


def notices() -> tuple[list[tuple[str, str]], Any]:
    seen: list[tuple[str, str]] = []
    return seen, lambda level, message: seen.append((level, message))


# Release state ---------------------------------------------------------------


def test_new_version_requires_every_publication_step() -> None:
    github = FakeGitHub()
    github.source(SHA)
    # Older releases keep their own inventory and are never re-checked.
    github.release(version="0.4.0", target=OLD_SHA, files={"SHA256SUMS.txt": b"x"})
    seen, notice = notices()

    state = workflows.release_state(github, SHA, transport=Endpoints(), notice=notice)

    assert state.outputs() == {
        "version": VERSION,
        "release_required": "true",
        "pypi_required": "true",
        "registry_required": "true",
    }
    assert ("notice", f"No release exists for {VERSION}; running release gates") in seen


def test_complete_release_is_verified_against_its_tagged_source() -> None:
    github = FakeGitHub()
    github.source(SHA, changelog=CHANGELOG + "\n## Unreleased later\n")
    github.source(OLD_SHA)
    files = assets_for()
    github.release(target=OLD_SHA, files=files)
    endpoints = Endpoints(
        pypi=pypi_document({WHEEL: files[WHEEL], SDIST: files[SDIST]}),
        registry=registry_document(),
    )

    state = workflows.release_state(
        github, SHA, transport=endpoints, notice=notices()[1]
    )

    assert (state.release_required, state.pypi_required, state.registry_required) == (
        False,
        False,
        False,
    )


def test_release_from_before_a_rename_matches_its_own_tagged_links() -> None:
    """A rename changes later notes, never what a published release must match."""
    old_url = "https://github.com/kogeler/old-name"
    github = FakeGitHub()
    github.source(SHA)
    github.source(OLD_SHA)
    github.files[(OLD_SHA, "pyproject.toml")] = (
        f'[project]\n[project.urls]\nRepository = "{old_url}"\n'
    )
    files = assets_for()
    github.release(
        target=OLD_SHA,
        files=files,
        body=NOTES.replace(f"https://github.com/{REPOSITORY}", old_url),
    )
    endpoints = Endpoints(
        pypi=pypi_document({WHEEL: files[WHEEL], SDIST: files[SDIST]}),
        registry=registry_document(),
    )

    state = workflows.release_state(
        github, SHA, transport=endpoints, notice=notices()[1]
    )

    assert state.release_required is False


@pytest.mark.parametrize(
    ("pypi_files", "required"),
    [({}, True), ({WHEEL}, True), ({WHEEL, SDIST}, False)],
)
def test_pypi_is_required_until_it_has_both_release_files(
    pypi_files: set[str], required: bool
) -> None:
    github = FakeGitHub()
    github.source(SHA)
    files = assets_for()
    github.release(files=files)
    document = (
        pypi_document({name: files[name] for name in pypi_files}) if pypi_files else 404
    )

    state = workflows.release_state(
        github, SHA, transport=Endpoints(pypi=document), notice=notices()[1]
    )

    assert state.release_required is False
    assert state.pypi_required is required


def test_pypi_file_that_differs_from_the_release_fails_closed() -> None:
    github = FakeGitHub()
    github.source(SHA)
    github.release(files=assets_for())
    conflicting = pypi_document({WHEEL: b"other wheel"})

    with pytest.raises(WorkflowError, match=f"PyPI already has a different {WHEEL}"):
        workflows.release_state(
            github, SHA, transport=Endpoints(pypi=conflicting), notice=notices()[1]
        )


def test_unexpected_pypi_state_fails_closed() -> None:
    github = FakeGitHub()
    github.source(SHA)
    for answer, message in (
        (403, "PyPI answered HTTP 403"),
        (pypi_document({"other.whl": b"x"}), "unexpected file"),
        (pypi_document({}, version="9.9.9"), "unexpected metadata"),
    ):
        with pytest.raises(WorkflowError, match=message):
            workflows.release_state(
                github, SHA, transport=Endpoints(pypi=answer), notice=notices()[1]
            )


def test_unavailable_registry_follows_the_pypi_decision() -> None:
    github = FakeGitHub()
    github.source(SHA)
    files = assets_for()
    github.release(files=files)
    complete = pypi_document({WHEEL: files[WHEEL], SDIST: files[SDIST]})
    seen, notice = notices()

    state = workflows.release_state(
        github, SHA, transport=Endpoints(pypi=complete, registry=429), notice=notice
    )

    assert state.registry_required is False
    assert ("warning", f"the MCP Registry did not report {VERSION}") in seen
    state = workflows.release_state(
        github, SHA, transport=Endpoints(registry=429), notice=notice
    )
    assert state.pypi_required is True and state.registry_required is True


def test_exact_draft_is_recovered() -> None:
    github = FakeGitHub()
    github.source(SHA)
    github.release(draft=True, files={WHEEL: b"partial"})
    seen, notice = notices()

    state = workflows.release_state(github, SHA, transport=Endpoints(), notice=notice)

    assert state.release_required is True
    assert ("notice", f"Recovering exact draft release {VERSION}") in seen


@pytest.mark.parametrize(
    ("arrange", "message"),
    [
        (lambda g: g.tag(VERSION, SHA), "exists without a recoverable release"),
        (lambda g: g.tag(VERSION, SHA, kind="tag"), "conflicting tag or target"),
        (
            lambda g: (g.release(draft=True), g.tag(VERSION, OLD_SHA)),
            "conflicting tag target",
        ),
        (lambda g: g.release(tag=False, files=assets_for()), "has no matching Git tag"),
        (lambda g: g.release(draft=True, body="other"), "metadata is not exact"),
        (lambda g: (g.release(), g.release()), "multiple releases"),
        (
            lambda g: g.release(files={WHEEL: b"x"}),
            "incomplete asset inventory",
        ),
        (
            lambda g: g.release(
                files={**assets_for(), "SHA256SUMS.txt": b"0" * 64 + b"  x\n"}
            ),
            "conflicting checksums",
        ),
        (
            lambda g: g.release(
                files={
                    **{
                        name: data
                        for name, data in assets_for().items()
                        if name != SDIST
                    },
                    "extra": b"x",
                }
            ),
            "invalid asset extra",
        ),
        (
            lambda g: (g.release(target=OLD_SHA), g.source(OLD_SHA, version="1.2.2")),
            f"release source {OLD_SHA} contains .version 1.2.2",
        ),
    ],
)
def test_conflicting_release_state_fails_closed(arrange: Any, message: str) -> None:
    github = FakeGitHub()
    github.source(SHA)
    arrange(github)

    with pytest.raises(WorkflowError, match=message):
        workflows.release_state(github, SHA, transport=Endpoints(), notice=notices()[1])
    assert github.writes == []


def test_published_asset_size_change_fails_closed() -> None:
    github = FakeGitHub()
    github.source(SHA)
    release = github.release(files=assets_for())
    github.data[github.assets[release["id"]][0]["id"]] = b"changed"

    with pytest.raises(WorkflowError, match="size changed"):
        workflows.release_state(github, SHA, transport=Endpoints(), notice=notices()[1])


def test_release_state_requires_a_full_commit() -> None:
    with pytest.raises(WorkflowError, match="full commit SHA"):
        workflows.release_state(FakeGitHub(), "main", transport=Endpoints())


# Publication -----------------------------------------------------------------


def test_publish_creates_verifies_and_then_publishes_one_exact_release() -> None:
    github = FakeGitHub()
    files = assets_for()

    url = workflows.publish_release(
        github,
        version=VERSION,
        body=NOTES,
        target=SHA,
        assets=files,
        transport=Endpoints(),
    )

    assert url.endswith(f"/releases/{VERSION}")
    (release,) = github.releases
    assert release["draft"] is False and release["target_commitish"] == SHA
    uploads = [name for method, name in github.writes if method == "UPLOAD"]
    assert sorted(uploads) == sorted(files) and uploads[-1] == "SHA256SUMS.txt"
    assert github.writes[0] == ("POST", "/releases")
    assert github.writes[-1][0] == "PATCH"
    assert github.tags[VERSION]["object"] == {"type": "commit", "sha": SHA}


def test_publish_recovers_only_a_byte_identical_draft() -> None:
    github = FakeGitHub()
    files = assets_for()
    github.release(draft=True, files={WHEEL: files[WHEEL]})

    workflows.publish_release(
        github,
        version=VERSION,
        body=NOTES,
        target=SHA,
        assets=files,
        transport=Endpoints(),
    )

    uploads = sorted(name for method, name in github.writes if method == "UPLOAD")
    assert uploads == sorted(set(files) - {WHEEL})
    assert ("POST", "/releases") not in github.writes

    conflicting = FakeGitHub()
    conflicting.release(draft=True, files={WHEEL: b"other bytes"})
    with pytest.raises(WorkflowError, match="conflicts with gated bytes"):
        workflows.publish_release(
            conflicting,
            version=VERSION,
            body=NOTES,
            target=SHA,
            assets=files,
            transport=Endpoints(),
        )
    assert not any(method == "UPLOAD" for method, _ in conflicting.writes)


@pytest.mark.parametrize(
    ("arrange", "message"),
    [
        (lambda g: g.tag(VERSION, OLD_SHA), "already points to another object"),
        (lambda g: g.tag(VERSION, SHA), "without a recoverable draft"),
        (lambda g: g.release(), "is not an exact draft"),
        (lambda g: g.release(draft=True, target=OLD_SHA), "is not an exact draft"),
    ],
)
def test_publish_refuses_unexpected_state(arrange: Any, message: str) -> None:
    github = FakeGitHub()
    arrange(github)

    with pytest.raises(WorkflowError, match=message):
        workflows.publish_release(
            github,
            version=VERSION,
            body=NOTES,
            target=SHA,
            assets=assets_for(),
            transport=Endpoints(),
        )
    assert not any(method in {"UPLOAD", "PATCH"} for method, _ in github.writes)


def test_publish_refuses_bytes_that_pypi_already_has_differently() -> None:
    github = FakeGitHub()
    pypi = Endpoints(pypi=pypi_document({SDIST: b"published elsewhere"}))

    with pytest.raises(WorkflowError, match="PyPI already has a different"):
        workflows.publish_release(
            github,
            version=VERSION,
            body=NOTES,
            target=SHA,
            assets=assets_for(),
            transport=pypi,
        )
    assert github.writes == []
    with pytest.raises(WorkflowError, match="release notes are empty"):
        workflows.publish_release(
            github, version=VERSION, body=" \n", target=SHA, assets=assets_for()
        )


def test_local_assets_must_be_the_exact_checksummed_inventory(tmp_path: Path) -> None:
    files = assets_for()
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)

    assert workflows._local_assets(tmp_path, VERSION) == files
    (tmp_path / WHEEL).write_bytes(b"changed after checksums")
    with pytest.raises(WorkflowError, match="does not match the release assets"):
        workflows._local_assets(tmp_path, VERSION)
    (tmp_path / "extra").write_bytes(b"x")
    with pytest.raises(WorkflowError, match="release inventory"):
        workflows._local_assets(tmp_path, VERSION)


# PyPI staging ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("published", "staged"),
    [((), [WHEEL, SDIST]), ((WHEEL,), [SDIST]), ((WHEEL, SDIST), [])],
)
def test_pypi_receives_only_missing_release_files(
    tmp_path: Path, published: tuple[str, ...], staged: list[str]
) -> None:
    github = FakeGitHub()
    files = assets_for()
    github.release(files=files)
    pypi = (
        pypi_document({name: files[name] for name in published}) if published else 404
    )
    output = tmp_path / "pypi"

    missing = workflows.stage_pypi_distributions(
        github, version=VERSION, output=output, transport=Endpoints(pypi=pypi)
    )

    assert missing == sorted(staged)
    assert sorted(path.name for path in output.iterdir()) == sorted(staged)
    for name in staged:
        assert (output / name).read_bytes() == files[name]


@pytest.mark.parametrize(
    ("arrange", "message"),
    [
        (lambda g: None, "no published GitHub release"),
        (
            lambda g: g.release(draft=True, files=assets_for()),
            "no published GitHub release",
        ),
        (
            lambda g: g.release(
                files={n: d for n, d in assets_for().items() if n != SDIST}
            ),
            "lacks its Python distributions",
        ),
        (
            lambda g: g.release(
                files={**assets_for(), WHEEL: b"not the checksummed wheel"}
            ),
            "does not match SHA256SUMS.txt",
        ),
        (
            lambda g: g.release(files={**assets_for(), "SHA256SUMS.txt": b"bad"}),
            "invalid checksum file",
        ),
    ],
)
def test_pypi_staging_fails_closed(tmp_path: Path, arrange: Any, message: str) -> None:
    github = FakeGitHub()
    arrange(github)

    with pytest.raises(WorkflowError, match=message):
        workflows.stage_pypi_distributions(
            github, version=VERSION, output=tmp_path / "pypi", transport=Endpoints()
        )
    assert not (tmp_path / "pypi").exists()


def test_pypi_staging_needs_an_empty_directory(tmp_path: Path) -> None:
    github = FakeGitHub()
    github.release(files=assets_for())
    (tmp_path / "stale.whl").write_bytes(b"stale")

    with pytest.raises(WorkflowError, match="new or empty"):
        workflows.stage_pypi_distributions(
            github, version=VERSION, output=tmp_path, transport=Endpoints()
        )


# Version gate ----------------------------------------------------------------


def write_project(root: Path, version: str = VERSION) -> Path:
    package = root / "remote_ssh_mcp"
    package.mkdir(parents=True)
    (root / ".version").write_text(f"{version}\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "remote-ssh-mcp"\nversion = "{version}"\n', encoding="utf-8"
    )
    (package / "__init__.py").write_text(
        f'__version__ = "{version}"\n', encoding="utf-8"
    )
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## {version} - 2026-12-12\n\n- Entry.\n", encoding="utf-8"
    )
    return root


@pytest.mark.parametrize(
    ("base", "published", "latest", "accepted"),
    [
        ("1.2.2", False, "1.2.2", True),
        ("1.2.4", False, "1.2.2", False),
        (VERSION, True, None, True),
        (VERSION, False, "1.2.2", True),
        (VERSION, False, VERSION, False),
        (VERSION, False, None, True),
    ],
)
def test_version_gate_matches_published_and_unpublished_progression(
    tmp_path: Path, base: str, published: bool, latest: str | None, accepted: bool
) -> None:
    root = write_project(tmp_path)
    github = FakeGitHub()
    github.source(OLD_SHA, version=base)
    if published:
        github.release()
    github.latest = {"tag_name": latest} if latest else None

    if accepted:
        assert workflows.version_gate(github, root, OLD_SHA) == VERSION
    else:
        with pytest.raises(WorkflowError, match="must be greater than base version"):
            workflows.version_gate(github, root, OLD_SHA)


@pytest.mark.parametrize("base_ref", ["", "0" * 40])
def test_version_gate_without_a_base_compares_with_zero(
    tmp_path: Path, base_ref: str
) -> None:
    root = write_project(tmp_path)

    assert workflows.version_gate(FakeGitHub(), root, base_ref) == VERSION


def test_version_gate_rejects_an_unstable_latest_release(tmp_path: Path) -> None:
    root = write_project(tmp_path)
    github = FakeGitHub()
    github.latest = {"tag_name": "v1.0.0"}

    with pytest.raises(WorkflowError, match="latest release"):
        workflows.version_gate(github, root, "")


# CI result -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("results", "event", "failed"),
    [
        ({"quality": "success", "review": "skipped"}, "push", []),
        (
            {"quality": "success", "review": "skipped"},
            "pull_request",
            ["review was skipped"],
        ),
        (
            {"quality": "failure", "live": "cancelled"},
            "push",
            ["live cancelled", "quality failure"],
        ),
        ({"quality": "neutral"}, "push", ["quality reported an unknown result"]),
        ({}, "push", ["no CI job results were provided"]),
    ],
)
def test_ci_result_fails_unless_every_job_succeeded(
    results: dict[str, str], event: str, failed: list[str]
) -> None:
    needs = {job: {"result": result, "outputs": {}} for job, result in results.items()}

    assert workflows.ci_failures(needs, event) == failed


def test_command_line_adapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("CI_NEEDS", json.dumps({"quality": {"result": "success"}}))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    assert workflows.main(["ci-result"]) == 0
    monkeypatch.setenv("CI_NEEDS", json.dumps({"quality": {"result": "failure"}}))
    assert workflows.main(["ci-result"]) == 1
    assert "error: quality failure" in capsys.readouterr().out

    github = FakeGitHub()
    github.source(SHA)
    monkeypatch.setattr(workflows, "_client", lambda: github)
    monkeypatch.setattr(workflows, "pypi_files", lambda version, transport=None: {})
    monkeypatch.setattr(
        workflows, "registry_listed", lambda version, transport=None: False
    )
    monkeypatch.setenv("GITHUB_SHA", SHA)
    assert workflows.main(["release-state"]) == 0
    assert output.read_text() == (
        f"version={VERSION}\nrelease_required=true\npypi_required=true\n"
        "registry_required=true\n"
    )
    monkeypatch.delenv("GITHUB_SHA")
    assert workflows.main(["release-state"]) == 1
    assert "GITHUB_SHA is required" in capsys.readouterr().out

    monkeypatch.setattr(
        workflows.github_api.GitHub,
        "from_environment",
        classmethod(lambda cls: (_ for _ in ()).throw(WorkflowError("refusing"))),
    )
    monkeypatch.setattr(
        workflows, "_client", workflows.github_api.GitHub.from_environment
    )
    assert workflows.main(["version-gate"]) == 1
