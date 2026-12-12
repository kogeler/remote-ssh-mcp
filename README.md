# Remote SSH MCP

<!-- mcp-name: io.github.kogeler/remote-ssh-mcp-server -->

**Give AI coding agents reliable remote-machine access without handing them a
raw terminal.**

Remote SSH MCP turns ordinary OpenSSH connections into 13 structured tools
for Codex, Claude Code, and other MCP clients. Agents can inspect files, run
bounded commands, use passwordless sudo, and move large files without pushing
terminal noise or file contents through the model context.

## Why Use It?

- **Authenticate once per server.** A deliberate `connect` opens one native
  OpenSSH master as an independent session; every command and transfer in that
  session reuses it. FIDO2/YubiKey PIN and touch happen once per session, not
  once per tool call.
- **Never hit the wrong server.** Each session has a public ID and a secret key
  returned only once; every operation must present both. Several agents, or
  one agent with several servers, can share a server process, and each remote
  server has at most one session.
- **Move large files properly.** Background rsync transfers support progress,
  cancellation, resume, SHA-256 verification, and atomic publication.
- **Fail closed.** A lost master never reconnects silently, sudo never asks for
  a password, and mux clients cannot fall back to a new SSH login.
- **Keep control visible.** The server starts without sessions, lists them
  for every caller without keys, exposes no network listener, and separates
  read-only tools from state-changing operations for client approval policies.
- **Use your existing SSH setup.** Host aliases, ProxyJump, host keys, agents,
  and hardware-token integration remain OpenSSH's responsibility.

## Requirements

- Linux on the local and remote machines
- OpenSSH and rsync on both machines, plus the standard `false` utility locally
- [uv](https://docs.astral.sh/uv/) and CPython 3.13 or 3.14 for the published
  package; CPython 3.13 or 3.14 with `venv`, Bash, and GNU Make when
  installing from source; the standalone Linux executable bundles its Python
  runtime
- access to PyPI for the published
  [`ssh-wrapper`](https://pypi.org/project/ssh-wrapper/) wheel and the other
  packages pinned in `uv.lock` when preparing a source environment
- rootless Podman only for disposable container and live acceptance targets

## Quick Start

The package is published on PyPI as
[`remote-ssh-mcp`](https://pypi.org/project/remote-ssh-mcp/) and runs with
`uvx`:

```bash
uvx remote-ssh-mcp --help
```

Register it with your MCP client as a stdio server, for example in Claude
Code:

```bash
claude mcp add --transport stdio --scope local remote_machine -- \
  uvx remote-ssh-mcp
```

or in an `mcpServers` configuration such as a project `.mcp.json`:

```json
{
  "mcpServers": {
    "remote_machine": {
      "type": "stdio",
      "command": "uvx",
      "args": ["remote-ssh-mcp"]
    }
  }
}
```

Append `@<version>` to `remote-ssh-mcp` to pin a release. The installed
package keeps its private runtime state in
`${XDG_STATE_HOME:-$HOME/.local/state}/remote-ssh-mcp`, which it creates with
mode `0700` and refuses when it is a symbolic link or owned by another user.
uvx resolves the package's bounded requirements when it installs; the source
checkout and the standalone executable use the exact versions in `uv.lock`.
The server is also listed in the MCP Registry as
`io.github.kogeler/remote-ssh-mcp-server`.

GitHub Releases provide `remote-ssh-mcp-linux-amd64` and
`remote-ssh-mcp-linux-arm64` executables built and smoke-tested natively on
Ubuntu 26.04 runners, the same wheel and sdist as PyPI, plus
`SHA256SUMS.txt`. Download the matching binary and checksum file, verify it,
make it executable, and place it in a dedicated writable directory on `PATH`;
that directory holds the executable's private runtime state.

To run from a source checkout instead:

```bash
cd /path/to/remote-ssh-mcp-server
make runtime-venv
export PATH="$PWD:$PATH"
remote-ssh-mcp --help
```

`make runtime-venv` is a required, explicit installation step. It installs a
hash-pinned uv, syncs the runtime dependencies from `uv.lock` as hash-verified
binary packages together with this checkout into
`.venvs/<machine-user-key>/venv-runtime/`, and verifies the exact published
`ssh-wrapper` dependency. The completed runtime contains no pip. Make and the
launcher select that directory automatically from an application-specific hash
of `/etc/machine-id` and the local UID, so a checkout shared across machines,
for example on a network drive, keeps a separate environment per machine: run
`make runtime-venv` once on each machine.
The launcher never installs or updates packages and refuses a missing or stale
environment. Its state is bound to both `uv.lock` and the project `.version`,
so a dependency or product-version change requires an explicit
`make runtime-venv` refresh.

After setup, add `remote-ssh-mcp` to your MCP client. The server starts
without sessions; each approved `connect` call selects an OpenSSH alias or a
direct host/user pair with an optional port and returns that session's ID and
one-time key.

## Documentation

- [Getting started and client setup](doc/getting-started.md)
- [MCP tools and operations](doc/tools.md)
- [Security model](doc/security.md)
- [Architecture and design decisions](doc/architecture.md)
- [Development and live container testing](doc/development.md)
- [Contributing](doc/contributing.md)
- [Complete documentation index](doc/README.md)

The same documentation is published as a browsable
[GitHub Pages site](https://kogeler.github.io/remote-ssh-mcp-server/).

Ready-to-adapt client configurations are in [`doc/examples/`](doc/examples/).

## Tested End To End

The MCP surface is covered by unit and process-level integration tests and by
an automatic ephemeral-key Podman matrix with real OpenSSH, rsync, NOPASSWD
sudo, large transfers, transport loss, and selective cleanup. Separate
operator-controlled targets exercise hardware-backed OpenSSH identities.

Released under the [MIT License](LICENSE).
