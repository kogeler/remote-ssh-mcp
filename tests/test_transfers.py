from __future__ import annotations

import asyncio
import errno
import hashlib
import inspect
import json
import os
import shlex
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from remote_ssh_mcp import transfers as transfers_module
from remote_ssh_mcp.commands import CommandRunner
from remote_ssh_mcp.config import ConnectionSpec, RuntimeConfig
from remote_ssh_mcp.errors import RemoteMCPError
from remote_ssh_mcp.inspection import RemoteInspector
from remote_ssh_mcp.local_paths import LocalPathPolicy
from remote_ssh_mcp.transfers import (
    TransferManager,
    TransferOperation,
    TransferReservations,
)

FAKE_RSYNC = r"""#!__PYTHON__
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
source_arg, destination_arg = args[-2:]
target = os.environ.get("FAKE_RSYNC_TARGET", "test-target") + ":"

def local_path(value):
    return Path(value[len(target):] if value.startswith(target) else value)

source = local_path(source_arg)
destination = local_path(destination_arg)
initial_size = destination.stat().st_size if destination.exists() else 0
log = os.environ.get("FAKE_RSYNC_LOG")
if log:
    with Path(log).open("a", encoding="utf-8") as output:
        output.write(json.dumps({"args": args, "initial_size": initial_size}) + "\n")

if os.environ.get("FAKE_RSYNC_FAIL") == "1":
    print("simulated rsync failure", file=sys.stderr)
    raise SystemExit(23)

source_size = source.stat().st_size
if initial_size > source_size:
    destination.unlink()
    initial_size = 0

delay = float(os.environ.get("FAKE_RSYNC_DELAY", "0"))
with source.open("rb") as incoming:
    incoming.seek(initial_size)
    mode = "ab" if initial_size else "wb"
    with destination.open(mode, buffering=0) as outgoing:
        copied = initial_size
        while data := incoming.read(65536):
            outgoing.write(data)
            copied += len(data)
            percent = 100 if source_size == 0 else copied * 100 // source_size
            print(f"\r{copied:,} {percent}% 1.00MB/s 0:00:00", end="", flush=True)
            if delay:
                time.sleep(delay)

if os.environ.get("FAKE_RSYNC_CORRUPT") == "1" and destination.stat().st_size:
    with destination.open("r+b") as output:
        first = output.read(1)
        output.seek(0)
        output.write(bytes([first[0] ^ 0xff]))
raise SystemExit(0)
"""


class LocalTransferMaster:
    def __init__(self, target: str = "test-target") -> None:
        self.ready_checks = 0
        self.fail_after: int | None = None
        self.connection = ConnectionSpec.from_alias(target)

    async def ensure_ready(self) -> None:
        self.ready_checks += 1
        if self.fail_after is not None and self.ready_checks > self.fail_after:
            raise RemoteMCPError("connection_lost", "fake master is gone")

    def command_argv(self, remote_program: str) -> list[str]:
        return shlex.split(remote_program)

    def rsync_ssh_command(self) -> str:
        return "ssh -T -S /owned/mux -o ProxyCommand=/bin/false"


@pytest.fixture
def transfer_stack(
    runtime_config: RuntimeConfig, tmp_path: Path
) -> tuple[TransferManager, LocalTransferMaster, LocalPathPolicy, Path]:
    fake_rsync = tmp_path / "fake-rsync"
    fake_rsync.write_text(
        FAKE_RSYNC.replace("__PYTHON__", sys.executable), encoding="utf-8"
    )
    fake_rsync.chmod(0o755)
    config = replace(runtime_config, rsync_path=fake_rsync)
    paths = LocalPathPolicy(config.repository_root)
    paths.initialize()
    master = LocalTransferMaster()
    runner = CommandRunner(config, master, paths)  # type: ignore[arg-type]
    inspector = RemoteInspector(runner)
    manager = TransferManager(
        config,
        master,
        paths,
        runner,
        inspector,  # type: ignore[arg-type]
    )
    return manager, master, paths, fake_rsync


