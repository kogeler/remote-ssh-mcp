# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The MCP Registry entry of this project and the pinned publisher that sends it.

server-json --output FILE
    write server.json for .version: the PyPI package run by uvx over stdio.
    The registry proves PyPI ownership through the README's mcp-name line,
    which is the PyPI project description.
fetch --directory DIR
    download the pinned mcp-publisher release archive for this machine,
    verify its SHA-256, extract the binary, and print its path.
validate --server-json FILE --directory DIR
    have the registry validate the entry: three attempts, 20 seconds apart,
    because a registry slow or down for a moment is no verdict.
publish --server-json FILE --directory DIR [--login METHOD]
    publish the entry unless the registry lists its version already: six
    attempts a minute apart, because PyPI may take minutes to show a new
    version to the registry, with a fresh login each time.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import re
import subprocess  # nosec B404 - runs only the verified publisher binary.
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
NAME = "io.github.kogeler/remote-ssh-mcp-server"
SCHEMA = "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"
TITLE = "Remote SSH MCP"
REGISTRY = "https://registry.modelcontextprotocol.io"
MAX_DESCRIPTION = 100
# The official publisher, pinned to an exact release; each digest is the one
# that release lists in registry_<version>_checksums.txt.
PUBLISHER_VERSION = "1.8.26"
PUBLISHER_URL = (
    "https://github.com/modelcontextprotocol/registry/releases/download/"
    "v{version}/mcp-publisher_linux_{arch}.tar.gz"
)
PUBLISHER_SHA256 = {
    "amd64": "0236fbded8db89b856ac1497158895350e29343e57d6106647ee30cd570af2e6",
    "arm64": "7cbffa380b17607e9f1e29c5f4622b61cb012b201d51ae03714f20995165a730",
}
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
LOGIN_METHODS = ("github-oidc", "github")

Runner = Callable[[list[str]], int]


class RegistryError(RuntimeError):
    """The registry entry or its publisher cannot be prepared."""


def entry_url(version: str) -> str:
    """Return the registry API URL of one version of this server."""
    return (
        f"{REGISTRY}/v0/servers/{urllib.parse.quote(NAME, safe='')}"
        f"/versions/{urllib.parse.quote(version, safe='')}"
    )


def server_json(root: Path = ROOT) -> dict[str, Any]:
    """Build server.json from pyproject.toml, .version, and the README marker."""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    version = (root / ".version").read_text(encoding="utf-8").strip()
    if (
        re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version)
        is None
    ):
        raise RegistryError(".version is not a stable X.Y.Z version")
    readme = (root / project["readme"]).read_text(encoding="utf-8")
    marker = rf"(?m)^<!-- mcp-name: {re.escape(NAME)} -->$"
    if len(re.findall(marker, readme)) != 1:
        raise RegistryError(
            f"{project['readme']} must contain one line '<!-- mcp-name: {NAME} -->'"
        )
    description = project["description"]
    if not isinstance(description, str) or not 0 < len(description) <= MAX_DESCRIPTION:
        raise RegistryError(
            f"project.description must have 1..{MAX_DESCRIPTION} characters"
        )
    urls = project["urls"]
    return {
        "$schema": SCHEMA,
        "name": NAME,
        "title": TITLE,
        "description": description,
        "version": version,
        "websiteUrl": urls["Documentation"],
        "repository": {"url": urls["Repository"], "source": "github"},
        "packages": [
            {
                "registryType": "pypi",
                "registryBaseUrl": "https://pypi.org",
                "identifier": project["name"],
                "version": version,
                "runtimeHint": "uvx",
                "transport": {"type": "stdio"},
            }
        ],
    }


def machine() -> str:
    """Return this machine's architecture in release-asset naming."""
    current = platform.machine().lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64"}.get(
        current, current
    )


def _download(url: str) -> bytes:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise RegistryError("refusing a non-HTTPS download")
    try:
        with urllib.request.urlopen(url, timeout=120) as response:  # nosec B310
            data: bytes = response.read(MAX_ARCHIVE_BYTES + 1)
    except (urllib.error.URLError, OSError) as error:
        raise RegistryError(f"cannot download {url}: {error}") from None
    if len(data) > MAX_ARCHIVE_BYTES:
        raise RegistryError(f"{url} exceeds its size limit")
    return data


