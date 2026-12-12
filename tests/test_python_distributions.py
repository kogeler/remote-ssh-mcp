# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Reproducible wheel and sdist normalization and package-smoke checks."""

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _tool(name: str) -> ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


normalize_dist = _tool("normalize_dist")
smoke_package = _tool("smoke_package")


def _build(
    directory: Path, stamp: tuple[int, int, int, int, int, int], uid: int
) -> None:
    directory.mkdir()
    with zipfile.ZipFile(directory / "demo-1.0.0-py3-none-any.whl", "w") as wheel:
        for name, mode in (("demo/__init__.py", 0o664), ("demo/run", 0o775)):
            info = zipfile.ZipInfo(name, stamp)
            info.external_attr = (0o100000 | mode) << 16
            wheel.writestr(info, b"data " + name.encode())
    with tarfile.open(directory / "demo-1.0.0.tar.gz", "w:gz") as sdist:
        for name in ("demo-1.0.0/z.txt", "demo-1.0.0/a.txt"):
            info = tarfile.TarInfo(name)
            info.size = 4
            info.mtime = 1_700_000_000 + uid
            info.uid = uid
            info.uname = f"user{uid}"
            info.mode = 0o664
            sdist.addfile(info, io.BytesIO(b"text"))
        folder = tarfile.TarInfo("demo-1.0.0")
        folder.type = tarfile.DIRTYPE
        folder.mode = 0o775
        sdist.addfile(folder)


def test_normalization_yields_identical_bytes_from_different_builds(
    tmp_path: Path,
) -> None:
    _build(tmp_path / "first", (2026, 1, 2, 3, 4, 6), 1000)
    _build(tmp_path / "second", (2025, 5, 6, 7, 8, 10), 2000)

    first = normalize_dist.normalize(tmp_path / "first", 315_532_800)
    second = normalize_dist.normalize(tmp_path / "second", 315_532_800)

    assert [path.read_bytes() for path in first] == [
        path.read_bytes() for path in second
    ]
    with zipfile.ZipFile(first[0]) as wheel:
        modes = {
            info.filename: (info.external_attr >> 16) & 0o777
            for info in wheel.infolist()
        }
        assert {info.date_time for info in wheel.infolist()} == {(1980, 1, 1, 0, 0, 0)}
    assert modes == {"demo/__init__.py": 0o644, "demo/run": 0o755}
    with tarfile.open(first[1]) as sdist:
        members = sdist.getmembers()
    assert [member.name for member in members] == [
        "demo-1.0.0",
        "demo-1.0.0/a.txt",
        "demo-1.0.0/z.txt",
    ]
    assert {(member.uid, member.uname, member.mtime) for member in members} == {
        (0, "", 315_532_800)
    }
    assert [member.mode for member in members] == [0o755, 0o644, 0o644]


def test_normalization_refuses_an_ambiguous_directory(tmp_path: Path) -> None:
    with pytest.raises(normalize_dist.NormalizationError, match="exactly one"):
        normalize_dist.normalize(tmp_path, 315_532_800)


def test_package_smoke_compares_metadata_as_specifier_sets() -> None:
    assert smoke_package.requirement("mcp<3,>=2.3") == smoke_package.requirement(
        "mcp >=2.3, <3"
    )
    assert smoke_package.requirement("Pydantic>=2") != smoke_package.requirement(
        "pydantic>=2,<3"
    )
