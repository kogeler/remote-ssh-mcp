"""Strict MCP input and output models."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .commands import MAX_COMMAND_BYTES
from .config import MAX_COMMAND_TIMEOUT, MAX_OUTPUT_BYTES, ConnectionSpec
from .errors import RemoteMCPError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


RemotePath = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_COMMAND_BYTES,
        pattern=r"^[^\x00]+$",
        description="Path on the fixed remote host",
    ),
]
LocalPath = Annotated[
    str,
    Field(
        min_length=1,
        max_length=16_384,
        pattern=r"^[^\x00]+$",
        description=(
            "Absolute local path. Relative paths, '..' components, and the "
            "server's private .remote-ssh-mcp directory are rejected."
        ),
    ),
]
LocalSourcePath = Annotated[
    LocalPath,
    Field(
        description=(
            "Absolute path of an existing local regular file to read; symbolic "
            "links are followed. Relative paths, '..' components, and the "
            "server's private .remote-ssh-mcp directory are rejected."
        )
    ),
]
LocalDestinationPath = Annotated[
    LocalPath,
    Field(
        description=(
            "Absolute path of a new local file in an existing directory. It must "
            "not exist yet and is never overwritten; save to a new path and move "
            "the file afterwards. Relative paths, '..' components, and the "
            "server's private .remote-ssh-mcp directory are rejected."
        )
    ),
]
RemoteDestinationPath = Annotated[
    RemotePath,
    Field(
        description=(
            "Path of a new remote file. It must not exist yet and is never "
            "overwritten; upload to a new path and move the file afterwards."
        )
    ),
]
OperationId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
SessionId = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-f]{32}$",
        description="Public session ID returned by connect and shown by session_list",
    ),
]
SessionKey = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9_-]{43}$",
        description=(
            "Secret key returned only once by connect for this session; "
            "never share it with other agents"
        ),
    ),
]
Timeout = Annotated[float, Field(ge=0.1, le=MAX_COMMAND_TIMEOUT)]
SSHAlias = Annotated[
    str,
    Field(
        min_length=1,
        max_length=255,
        description="Host alias from the user's standard OpenSSH config",
    ),
]
SSHHost = Annotated[
    str,
    Field(
        min_length=1,
        max_length=253,
        description="DNS name, IPv4 address, or unbracketed IPv6 address",
    ),
]
SSHUser = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        description="SSH user for direct host mode",
    ),
]
SSHPort = Annotated[
    int,
    Field(ge=1, le=65_535, description="SSH port for direct mode; defaults to 22"),
]


class EmptyInput(StrictModel):
    pass


class SessionInput(StrictModel):
    session_id: SessionId
    session_key: SessionKey


class DisconnectInput(StrictModel):
    session_id: SessionId


class ConnectInput(StrictModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        json_schema_extra={
            "oneOf": [
                {
                    "required": ["ssh_alias"],
                    "properties": {
                        "ssh_alias": {"type": "string"},
                        "host": {"type": "null"},
                        "user": {"type": "null"},
                        "port": {"type": "null"},
                    },
                },
                {
                    "required": ["host", "user"],
                    "properties": {
                        "ssh_alias": {"type": "null"},
                        "host": {"type": "string"},
                        "user": {"type": "string"},
                    },
                },
            ]
        },
    )
    ssh_alias: SSHAlias | None = None
    host: SSHHost | None = None
    user: SSHUser | None = None
    port: SSHPort | None = None

    @model_validator(mode="after")
    def validate_mode(self) -> ConnectInput:
        try:
            self.connection_spec()
        except RemoteMCPError as error:
            raise ValueError(error.message) from None
        return self

    def connection_spec(self) -> ConnectionSpec:
        if self.ssh_alias is not None:
            if self.host is not None or self.user is not None or self.port is not None:
                raise RemoteMCPError(
                    "invalid_connection",
                    "ssh_alias cannot be combined with host, user, or port",
                )
            return ConnectionSpec.from_alias(self.ssh_alias)
        if self.host is None or self.user is None:
            raise RemoteMCPError(
                "invalid_connection",
                "provide either ssh_alias or both host and user",
            )
        return ConnectionSpec.from_direct(self.host, self.user, self.port or 22)


class ExecInput(SessionInput):
    command: Annotated[str, Field(min_length=1, max_length=MAX_COMMAND_BYTES)]
    cwd: RemotePath | None = None
    timeout: Timeout | None = None
    spool_output: bool = False


class StatInput(SessionInput):
    remote_path: RemotePath


class ListDirectoryInput(SessionInput):
    remote_path: RemotePath


class ReadFileRangeInput(SessionInput):
    remote_path: RemotePath
    offset: Annotated[int, Field(ge=0)] = 0
    max_bytes: Annotated[int, Field(ge=1, le=MAX_OUTPUT_BYTES)] = 65_536


class DownloadStartInput(SessionInput):
    remote_path: RemotePath
    local_path: LocalDestinationPath


class UploadStartInput(SessionInput):
    local_path: LocalSourcePath
    remote_path: RemoteDestinationPath


class TransferIdInput(SessionInput):
    operation_id: OperationId


class PublicError(StrictModel):
    code: str
    message: str


class EncodedData(StrictModel):
    data: str
    encoding: str


class CapturedStreamData(EncodedData):
    captured_bytes: int
    total_bytes: int
    truncated: bool
    spool_path: str | None = None


class CommandData(StrictModel):
    exit_code: int
    stdout: CapturedStreamData
    stderr: CapturedStreamData
    timed_out: bool
    duration_ms: int


class SessionData(StrictModel):
    session_id: str
    state: str
    mode: str
    target: str
    ssh_alias: str | None
    host: str | None
    user: str | None
    port: int | None
    server_host: str
    server_port: int
    master_pid: int | None
    created_at: str
    last_used_at: str | None
    active_commands: int
    active_transfers: int


class ConnectData(SessionData):
    session_key: str


class StatData(StrictModel):
    path: str
    mode: int
    size: int
    mtime: int
    type: str


class DirectoryEntry(StrictModel):
    name: EncodedData
    type: str
    size: int
    mtime: float


class DirectoryData(StrictModel):
    path: str
    entries: list[DirectoryEntry]
    count: int


class ReadFileRangeData(EncodedData):
    path: str
    offset: int
    bytes_read: int
    eof: bool


class TransferData(StrictModel):
    operation_id: OperationId
    direction: str
    state: str
    local_path: str
    remote_path: str
    created_at: str
    started_at: str | None
    finished_at: str | None
    bytes_transferred: int
    total_bytes: int | None
    sha256: str | None
    exit_code: int | None
    stdout_tail: str
    stderr_tail: str
    error: PublicError | None


class ConnectResponse(StrictModel):
    ok: bool
    result: ConnectData | None = None
    error: PublicError | None = None


class SessionResponse(StrictModel):
    ok: bool
    result: SessionData | None = None
    error: PublicError | None = None


class SessionListResponse(StrictModel):
    ok: bool
    result: list[SessionData] | None = None
    error: PublicError | None = None


class CommandResponse(StrictModel):
    ok: bool
    result: CommandData | None = None
    error: PublicError | None = None


class StatResponse(StrictModel):
    ok: bool
    result: StatData | None = None
    error: PublicError | None = None


class DirectoryResponse(StrictModel):
    ok: bool
    result: DirectoryData | None = None
    error: PublicError | None = None


class ReadFileRangeResponse(StrictModel):
    ok: bool
    result: ReadFileRangeData | None = None
    error: PublicError | None = None


class TransferResponse(StrictModel):
    ok: bool
    result: TransferData | None = None
    error: PublicError | None = None


class TransferListResponse(StrictModel):
    ok: bool
    result: list[TransferData] | None = None
    error: PublicError | None = None
