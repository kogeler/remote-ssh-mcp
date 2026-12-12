# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""The MCP Registry entry and its pinned publisher, without the network."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import tomllib
import urllib.error
from pathlib import Path
from typing import Any, Self

import pytest

from tests.workflow_scripts import ROOT, load_script

registry = load_script("mcp_registry")


def test_server_json_points_to_the_pypi_package_over_stdio() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = (ROOT / ".version").read_text(encoding="utf-8").strip()

    document = registry.server_json(ROOT)

    assert document["$schema"] == registry.SCHEMA
    assert document["name"] == "io.github.kogeler/remote-ssh-mcp-server"
    assert document["version"] == version
    assert len(document["description"]) <= registry.MAX_DESCRIPTION
    assert document["repository"] == {
        "url": "https://github.com/kogeler/remote-ssh-mcp-server",
        "source": "github",
    }
    assert document["packages"] == [
        {
            "registryType": "pypi",
            "registryBaseUrl": "https://pypi.org",
            "identifier": project["project"]["name"],
            "version": version,
            "runtimeHint": "uvx",
            "transport": {"type": "stdio"},
        }
    ]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"<!-- mcp-name: {document['name']} -->" in readme.splitlines()


def _project_copy(tmp_path: Path) -> Path:
    for name in ("pyproject.toml", "README.md", ".version"):
        shutil.copy(ROOT / name, tmp_path / name)
    return tmp_path


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda root: (root / "README.md").write_text("# No marker\n"), "mcp-name"),
        (lambda root: (root / ".version").write_text("v1\n"), "stable"),
        (
            lambda root: (root / "pyproject.toml").write_text(
                (root / "pyproject.toml")
                .read_text()
                .replace('description = "', 'description = "' + "x" * 100)
            ),
            "description",
        ),
    ],
)
def test_server_json_refuses_an_unverifiable_entry(
    tmp_path: Path, change: Any, message: str
) -> None:
    root = _project_copy(tmp_path)
    change(root)

    with pytest.raises(registry.RegistryError, match=message):
        registry.server_json(root)


def test_publisher_pins_are_exact() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", registry.PUBLISHER_VERSION)
    assert set(registry.PUBLISHER_SHA256) == {"amd64", "arm64"}
    assert all(
        re.fullmatch(r"[0-9a-f]{64}", digest)
        for digest in registry.PUBLISHER_SHA256.values()
    )
    assert registry.PUBLISHER_URL.startswith(
        "https://github.com/modelcontextprotocol/registry/releases/download/"
    )


def _archive(member: str = "mcp-publisher", data: bytes = b"#!/bin/sh\n") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_fetch_verifies_the_pinned_archive_and_reuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = _archive()
    monkeypatch.setitem(
        registry.PUBLISHER_SHA256, "amd64", hashlib.sha256(archive).hexdigest()
    )
    downloads: list[str] = []

    def download(url: str) -> bytes:
        downloads.append(url)
        return archive

    publisher = registry.fetch(tmp_path, "amd64", download=download)

    assert publisher.read_bytes() == b"#!/bin/sh\n"
    assert publisher.stat().st_mode & 0o777 == 0o755
    assert downloads == [
        registry.PUBLISHER_URL.format(version=registry.PUBLISHER_VERSION, arch="amd64")
    ]
    publisher.write_bytes(b"tampered")
    assert registry.fetch(tmp_path, "amd64", download=download).read_bytes() == (
        b"#!/bin/sh\n"
    )
    assert len(downloads) == 1

    with pytest.raises(registry.RegistryError, match="not mips"):
        registry.fetch(tmp_path, "mips", download=download)
    monkeypatch.setitem(registry.PUBLISHER_SHA256, "amd64", "0" * 64)
    with pytest.raises(registry.RegistryError, match="pinned SHA-256"):
        registry.fetch(tmp_path / "other", "amd64", download=download)
    other = _archive(member="something-else")
    monkeypatch.setitem(
        registry.PUBLISHER_SHA256, "amd64", hashlib.sha256(other).hexdigest()
    )
    with pytest.raises(registry.RegistryError, match="has no mcp-publisher"):
        registry.fetch(tmp_path / "third", "amd64", download=lambda _url: other)


