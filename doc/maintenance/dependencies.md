# Dependency Contract

`uv.lock` is the only committed Python dependency lock. It is one universal
resolution for CPython 3.13 and 3.14 and pins every runtime, development,
lint, standalone, and documentation package to an exact version and its
published artifact hashes. Only uv, through `make lock` or
`make refresh-dependencies`, or Dependabot's native `uv` integration may
change it; never edit it by hand.

`pyproject.toml` owns the requirements the lock satisfies. The published
runtime requirements in `project.dependencies` carry a lower and an upper
bound, because installed package metadata never sees the lock: the PyPI
package, and therefore `uvx remote-ssh-mcp`, resolves within those bounds at
install time. Development
tools live in standard `dependency-groups`, each with a lower bound only:

| Group | Environment | Contents |
| --- | --- | --- |
| *(runtime)* | `venv-runtime` | runtime requirements and this checkout |
| `dev` | `venv-dev` | runtime, this checkout, tests, typing, security, packaging |
| `lint` | `venv-lint` | Ruff only, independent of the runtime |
| `standalone` | `venv-standalone` | runtime plus the PyInstaller toolchain |
| `docs` | `venv-docs` | MkDocs Material only |

No group is installed by default, and no group is published as an extra. The
build-system setuptools range expresses a backend capability; the exact
setuptools used by project commands comes from the `dev` group.

Make installs exactly one uv, hash-pinned in `tools/uv/requirements.txt`, into
the machine-scoped `venv-uv`, and both container images install it from the
same file. Every environment is created with `uv sync --locked --no-build`
for `SYSTEM_PYTHON`: a stale lock fails instead of being rewritten,
third-party packages must be published wheels, and uv neither downloads nor
prefers its own interpreters. The prepared runtime is bound to both `uv.lock`
and `.version`. `make lock-check` runs `uv lock --check`; a newly published
upstream release alone never invalidates a committed compatible lock, and no
repository code defines a second notion of lock equivalence.

The exact `ssh-wrapper` version is the one `uv.lock` pins, resolved from PyPI
with its artifact hashes; no source directory is added to `PYTHONPATH`. The
runtime check, the launcher probe, and the live harness read that version from
`uv.lock`.

## Updates

Use `make lock` after changing `pyproject.toml` requirements and
`make refresh-dependencies` for a deliberate whole-graph upgrade within the
declared bounds. Review every changed version in the `uv.lock` diff.

Dependabot is configured so that its pull requests never block each other:

- The `uv` ecosystem updates the complete graph, direct and transitive, in
  one grouped version update. `increase-if-necessary` keeps in-range releases
  to a lock-only change and raises a runtime bound in the same pull request
  only when a release falls outside it.
- Every ecosystem allows at most one open version update and rebases it
  automatically, so no two Dependabot branches rewrite the same lock.
- All security fixes for an ecosystem arrive in one grouped security update,
  so fixing one advisory never fails on another still-open advisory.
- A seven-day cooldown delays version updates, but not security updates,
  until a release has been public for a week.
- The pip ecosystem for `/tools/uv` updates the hash-pinned uv; GitHub
  Actions updates are grouped the same way.

Dependabot does not track `mcp-publisher`. Its version and the per-architecture
SHA-256 values in `.github/scripts/mcp_registry.py` are updated together by
hand from the `registry_<version>_checksums.txt` file of the matching
[MCP Registry release](https://github.com/modelcontextprotocol/registry/releases),
and `SCHEMA` moves to the `server.json` schema that publisher version
expects.

GitHub reads `uv.lock` natively for the dependency graph, Dependabot alerts,
and Dependency Review; the repository submits no separate snapshot.

## Vulnerability And License Gates

`make audit` exports every locked group with `uv export` and audits the export
strictly with pip-audit. Every finding must match an exact package, version,
and advisory exception with a review reason in
`.github/dependency-audit-exceptions.json`. With `AUDIT_BASE_REF=<commit>` the
same audit also exports and audits that commit's `uv.lock` and fails only for
advisories the change introduces. An advisory already affecting the same
package in the base is reported as a warning: the change neither caused it nor
is expected to fix it, and the grouped security update does. Stale exceptions
are warnings in both modes, so an update that removes a vulnerable package is
never blocked by a file only a human can edit; remove them in the next change.

`.github/dependency-review-config.yml` is the single license policy consumed
by GitHub Dependency Review and the local `make licenses` gate. Globally
allowed entries are reviewed project-wide SPDX identifiers, including
`MPL-2.0`. A dependency whose reported license set also contains a
GPL-family identifier must never widen that global list: it requires a
package-only PyPI URL under `allow-dependencies-licenses` and an adjacent
review rationale. A package exception permits only its otherwise rejected
GPL-family identifiers; every non-GPL identifier still has to belong to the
project-wide allow-list.

The local gate inspects the installed package metadata of all five locked
environments. GitHub additionally uses its dependency-graph license data,
which may aggregate license files not declared by wheel metadata; the package
exceptions cover that aggregation without granting the same license to
unrelated dependencies. GitHub's exception is package-wide, so reviewers must
inspect a changed license finding for an excepted package. An exception whose
package no longer appears in any environment is reported as a stale warning.
