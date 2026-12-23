"""Sandboxed workspace file manager for jlceda."""

from __future__ import annotations

import shutil
from pathlib import Path

from jlceda.core.errors import ConflictError, NotFoundError, SecurityError, ValidationError
from jlceda.core.validation import resolve_safe_path
from jlceda.sys.environment import SYS_Environment


class SYS_FileManager:
    """Sandboxed file I/O scoped strictly to SYS_Environment.get_workspace_root()."""

    def __init__(self, environment: SYS_Environment) -> None:
        self._env = environment

    def _resolve(self, relative_path: str) -> Path:
        if not isinstance(relative_path, str):
            raise SecurityError(
                f"relative_path must be str, got {type(relative_path).__name__}"
            )
        return resolve_safe_path(self._env.get_workspace_root(), relative_path)

    def read_text(self, relative_path: str, encoding: str = "utf-8") -> str:
        """Read UTF-8 (or specified encoding) text from a workspace file."""
        target = self._resolve(relative_path)
        if not target.exists() or not target.is_file():
            raise NotFoundError(
                f"File not found: {relative_path}",
                details={"path": relative_path},
            )
        return target.read_text(encoding=encoding)

    def write_text(
        self,
        relative_path: str,
        content: str,
        overwrite: bool = True,
        encoding: str = "utf-8",
    ) -> Path:
        """Write text to a workspace file, creating parent directories as needed."""
        if not isinstance(content, str):
            raise ValidationError("content must be a string")
        target = self._resolve(relative_path)
        if target.exists():
            if target.is_dir():
                raise ValidationError(f"Target path is a directory: {relative_path}")
            if not overwrite:
                raise ConflictError(
                    f"File already exists and overwrite=False: {relative_path}",
                    details={"path": relative_path},
                )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding=encoding)
        return target

    def read_bytes(self, relative_path: str) -> bytes:
        """Read raw bytes from a workspace file."""
        target = self._resolve(relative_path)
        if not target.exists() or not target.is_file():
            raise NotFoundError(
                f"File not found: {relative_path}",
                details={"path": relative_path},
            )
        return target.read_bytes()

    def write_bytes(
        self,
        relative_path: str,
        data: bytes,
        overwrite: bool = True,
    ) -> Path:
        """Write raw bytes to a workspace file."""
        if not isinstance(data, (bytes, bytearray)):
            raise ValidationError("data must be bytes")
        target = self._resolve(relative_path)
        if target.exists():
            if target.is_dir():
                raise ValidationError(f"Target path is a directory: {relative_path}")
            if not overwrite:
                raise ConflictError(
                    f"File already exists and overwrite=False: {relative_path}",
                    details={"path": relative_path},
                )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bytes(data))
        return target

    def exists(self, relative_path: str) -> bool:
        """Check whether a file or directory exists within the workspace."""
        target = self._resolve(relative_path)
        return target.exists()

    def list_dir(self, relative_path: str = ".") -> list[str]:
        """List sorted entry names inside a workspace directory."""
        target = self._resolve(relative_path)
        if not target.exists() or not target.is_dir():
            raise NotFoundError(
                f"Directory not found: {relative_path}",
                details={"path": relative_path},
            )
        return sorted(entry.name for entry in target.iterdir())

    def delete(self, relative_path: str) -> bool:
        """Delete a file or subdirectory inside workspace; never allows deleting root."""
        if not isinstance(relative_path, str) or relative_path.strip() in {"", "."}:
            raise SecurityError("Deleting workspace root is prohibited")
        target = self._resolve(relative_path)
        root = self._env.get_workspace_root().resolve()
        if target == root:
            raise SecurityError("Deleting workspace root is prohibited")
        if not target.exists():
            return False
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return True

    def mkdir(self, relative_path: str) -> Path:
        """Create a directory (and parents) inside the workspace."""
        target = self._resolve(relative_path)
        if target.exists() and not target.is_dir():
            raise ConflictError(
                f"Cannot create directory; file exists at {relative_path}",
                details={"path": relative_path},
            )
        target.mkdir(parents=True, exist_ok=True)
        return target