class Run:
    """Stands in for the publisher: exit codes in order."""

    def __init__(self, *codes: int) -> None:
        self.codes = list(codes)
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> int:
        self.calls.append(argv[1:2])
        return self.codes.pop(0)


def test_validate_retries_a_registry_that_does_not_answer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slept: list[float] = []
    entry = tmp_path / "server.json"

    assert registry.validate(Path("/p"), entry, run=Run(1, 0), sleep=slept.append) == 0
    assert slept == [20]
    assert (
        registry.validate(Path("/p"), entry, run=Run(1, 1, 1), sleep=slept.append) == 1
    )
    assert "did not validate server.json" in capsys.readouterr().out


def test_publish_is_idempotent_and_logs_in_freshly_on_every_attempt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = tmp_path / "server.json"
    entry.write_text(json.dumps({"version": "1.2.3"}), encoding="utf-8")

    listed = Run()
    assert (
        registry.publish(Path("/p"), entry, run=listed, is_listed=lambda _v: True) == 0
    )
    assert listed.calls == []
    assert "1.2.3 is in the MCP Registry" in capsys.readouterr().out

    run, slept = Run(1, 0, 1, 0, 0), []
    assert (
        registry.publish(
            Path("/p"), entry, run=run, sleep=slept.append, is_listed=lambda _v: False
        )
        == 0
    )
    assert run.calls == [["login"], ["login"], ["publish"], ["login"], ["publish"]]
    assert slept == [60, 60]
    assert (
        registry.publish(
            Path("/p"),
            entry,
            run=Run(*[1] * 6),
            sleep=slept.append,
            is_listed=lambda _v: False,
        )
        == 1
    )
    with pytest.raises(registry.RegistryError, match="unsupported registry login"):
        registry.publish(Path("/p"), entry, login="token")


def test_listed_requires_this_exact_server_version() -> None:
    class Answer(io.BytesIO):
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_arguments: object) -> None:
            self.close()

    def answering(document: object) -> Any:
        return lambda url, timeout: Answer(json.dumps(document).encode())

    exact = {"server": {"name": registry.NAME, "version": "1.2.3"}}
    assert registry.listed("1.2.3", answering(exact)) is True
    assert registry.listed("1.2.4", answering(exact)) is False

    def missing(url: str, timeout: float) -> Any:
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    assert registry.listed("1.2.3", missing) is False
    assert registry.entry_url("1.2.3") == (
        "https://registry.modelcontextprotocol.io/v0/servers/"
        "io.github.kogeler%2Fremote-ssh-mcp-server/versions/1.2.3"
    )


def test_run_publisher_bounds_its_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    def expire(*_arguments: object, **_options: object) -> Any:
        raise subprocess.TimeoutExpired("mcp-publisher", 180)

    monkeypatch.setattr(registry.subprocess, "run", expire)
    assert registry.run_publisher(["mcp-publisher", "validate"]) == 124


def test_command_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "mcp" / "server.json"
    assert registry.main(["server-json", "--output", str(output)]) == 0
    assert json.loads(output.read_text())["name"] == registry.NAME

    monkeypatch.setattr(
        registry,
        "fetch",
        lambda directory: (_ for _ in ()).throw(registry.RegistryError("offline")),
    )
    assert registry.main(["fetch", "--directory", str(tmp_path)]) == 1
    monkeypatch.setattr(registry, "fetch", lambda directory: Path("/p"))
    monkeypatch.setattr(registry, "validate", lambda publisher, entry: 0)
    monkeypatch.setattr(registry, "publish", lambda publisher, entry, login: 7)
    arguments = ["--server-json", str(output), "--directory", str(tmp_path)]
    assert registry.main(["validate", *arguments]) == 0
    assert registry.main(["publish", *arguments, "--login", "github-oidc"]) == 7
    assert registry.main(["fetch", "--directory", str(tmp_path)]) == 0
