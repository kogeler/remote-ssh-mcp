# Changelog

All notable Remote SSH MCP changes are recorded here. Changes to the external
SSH transport library have their own changelog.

## Unreleased

## 1.0.1 - 2026-12-22

### Changed

- The GitHub repository is now `kogeler/remote-ssh-mcp`. The package's
  project URLs, the documentation site
  (`https://kogeler.github.io/remote-ssh-mcp/`), and the docs point to the new
  name. The MCP Registry name `io.github.kogeler/remote-ssh-mcp-server` stays
  unchanged.
- Workflow scripts no longer hard-code the repository name. They take it from
  GitHub's `GITHUB_REPOSITORY` and only check its format, so after the rename
  every pull request, including Dependabot's, stopped failing
  `Exact version progression` with `refusing unexpected repository`. Release
  notes take their changelog link from `[project.urls] Repository` of the same
  source tree, so the published 1.0.0 release still matches its tag, which
  carries the old URL. Documentation links to repository files use
  `repo_url` from `mkdocs.yml`.
- Maintainers: the PyPI trusted publisher must name repository
  `remote-ssh-mcp` before the next release publishes.
- Updated the locked dependencies: `sse-starlette` 3.8.0, which the
  standalone executables bundle, and the development and documentation tools
  `backrefs` 8.3.2, `filelock` 4.5.3, `pymdown-extensions` 14.0, and `uv`
  0.13.15.

## 1.0.0 - 2026-12-12

### Changed

- Local transfer paths are now absolute instead of relative to the server's
  local root. `upload_start` can read and `download_start` can create any
  local file the server's user may access, except inside the server's private
  `.remote-ssh-mcp/` directory, which stays protected even through symbolic
  links. Relative paths and `..` components fail with `invalid_local_path`.
  Transfer results and `exec`/`sudo_exec` spool paths now report absolute
  local paths. This changes the `download_start`, `upload_start`, and
  transfer result schemas.
- Removed the `overwrite` option from `download_start`, `upload_start`, and
  transfer results. Every transfer now only creates a file that does not
  exist yet, locally and remotely; an existing destination, including a
  dangling symbolic link, fails with `local_path_exists` or
  `remote_path_exists`, and a client that still sends `overwrite` receives
  `invalid_arguments`. The server instructions and tool descriptions now tell
  agents to save to a new path and move the file in a separate step.
- A download whose destination is on another filesystem than the server's
  private partials is now copied into an exclusive temporary file next to the
  destination, verified against the remote SHA-256 again, and linked into
  place without replacement; free space is checked on that filesystem too. A
  destination that appears while a download runs fails with
  `local_path_exists` and removes the now-useless partial.
- Published the package to PyPI as `remote-ssh-mcp`; `uvx remote-ssh-mcp` now
  runs the server. Its `remote-ssh-mcp` console script keeps private state in
  `${XDG_STATE_HOME:-$HOME/.local/state}/remote-ssh-mcp`, created with mode
  `0700` and refused when it is a symbolic link or owned by another user. The
  source launcher, `python -m remote_ssh_mcp`, and the standalone executable
  keep their local roots and never fall back to it; the console script inside
  a `make runtime-venv` environment now also uses the per-user state root.
- Listed the server in the MCP Registry as
  `io.github.kogeler/remote-ssh-mcp-server`, run from the PyPI package with
  `uvx` over stdio.
- GitHub releases now also carry the wheel and sdist, and `SHA256SUMS.txt`
  covers all four assets. The release workflow then publishes those exact
  files to PyPI through trusted publishing with attestations and the registry
  entry through GitHub OIDC. Each step runs only while its part of the current
  version is incomplete, and PyPI never receives a file it already has.
- `make package` now builds a reproducible wheel and sdist, installs the wheel
  into a fresh locked venv, and completes an MCP stdio handshake through its
  console script. CI runs it and validates `server.json` with a pinned
  `mcp-publisher` on every pull request.
- Moved all workflow logic into tested, standard-library-only `make github-*`
  targets; every workflow step is now a pinned action or one `make` target.
