# Development

## Project Boundary

Run commands from this directory. No source or test may import another project
tree or its test infrastructure.

## Local Workflow

```bash
make runtime-venv
make format
make check
```

The runtime environment is separate from development tooling. The launcher
checks its recorded runtime lock and project version but never creates or
modifies the environment.

All Make environments live beneath `.venvs/<machine-user-key>/`; the
standard-library-only `remote_ssh_mcp/machine.py` selects the same namespace for
Make and the repository launcher before any venv exists. It runs with isolated
`/usr/bin/python3` and uses an application-specific hash of `/etc/machine-id`
and the local UID, independently of the checkout path, hostname, or boot.
Checkouts shared across machines cannot reuse another machine's Python or
native extensions. A missing or invalid OS identity fails explicitly instead
of selecting a common directory. Cloned systems must have distinct OS machine
IDs. Old root-level venvs are neither reused nor migrated or deleted.
`make clean` removes environments only from the current machine/user
namespace. The complete `.venvs/` tree is excluded from Git and container
payloads. The CPython 3.13 compatibility image includes Make and the
distribution's `/usr/bin/python3` to exercise the real pre-venv bootstrap.
Unit tests use fake programs and must not access the network or a real SSH
identity.

The production launcher executes the installed module with Python isolated
mode. That module derives the local file boundary from the marked project
whose `.venvs/<machine-user-key>/` directory owns the active venv. A global interpreter, a detached venv, the
current directory, and the package's `site-packages` location are not accepted
as substitute roots.

The entry point, never the environment, selects the local root, and no mode
falls back to another:

| Entry point | Local root |
| --- | --- |
| `./remote-ssh-mcp` launcher, `python -m remote_ssh_mcp` (`cli.main`) | the checkout owning the active machine-scoped venv |
| `remote-ssh-mcp.py` and the standalone executable (`cli.main(repository_root=...)`) | the explicit root or the executable's directory |
| `remote-ssh-mcp` console script of an installed package, such as `uvx remote-ssh-mcp` (`cli.installed_main`) | `${XDG_STATE_HOME:-$HOME/.local/state}/remote-ssh-mcp` |

`remote_ssh_mcp.config.installed_state_root()` uses only an absolute
`XDG_STATE_HOME`, otherwise the absolute `HOME` or the account's home
directory. It creates missing directories with mode `0700`, requires the final
directory to be a real directory owned by the current user rather than a
symbolic link, and tightens it to `0700`. The installed mode never uses the
current directory or `site-packages`. The console script that
`make runtime-venv` also places in `venv-runtime/bin/` is that installed
entry point; the checkout launcher stays the documented source entry.

`make test` runs the ordinary parallel pytest suite with branch coverage.
`make host-tests` runs the explicitly marked launcher cases. `make check`
combines formatting, lint, strict typing, Bandit, tests, network and container
confinement proofs, lock validity, compatibility, policy, workflow,
version, Python compilation, shell validation, and a network-free,
reproducible wheel/source archive build. The package gate installs the wheel
into a fresh locked venv outside the source tree and completes an MCP stdio
handshake through its declared `remote-ssh-mcp` console script, including
state-root and configuration validation rather than only `--help`. `make ci`
adds the vulnerability audit and `make mcp-registry-validate`, which validates
the generated `server.json` with the pinned `mcp-publisher` against the MCP
Registry.

`make standalone smoke-standalone` builds the current native Linux executable
with the separate hash-locked PyInstaller environment, validates its ELF
architecture and source/lock provenance, and then runs it from a hostile
directory. The smoke proves version/help/error behavior, clean stdio EOF, and
that private state is created beside the executable rather than in the current
directory or PyInstaller's temporary extraction directory. CI performs this
flow natively on Ubuntu 26.04 runners for both amd64 and arm64.

Render the public documentation site and validate its generated routes with:

```bash
make docs-audit
```

This prepares the separate hash-locked documentation environment, rebuilds
`site/`, and checks local links and anchors, canonical URLs, sitemap forms,
`robots.txt`, `llms.txt`, and deterministic output metadata. Preparing a
missing environment may download its locked wheels; rendering and auditing
make no network requests. Use `make docs-serve` for a local preview; generated
`site/` is never maintained source.

## Published SSH Dependency

`pyproject.toml` bounds the `ssh-wrapper` requirement; `uv.lock` pins its
exact published PyPI version and binds its artifacts by SHA-256 for every
environment that includes the runtime: runtime, development, and standalone.
The runtime check, the launcher, and the live harness read that exact version
from `uv.lock`. Tests and the launcher import only that installed distribution
and never add an alternate source directory to `PYTHONPATH`.

## Tests

Keep process fakes strict enough to prove argv, one authentication, mux-only
reuse, bounds, and cleanup. Tests run concurrently and therefore cannot share
fixed ports or mutable paths. A behavior change must be accompanied by a test
that fails without it and by synchronized documentation.

Live Podman acceptance is intentionally a separate boundary and is not hidden
inside ordinary unit tests. Hardware-key cases remain operator controlled and
must receive key paths only at invocation time.

## Live Acceptance

Prepare the explicit runtime first, then run the unattended matrix:

```bash
make runtime-venv
make live-preflight
make live-test
```

The automatic path generates an ephemeral Ed25519 key, creates one private
Podman network, starts a confined MCP server container and a disposable SSH
target, and proves command, inspection, sudo, transfer, disconnect, master-loss,
independent keyed sessions, and selective-cleanup behavior. A second SSH alias
reaches the same target through a different effective `HostName`, so the server
treats it as a second server: the matrix proves one session per server, key
isolation, parallel sessions, private transfers, and disconnect by ID. The
harness removes only resources bearing its per-run ownership labels. The
hardware-key matrix therefore asks for a second PIN or touch when it opens the
second session.

Hardware-token acceptance keeps the MCP process on the host so OpenSSH can use
the operator's normal authentication UI:

```bash
make live-fido-preflight PUBLIC_KEY=... IDENTITY_FILE=...
make live-fido-test PUBLIC_KEY=... IDENTITY_FILE=...
make live-fido-sanitized-preflight PUBLIC_KEY=... IDENTITY_FILE=...
make live-fido-sanitized-test PUBLIC_KEY=... IDENTITY_FILE=...
```

Every repository-owned file transfer into or out of Podman uses the bounded
deterministic tar protocol in `tools/container_payload.py`. Build and runtime
payloads place exactly this repository beneath the fixed `remote_ssh_mcp/`
archive prefix; bind mounts, named volumes, and `podman cp` are forbidden.

## Debugging Silent Process Failures

When output is correct but a process hangs or disappears without a useful
diagnostic, trace the real path immediately:

```bash
strace -f -e trace=execve,wait4,exit_group,kill -o trace.log <command>
```

An `execve` `ENOENT` identifies a missing program; `exit_group(127)` is the
corresponding shell outcome.
