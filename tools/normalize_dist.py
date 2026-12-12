# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Rewrite a built wheel and sdist with fixed timestamps, owners, and modes.

The same source then yields byte-identical Python distributions in every CI
run, so an interrupted GitHub release draft can be recovered only with exactly
the bytes it already holds.
"""

from __future__ import annotations

import argparse
import gzip
import io
import sys
import tarfile
import time
import zipfile
from pathlib import Path

ZIP_EPOCH = 315_532_800


class NormalizationError(ValueError):
    """A distribution contains an entry that cannot be normalized."""


def _mode(executable: bool) -> int:
    return 0o755 if executable else 0o644


def normalize_wheel(path: Path, epoch: int) -> None:
    """Fix every wheel entry's timestamp and permissions, keeping order and bytes."""
    date_time = time.gmtime(max(epoch, ZIP_EPOCH))[:6]
    with zipfile.ZipFile(path) as source:
        entries = [(info, source.read(info)) for info in source.infolist()]
    temporary = path.with_name(f".{path.name}.normalizing")
    with zipfile.ZipFile(temporary, "w") as target:
        for info, data in entries:
            if info.is_dir():
                raise NormalizationError(f"unexpected wheel directory {info.filename}")
            normalized = zipfile.ZipInfo(info.filename, date_time)
            normalized.compress_type = zipfile.ZIP_DEFLATED
            normalized.create_system = 3
            executable = bool((info.external_attr >> 16) & 0o111)
            normalized.external_attr = (0o100000 | _mode(executable)) << 16
            target.writestr(normalized, data, compresslevel=9)
    temporary.replace(path)


def normalize_sdist(path: Path, epoch: int) -> None:
    """Sort sdist members and fix their metadata and the gzip header."""
    members: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with tarfile.open(path, "r:gz") as source:
        for member in source.getmembers():
            if member.isdir():
                members.append((member, None))
                continue
            stream = source.extractfile(member) if member.isfile() else None
            if stream is None:
                raise NormalizationError(f"unexpected sdist member {member.name}")
            members.append((member, stream.read()))
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w", format=tarfile.PAX_FORMAT) as target:
        for member, data in sorted(members, key=lambda item: item[0].name):
            info = tarfile.TarInfo(member.name)
            info.mtime = epoch
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                target.addfile(info)
            else:
                info.size = len(data)
                info.mode = _mode(bool(member.mode & 0o111))
                target.addfile(info, io.BytesIO(data))
    temporary = path.with_name(f".{path.name}.normalizing")
    with (
        temporary.open("wb") as output,
        gzip.GzipFile(
            filename="", mode="wb", fileobj=output, mtime=0, compresslevel=9
        ) as compressed,
    ):
        compressed.write(archive.getvalue())
    temporary.replace(path)


def normalize(directory: Path, epoch: int) -> list[Path]:
    """Normalize the single wheel and sdist of a distribution directory."""
    wheels = sorted(directory.glob("*.whl"))
    sdists = sorted(directory.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise NormalizationError("expected exactly one wheel and one sdist")
    normalize_wheel(wheels[0], epoch)
    normalize_sdist(sdists[0], epoch)
    return [wheels[0], sdists[0]]


def main() -> int:
    """Normalize one distribution directory in place."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--epoch", type=int, required=True)
    arguments = parser.parse_args()
    try:
        for path in normalize(arguments.directory, arguments.epoch):
            print(f"normalized {path.name}")
    except (NormalizationError, OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"normalization failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
