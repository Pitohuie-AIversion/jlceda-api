"""Runtime environment management for jlceda."""

from __future__ import annotations

import platform
from pathlib import Path

from jlceda._version import __api_level__, __version__
from jlceda.core.errors import SecurityError, ValidationError
from jlceda.core.validation import require_non_empty_str


class SYS_Environment:
    """Manages runtime environment metadata and workspace root directory."""

    def __init__(
        self,
        workspace_root: Path | str | None = None,
        mode: str = "headless",
    ) -> None:
        require_non_empty_str(mode, "mode")
        self._mode = mode.strip().lower()
        if workspace_root is None:
            self._workspace_root = Path.cwd().resolve()
        else:
            self._workspace_root = self.set_workspace_root(workspace_root)

    def get_version(self) -> str:
        """Return the jlceda package version string."""
        return __version__

    def get_api_level(self) -> str:
        """Return the EasyEDA Pro compatible API level string."""
        return __api_level__

    def get_platform(self) -> dict[str, str]:
        """Return host platform and runtime mode details."""
        return {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "mode": self._mode,
        }

    def get_workspace_root(self) -> Path:
        """Return the resolved workspace root directory."""
        return self._workspace_root

    def set_workspace_root(self, path: Path | str) -> Path:
        """Validate/create and switch the active workspace root directory."""
        if not isinstance(path, (str, Path)):
            raise ValidationError(
                f"workspace_root must be Path or str, got {type(path).__name__}"
            )
        path_str = str(path)
        if not path_str.strip():
            raise ValidationError("workspace_root must not be empty")
        if "\x00" in path_str:
            raise SecurityError("Null byte is not permitted in workspace_root")
        resolved = Path(path).resolve()
        if resolved.exists() and not resolved.is_dir():
            raise ValidationError(
                f"Workspace root path is an existing file: {resolved}",
                details={"path": str(resolved)},
            )
        resolved.mkdir(parents=True, exist_ok=True)
        self._workspace_root = resolved
        return resolved

    def is_headless(self) -> bool:
        """Return True when running in headless mode."""
        return self._mode == "headless"
