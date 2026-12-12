from __future__ import annotations

import os
from pathlib import Path

import pytest

from remote_ssh_mcp.errors import RemoteMCPError
from remote_ssh_mcp.local_paths import INTERNAL_DIRECTORY, LocalPathPolicy


@pytest.fixture
def policy(tmp_path: Path) -> LocalPathPolicy:
    root = tmp_path / "root"
    root.mkdir()
    result = LocalPathPolicy(root)
    result.initialize()
    return result


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """Return a directory that is not below the server's local root."""
    directory = tmp_path / "outside"
    directory.mkdir()
    return directory


def test_internal_directories_are_private(policy: LocalPathPolicy) -> None:
    assert policy.internal_root.name == INTERNAL_DIRECTORY
    assert policy.internal_root.stat().st_mode & 0o777 == 0o700
    assert (policy.internal_root / "spool").stat().st_mode & 0o777 == 0o700


def test_internal_directories_remain_private_below_shared_root(tmp_path: Path) -> None:
    tmp_path.chmod(0o777)

    policy = LocalPathPolicy(tmp_path)
    policy.initialize()

    assert tmp_path.stat().st_mode & 0o777 == 0o777
    assert policy.internal_root.stat().st_mode & 0o777 == 0o700


def test_internal_directory_cannot_be_a_symlink(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-internal-outside"
    outside.mkdir()
    (tmp_path / INTERNAL_DIRECTORY).symlink_to(outside, target_is_directory=True)

    with pytest.raises(RemoteMCPError, match="real directory"):
        LocalPathPolicy(tmp_path).initialize()


def test_existing_file_anywhere_resolves(
    policy: LocalPathPolicy, outside: Path
) -> None:
    inside = policy.repository / "nested" / "file.txt"
    inside.parent.mkdir()
    inside.write_text("data", encoding="utf-8")
    elsewhere = outside / "file.txt"
    elsewhere.write_text("data", encoding="utf-8")

    assert policy.resolve_existing(str(inside), require_file=True) == inside
    assert policy.resolve_existing(str(elsewhere), require_file=True) == elsewhere
    assert (
        policy.resolve_existing(f"{outside}//./file.txt", require_file=True)
        == elsewhere
    )


def test_existing_source_follows_symlinks_outside_the_root(
    policy: LocalPathPolicy, outside: Path
) -> None:
    target = outside / "target.bin"
    target.write_bytes(b"data")
    link = policy.repository / "link.bin"
    link.symlink_to(target)

    assert policy.resolve_existing(str(link), require_file=True) == target


@pytest.mark.parametrize(
    "value",
    ["", ".", "relative/file", "./file", "~/file", "../outside", "a\x00b"],
)
def test_relative_empty_and_nul_paths_are_rejected(
    policy: LocalPathPolicy, value: str
) -> None:
    for resolve in (policy.resolve_existing, policy.resolve_destination):
        with pytest.raises(RemoteMCPError) as raised:
            resolve(value)
        assert raised.value.code == "invalid_local_path"


def test_parent_components_are_rejected_even_when_absolute(
    policy: LocalPathPolicy, outside: Path
) -> None:
    (outside / "file").write_text("data", encoding="utf-8")
    value = f"{policy.repository}/../outside/file"

    for resolve in (policy.resolve_existing, policy.resolve_destination):
        with pytest.raises(RemoteMCPError, match=r"'\.\.'") as raised:
            resolve(value)
        assert raised.value.code == "invalid_local_path"


def test_missing_source_and_directory_source_are_rejected(
    policy: LocalPathPolicy, outside: Path
) -> None:
    with pytest.raises(RemoteMCPError, match="does not exist") as missing:
        policy.resolve_existing(str(outside / "missing"), require_file=True)
    assert missing.value.code == "invalid_local_path"

    with pytest.raises(RemoteMCPError, match="regular file") as directory:
        policy.resolve_existing(str(outside), require_file=True)
    assert directory.value.code == "invalid_local_path"


def test_internal_directory_is_not_readable(policy: LocalPathPolicy) -> None:
    spool = policy.new_spool_path("stdout")
    spool.write_bytes(b"private")

    for value in (str(policy.internal_root), str(spool)):
        with pytest.raises(RemoteMCPError, match="protected") as raised:
            policy.resolve_existing(value)
        assert raised.value.code == "invalid_local_path"


def test_internal_directory_is_not_readable_through_symlinks(
    policy: LocalPathPolicy, outside: Path
) -> None:
    spool = policy.new_spool_path("stderr")
    spool.write_bytes(b"private")
    (outside / "file-link").symlink_to(spool)
    (outside / "directory-link").symlink_to(
        policy.internal_root, target_is_directory=True
    )

    for value in (
        str(outside / "file-link"),
        str(outside / "directory-link" / "spool" / spool.name),
    ):
        with pytest.raises(RemoteMCPError) as raised:
            policy.resolve_existing(value, require_file=True)
        assert raised.value.code == "invalid_local_path"
        assert "protected" in raised.value.message
        assert str(policy.internal_root) not in raised.value.message


def test_destination_anywhere_resolves_without_existing(
    policy: LocalPathPolicy, outside: Path
) -> None:
    assert policy.resolve_destination(str(outside / "new.bin")) == outside / "new.bin"
    assert (
        policy.resolve_destination(str(policy.repository / "new.bin"))
        == policy.repository / "new.bin"
    )
    assert not (outside / "new.bin").exists()


def test_destination_parent_is_resolved_but_final_name_is_kept(
    policy: LocalPathPolicy, outside: Path
) -> None:
    (policy.repository / "via").symlink_to(outside, target_is_directory=True)

    assert policy.resolve_destination(str(policy.repository / "via" / "new")) == (
        outside / "new"
    )
    assert policy.public_path(f"{policy.repository}//via/./new") == str(
        policy.repository / "via" / "new"
    )


def test_destination_requires_existing_parent_directory(
    policy: LocalPathPolicy, outside: Path
) -> None:
    with pytest.raises(RemoteMCPError, match="parent does not exist"):
        policy.resolve_destination(str(outside / "missing" / "file"))
    (outside / "file").write_text("data", encoding="utf-8")
    with pytest.raises(RemoteMCPError, match="not a directory"):
        policy.resolve_destination(str(outside / "file" / "child"))


@pytest.mark.parametrize("suffix", ["/", "/.", "//"])
def test_destination_must_name_a_file(
    policy: LocalPathPolicy, outside: Path, suffix: str
) -> None:
    with pytest.raises(RemoteMCPError, match="name a file") as raised:
        policy.resolve_destination(f"{outside}/new{suffix}")
    assert raised.value.code == "invalid_local_path"
    with pytest.raises(RemoteMCPError, match="name a file"):
        policy.resolve_destination("/")


def test_existing_destination_of_any_type_is_refused(
    policy: LocalPathPolicy, outside: Path
) -> None:
    regular = outside / "regular"
    regular.write_bytes(b"old")
    directory = outside / "directory"
    directory.mkdir()
    live_link = outside / "live-link"
    live_link.symlink_to(regular)
    dangling = outside / "dangling"
    dangling.symlink_to(outside / "missing-target")

    for destination in (regular, directory, live_link, dangling):
        with pytest.raises(RemoteMCPError) as raised:
            policy.resolve_destination(str(destination))
        assert raised.value.code == "local_path_exists", destination
    assert regular.read_bytes() == b"old"
    assert not (outside / "missing-target").exists()


def test_internal_directory_is_not_writable(
    policy: LocalPathPolicy, outside: Path
) -> None:
    (outside / "into-internal").symlink_to(
        policy.internal_root / "partials", target_is_directory=True
    )

    for value in (
        str(policy.internal_root),
        str(policy.internal_root / "new"),
        str(policy.internal_root / "spool" / "new"),
        str(outside / "into-internal" / "new"),
    ):
        with pytest.raises(RemoteMCPError) as raised:
            policy.resolve_destination(value)
        assert raised.value.code == "invalid_local_path", value
        assert "protected" in raised.value.message
    assert not (policy.internal_root / "partials" / "new").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
def test_destination_directory_must_be_writable(outside: Path, tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    policy = LocalPathPolicy(root)
    readonly = outside / "readonly"
    readonly.mkdir()
    readonly.chmod(0o500)
    try:
        with pytest.raises(RemoteMCPError, match="not writable") as raised:
            policy.resolve_destination(str(readonly / "new"))
        assert raised.value.code == "invalid_local_path"
    finally:
        readonly.chmod(0o700)


def test_spool_paths_are_unique_absolute_and_private(policy: LocalPathPolicy) -> None:
    first = policy.new_spool_path("stdout")
    second = policy.new_spool_path("stdout")

    assert first != second
    assert first.is_absolute()
    assert first.parent == policy.internal_root / "spool"
    assert os.path.commonpath((policy.repository, first)) == str(policy.repository)
