# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Tests for dependency locks and active repository workflows."""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)\s+\\$")
HASH = re.compile(r"^--hash=sha256:([0-9a-f]{64})(?:\s+\\)?$")
DIRECT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^]]+\])?==([^\s;]+)$")


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).casefold()


def _workflow_document(name: str) -> dict[str, object]:
    document = yaml.load(
        (ROOT / ".github/workflows" / name).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    assert isinstance(document, dict)
    return document


def _workflow_jobs(document: dict[str, object]) -> dict[str, dict[str, Any]]:
    jobs = document.get("jobs")
    assert isinstance(jobs, dict)
    assert all(isinstance(job, dict) for job in jobs.values())
    return jobs


def _job_steps(job: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    steps = job.get("steps", [])
    assert isinstance(steps, list)
    assert all(isinstance(step, dict) for step in steps)
    return tuple(steps)


def _workflow_steps(document: dict[str, object]) -> tuple[dict[str, Any], ...]:
    return tuple(
        step for job in _workflow_jobs(document).values() for step in _job_steps(job)
    )


def _make_runs(job: dict[str, Any]) -> list[str]:
    return [str(step["run"]) for step in _job_steps(job) if "run" in step]


def _actions(job: dict[str, Any]) -> list[str]:
    return [
        str(step["uses"]).split("@", maxsplit=1)[0]
        for step in _job_steps(job)
        if "uses" in step
    ]


def _all_workflows() -> dict[str, dict[str, object]]:
    return {
        path.name: _workflow_document(path.name)
        for path in sorted((ROOT / ".github/workflows").glob("*.yml"))
    }


def _make_recipe(path: Path, target: str) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.search(
        rf"^{re.escape(target)}:[^\n]*\n((?:\t[^\n]*\n)+)", text, re.MULTILINE
    )
    assert match, target
    return match.group(1)


def test_uv_owns_one_universal_lock_and_bounded_project_requirements() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    metadata = project["project"]
    assert "dynamic" not in metadata
    assert "optional-dependencies" not in metadata
    assert "dynamic" not in project["tool"]["setuptools"]

    runtime = {
        _normalize(re.split(r"[<>=!~\[;]", item, maxsplit=1)[0]): item
        for item in metadata["dependencies"]
    }
    assert set(runtime) == {"mcp", "pydantic", "ssh-wrapper"}
    # Published metadata is bounded; uv.lock alone holds exact versions.
    assert all(">=" in item and "<" in item for item in runtime.values())
    groups = project["dependency-groups"]
    assert set(groups) == {"dev", "lint", "standalone", "docs"}
    assert all(
        isinstance(item, str) and ">=" in item and "==" not in item
        for items in groups.values()
        for item in items
    )
    assert [_normalize(item.split(">=")[0]) for item in groups["lint"]] == ["ruff"]
    assert project["tool"]["uv"]["default-groups"] == []

    assert (ROOT / "uv.lock").is_file()
    assert not tuple(ROOT.glob("requirements*.in"))
    assert not tuple(ROOT.glob("requirements*.txt"))
    bootstrap = (ROOT / "tools/uv/requirements.txt").read_text(encoding="utf-8")
    pins = [
        line
        for line in bootstrap.splitlines()
        if line and not line.startswith(("#", " "))
    ]
    assert len(pins) == 1 and re.fullmatch(r"uv==\S+ \\", pins[0])
    assert re.search(r"^    --hash=sha256:[0-9a-f]{64}", bootstrap, re.MULTILINE)


def test_python_313_and_314_are_both_enforced_by_metadata_and_ci() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    workflow = _workflow_document("ci.yml")
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    compatibility = (ROOT / "containers/compatibility/Containerfile").read_text(
        encoding="utf-8"
    )
    ruff = (ROOT / "ruff.toml").read_text(encoding="utf-8")

    assert project["project"]["requires-python"] == ">=3.13,<3.15"
    assert project["tool"]["mypy"]["python_version"] == "3.13"
    setup_versions = [
        step["with"]["python-version"]
        for step in _workflow_steps(workflow)
        if isinstance(step.get("uses"), str)
        and str(step["uses"]).startswith("actions/setup-python@")
        and isinstance(step.get("with"), dict)
    ]
    assert setup_versions and set(setup_versions) == {"3.14"}
    assert re.search(
        r"^ci:\s+check audit mcp-registry-validate$", makefile, re.MULTILINE
    )
    assert "compatibility-python" in makefile
    assert "python313" in makefile
    assert "python:3.13-slim@sha256:" in compatibility
    assert 'target-version = "py313"' in ruff


def test_make_installs_every_environment_from_the_locked_graph() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

    assert "UV_REQUIREMENTS := tools/uv/requirements.txt" in makefile
    assert "--require-hashes" in makefile
    assert "UV_SYNC = $(UV) sync --quiet --locked --no-build" in makefile
    assert "export UV_PYTHON_DOWNLOADS := never" in makefile
    assert "export UV_PYTHON_PREFERENCE := only-system" in makefile
    for selection in (
        "$(UV_SYNC) --no-default-groups\n",
        "--group dev",
        "--group standalone --no-install-project",
        "--only-group lint",
        "--only-group docs",
    ):
        assert selection in makefile
    assert "pip-compile" not in makefile
    assert "piptools" not in makefile
    assert "requirements-" not in makefile
    assert re.search(
        r"^lock-check: uv-venv\n\t@\$\(UV\) lock --check$", makefile, re.MULTILINE
    )
    check = makefile.split("\ncheck:", maxsplit=1)[1].split("\n\n", maxsplit=1)[0]
    assert re.search(r"\block-check\b", check)
    assert (
        "import importlib.metadata, pathlib, sys, tomllib, remote_ssh_mcp" in makefile
    )
    assert 'importlib.metadata.version("remote-ssh-mcp") == expected' in makefile
    assert "cp -- '$(LOCK)' '$(RUNTIME_VENV)/.uv.lock'" in makefile
    assert re.search(r"^package:\s+dev-venv$", makefile, re.MULTILINE)
    package = _make_recipe(ROOT / "Makefile", "package")
    assert re.search(r"-m build \\\n\t+--no-isolation --wheel --sdist ", package)
    assert "SOURCE_DATE_EPOCH='$(NORMALIZATION_EPOCH)'" in package
    assert "tools/normalize_dist.py" in package
    assert "tools/smoke_package.py" in package
    smoke = (ROOT / "tools/smoke_package.py").read_text(encoding="utf-8")
    # The fresh venv is the locked graph, offline, plus only the built wheel.
    for token in ('"--locked"', '"--no-build"', '"--offline"', '"--no-deps"'):
        assert token in smoke
    assert '"initialize"' in smoke and '"tools/list"' in smoke
    assert re.search(
        r"^ci:\s+check audit mcp-registry-validate$", makefile, re.MULTILINE
    )
    assert re.search(r"^standalone:\s+standalone-venv$", makefile, re.MULTILINE)
    assert re.search(r"^smoke-standalone:\s+standalone$", makefile, re.MULTILINE)
    assert "tools/verify_standalone.py" in makefile

    build_standalone = (ROOT / "tools/build_standalone.py").read_text(encoding="utf-8")
    assert '"--collect-submodules",\n        "mcp"' not in build_standalone
    assert 'root / "uv.lock"' in build_standalone

    for containerfile in (
        ROOT / "containers/toolbox/Containerfile",
        ROOT / "containers/compatibility/Containerfile",
    ):
        content = containerfile.read_text(encoding="utf-8")
        assert "remote_ssh_mcp/tools/uv/requirements.txt" in content
        assert "--require-hashes" in content
        assert "pip-tools" not in content


def test_active_workflows_are_complete_pinned_and_root_native() -> None:
    workflow_directory = ROOT / ".github/workflows"
    workflows = tuple(sorted(workflow_directory.glob("*.yml")))
    assert workflows
    external_actions: list[str] = []
    for path in workflows:
        document = _workflow_document(path.name)
        assert document.get("permissions") == {"contents": "read"}
        for step in _workflow_steps(document):
            action = step.get("uses")
            if not isinstance(action, str) or action.startswith("./"):
                continue
            external_actions.append(action)
            assert re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", action)
            if action.startswith("actions/checkout@"):
                options = step.get("with")
                assert isinstance(options, dict)
                assert options.get("persist-credentials") == "false"
                assert "repository" not in options
    assert external_actions


# One make target, optionally with plain variable overrides; nothing a
# workflow could interpolate into a shell.
MAKE_STEP = re.compile(r"make(?: [a-z][a-z0-9-]*)+(?: [A-Z][A-Z0-9_]*=[a-z0-9]+)*")


def test_workflows_are_triggers_and_every_decision_is_a_make_target() -> None:
    for name, document in _all_workflows().items():
        for job_id, job in _workflow_jobs(document).items():
            assert "container" not in job, (name, job_id)
            assert "defaults" not in job, (name, job_id)
            for step in _job_steps(job):
                assert ("uses" in step) != ("run" in step), (name, job_id, step)
                assert "shell" not in step, (name, job_id)
                if "uses" in step:
                    action = str(step["uses"])
                    assert not action.startswith("actions/github-script@"), name
                    continue
                command = str(step["run"])
                assert MAKE_STEP.fullmatch(command), (name, job_id, command)
                assert "with" not in step, (name, job_id)
                for value in step.get("env", {}).values():
                    assert str(value) in {
                        "${{ github.token }}",
                        "${{ toJSON(needs) }}",
                    }, (name, job_id, value)
            # The job token reaches only the step that needs it.
            assert "GITHUB_TOKEN" not in job.get("env", {}), (name, job_id)
        text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        assert "secrets." not in text, name

    adapters = (ROOT / "make/github.mk").read_text(encoding="utf-8")
    assert "include make/github.mk" in (ROOT / "Makefile").read_text(encoding="utf-8")
    for target, command in {
        "github-version-check": "$(GITHUB_WORKFLOWS) version-gate",
        "github-ci-result": "$(GITHUB_WORKFLOWS) ci-result",
        "github-release-state": "$(GITHUB_WORKFLOWS) release-state",
        "github-release-publish": "$(GITHUB_WORKFLOWS) release-publish",
        "github-pypi-distributions": "$(GITHUB_WORKFLOWS) pypi-distributions",
        "github-pr-body": "$(GITHUB_SCRIPTS)/pr_body.py sync --changelog CHANGELOG.md",
        "github-mcp-registry-publish": "$(MCP_REGISTRY) publish",
    }.items():
        recipe = re.sub(r"\\\n\t+", "", _make_recipe(ROOT / "make/github.mk", target))
        assert command in recipe, target
    assert "GITHUB_WORKFLOWS := $(GITHUB_SCRIPTS)/github_workflows.py" in adapters
    assert re.search(
        r"^github-release-publish: checksums release-notes$", adapters, re.MULTILINE
    )
    assert re.search(
        r"^github-mcp-registry-publish: mcp-server-json$", adapters, re.MULTILINE
    )
    assert "--login github-oidc" in _make_recipe(
        ROOT / "make/github.mk", "github-mcp-registry-publish"
    )

    scripts = ROOT / ".github/scripts"
    api = (scripts / "github_api.py").read_text(encoding="utf-8")
    # The repository comes from GitHub, so a rename needs no code change.
    assert "kogeler/" not in api
    for name in ("github_api.py", "github_workflows.py", "mcp_registry.py"):
        source = (scripts / name).read_text(encoding="utf-8")
        imported = {
            module.split(".", maxsplit=1)[0]
            for module in re.findall(
                r"^(?:from|import) ([A-Za-z_][A-Za-z0-9_.]*)", source, re.MULTILINE
            )
        }
        # Standard library only: a workflow job installs nothing first.
        assert imported <= set(sys.stdlib_module_names) | {"__future__"}, name


def test_ci_distinguishes_published_maintenance_from_unpublished_stasis() -> None:
    workflow = _workflow_document("ci.yml")
    triggers = workflow.get("on")
    assert isinstance(triggers, dict)
    workflow_call = triggers.get("workflow_call")
    assert isinstance(workflow_call, dict)
    inputs = workflow_call.get("inputs")
    assert isinstance(inputs, dict)
    base_ref = inputs.get("base_ref")
    assert isinstance(base_ref, dict) and base_ref.get("default") == ""

    version = _workflow_jobs(workflow)["version"]
    assert "permissions" not in version
    base = version.get("env", {}).get("BASE_REF")
    assert isinstance(base, str)
    for source in (
        "inputs.base_ref",
        "github.event.pull_request.base.sha",
        "github.event.before",
    ):
        assert source in base
    (gate,) = [step for step in _job_steps(version) if "run" in step]
    assert gate["run"] == "make github-version-check"
    assert gate.get("env") == {"GITHUB_TOKEN": "${{ github.token }}"}


def test_ci_reports_one_required_result_and_a_base_relative_audit() -> None:
    workflow = _workflow_document("ci.yml")
    jobs = _workflow_jobs(workflow)

    result = jobs["result"]
    assert result.get("if") == "always()"
    needs = result.get("needs")
    assert isinstance(needs, list)
    assert set(needs) == set(jobs) - {"result"}
    (decision,) = [step for step in _job_steps(result) if "run" in step]
    assert "if" not in decision
    assert decision["run"] == "make github-ci-result"
    assert decision.get("env") == {"CI_NEEDS": "${{ toJSON(needs) }}"}

    audit = jobs["audit"]
    base = audit.get("env", {}).get("AUDIT_BASE_REF")
    assert isinstance(base, str)
    # Pull requests and pushes compare with their base; a release is strict.
    assert "!inputs.upload_release_artifacts" in base
    assert "github.event.pull_request.base.sha" in base
    assert "github.event.before" in base
    checkout = next(
        step
        for step in _job_steps(audit)
        if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout.get("with", {}).get("fetch-depth") == "0"
    assert _make_runs(audit) == ["make audit SYSTEM_PYTHON=python"]
    assert re.search(
        r"^AUDIT_BASE_REF \?=$",
        (ROOT / "Makefile").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert "make check" in _make_runs(jobs["quality"])

    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for step in _workflow_steps(_workflow_document(path.name)):
            options = step.get("with")
            if isinstance(options, dict):
                assert options.get("cache") != "pip", path.name


def test_ci_builds_the_published_distributions_and_validates_the_registry() -> None:
    jobs = _workflow_jobs(_workflow_document("ci.yml"))
    package = jobs["package"]
    # Every pull request builds, smokes, and validates server.json.
    assert "if" not in package
    assert _make_runs(package) == [
        "make package mcp-registry-validate SYSTEM_PYTHON=python"
    ]
    uploads = [
        step
        for step in _job_steps(package)
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert [step["with"]["name"] for step in uploads] == ["python-distributions"]
    assert uploads[0]["with"]["path"] == "dist/python/"
    assert uploads[0]["if"] == "inputs.upload_release_artifacts"
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "PYTHON_DIST := dist/python" in makefile

    registry = (ROOT / ".github/scripts/mcp_registry.py").read_text(encoding="utf-8")
    assert re.search(r'^PUBLISHER_VERSION = "\d+\.\d+\.\d+"$', registry, re.MULTILINE)
    for architecture in ("amd64", "arm64"):
        assert re.search(rf'"{architecture}": "[0-9a-f]{{64}}"', registry)
    assert (
        'SCHEMA = "https://static.modelcontextprotocol.io/schemas/2025-12-11/'
        'server.schema.json"' in registry
    )
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert (
        "<!-- mcp-name: io.github.kogeler/remote-ssh-mcp-server -->"
        in readme.splitlines()
    )


def test_pr_body_is_a_same_repository_metadata_write_boundary() -> None:
    documents = _all_workflows()
    for name, document in documents.items():
        triggers = document.get("on")
        assert isinstance(triggers, dict), name
        assert "pull_request_target" not in triggers, name

    write_boundaries = [
        (name, job)
        for name, document in documents.items()
        for job in _workflow_jobs(document).values()
        if job.get("permissions", {}).get("pull-requests") == "write"
    ]
    assert len(write_boundaries) == 1
    name, job = write_boundaries[0]
    assert name == "pr-body.yml"

    workflow = documents[name]
    triggers = workflow["on"]
    assert isinstance(triggers, dict)
    assert set(triggers) == {"pull_request"}
    assert triggers["pull_request"]["branches"] == ["main"]
    assert triggers["pull_request"]["paths"] == ["CHANGELOG.md"]
    assert workflow["permissions"] == {"contents": "read"}
    assert list(_workflow_jobs(workflow).values()) == [job]
    assert job["if"] == (
        "github.event.pull_request.head.repo.full_name == github.repository"
    )
    assert job["permissions"] == {"contents": "read", "pull-requests": "write"}

    checkouts = [
        step.get("with")
        for step in _job_steps(job)
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert checkouts == [
        {
            "ref": "${{ github.event.pull_request.head.sha }}",
            "persist-credentials": "false",
        }
    ]
    assert _actions(job) == ["actions/checkout"]
    (write,) = [step for step in _job_steps(job) if "run" in step]
    assert write["run"] == "make github-pr-body"
    assert write["env"] == {"GITHUB_TOKEN": "${{ github.token }}"}

    text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
    for forbidden in ("contents: write", "pip install", "secrets.", "git fetch"):
        assert forbidden not in text
    # The script re-reads the body and refuses to overwrite a concurrent edit.
    script = (ROOT / ".github/scripts/pr_body.py").read_text(encoding="utf-8")
    assert "refusing concurrent overwrite" in script
    assert "head" in script and "full_name" in script


def test_pages_builds_prs_but_deploys_only_trusted_main() -> None:
    workflow = _workflow_document("pages.yml")
    triggers = workflow["on"]
    permissions = workflow["permissions"]
    jobs = workflow["jobs"]
    assert isinstance(triggers, dict)
    assert isinstance(permissions, dict)
    assert isinstance(jobs, dict)

    assert set(triggers) == {"pull_request", "push", "workflow_dispatch"}
    assert triggers["pull_request"]["branches"] == ["main"]
    assert triggers["push"]["branches"] == ["main"]
    assert permissions == {"contents": "read"}

    build = jobs["build"]
    deploy = jobs["deploy"]
    assert isinstance(build, dict) and isinstance(deploy, dict)
    assert "permissions" not in build
    assert deploy["needs"] == "build"
    assert deploy["permissions"] == {"pages": "write", "id-token": "write"}
    deployment_condition = deploy["if"]
    assert isinstance(deployment_condition, str)
    assert "github.event_name == 'push'" in deployment_condition
    assert "github.ref == 'refs/heads/main'" in deployment_condition

    build_steps = build["steps"]
    deploy_steps = deploy["steps"]
    assert isinstance(build_steps, list) and isinstance(deploy_steps, list)
    build_actions = {step.get("uses", "") for step in build_steps}
    deploy_actions = {step.get("uses", "") for step in deploy_steps}
    assert any(
        action.startswith("actions/upload-pages-artifact@") for action in build_actions
    )
    assert any(action.startswith("actions/deploy-pages@") for action in deploy_actions)


def test_governance_files_are_repository_local() -> None:
    assert (
        (ROOT / ".github/CODEOWNERS")
        .read_text(encoding="utf-8")
        .endswith("* @kogeler\n")
    )
    dependabot = yaml.load(
        (ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    assert isinstance(dependabot, dict)
    updates = dependabot.get("updates")
    assert isinstance(updates, list)
    ecosystems = {
        update["package-ecosystem"]: update
        for update in updates
        if isinstance(update, dict) and "package-ecosystem" in update
    }
    assert len(ecosystems) == len(updates)
    assert set(ecosystems) == {"uv", "pip", "github-actions"}
    assert ecosystems["uv"].get("directory") == "/"
    assert ecosystems["pip"].get("directory") == "/tools/uv"
    assert ecosystems["github-actions"].get("directory") == "/"
    for update in ecosystems.values():
        # One open version update per ecosystem never conflicts with another.
        assert update.get("open-pull-requests-limit") == "1"
        assert update.get("rebase-strategy") == "auto"
        assert update.get("cooldown") == {"default-days": "7"}
        assert "ignore" not in update
    python = ecosystems["uv"]
    assert python.get("allow") == [{"dependency-type": "all"}]
    assert python.get("versioning-strategy") == "increase-if-necessary"
    for name in ("uv", "github-actions"):
        groups = ecosystems[name].get("groups")
        assert isinstance(groups, dict) and len(groups) == 2
        kinds = sorted(group.get("applies-to", "") for group in groups.values())
        # Every security fix arrives in one grouped pull request.
        assert kinds == ["", "security-updates"]
        assert all(group.get("patterns") == ["*"] for group in groups.values())
    assert (ROOT / ".github/dependency-audit-exceptions.json").is_file()
    assert (ROOT / ".github/dependency-review-config.yml").is_file()
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/.artifacts/" in ignored
    assert "/.dependencies/" not in ignored


def test_ci_checkouts_never_replace_the_published_dependency() -> None:
    workflow = _workflow_document("ci.yml")
    checkout_steps = [
        step
        for step in _workflow_steps(workflow)
        if isinstance(step.get("uses"), str)
        and str(step["uses"]).startswith("actions/checkout@")
    ]
    assert checkout_steps
    for step in checkout_steps:
        options = step.get("with")
        assert isinstance(options, dict)
        assert "repository" not in options
        assert "path" not in options


def test_release_publishes_gated_assets_then_pypi_then_the_registry() -> None:
    """Release reuses CI bytes and confines each write to its smallest job."""
    workflow = _workflow_document("release.yml")
    triggers = workflow.get("on")
    assert isinstance(triggers, dict)
    assert set(triggers) == {"push"}
    push = triggers.get("push")
    assert isinstance(push, dict)
    assert push.get("branches") == ["main"]
    assert "paths" not in push
    assert workflow.get("concurrency", {}).get("cancel-in-progress") == "false"
    jobs = _workflow_jobs(workflow)

    state = jobs["release-state"]
    assert "permissions" not in state
    assert set(state["outputs"]) == {
        "version",
        "release_required",
        "pypi_required",
        "registry_required",
    }
    (inspect,) = [step for step in _job_steps(state) if "run" in step]
    assert inspect["run"] == "make github-release-state"
    assert all(
        output == f"${{{{ steps.{inspect['id']}.outputs.{name} }}}}"
        for name, output in state["outputs"].items()
    )

    reusable_ci = [
        job for job in jobs.values() if job.get("uses") == "./.github/workflows/ci.yml"
    ]
    assert len(reusable_ci) == 1
    assert reusable_ci[0].get("needs") == "release-state"
    assert reusable_ci[0].get("if") == (
        "needs.release-state.outputs.release_required == 'true'"
    )
    inputs = reusable_ci[0].get("with")
    assert isinstance(inputs, dict)
    assert inputs.get("base_ref") == "${{ github.event.before }}"
    assert inputs.get("upload_release_artifacts") == "true"

    def writers(scope: str) -> dict[str, dict[str, Any]]:
        return {
            job_id: job
            for job_id, job in jobs.items()
            if job.get("permissions", {}).get(scope) == "write"
            and job.get("uses") is None
        }

    publishing = writers("contents")
    assert list(publishing) == ["publish"]
    publish = publishing["publish"]
    assert publish["permissions"] == {"contents": "write"}
    assert publish.get("needs") == ["release-state", "ci"]
    assert publish.get("if") == (
        "needs.release-state.outputs.release_required == 'true'"
    )
    artifact_names = {
        step["with"]["name"]
        for step in _job_steps(publish)
        if str(step.get("uses", "")).startswith("actions/download-artifact@")
    }
    assert artifact_names == {
        "standalone-amd64",
        "standalone-arm64",
        "python-distributions",
    }
    assert _make_runs(publish) == ["make github-release-publish"]

    # OIDC belongs only to the two registry uploads.
    identity = writers("id-token")
    assert set(identity) == {"publish-pypi", "publish-mcp-registry"}
    pypi = identity["publish-pypi"]
    assert pypi["permissions"] == {"contents": "read", "id-token": "write"}
    assert pypi["environment"]["name"] == "pypi"
    assert pypi["environment"]["url"] == "https://pypi.org/project/remote-ssh-mcp/"
    assert pypi["needs"] == "pypi-distributions"
    assert pypi["if"] == "needs.pypi-distributions.outputs.upload == 'true'"
    # The job holding the PyPI identity runs no repository code.
    assert _actions(pypi) == [
        "actions/download-artifact",
        "pypa/gh-action-pypi-publish",
    ]
    assert _make_runs(pypi) == []
    (upload,) = [
        step
        for step in _job_steps(pypi)
        if str(step["uses"]).startswith("pypa/gh-action-pypi-publish@")
    ]
    assert upload["with"]["attestations"] == "true"
    assert "password" not in upload["with"]
    assert "repository-url" not in upload["with"]

    stage = jobs["pypi-distributions"]
    assert "permissions" not in stage
    assert stage["needs"] == ["release-state", "publish"]
    assert "needs.release-state.outputs.pypi_required == 'true'" in stage["if"]
    assert _make_runs(stage) == ["make github-pypi-distributions"]
    (handoff,) = [
        step
        for step in _job_steps(stage)
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert handoff["with"]["name"] == "pypi-distributions"

    registry = identity["publish-mcp-registry"]
    assert registry["permissions"] == {"contents": "read", "id-token": "write"}
    assert "environment" not in registry
    assert set(registry["needs"]) == {
        "release-state",
        "publish",
        "pypi-distributions",
        "publish-pypi",
    }
    assert "needs.release-state.outputs.registry_required == 'true'" in (registry["if"])
    assert _make_runs(registry) == ["make github-mcp-registry-publish"]

    for job_id, job in jobs.items():
        if job_id not in {"release-state", "publish", "pypi-distributions"}:
            continue
        for step in _job_steps(job):
            if "run" in step:
                assert step.get("env") == {"GITHUB_TOKEN": "${{ github.token }}"}
    assert "GITHUB_TOKEN" not in str(pypi) + str(registry)

    other_workflows = {
        name: document
        for name, document in _all_workflows().items()
        if name != "release.yml"
    }
    for name, document in other_workflows.items():
        for job_id, job in _workflow_jobs(document).items():
            if job.get("permissions", {}).get("id-token") == "write":
                assert (name, job_id) == ("pages.yml", "deploy")
            assert "environment" not in job or name == "pages.yml"
    assert [job_id for job_id, job in jobs.items() if "environment" in job] == [
        "publish-pypi"
    ]


def test_live_target_uses_one_bounded_low_id_namespace() -> None:
    makefile = (ROOT / "make/container.mk").read_text(encoding="utf-8")
    process = (ROOT / "tests/live_support/process.py").read_text(encoding="utf-8")
    installer = (ROOT / "containers/live-target/install-base.sh").read_text(
        encoding="utf-8"
    )
    target_policy = makefile.split("LIVE_TARGET_CONFINE =", maxsplit=1)[1].split(
        "\n\n", maxsplit=1
    )[0]

    assert target_policy.count("--userns=auto:size=2048") == 1
    assert 'LIVE_USER_NAMESPACE = "--userns=auto:size=2048"' in process
    assert "groupadd --system sshd" in installer
    assert "usermod --gid sshd sshd" in installer
    assert "((sshd_gid < 2048))" in installer


def test_launcher_uses_one_isolated_installed_module_boundary() -> None:
    launcher = (ROOT / "remote-ssh-mcp").read_text(encoding="utf-8")
    module_entry = (ROOT / "remote_ssh_mcp/__main__.py").read_text(encoding="utf-8")
    config = (ROOT / "remote_ssh_mcp/config.py").read_text(encoding="utf-8")

    assert 'exec "${venv_python}" -I -m remote_ssh_mcp "$@"' in launcher
    assert "main()" in module_entry
    assert "Path(__file__)" not in module_entry
    assert "def runtime_repository_root()" in config
    assert 'root / ".version"' in config
    assert "project_version != __version__" in config
    assert "Path(__file__).resolve().parents" not in config
