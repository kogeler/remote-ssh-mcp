# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Verify the built wheel and sdist and run the installed console script.

The wheel is installed without the source tree into a fresh environment whose
dependencies come from ``uv sync --locked``. Its console script then completes
an MCP stdio initialize handshake from a hostile working directory with its
private per-user state root, while ``python -m remote_ssh_mcp`` in the same
environment still refuses to run without a checkout.
"""

from __future__ import annotations

import argparse
import email.parser
import json
import os
import re
import selectors
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "remote-ssh-mcp"
MODULE = "remote_ssh_mcp"
MCP_NAME = "io.github.kogeler/remote-ssh-mcp-server"
CONSOLE_ENTRY = "remote-ssh-mcp = remote_ssh_mcp.cli:installed_main"
PROTOCOL_VERSION = "2025-06-18"
FORBIDDEN_SDIST_PARTS = {".git", ".github", ".venvs", ".artifacts", "dist", "build"}
TIMEOUT = 60.0


class PackageSmokeError(RuntimeError):
    """A built distribution differs from the published package contract."""


def _project(root: Path) -> tuple[str, dict[str, Any]]:
    version = (root / ".version").read_text(encoding="utf-8").strip()
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    return version, project["project"]


def _specifiers(text: str) -> frozenset[str]:
    return frozenset(part.replace(" ", "") for part in text.split(",") if part.strip())


def requirement(text: str) -> tuple[str, frozenset[str]]:
    """Return a requirement's normalized name and unordered specifier set."""
    match = re.fullmatch(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*([^;\[]*)", text)
    if match is None:
        raise PackageSmokeError(f"unsupported requirement {text!r}")
    name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
    return name, _specifiers(match.group(2))


def distributions(directory: Path, version: str) -> tuple[Path, Path]:
    """Return exactly the expected wheel and sdist."""
    wheel = directory / f"{MODULE}-{version}-py3-none-any.whl"
    sdist = directory / f"{MODULE}-{version}.tar.gz"
    actual = sorted(path.name for path in directory.iterdir())
    if actual != sorted((wheel.name, sdist.name)):
        raise PackageSmokeError(f"distribution inventory is {actual}")
    return wheel, sdist


def _record(wheel: Path) -> dict[str, str]:
    with zipfile.ZipFile(wheel) as archive:
        records = [
            name for name in archive.namelist() if name.endswith(".dist-info/RECORD")
        ]
        if len(records) != 1:
            raise PackageSmokeError(f"{wheel.name} has no single RECORD")
        lines = archive.read(records[0]).decode("utf-8").splitlines()
    entries: dict[str, str] = {}
    for line in lines:
        name, digest, _size = line.rsplit(",", 2)
        if not name.endswith(".dist-info/RECORD"):
            entries[name] = digest
    return entries


def verify_wheel(wheel: Path, version: str, project: dict[str, Any]) -> None:
    """Bind wheel metadata, entry point, and contents to pyproject.toml."""
    dist_info = f"{MODULE}-{version}.dist-info"
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        metadata = email.parser.Parser().parsestr(
            archive.read(f"{dist_info}/METADATA").decode("utf-8")
        )
        entry_points = archive.read(f"{dist_info}/entry_points.txt").decode("utf-8")
    for name in names:
        top = name.split("/", 1)[0]
        if top not in {MODULE, dist_info}:
            raise PackageSmokeError(f"wheel contains unexpected path {name}")
    if f"{MODULE}/__main__.py" not in names or f"{MODULE}/cli.py" not in names:
        raise PackageSmokeError("wheel lacks the package entry modules")
    if metadata["Name"] != PROJECT or metadata["Version"] != version:
        raise PackageSmokeError("wheel name or version differs from the project")
    if _specifiers(metadata["Requires-Python"]) != _specifiers(
        project["requires-python"]
    ):
        raise PackageSmokeError("wheel Requires-Python differs from pyproject.toml")
    requires = sorted(map(requirement, metadata.get_all("Requires-Dist") or []))
    if requires != sorted(map(requirement, project["dependencies"])):
        raise PackageSmokeError("wheel Requires-Dist differs from pyproject.toml")
    description = metadata.get_payload()
    if not isinstance(description, str) or (
        f"<!-- mcp-name: {MCP_NAME} -->" not in description.splitlines()
    ):
        raise PackageSmokeError(
            "wheel description lacks the MCP Registry mcp-name line"
        )
    if CONSOLE_ENTRY not in entry_points.splitlines():
        raise PackageSmokeError("wheel console script is not the installed entry point")
    _record(wheel)


def verify_sdist(sdist: Path, version: str) -> Path:
    """Require one top-level project directory without local state."""
    prefix = f"{MODULE}-{version}"
    with tarfile.open(sdist, "r:gz") as archive:
        names = archive.getnames()
        for member in archive.getmembers():
            if not (member.isfile() or member.isdir()):
                raise PackageSmokeError(f"sdist has a special member {member.name}")
    for name in names:
        parts = name.split("/")
        if (
            parts[0] != prefix
            or ".." in parts
            or FORBIDDEN_SDIST_PARTS & set(parts[1:])
        ):
            raise PackageSmokeError(f"sdist contains unexpected path {name}")
    for required in ("PKG-INFO", "pyproject.toml", "README.md", "LICENSE"):
        if f"{prefix}/{required}" not in names:
            raise PackageSmokeError(f"sdist lacks {required}")
    if f"{prefix}/{MODULE}/__init__.py" not in names:
        raise PackageSmokeError("sdist lacks the package")
    return Path(prefix)


def _run(
    command: list[str],
    *,
    cwd: Path,
    environment: dict[str, str] | None = None,
    expected: int = 0,
    timeout: float = 600.0,
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if completed.returncode != expected:
        detail = completed.stderr.strip() or completed.stdout.strip() or "no output"
        raise PackageSmokeError(
            f"{Path(command[0]).name} {' '.join(command[1:3])} returned "
            f"{completed.returncode}, expected {expected}: {detail[-2000:]}"
        )
    return completed


def rebuild_from_sdist(
    sdist: Path, wheel: Path, build_python: Path, work: Path
) -> None:
    """A wheel built from the sdist alone must hold exactly the same files."""
    source = work / "sdist"
    output = work / "rebuilt"
    source.mkdir()
    with tarfile.open(sdist, "r:gz") as archive:
        archive.extractall(source, filter="data")
    (project,) = tuple(source.iterdir())
    _run(
        [
            str(build_python),
            "-m",
            "build",
            "--no-isolation",
            "--wheel",
            "--outdir",
            str(output),
            str(project),
        ],
        cwd=work,
    )
    (rebuilt,) = tuple(output.glob("*.whl"))
    if _record(rebuilt) != _record(wheel):
        raise PackageSmokeError("the wheel built from the sdist has different files")


def fresh_environment(
    uv: Path, python: str, wheel: Path, root: Path, work: Path
) -> Path:
    """Sync the locked runtime graph into a new venv and add only the wheel."""
    venv = work / "venv"
    environment = os.environ.copy()
    environment["UV_PROJECT_ENVIRONMENT"] = str(venv)
    _run(
        [
            str(uv),
            "sync",
            "--quiet",
            "--locked",
            "--no-build",
            "--no-install-project",
            "--no-default-groups",
            "--python",
            python,
        ],
        cwd=root,
        environment=environment,
    )
    interpreter = venv / "bin" / "python"
    _run(
        [
            str(uv),
            "pip",
            "install",
            "--quiet",
            "--offline",
            "--no-deps",
            "--python",
            str(interpreter),
            str(wheel),
        ],
        cwd=work,
    )
    _run([str(uv), "pip", "check", "--quiet", "--python", str(interpreter)], cwd=work)
    return venv


def _child_environment(home: Path, state: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_STATE_HOME": str(state),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _read_message(process: subprocess.Popen[bytes], deadline: float) -> dict[str, Any]:
    assert process.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    line = b""
    try:
        while not line.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise PackageSmokeError("the MCP server did not answer in time")
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                raise PackageSmokeError("the MCP server closed stdout early")
            line += chunk
    finally:
        selector.close()
    if line.count(b"\n") != 1:
        raise PackageSmokeError("the MCP server sent more than one message")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise PackageSmokeError("the MCP server sent a non-object message")
    return message


def _send(process: subprocess.Popen[bytes], message: dict[str, Any]) -> None:
    assert process.stdin is not None
    process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
    process.stdin.flush()


def handshake(
    executable: Path, version: str, cwd: Path, environment: dict[str, str]
) -> None:
    """Initialize over stdio, list tools, then close stdin for a clean exit."""
    deadline = time.monotonic() + TIMEOUT
    process = subprocess.Popen(
        [str(executable), "--log-level", "WARNING"],
        cwd=cwd,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        _send(
            process,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "package-smoke", "version": version},
                },
            },
        )
        initialized = _read_message(process, deadline)
        result = initialized.get("result")
        server = result.get("serverInfo") if isinstance(result, dict) else None
        if (
            initialized.get("id") != 1
            or not isinstance(server, dict)
            or server.get("name") != PROJECT
            or server.get("version") != version
        ):
            raise PackageSmokeError(f"unexpected initialize result: {initialized}")
        _send(process, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        listed = _read_message(process, deadline)
        tools = (
            listed.get("result", {}).get("tools")
            if isinstance(listed.get("result"), dict)
            else None
        )
        names = {tool.get("name") for tool in tools or [] if isinstance(tool, dict)}
        if (
            listed.get("id") != 2
            or "connect" not in names
            or "session_list" not in names
        ):
            raise PackageSmokeError(f"unexpected tool list: {sorted(map(str, names))}")
        assert process.stdin is not None
        process.stdin.close()
        returncode = process.wait(timeout=max(deadline - time.monotonic(), 1.0))
        remaining = process.stdout.read() if process.stdout is not None else b""
        errors = process.stderr.read() if process.stderr is not None else b""
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()
    if returncode != 0 or remaining.strip() or b"Traceback" in errors:
        raise PackageSmokeError(
            f"server exited {returncode} after EOF: {errors.decode(errors='replace')[-2000:]}"
        )


def _private_directory(path: Path) -> bool:
    metadata = path.lstat()
    return stat.S_ISDIR(metadata.st_mode) and stat.S_IMODE(metadata.st_mode) == 0o700


def smoke(
    directory: Path, *, root: Path, uv: Path, python: str, build_python: Path
) -> None:
    """Run every package check."""
    version, project = _project(root)
    wheel, sdist = distributions(directory, version)
    verify_wheel(wheel, version, project)
    verify_sdist(sdist, version)
    with tempfile.TemporaryDirectory(prefix="remote-ssh-mcp-package-smoke-") as raw:
        work = Path(raw)
        rebuild_from_sdist(sdist, wheel, build_python, work)
        venv = fresh_environment(uv, python, wheel, root, work)
        executable = venv / "bin" / PROJECT
        hostile = work / "hostile"
        home = work / "home"
        hostile.mkdir()
        home.mkdir()
        (hostile / f"{MODULE}.py").write_text(
            "raise RuntimeError('hostile module imported')\n", encoding="utf-8"
        )

        environment = _child_environment(home, work / "state")
        reported = _run(
            [str(executable), "--version"], cwd=hostile, environment=environment
        )
        if reported.stdout.strip() != f"{PROJECT} {version}":
            raise PackageSmokeError("the console script reports the wrong version")
        invalid = _run(
            [str(executable), "--connect-timeout", "0"],
            cwd=hostile,
            environment=environment,
            expected=2,
        )
        if "connect timeout must be between" not in invalid.stderr:
            raise PackageSmokeError("the console script validates options differently")
        if (work / "state").exists():
            raise PackageSmokeError("invalid options created the state root")

        handshake(executable, version, hostile, environment)
        state_root = work / "state" / PROJECT
        for path in (work / "state", state_root, state_root / ".remote-ssh-mcp"):
            if not _private_directory(path):
                raise PackageSmokeError(f"{path.relative_to(work)} is not private")
        if any(path.name != f"{MODULE}.py" for path in hostile.iterdir()):
            raise PackageSmokeError(
                "the console script wrote into its working directory"
            )

        # The module entry is the checkout mode: outside a checkout it must fail
        # closed instead of falling back to the installed state root.
        checkout_state = work / "checkout-state"
        refused = _run(
            [str(venv / "bin" / "python"), "-I", "-m", MODULE],
            cwd=hostile,
            environment=_child_environment(home, checkout_state),
            expected=2,
        )
        if "virtual environment" not in refused.stderr or checkout_state.exists():
            raise PackageSmokeError("checkout mode did not refuse an installed package")


def main() -> int:
    """Smoke one distribution directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--uv", type=Path, required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--build-python", type=Path, required=True)
    parser.add_argument("--root", type=Path, default=ROOT)
    arguments = parser.parse_args()
    try:
        smoke(
            arguments.directory.resolve(),
            root=arguments.root.resolve(),
            uv=arguments.uv.resolve(),
            python=arguments.python,
            build_python=arguments.build_python.absolute(),
        )
    except (
        OSError,
        PackageSmokeError,
        subprocess.SubprocessError,
        tarfile.TarError,
        zipfile.BadZipFile,
        KeyError,
        ValueError,
    ) as error:
        print(f"package smoke failed: {error}", file=sys.stderr)
        return 1
    print(f"Package smoke passed: {PROJECT} {_project(arguments.root.resolve())[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
