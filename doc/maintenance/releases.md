# Release Contract

`.version` is the only human-maintained stable semantic version. The project
version and `remote_ssh_mcp.__version__` are exact mirrors. After a release,
leave it at the published value while ordinary changes accumulate in the
`## Unreleased` section of `CHANGELOG.md`. A pull request does not imply a new
release, and multiple merged pull requests may share that section without
changing package metadata or invoking publication.

CI compares the proposed `.version` with the exact base commit. A changed
version must be strictly greater. An unchanged version is valid when its stable
release is already published; if it is not yet published, it must still be
greater than the latest stable release, which permits an interrupted release
to be retried without weakening progression.

When a maintainer deliberately prepares a release, advance `.version`, move
the accumulated notes into one matching dated section, retain the empty
`## Unreleased` heading, and run `make version-sync`, which mirrors the
version into package metadata and records it in `uv.lock`. `make version-check`
rejects drift, duplicate or missing sections, malformed dates, and repository
metadata mismatches. `make release-notes` renders the exact release body with
a tag-stable link to this repository.

When a pull request from a branch of this repository changes `CHANGELOG.md`,
repository automation copies the newest level-two section containing a bullet
entry into one managed block in the pull-request body. A populated
`Unreleased` section is shown even though `.version` remains unchanged.
Contributors may freely edit text outside the marker block; malformed or
duplicate markers fail instead of replacing manual text.

On every direct push to `main`, the release workflow determines publication
need from exact external state rather than from changed paths. It inspects
only the current `.version`: its GitHub release and tag, its files on PyPI, and
its MCP Registry entry. Earlier releases are never inspected again. Each later
job runs only while its own part is incomplete, so a failed step is completed
by re-running the workflow or by the next push to `main`:

1. `release-state` (`make github-release-state`, read-only) decides
   `release_required`, `pypi_required`, and `registry_required`.
2. `ci` reuses the complete CI workflow when the GitHub release is new or an
   exact recoverable draft, and preserves its executables, wheel, and sdist.
3. `publish` (`make github-release-publish`, the only `contents: write` job)
   creates or recovers the draft, uploads the gated assets, verifies them, and
   publishes the release.
4. `pypi-distributions` (`make github-pypi-distributions`, read-only) takes
   the wheel and sdist from the published GitHub release, verifies them
   against its `SHA256SUMS.txt`, and hands on only the files PyPI lacks.
5. `publish-pypi` runs in the `pypi` environment with `id-token: write`. It
   runs no repository code: it downloads those files and uploads them with the
   pinned `pypa/gh-action-pypi-publish` through trusted publishing, with
   attestations and no stored token.
6. `publish-mcp-registry` (`make github-mcp-registry-publish`,
   `id-token: write`) generates `server.json`, logs in to the MCP Registry
   with GitHub OIDC for the `io.github.kogeler` namespace, and publishes the
   entry once the PyPI package exists.

A complete published match is a no-op even when `main` and `Unreleased` have
advanced: its metadata and every asset are checked against the immutable
tagged source and its checksum file, while reusable release CI and GitHub
publication are skipped. A new release or an exact recoverable draft reuses
the complete CI workflow. Unexpected, incomplete, moved-tag, or
byte-conflicting state fails without deletion or overwrite. The publication
job creates or validates one exact-version tag (`1.0.0`, without a prefix) and
non-draft, non-prerelease release.

The release contains exactly the `remote-ssh-mcp-linux-amd64` and
`remote-ssh-mcp-linux-arm64` executables produced and smoke-tested natively by
the Ubuntu 26.04 CI jobs, the `remote_ssh_mcp-<version>-py3-none-any.whl`
wheel and `remote_ssh_mcp-<version>.tar.gz` sdist produced and smoke-tested by
the CI package job, plus `SHA256SUMS.txt` covering all four. The wheel and
sdist are normalized to fixed timestamps, owners, and modes, so every CI run
yields the same bytes. Publication stages an exact draft, verifies uploaded
sizes and hashes, and only then makes it public. A rerun may recover only a
byte-identical draft; an unexpected asset, tag target, checksum, or release
body fails closed.

PyPI never receives a version twice. A file PyPI already has must be
byte-identical to the release's own file, otherwise release state and
publication fail; a version PyPI has completely is skipped, and a partial
upload is completed with only the missing file. The MCP Registry entry
`io.github.kogeler/remote-ssh-mcp-server` uses schema `2025-12-11`, points to
the PyPI package `remote-ssh-mcp` with `runtimeHint` `uvx` over stdio, and is
generated from `pyproject.toml`, `.version`, and the `mcp-name` line of
`README.md`. The registry verifies that line in the PyPI description, so
publication follows PyPI. An already listed version is skipped; when the
registry cannot be reached, release state warns and retries the entry only
together with a PyPI upload, and `make mcp-registry-publish` remains the
manual fallback. `mcp-publisher` is pinned by version and by the
per-architecture SHA-256 from that release's checksum file in
`.github/scripts/mcp_registry.py`; `make mcp-publisher` downloads and verifies
it.

## One-Time Publication Setup

PyPI trusted publishing requires a publisher for project `remote-ssh-mcp`
with owner `kogeler`, repository `remote-ssh-mcp-server`, workflow
`release.yml`, and environment `pypi`, and a GitHub environment named `pypi`
in this repository. The MCP Registry needs no stored credential: the GitHub
OIDC login proves the `io.github.kogeler` namespace.