- Updated the runtime to `ssh-wrapper==0.2.0`. A cancelled `connect` or
  session check now always ends as a cancellation, even when cleanup of its
  OpenSSH control check or session-environment probe fails, instead of
  surfacing that cleanup error or marking a healthy session `lost`. Closing a
  master while its startup is still finishing now cancels that startup
  immediately.
- When the private SSH runtime directory cannot be removed, `disconnect` now
  returns the path-free `connection_close_failed` error instead of
  `internal_error`. The session still ends closed, and its server can be
  connected again.

## 0.4.0 - 2026-12-12

### Changed

- Updated the runtime to `mcp==2.3.0` and `pydantic==2.14.4` and refreshed
  every locked development, documentation, and standalone dependency,
  including the fixed releases for the published `filelock`, `msgpack`,
  `opentelemetry-api`, `pyjwt`, and `setuptools` advisories.
- Replaced the five pip-compile `requirements*.in`/`requirements*.txt` pairs
  with one universal `uv.lock`. `pyproject.toml` now declares bounded runtime
  requirements and the `dev`, `lint`, `standalone`, and `docs` dependency
  groups; Make installs a hash-pinned uv from `tools/uv/requirements.txt` and
  syncs every environment with `uv sync --locked`, third-party wheels only.
- Bound the prepared runtime and the source launcher to `uv.lock` and
  `.version` instead of `requirements.txt`. An existing checkout reports a
  stale runtime until `make runtime-venv` is run once.
- Made the Python 3.13 compatibility run install the same locked graph instead
  of resolving the newest releases at test time.
- Switched Dependabot to the native `uv` ecosystem with transitive updates, at
  most one open version update per ecosystem, a seven-day cooldown, and one
  grouped security update, so dependency updates no longer conflict with each
  other.
- Moved the vulnerability audit into its own CI job that fails a pull request
  or `main` push only for advisories the change introduces; advisories already
  present in the base graph are reported as warnings, and a release still
  audits the complete graph strictly. Stale audit and license exceptions are
  warnings instead of failures.
- Added one always-reporting `CI result` job for branch protection, removed
  the custom dependency-graph snapshot submission because GitHub reads
  `uv.lock` natively, and updated every pinned GitHub Action.
- Moved the workflow that copies `CHANGELOG.md` into pull-request
  descriptions from `pull_request_target`, which GitHub's default policy for
  public repositories now blocks, to `pull_request`. It writes only for
  branches of this repository and renders the exact head's changelog; a pull
  request from a fork keeps its description unchanged.

## 0.3.0 - 2026-09-23

### Changed

- Replaced the single connection with independent keyed SSH sessions so
  several agents, or one agent working with several servers, can share one
  server process. `connect` now returns a public `session_id` and a secret
  `session_key` exactly once; every remote operation requires both, and a key
  from another session is rejected. This changes every operational tool
  schema.
- Replaced `connection_status` with `session_list`, which shows every session
  without keys, and made `disconnect` close any session by `session_id`
  without a key, including one that is still authenticating.
- Allowed at most one session per remote server, identified before
  authentication by the effective OpenSSH `HostName` and `Port`; a duplicate
  `connect` fails with `already_connected` and names the owning session.
- Serialized session authentication so each PIN dialog or hardware-key touch
  belongs to one pending `connect`, added `--max-sessions` (default 8), made
  `--max-transfers` a per-session limit, and reserved active transfer
  destinations across sessions.
- Made `invalid_arguments` errors name the missing or invalid schema fields,
  for example a missing `session_id` and `session_key`, without repeating
  argument values or unknown field names.
- Isolated all checkout Python environments beneath `.venvs/` by an
  application-specific hash of the OS machine ID and local UID, shared by Make
  and the repository launcher, so one checkout on a network drive can be used
  from several machines. Missing or invalid machine IDs fail closed; legacy
  root-level environments and other machines' venvs are left untouched.
- Updated the runtime to the published `ssh-wrapper==0.1.1` and `mcp==2.2.0`;
  closing a session that is still authenticating relies on the wrapper's
  cancellable master startup.
