"""Validate model-selected absolute local paths and own private server state."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path

from .errors import RemoteMCPError

INTERNAL_DIRECTORY = ".remote-ssh-mcp"


class LocalPathPolicy:
    """Accept absolute local paths outside the server's private directory.

    The local root only hosts ``.remote-ssh-mcp/``. A model-selected path may
    name any file the current local user can access, but it can neither read
    nor create anything inside that private directory, and a destination is
    accepted only while its final component does not exist.
    """

    def __init__(self, repository: Path) -> None:
        self.repository = repository.resolve(strict=True)
        if not self.repository.is_dir():
            raise RemoteMCPError("invalid_local_path", "local root is not a directory")
        self.internal_root = self.repository / INTERNAL_DIRECTORY

    def initialize(self) -> None:
        self._ensure_private_directory(self.internal_root)
        for name in ("spool", "partials"):
            self._ensure_private_directory(self.internal_root / name)

    @staticmethod
    def _ensure_private_directory(path: Path) -> None:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        try:
            metadata = path.lstat()
        except OSError as error:
            raise RemoteMCPError(
                "invalid_local_path", "cannot inspect the internal tool directory"
            ) from error
        if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
            raise RemoteMCPError(
                "invalid_local_path",
                "the internal tool path must be a real directory",
            )
        if metadata.st_uid != os.getuid():
            raise RemoteMCPError(
                "invalid_local_path",
                "the internal tool directory must be owned by the current user",
            )
        os.chmod(path, 0o700, follow_symlinks=False)

    @staticmethod
    def _absolute(value: str) -> Path:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise RemoteMCPError(
                "invalid_local_path",
                "local path must be a non-empty string without NUL bytes",
            )
        path = Path(value)
        if not path.is_absolute():
            raise RemoteMCPError(
                "invalid_local_path",
                "local path must be absolute; relative paths are not allowed",
            )
        if ".." in path.parts:
            raise RemoteMCPError(
                "invalid_local_path", "local path cannot contain '..' components"
            )
        return path

    def _is_internal(self, path: Path) -> bool:
        return path == self.internal_root or path.is_relative_to(self.internal_root)

    def _reject_internal(self, *paths: Path) -> None:
        if any(self._is_internal(path) for path in paths):
            raise RemoteMCPError(
                "invalid_local_path",
                "the server's private internal directory is protected",
            )

    def public_path(self, value: str) -> str:
        """Return the normalized absolute form of a validated caller path."""
        return str(self._absolute(value))

    def resolve_existing(self, value: str, *, require_file: bool = False) -> Path:
        """Resolve an existing local source, following symbolic links."""
        path = self._absolute(value)
        self._reject_internal(path)
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise RemoteMCPError(
                "invalid_local_path",
                f"local path does not exist or cannot be resolved: {path}",
            ) from error
        self._reject_internal(resolved)
        if require_file and not resolved.is_file():
            raise RemoteMCPError(
                "invalid_local_path", "local path is not a regular file"
            )
        return resolved

    def resolve_destination(self, value: str) -> Path:
        """Resolve a new local file below an existing directory.

        The parent is resolved, the final component is never followed, and any
        existing final component, including a dangling symbolic link, is
        refused because no tool may replace a local file.
        """
        path = self._absolute(value)
        if os.path.basename(value) in {"", "."}:
            raise RemoteMCPError(
                "invalid_local_path", "local destination must name a file"
            )
        self._reject_internal(path)
        try:
            parent = path.parent.resolve(strict=True)
        except (OSError, RuntimeError) as error:
            raise RemoteMCPError(
                "invalid_local_path", "local destination parent does not exist"
            ) from error
        destination = parent / path.name
        self._reject_internal(parent, destination)
        if not parent.is_dir():
            raise RemoteMCPError(
                "invalid_local_path", "local destination parent is not a directory"
            )
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise RemoteMCPError(
                "invalid_local_path", "local destination cannot be inspected"
            ) from error
        else:
            raise RemoteMCPError(
                "local_path_exists",
                "local destination already exists; choose a new path",
                {"path": str(path)},
            )
        if not os.access(parent, os.W_OK | os.X_OK):
            raise RemoteMCPError(
                "invalid_local_path", "local destination directory is not writable"
            )
        return destination

    def internal_path(self, category: str, token: str, suffix: str = "") -> Path:
        if category not in {"spool", "partials"}:
            raise ValueError(f"unsupported internal path category: {category}")
        if not token or any(character not in "0123456789abcdef" for character in token):
            raise ValueError("internal path token must be lowercase hexadecimal")
        return self.internal_root / category / f"{token}{suffix}"

    def new_spool_path(self, stream_name: str) -> Path:
        if stream_name not in {"stdout", "stderr"}:
            raise ValueError("unsupported stream name")
        return self.internal_path("spool", secrets.token_hex(16), f".{stream_name}")