async def wait_for_final(
    manager: TransferManager, operation_id: str, timeout: float = 5.0
) -> dict[str, object]:
    async with asyncio.timeout(timeout):
        while True:
            status = await manager.status(operation_id)
            if status["state"] in {"completed", "failed", "cancelled"}:
                return status
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_large_download_is_verified_and_atomically_published(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "remote source.bin"
    payload = b"0123456789abcdef" * 10_000
    source.write_bytes(payload)
    log = tmp_path / "rsync.log"
    monkeypatch.setenv("FAKE_RSYNC_LOG", str(log))

    destination = tmp_path / "downloaded.bin"
    started = await manager.start_download(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "completed", result
    assert len(str(result["operation_id"])) == 32
    assert result["local_path"] == str(destination)
    assert "overwrite" not in result
    assert result["bytes_transferred"] == len(payload)
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    assert destination.read_bytes() == payload
    assert not list((_paths.internal_root / "partials").iterdir())
    assert "data" not in result
    invocation = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert "--append-verify" in invocation["args"]
    assert "--protect-args" in invocation["args"]
    assert any("ProxyCommand=/bin/false" in value for value in invocation["args"])


@pytest.mark.asyncio
async def test_upload_is_verified_then_renamed(transfer_stack, tmp_path: Path) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "upload source.bin"
    destination = tmp_path / "remote destination.bin"
    payload = b"upload-payload" * 1000
    source.write_bytes(payload)

    started = await manager.start_upload(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "completed"
    assert result["local_path"] == str(source)
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    assert destination.read_bytes() == payload
    assert not list(tmp_path.glob("remote destination.bin.remote-ssh-mcp-*.partial"))


@pytest.mark.asyncio
async def test_cancelled_download_resumes_the_deterministic_partial(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "large remote.bin"
    payload = bytes(range(256)) * 8192
    source.write_bytes(payload)
    log = tmp_path / "resume.log"
    monkeypatch.setenv("FAKE_RSYNC_LOG", str(log))
    monkeypatch.setenv("FAKE_RSYNC_DELAY", "0.01")

    destination = str(tmp_path / "resumed.bin")
    first = await manager.start_download(str(source), destination)
    first_id = str(first["operation_id"])
    async with asyncio.timeout(3):
        while (await manager.status(first_id))["bytes_transferred"] == 0:
            await asyncio.sleep(0.01)
    cancelled = await manager.cancel(first_id)
    assert cancelled["state"] == "cancelled"
    assert int(cancelled["bytes_transferred"]) > 0

    second = await manager.start_download(str(source), destination)
    result = await wait_for_final(manager, str(second["operation_id"]))

    assert result["state"] == "completed"
    assert (tmp_path / "resumed.bin").read_bytes() == payload
    invocations = [json.loads(line) for line in log.read_text().splitlines()]
    assert invocations[1]["initial_size"] > 0


@pytest.mark.asyncio
async def test_failed_hash_publishes_nothing_and_keeps_partial(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, paths, _fake = transfer_stack
    source = tmp_path / "remote-hash-source"
    source.write_bytes(b"new data")
    final = tmp_path / "unverified.bin"
    monkeypatch.setenv("FAKE_RSYNC_CORRUPT", "1")

    started = await manager.start_download(str(source), str(final))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "verification_failed"  # type: ignore[index]
    assert not final.exists()
    assert list((paths.internal_root / "partials").iterdir())


@pytest.mark.asyncio
async def test_unusual_names_remain_single_rsync_arguments(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "remote '$;\n Unicode file"
    source.write_bytes(b"safe")
    destination = str(tmp_path / "-local '$; Unicode file")
    log = tmp_path / "argv.log"
    sentinel = tmp_path / "INJECTED"
    monkeypatch.setenv("FAKE_RSYNC_LOG", str(log))

    started = await manager.start_download(f"{source}; touch {sentinel}", destination)
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert not sentinel.exists()
    assert not log.exists()

    started = await manager.start_download(str(source), destination)
    result = await wait_for_final(manager, str(started["operation_id"]))
    invocation = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert result["state"] == "completed"
    assert invocation["args"][-2] == f"test-target:{source}"
    assert invocation["args"][-1].endswith(".download")


@pytest.mark.asyncio
async def test_existing_remote_upload_is_not_overwritten(
    transfer_stack, tmp_path: Path
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "local-upload"
    destination = tmp_path / "remote-existing"
    source.write_bytes(b"replacement")
    destination.write_bytes(b"original")

    started = await manager.start_upload(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "remote_path_exists"  # type: ignore[index]
    assert destination.read_bytes() == b"original"
    assert not list(tmp_path.glob("remote-existing.remote-ssh-mcp-*.partial"))


@pytest.mark.asyncio
async def test_existing_remote_symlink_is_not_replaced(
    transfer_stack, tmp_path: Path
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "symlink-upload"
    source.write_bytes(b"replacement")
    destination = tmp_path / "remote-dangling"
    destination.symlink_to(tmp_path / "remote-missing-target")

    started = await manager.start_upload(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "remote_path_exists"  # type: ignore[index]
    assert destination.is_symlink()
    assert not (tmp_path / "remote-missing-target").exists()


def test_transfer_starts_have_no_overwrite_option() -> None:
    for start in (TransferManager.start_download, TransferManager.start_upload):
        assert "overwrite" not in inspect.signature(start).parameters
    assert "overwrite" not in TransferOperation.__dataclass_fields__


@pytest.mark.asyncio
async def test_upload_conflict_during_copy_removes_partial_before_failure(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "racing-upload"
    destination = tmp_path / "racing-destination"
    source.write_bytes(b"replacement")
    run_rsync = manager._run_rsync

    async def create_destination_then_copy(
        operation: TransferOperation, rsync_source: str, rsync_destination: str
    ) -> None:
        destination.write_bytes(b"concurrent data")
        await run_rsync(operation, rsync_source, rsync_destination)

    monkeypatch.setattr(manager, "_run_rsync", create_destination_then_copy)

    started = await manager.start_upload(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "remote_path_exists"  # type: ignore[index]
    assert destination.read_bytes() == b"concurrent data"
    assert not list(tmp_path.glob("racing-destination.remote-ssh-mcp-*.partial"))


@pytest.mark.asyncio
async def test_remote_partial_symlink_is_rejected(
    transfer_stack, tmp_path: Path
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "partial-source"
    destination = tmp_path / "partial-destination"
    victim = tmp_path / "partial-victim"
    source.write_bytes(b"replacement")
    victim.write_bytes(b"protected")

    started = await manager.start_upload(str(source), str(destination))
    operation = manager._operations[str(started["operation_id"])]
    assert operation._remote_partial is not None
    Path(operation._remote_partial).symlink_to(victim)
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "invalid_transfer_partial"  # type: ignore[index]
    assert victim.read_bytes() == b"protected"


@pytest.mark.asyncio
async def test_transfer_limit_and_destination_conflict_are_enforced(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "slow-source"
    source.write_bytes(b"x" * 2_000_000)
    monkeypatch.setenv("FAKE_RSYNC_DELAY", "0.02")

    first = await manager.start_download(str(source), str(tmp_path / "one.bin"))
    with pytest.raises(RemoteMCPError) as conflict:
        await manager.start_download(str(source), str(tmp_path / "one.bin"))
    assert conflict.value.code == "transfer_conflict"
    (tmp_path / "alias").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RemoteMCPError) as aliased:
        await manager.start_download(str(source), str(tmp_path / "alias/one.bin"))
    assert aliased.value.code == "transfer_conflict"

    second = await manager.start_download(str(source), str(tmp_path / "two.bin"))
    with pytest.raises(RemoteMCPError) as limited:
        await manager.start_download(str(source), str(tmp_path / "three.bin"))
    assert limited.value.code == "transfer_limit_reached"

    await manager.cancel(str(first["operation_id"]))
    await manager.cancel(str(second["operation_id"]))


@pytest.mark.asyncio
async def test_lost_master_fails_without_starting_rsync(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, master, _paths, _fake = transfer_stack
    source = tmp_path / "remote"
    source.write_bytes(b"data")
    log = tmp_path / "never-rsync.log"
    monkeypatch.setenv("FAKE_RSYNC_LOG", str(log))
    master.fail_after = 1

    started = await manager.start_download(str(source), str(tmp_path / "lost.bin"))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "connection_lost"  # type: ignore[index]
    assert master.ready_checks == 2
    assert not log.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "local_path",
    [
        "relative.bin",
        "../escape",
        "/tmp/../escape",
        "{internal}/partials/new.bin",
        "{root}/into-internal/new.bin",
    ],
)
async def test_invalid_local_destination_is_rejected_before_master_check(
    transfer_stack, tmp_path: Path, local_path: str
) -> None:
    manager, master, paths, _fake = transfer_stack
    (tmp_path / "into-internal").symlink_to(
        paths.internal_root, target_is_directory=True
    )
    value = local_path.format(internal=paths.internal_root, root=tmp_path)

    with pytest.raises(RemoteMCPError) as raised:
        await manager.start_download("/remote/file", value)

    assert raised.value.code == "invalid_local_path"
    assert master.ready_checks == 0
    assert await manager.list() == []


@pytest.mark.asyncio
async def test_existing_local_destination_is_rejected_before_master_check(
    transfer_stack, tmp_path: Path
) -> None:
    manager, master, _paths, _fake = transfer_stack
    existing = tmp_path / "existing.bin"
    existing.write_bytes(b"keep")
    dangling = tmp_path / "dangling.bin"
    dangling.symlink_to(tmp_path / "dangling-target")

    for destination in (existing, dangling):
        with pytest.raises(RemoteMCPError) as raised:
            await manager.start_download("/remote/file", str(destination))
        assert raised.value.code == "local_path_exists"

    assert master.ready_checks == 0
    assert existing.read_bytes() == b"keep"
    assert not (tmp_path / "dangling-target").exists()


@pytest.mark.asyncio
async def test_upload_source_inside_internal_directory_is_rejected(
    transfer_stack, tmp_path: Path
) -> None:
    manager, master, paths, _fake = transfer_stack
    spool = paths.new_spool_path("stdout")
    spool.write_bytes(b"private")
    (tmp_path / "spool-link").symlink_to(spool)

    for value in (str(spool), str(tmp_path / "spool-link"), "spool-link"):
        with pytest.raises(RemoteMCPError) as raised:
            await manager.start_upload(value, str(tmp_path / "remote-new"))
        assert raised.value.code == "invalid_local_path"
        assert str(spool) not in raised.value.message
    assert master.ready_checks == 0


@pytest.mark.asyncio
async def test_close_cancels_active_transfers(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    source = tmp_path / "close-source"
    source.write_bytes(b"z" * 2_000_000)
    monkeypatch.setenv("FAKE_RSYNC_DELAY", "0.02")
    started = await manager.start_download(str(source), str(tmp_path / "closed.bin"))

    await manager.close()
    result = await manager.status(str(started["operation_id"]))

    assert result["state"] == "cancelled"
    with pytest.raises(RemoteMCPError) as raised:
        await manager.start_download(str(source), str(tmp_path / "another.bin"))
    assert raised.value.code == "transfer_manager_closed"


@pytest.mark.asyncio
async def test_completed_operation_metadata_expires(
    transfer_stack, tmp_path: Path
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    manager.completed_ttl = 0.1
    source = tmp_path / "ttl-source"
    source.write_bytes(b"short")
    started = await manager.start_download(str(source), str(tmp_path / "ttl-result"))
    result = await wait_for_final(manager, str(started["operation_id"]))
    assert result["state"] == "completed"

    await asyncio.sleep(0.12)

    assert await manager.list() == []
    with pytest.raises(RemoteMCPError) as raised:
        await manager.status(str(started["operation_id"]))
    assert raised.value.code == "transfer_not_found"


def sibling_manager(
    manager: TransferManager, target: str = "test-target"
) -> TransferManager:
    """Create another session's manager sharing the server-wide reservations."""
    master = LocalTransferMaster(target)
    runner = CommandRunner(manager.config, master, manager.paths)  # type: ignore[arg-type]
    return TransferManager(
        manager.config,
        master,  # type: ignore[arg-type]
        manager.paths,
        runner,
        RemoteInspector(runner),
        reservations=manager.reservations,
    )


@pytest.mark.asyncio
async def test_sessions_cannot_share_an_active_local_download_destination(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    other = sibling_manager(manager, "other-target")
    source = tmp_path / "shared-source"
    source.write_bytes(b"s" * 2_000_000)
    monkeypatch.setenv("FAKE_RSYNC_DELAY", "0.02")

    shared = str(tmp_path / "shared.bin")
    first = await manager.start_download(str(source), shared)
    with pytest.raises(RemoteMCPError) as conflict:
        await other.start_download("/remote/elsewhere", shared)
    assert conflict.value.code == "transfer_conflict"
    with pytest.raises(RemoteMCPError) as foreign:
        await other.status(str(first["operation_id"]))
    assert foreign.value.code == "transfer_not_found"
    with pytest.raises(RemoteMCPError) as foreign_cancel:
        await other.cancel(str(first["operation_id"]))
    assert foreign_cancel.value.code == "transfer_not_found"
    assert await other.list() == []

    cancelled = await manager.cancel(str(first["operation_id"]))
    assert cancelled["state"] == "cancelled"
    retried = await other.start_download("/remote/elsewhere", shared)
    await other.cancel(str(retried["operation_id"]))
    await other.close()


@pytest.mark.asyncio
async def test_upload_reservations_are_scoped_to_the_ssh_authority(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    same_authority = sibling_manager(manager, "test-target")
    other_authority = sibling_manager(manager, "other-target")
    upload = tmp_path / "upload.bin"
    upload.write_bytes(b"u" * 2_000_000)
    remote = tmp_path / "remote-upload.bin"
    monkeypatch.setenv("FAKE_RSYNC_DELAY", "0.02")

    first = await manager.start_upload(str(upload), str(remote))
    with pytest.raises(RemoteMCPError) as conflict:
        await same_authority.start_upload(str(upload), str(remote))
    assert conflict.value.code == "transfer_conflict"
    independent = await other_authority.start_upload(str(upload), str(remote))

    await manager.cancel(str(first["operation_id"]))
    await other_authority.cancel(str(independent["operation_id"]))
    await same_authority.close()


@pytest.mark.asyncio
async def test_transfer_limit_applies_per_session(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    other = sibling_manager(manager, "other-target")
    source = tmp_path / "limit-source"
    source.write_bytes(b"l" * 2_000_000)
    monkeypatch.setenv("FAKE_RSYNC_DELAY", "0.02")

    started = [
        await manager.start_download(str(source), str(tmp_path / name))
        for name in ("limit-one.bin", "limit-two.bin")
    ]
    with pytest.raises(RemoteMCPError) as limited:
        await manager.start_download(str(source), str(tmp_path / "limit-three.bin"))
    assert limited.value.code == "transfer_limit_reached"
    independent = await other.start_download(
        "/remote/other", str(tmp_path / "limit-three.bin")
    )
    assert manager.active_count() == 2
    assert other.active_count() == 1

    for operation in started:
        await manager.cancel(str(operation["operation_id"]))
    await other.cancel(str(independent["operation_id"]))
    assert manager.active_count() == 0
    await other.close()


@pytest.mark.asyncio
async def test_reservation_is_released_when_cancelled_before_running(
    transfer_stack, tmp_path: Path
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    reservations = manager.reservations
    source = tmp_path / "instant-source"
    source.write_bytes(b"i")

    destination = tmp_path.resolve() / "instant.bin"
    key = f"download\0{destination}"
    started = await manager.start_download(str(source), str(destination))
    assert not reservations.claim(key)
    cancelled = await manager.cancel(str(started["operation_id"]))

    assert cancelled["state"] == "cancelled"
    assert reservations.claim(key)
    reservations.release(key)


def test_reservations_are_exclusive_until_released() -> None:
    reservations = TransferReservations()

    assert reservations.claim("download\0a")
    assert not reservations.claim("download\0a")
    assert reservations.claim("download\0b")
    reservations.release("download\0a")
    reservations.release("download\0missing")
    assert reservations.claim("download\0a")


@pytest.mark.asyncio
async def test_download_and_upload_work_outside_the_local_root(
    transfer_stack, tmp_path_factory: pytest.TempPathFactory
) -> None:
    manager, _master, paths, _fake = transfer_stack
    outside = tmp_path_factory.mktemp("outside-root")
    assert not outside.is_relative_to(paths.repository)
    remote_source = outside / "remote.bin"
    remote_source.write_bytes(b"remote payload")
    local_source = outside / "local.bin"
    local_source.write_bytes(b"local payload")
    downloaded = outside / "downloaded.bin"
    uploaded = outside / "uploaded.bin"

    download = await manager.start_download(str(remote_source), str(downloaded))
    upload = await manager.start_upload(str(local_source), str(uploaded))
    download_result = await wait_for_final(manager, str(download["operation_id"]))
    upload_result = await wait_for_final(manager, str(upload["operation_id"]))

    assert download_result["state"] == "completed", download_result
    assert upload_result["state"] == "completed", upload_result
    assert download_result["local_path"] == str(downloaded)
    assert upload_result["local_path"] == str(local_source)
    assert downloaded.read_bytes() == b"remote payload"
    assert uploaded.read_bytes() == b"local payload"


@pytest.mark.asyncio
async def test_result_reports_the_caller_path_not_symlink_targets(
    transfer_stack, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    manager, _master, _paths, _fake = transfer_stack
    private_target = tmp_path_factory.mktemp("private-target")
    (tmp_path / "public").symlink_to(private_target, target_is_directory=True)
    source = tmp_path / "linked-source"
    source.write_bytes(b"linked")

    requested = f"{tmp_path}//public/./linked.bin"
    started = await manager.start_download(str(source), requested)
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "completed", result
    assert result["local_path"] == str(tmp_path / "public" / "linked.bin")
    assert str(private_target) not in json.dumps(result)
    assert (private_target / "linked.bin").read_bytes() == b"linked"


@pytest.mark.asyncio
async def test_destination_created_during_download_is_kept_and_partial_removed(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, paths, _fake = transfer_stack
    source = tmp_path / "race-source"
    source.write_bytes(b"downloaded data")
    destination = tmp_path / "race-destination"
    run_rsync = manager._run_rsync

    async def create_destination_then_copy(
        operation: TransferOperation, rsync_source: str, rsync_destination: str
    ) -> None:
        await run_rsync(operation, rsync_source, rsync_destination)
        destination.write_bytes(b"concurrent data")

    monkeypatch.setattr(manager, "_run_rsync", create_destination_then_copy)

    started = await manager.start_download(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "local_path_exists"  # type: ignore[index]
    assert destination.read_bytes() == b"concurrent data"
    assert not list((paths.internal_root / "partials").iterdir())


@pytest.mark.asyncio
async def test_destination_created_at_link_time_is_never_replaced(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, paths, _fake = transfer_stack
    source = tmp_path / "link-race-source"
    source.write_bytes(b"downloaded data")
    destination = tmp_path / "link-race-destination"
    resolve = paths.resolve_destination
    calls = 0

    def resolve_then_create(value: str) -> Path:
        nonlocal calls
        calls += 1
        resolved = resolve(value)
        if calls == 2:
            destination.symlink_to(tmp_path / "link-race-missing")
        return resolved

    monkeypatch.setattr(paths, "resolve_destination", resolve_then_create)

    started = await manager.start_download(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert calls == 2
    assert result["state"] == "failed"
    assert result["error"]["error"] == "local_path_exists"  # type: ignore[index]
    assert destination.is_symlink()
    assert not (tmp_path / "link-race-missing").exists()
    assert not list((paths.internal_root / "partials").iterdir())


def cross_filesystem_links(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Make links out of the partials directory fail like another filesystem."""
    real_link = os.link
    calls: list[tuple[str, str]] = []

    def link(
        source: os.PathLike[str] | str, destination: os.PathLike[str] | str
    ) -> None:
        calls.append((str(source), str(destination)))
        if "/.remote-ssh-mcp/partials/" in str(source):
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
        real_link(source, destination)

    monkeypatch.setattr(transfers_module.os, "link", link)
    return calls


@pytest.mark.asyncio
async def test_cross_filesystem_download_is_copied_verified_and_linked(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, paths, _fake = transfer_stack
    payload = bytes(range(256)) * 9000
    source = tmp_path / "cross-source"
    source.write_bytes(payload)
    target_directory = tmp_path.resolve() / "other-filesystem"
    target_directory.mkdir()
    destination = target_directory / "cross.bin"
    calls = cross_filesystem_links(monkeypatch)
    run_rsync = manager._run_rsync

    async def copy_with_distinct_mode(
        operation: TransferOperation, rsync_source: str, rsync_destination: str
    ) -> None:
        await run_rsync(operation, rsync_source, rsync_destination)
        Path(rsync_destination).chmod(0o640)

    monkeypatch.setattr(manager, "_run_rsync", copy_with_distinct_mode)

    started = await manager.start_download(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "completed", result
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()
    assert destination.read_bytes() == payload
    assert destination.stat().st_mode & 0o777 == 0o640
    assert len(calls) == 2
    temporary = Path(calls[1][0])
    assert temporary.parent == target_directory
    assert not temporary.exists()
    assert sorted(target_directory.iterdir()) == [destination]
    assert not list((paths.internal_root / "partials").iterdir())


@pytest.mark.asyncio
async def test_cross_filesystem_destination_race_removes_temporary_and_partial(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, paths, _fake = transfer_stack
    source = tmp_path / "cross-race-source"
    source.write_bytes(b"x" * 300_000)
    target_directory = tmp_path / "cross-race"
    target_directory.mkdir()
    destination = target_directory / "cross.bin"
    real_link = os.link

    def link(source: os.PathLike[str] | str, target: os.PathLike[str] | str) -> None:
        if "/.remote-ssh-mcp/partials/" in str(source):
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
        destination.write_bytes(b"concurrent data")
        real_link(source, target)

    monkeypatch.setattr(transfers_module.os, "link", link)

    started = await manager.start_download(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "local_path_exists"  # type: ignore[index]
    assert destination.read_bytes() == b"concurrent data"
    assert sorted(target_directory.iterdir()) == [destination]
    assert not list((paths.internal_root / "partials").iterdir())


@pytest.mark.asyncio
async def test_other_publish_errors_keep_the_verified_partial(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, paths, _fake = transfer_stack
    source = tmp_path / "publish-error-source"
    source.write_bytes(b"data")
    destination = tmp_path / "publish-error.bin"

    def link(_source: object, _destination: object) -> None:
        raise OSError(errno.EPERM, os.strerror(errno.EPERM))

    monkeypatch.setattr(transfers_module.os, "link", link)

    started = await manager.start_download(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "transfer_publish_failed"  # type: ignore[index]
    assert str(tmp_path) not in result["error"]["message"]  # type: ignore[index]
    assert not destination.exists()
    assert list((paths.internal_root / "partials").iterdir())


def test_cross_filesystem_copy_rejects_a_mismatched_copy(tmp_path: Path) -> None:
    partial = tmp_path / "partial"
    partial.write_bytes(b"verified bytes")
    destination = tmp_path / "published"

    with pytest.raises(RemoteMCPError) as raised:
        transfers_module._copy_verified_partial(
            partial, destination, "0" * 64, threading.Event()
        )

    assert raised.value.code == "verification_failed"
    assert sorted(tmp_path.iterdir()) == [partial]


def test_cross_filesystem_copy_honours_cancellation(tmp_path: Path) -> None:
    partial = tmp_path / "partial"
    partial.write_bytes(b"verified bytes")
    destination = tmp_path / "published"
    cancelled = threading.Event()
    cancelled.set()

    with pytest.raises(transfers_module._TransferCancelled):
        transfers_module._copy_verified_partial(
            partial,
            destination,
            hashlib.sha256(b"verified bytes").hexdigest(),
            cancelled,
        )

    assert sorted(tmp_path.iterdir()) == [partial]


def test_cross_filesystem_copy_reports_write_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    partial = tmp_path / "partial"
    partial.write_bytes(b"verified bytes")

    def no_space(_descriptor: int) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(transfers_module.os, "fsync", no_space)

    with pytest.raises(RemoteMCPError) as raised:
        transfers_module._copy_verified_partial(
            partial,
            tmp_path / "published",
            hashlib.sha256(b"verified bytes").hexdigest(),
            threading.Event(),
        )

    assert raised.value.code == "transfer_publish_failed"
    assert sorted(tmp_path.iterdir()) == [partial]


@pytest.mark.asyncio
async def test_destination_filesystem_space_is_checked_when_it_differs(
    transfer_stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _master, paths, _fake = transfer_stack
    source = tmp_path / "space-source"
    source.write_bytes(b"s" * 4096)
    target_directory = tmp_path.resolve() / "small-filesystem"
    target_directory.mkdir()
    destination = target_directory / "space.bin"
    real_usage = transfers_module.shutil.disk_usage

    def filesystem_id(path: Path) -> int:
        return 2 if path == target_directory else 1

    def disk_usage(path: os.PathLike[str] | str) -> object:
        usage = real_usage(path)
        if Path(path) == target_directory:
            return usage._replace(free=100)
        return usage

    monkeypatch.setattr(transfers_module, "_filesystem_id", filesystem_id)
    monkeypatch.setattr(transfers_module.shutil, "disk_usage", disk_usage)

    started = await manager.start_download(str(source), str(destination))
    result = await wait_for_final(manager, str(started["operation_id"]))

    assert result["state"] == "failed"
    assert result["error"]["error"] == "insufficient_local_space"  # type: ignore[index]
    assert result["error"]["details"] == {  # type: ignore[index]
        "required_bytes": 4096,
        "free_bytes": 100,
    }
    assert not destination.exists()
    assert not list((paths.internal_root / "partials").iterdir())


@pytest.mark.asyncio
async def test_cancelled_publication_waits_for_the_worker(tmp_path: Path) -> None:
    operation = TransferOperation(
        operation_id="0" * 32,
        direction=transfers_module.TransferDirection.DOWNLOAD,
        local_path=str(tmp_path / "unused"),
        remote_path="/remote",
    )
    entered = threading.Event()
    finished = threading.Event()

    def blocking() -> None:
        entered.set()
        try:
            if not operation._cancel_event.wait(5):
                raise AssertionError("cancellation was not signalled")
            raise transfers_module._TransferCancelled
        finally:
            finished.set()

    task = asyncio.create_task(TransferManager._finish_blocking(operation, blocking))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.asyncio
async def test_publication_finished_before_cancellation_is_reported(
    tmp_path: Path,
) -> None:
    operation = TransferOperation(
        operation_id="0" * 32,
        direction=transfers_module.TransferDirection.DOWNLOAD,
        local_path=str(tmp_path / "unused"),
        remote_path="/remote",
    )
    entered = threading.Event()
    release = threading.Event()

    def blocking() -> None:
        entered.set()
        release.wait(5)

    task = asyncio.create_task(TransferManager._finish_blocking(operation, blocking))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    release.set()

    await task
    assert operation._cancel_event.is_set()