def fetch(
    directory: Path,
    arch: str | None = None,
    *,
    download: Callable[[str], bytes] = _download,
) -> Path:
    """Return the publisher extracted from a verified, pinned archive."""
    architecture = arch or machine()
    if platform.system() != "Linux" and arch is None:
        raise RegistryError("mcp-publisher is pinned for Linux only")
    if architecture not in PUBLISHER_SHA256:
        raise RegistryError(
            f"mcp-publisher is pinned for {', '.join(sorted(PUBLISHER_SHA256))}, "
            f"not {architecture}"
        )
    folder = directory / f"mcp-publisher-{PUBLISHER_VERSION}-{architecture}"
    archive = folder / "mcp-publisher.tar.gz"
    expected = PUBLISHER_SHA256[architecture]
    data = archive.read_bytes() if archive.is_file() else b""
    if hashlib.sha256(data).hexdigest() != expected:
        url = PUBLISHER_URL.format(version=PUBLISHER_VERSION, arch=architecture)
        data = download(url)
        digest = hashlib.sha256(data).hexdigest()
        if digest != expected:
            raise RegistryError(f"{url} does not match its pinned SHA-256 ({digest})")
        folder.mkdir(parents=True, exist_ok=True)
        partial = archive.with_suffix(".part")
        partial.write_bytes(data)
        partial.replace(archive)
    # The binary is extracted from the verified archive on every use.
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
        try:
            member = bundle.getmember("mcp-publisher")
        except KeyError:
            raise RegistryError("the publisher archive has no mcp-publisher") from None
        stream = bundle.extractfile(member) if member.isfile() else None
        if stream is None:
            raise RegistryError("mcp-publisher in the archive is not a regular file")
        binary = stream.read()
    target = folder / "mcp-publisher"
    partial = folder / "mcp-publisher.part"
    partial.write_bytes(binary)
    partial.chmod(0o755)
    partial.replace(target)
    return target


def annotate(level: str, message: str) -> None:
    """Emit an Actions annotation, or plain text elsewhere."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level}::{message}", flush=True)
    else:
        print(f"{level}: {message}", flush=True)


def run_publisher(argv: list[str]) -> int:
    """Run the publisher with a bounded duration."""
    try:
        return subprocess.run(argv, check=False, timeout=180).returncode  # nosec B603
    except subprocess.TimeoutExpired:
        return 124


def listed(version: str, opener: Callable[..., Any] = urllib.request.urlopen) -> bool:
    """Whether the registry already lists this exact version."""
    try:
        with opener(entry_url(version), timeout=30) as response:
            document = json.loads(response.read(1024 * 1024))
    except (urllib.error.URLError, OSError, ValueError):
        return False
    server = document.get("server") if isinstance(document, dict) else None
    return (
        isinstance(server, dict)
        and server.get("name") == NAME
        and server.get("version") == version
    )


def attempts(
    count: int,
    pause: float,
    step: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Run step up to count times, pause seconds apart, until it succeeds."""
    for attempt in range(1, count + 1):
        if step():
            return True
        if attempt < count:
            sleep(pause)
    return False


def validate(
    publisher: Path,
    entry: Path,
    *,
    run: Runner = run_publisher,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Validate server.json against the registry."""
    if attempts(
        3, 20, lambda: run([str(publisher), "validate", str(entry)]) == 0, sleep
    ):
        return 0
    annotate("error", "the MCP Registry did not validate server.json")
    return 1


def publish(
    publisher: Path,
    entry: Path,
    *,
    login: str = "github-oidc",
    run: Runner = run_publisher,
    sleep: Callable[[float], None] = time.sleep,
    is_listed: Callable[[str], bool] = listed,
) -> int:
    """Publish server.json once; an already listed version is left as it is."""
    if login not in LOGIN_METHODS:
        raise RegistryError(f"unsupported registry login {login!r}")
    version = json.loads(entry.read_text(encoding="utf-8"))["version"]

    def step() -> bool:
        if is_listed(version):
            annotate("notice", f"{NAME} {version} is in the MCP Registry")
            return True
        if (
            run([str(publisher), "login", login]) == 0
            and run([str(publisher), "publish", str(entry)]) == 0
        ):
            annotate("notice", f"published {NAME} {version} to the MCP Registry")
            return True
        return False

    if attempts(6, 60, step, sleep):
        return 0
    annotate("error", "the MCP Registry did not take the entry; re-run this job")
    return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("server-json")
    server.add_argument("--output", type=Path, required=True)
    fetcher = commands.add_parser("fetch")
    fetcher.add_argument("--directory", type=Path, required=True)
    for name in ("validate", "publish"):
        command = commands.add_parser(name)
        command.add_argument("--server-json", type=Path, required=True)
        command.add_argument("--directory", type=Path, required=True)
        if name == "publish":
            command.add_argument(
                "--login", choices=LOGIN_METHODS, default="github-oidc"
            )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one registry command."""
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "server-json":
            document = server_json()
            arguments.output.parent.mkdir(parents=True, exist_ok=True)
            arguments.output.write_text(
                json.dumps(document, indent=2) + "\n", encoding="utf-8"
            )
            print(f"{NAME} {document['version']}")
            return 0
        publisher = fetch(arguments.directory)
        if arguments.command == "fetch":
            print(publisher)
            return 0
        if arguments.command == "validate":
            return validate(publisher, arguments.server_json)
        return publish(publisher, arguments.server_json, login=arguments.login)
    except (RegistryError, OSError, KeyError, ValueError) as error:
        print(f"registry error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