- Moved all exact direct Python versions to native
  `requirements*.in`/`requirements*.txt` pip-compile pairs so Dependabot can
  update each complete graph instead of treating `pyproject.toml` as a plain
  requirements manifest.
- Aligned both local lock resolvers with Dependabot's pip and pip-tools pair,
  and made the published wheel derive its runtime metadata from
  `requirements.in` without a second version authority.
- Made ordinary CI accept maintenance at an already published version while
  still requiring a new or unpublished version to advance beyond published
  history.
- Made every direct `main` push inspect exact release state, validate an
  existing release against its immutable tagged source, and skip reusable CI
  and publication when that release is already complete.
- Clarified and regression-tested PR-body mirroring of a populated
  `Unreleased` section without requiring a version change.

### Fixed

- Stopped the source launcher, runtime and development environment checks, and
  the live harness from requiring a hard-coded `ssh-wrapper` version; they now
  read the exact version from the hash locks, so the launcher accepts the
  locked `ssh-wrapper==0.1.1` runtime.
- Made the hardware-key live harness give its disposable server workspace the
  project version and its own copy of the prepared runtime, so the launcher
  starts there and serves files from that workspace.
- Closed a command-cancellation race that could detach the channel-loss
  watcher before its PID was registered, leaving a blocked FIFO reader or its
  private runtime directory behind.

## 0.2.0 - 2026-08-29

### Changed

- Published the complete documentation through a GitHub Pages workflow whose
  rendering and audit make no network requests after preparing the dedicated
  hash-locked MkDocs environment.
- Added a trusted changelog-to-PR workflow that updates only one managed body
  section while preserving contributor-written text.
- Made the complete five-lock dependency license policy a blocking local gate,
  shared its package-scoped policy with GitHub Dependency Review, kept versions
  solely in generated locks, and prevented exceptions from hiding non-GPL
  package metadata locally.
- Added native amd64 and arm64 standalone Linux executables which CI builds,
  verifies, and smoke-tests before attaching the exact bytes and checksums to
  a release.
- Enforced the documented regular-file boundary before remote range reads.
- Enforced the documented directory boundary before remote directory listings.
- Made exact-length final range reads report `eof=true` without returning an
  extra probe byte.
- Bound the prepared source runtime to the project `.version` as well as its
  dependency lock, removing a release-specific version literal from the
  environment validator.
- Replaced the in-repository SSH wrapper build with the hash-locked
  published `ssh-wrapper==0.1.0` wheel and raised the minimum interpreter to
  CPython 3.13 to match that dependency; CPython 3.13 and 3.14 are the two
  supported interpreter releases.
- Derived the local file boundary from the MCP project containing the launcher
  while preserving relative-path containment and private artifact modes.
- Separated the MCP server from other consumers of the external SSH transport
  library so its packaging, tests, documentation, and release metadata stand
  on their own.
- Restored the repository root as the sole Remote SSH MCP project and activated
  its root-native CI, dependency-submission, and release workflows.
- Bounded every disposable container to a 2,048-ID rootless namespace and
  assigned OpenSSH's privilege-separation account a representable low group so
  the real SSH live matrix remains functional without exhausting host ID maps.

## 0.1.1 - 2026-08-24

### Fixed

- Recovered only the narrow graphical, D-Bus, askpass, and SSH-agent session
  environment needed for hardware-backed OpenSSH from sanitized stdio clients.
- Mapped unavailable interactive prompt routing to a stable path-free error.

## 0.1.0 - 2026-08-19

### Added

- Added the bounded MCP server for commands, structured inspection,
  passwordless sudo, and resumable verified transfers over one explicitly
  authenticated OpenSSH master.
- Added automatic ephemeral-key and operator-controlled hardware-key live
  acceptance for OpenSSH, rsync, sudo, cleanup, and transport loss.

### Security

- Confined local paths to the project containing the launcher, bounded all
  command capture, disabled secondary SSH authentication, and made cleanup
  selective to resources owned by the server process.
