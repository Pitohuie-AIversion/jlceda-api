"""Domain exception hierarchy for jlceda."""

from __future__ import annotations

from typing import Any


class JlcEdaError(Exception):
    """Base exception for all jlceda domain errors."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "EDA_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.message = message
        self.code = code
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        """Serialize error details to a plain dictionary."""
        return {
            "code": self.code,
            "message": self.message,
            "details": dict(self.details),
        }

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(message={self.message!r}, code={self.code!r}, details={self.details!r})"


class ValidationError(JlcEdaError):
    """Raised on invalid input values, dimensions, geometry, or schema errors."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "VALIDATION_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class NotFoundError(JlcEdaError):
    """Raised when a requested project, document, primitive, or library item does not exist."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "NOT_FOUND",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class ConflictError(JlcEdaError):
    """Raised on duplicate identifiers, names, or conflicting existing files."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "CONFLICT",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class SecurityError(JlcEdaError):
    """Raised on path traversal, symlink escape, or Zip Slip archive attacks."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "SECURITY_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class StateError(JlcEdaError):
    """Raised when an operation is invalid in the current lifecycle or editor state."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "STATE_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class BridgeError(JlcEdaError):
    """Raised on JSON-RPC bridge protocol or dispatch failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "BRIDGE_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class RuleCheckError(JlcEdaError):
    """Raised when ERC or DRC detects ERROR-severity violations with raise_on_error=True."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "RULE_CHECK_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class ExportError(JlcEdaError):
    """Raised when manufacturing export cannot proceed cleanly."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "EXPORT_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class OnlineFetchError(JlcEdaError):
    """Raised when online LCSC/EasyEDA HTTP fetching, rate-limiting, or payload parsing fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "ONLINE_FETCH_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)
