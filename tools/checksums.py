# Copyright (c) 2026 kogeler
# SPDX-License-Identifier: MIT

"""Write and verify the exact SHA-256 inventory of a GitHub release."""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHA256 = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
CHECKSUM_FILE = "SHA256SUMS.txt"


class ChecksumError(ValueError):
    """A checksum inventory is missing, malformed, or unexpected."""


def standalone_names() -> set[str]:
    """Return the native executables of a release."""
    return {"remote-ssh-mcp-linux-amd64", "remote-ssh-mcp-linux-arm64"}


def distribution_names(version: str) -> set[str]:
    """Return the wheel and source archive that PyPI receives from a release."""
    if VERSION.fullmatch(version) is None:
        raise ChecksumError(f"release version is not stable X.Y.Z: {version!r}")
    return {
        f"remote_ssh_mcp-{version}-py3-none-any.whl",
        f"remote_ssh_mcp-{version}.tar.gz",
    }


def expected_names(version: str) -> set[str]:
    """Return the complete GitHub Release artifact inventory except checksums."""
    return standalone_names() | distribution_names(version)


def current_version(root: Path = ROOT) -> str:
    """Read the release version from the project root."""
    return (root / ".version").read_text(encoding="utf-8").strip()


def render(digests: dict[str, str]) -> str:
    """Render the canonical checksum file for named SHA-256 digests."""
    return "".join(f"{digests[name]}  {name}\n" for name in sorted(digests))


def parse(text: str) -> dict[str, str]:
    """Parse a canonical checksum file into name to digest."""
    parsed: dict[str, str] = {}
    for line in text.splitlines():
        digest, separator, name = line.partition("  ")
        if not separator or SHA256.fullmatch(digest) is None or not name:
            raise ChecksumError(f"malformed checksum line: {line!r}")
        if name in parsed:
            raise ChecksumError(f"duplicate checksum entry: {name}")
        parsed[name] = digest
    return parsed


def write(directory: Path, version: str) -> Path:
    """Write checksums for exactly the expected release artifacts."""
    names = expected_names(version)
    actual = {
        path.name
        for path in directory.iterdir()
        if path.is_file() and path.name != "SHA256SUMS.txt"
    }
    if actual != names:
        raise ChecksumError(f"release inventory {sorted(actual)} != {sorted(names)}")
    output = directory / CHECKSUM_FILE
    output.write_text(
        render(
            {
                name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
                for name in names
            }
        ),
        encoding="ascii",
    )
    output.chmod(0o644)
    return output


def verify(directory: Path, version: str) -> None:
    """Verify the checksum file and complete local release inventory."""
    path = directory / CHECKSUM_FILE
    expected = expected_names(version)
    actual = {
        candidate.name for candidate in directory.iterdir() if candidate.is_file()
    }
    if actual != expected | {path.name}:
        raise ChecksumError(
            f"release inventory {sorted(actual)} != {sorted(expected | {path.name})}"
        )
    parsed = parse(path.read_text(encoding="ascii"))
    if set(parsed) != expected:
        raise ChecksumError("checksum entries differ from the release inventory")
    for name, digest in parsed.items():
        if hashlib.sha256((directory / name).read_bytes()).hexdigest() != digest:
            raise ChecksumError(f"checksum mismatch for {name}")


def main() -> int:
    """Generate and verify the complete release inventory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--version")
    arguments = parser.parse_args()
    try:
        version = arguments.version or current_version()
        output = write(arguments.directory.resolve(), version)
        verify(arguments.directory.resolve(), version)
    except (ChecksumError, OSError) as error:
        print(f"checksum error: {error}", file=sys.stderr)
        return 1
    print(output.read_text(encoding="ascii"), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
