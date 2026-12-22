# Continuous Integration Contract

The workflows under `.github/workflows/` are active at the repository root.
They never check out another source repository: `ssh-wrapper` is resolved
only from the hash-locked published dependency graph in `uv.lock`.

Workflows are triggers, not build systems. Every step is either an external
action pinned to a full commit SHA or a single `make` target; no workflow
contains a script, a multi-line `run` block, or `actions/github-script`. The
logic behind the GitHub-specific targets in `make/github.mk` is
standard-library-only Python under `.github/scripts/`, unit-tested with fake
HTTP answers. Those scripts call the GitHub REST API through `urllib` with the
job token, which only the step that needs it receives as `GITHUB_TOKEN`. They
take the repository only from GitHub's `GITHUB_REPOSITORY` and hard-code no
repository name, so a rename needs no workflow change. The release notes'
changelog link comes from `[project.urls] Repository` in the release's own
tagged `pyproject.toml`, so a published release keeps matching its source.
Every other target behaves the same locally:

| Workflow step | Make target | Logic |
| --- | --- | --- |
| CI quality | `make check` | `Makefile` |
| CI standalone (amd64, arm64) | `make standalone smoke-standalone` | `tools/*standalone*.py` |
| CI package | `make package mcp-registry-validate` | `tools/normalize_dist.py`, `tools/smoke_package.py`, `.github/scripts/mcp_registry.py` |
| CI audit | `make audit` | `.github/scripts/dependency_audit.py` |
| CI version | `make github-version-check` | `github_workflows.py version-gate` |
| CI result | `make github-ci-result` | `github_workflows.py ci-result` |
| CI live | `make doctor`, `runtime-venv`, `host-tests`, `live-test` | `make/live.mk` |
| Release state | `make github-release-state` | `github_workflows.py release-state` |
| GitHub release | `make github-release-publish` | `github_workflows.py release-publish` |
| PyPI staging | `make github-pypi-distributions` | `github_workflows.py pypi-distributions` |
| MCP Registry | `make github-mcp-registry-publish` | `mcp_registry.py publish` |
| PR changelog body | `make github-pr-body` | `pr_body.py sync` |
| Pages build | `make docs-audit` | `tools/audit_docs_site.py` |

CI grants read-only contents permission by default, pins every external action
to a full commit SHA, and persists no checkout credentials. The quality job
runs `make check` with Python 3.14; that aggregate also executes the complete
suite in the disposable Python 3.13 compatibility image from the same lock and
runs the blocking local five-environment license gate. CodeQL receives
`security-events: write` only in its own job. The automatic live job runs with
Python 3.14 only after quality succeeds, uses a newly generated identity, and
also exercises the isolated production launcher. Separate Ubuntu 26.04 jobs
build and smoke standalone Linux executables natively on amd64 and arm64.
Hardware-token tests remain operator controlled.

The package job runs on every pull request. It builds the reproducible wheel
and sdist that a release publishes, installs the wheel into a fresh locked
venv outside the source tree, and completes an MCP stdio `initialize` and
`tools/list` exchange through the installed `remote-ssh-mcp` console script.
It then generates `server.json` and validates it with the pinned
`mcp-publisher`, which `make` downloads and verifies against its pinned
SHA-256; validation asks the MCP Registry's public validation endpoint.

A separate vulnerability audit job exports and audits every locked group.
For a pull request it compares with the pull-request base and for a direct
`main` push with the previous `main` commit: only advisories the change
introduces fail, and advisories already in the base graph are reported as
warnings. A release run and a manual run audit the complete graph strictly, so
a release never publishes a known unreviewed vulnerability. Pull requests also
receive GitHub Dependency Review with the same reviewed license and severity
configuration; a pull request from a fork, which has no dependency-graph
access, relies on the audit job.

A separate read-only version job, `make github-version-check`, compares
`.version` with the exact base revision and published release state. An unchanged version is accepted for
ordinary maintenance only when it is already published; an unpublished version
must remain newer than published history so a failed publication can be
retried without allowing a downgrade.

One `CI result` job depends on every other CI job and always reports. It hands
the needs context to `make github-ci-result`, which fails when any job failed,
was cancelled, or reported an unknown result, and on a pull request also when
any job was skipped; only Dependency Review is skipped by design outside pull
requests. A failure to check out or run the decision fails the check too. The default-branch ruleset requires only this check, without
requiring the branch to be up to date, so renamed jobs, matrix changes, or a
path-filtered workflow can never leave a pull request waiting for a check that
does not report.

The documentation workflow renders and audits the complete site on relevant
pull requests and `main` pushes. Pull requests receive no Pages credentials or
artifact deployment. Only the direct-`main` deploy job receives `pages: write`
and `id-token: write`, and it publishes the exact site produced by the audited
build job. The quality job audits the same site on every pull request, so the
documentation workflow is not a required check.

Release runs only on trusted direct pushes to `main`. Its `contents: write`
permission is scoped to the single job that publishes the exact GitHub
release, and `id-token: write` only to the PyPI and MCP Registry jobs. The
release caller preserves the exact executables, wheel, and sdist produced by
the CI jobs; the publication job downloads rather than rebuilds them. On every
direct `main` push, the release workflow performs a read-only external-state
inspection. A complete release for the current version is verified against its
immutable tagged source and skips both reusable release CI and publication,
even when `main` and `Unreleased` have advanced. A new or recoverable draft
release alone runs those jobs. PyPI and the MCP Registry are completed
independently; see [Releases](releases.md).

A separate PR metadata workflow runs on `pull_request` only when a pull
request changes `CHANGELOG.md`, and only for branches of this repository. A
fork never receives its `pull-requests: write` token, and a fork's body stays
unchanged. The workflow checks out the exact head and runs
`make github-pr-body`, which renders its bounded changelog and updates only
one marker-delimited section of the pull-request body. Manual text outside that section is preserved. A populated `Unreleased`
section is copied without requiring a version change. The workflow re-reads
the body immediately before writing and refuses to overwrite a concurrent
edit. It is the only job granted `pull-requests: write`. No workflow uses
`pull_request_target`, which GitHub's default policy blocks in public
repositories.
