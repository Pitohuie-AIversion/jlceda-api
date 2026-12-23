"""Headless-safe UI notification and dialog interfaces."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from jlceda.core.errors import ValidationError
from jlceda.core.validation import require_non_empty_str, require_uuid
from jlceda.sys.events import SYS_MessageBus


class SYS_ToastMessage:
    """Records and optionally broadcasts toast notifications."""

    def __init__(self, bus: SYS_MessageBus | None = None) -> None:
        self._bus = bus
        self._messages: list[dict[str, Any]] = []

    def _record(self, level: str, message: str, title: str) -> dict[str, Any]:
        require_non_empty_str(message, "message")
        require_non_empty_str(title, "title")
        entry: dict[str, Any] = {
            "id": require_uuid(),
            "level": level,
            "title": title,
            "message": message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._messages.append(entry)
        if self._bus is not None:
            self._bus.publish(f"ui.toast.{level}", dict(entry), source="ui")
        return dict(entry)

    def show_info(self, message: str, title: str = "Info") -> dict[str, Any]:
        """Emit an informational toast message."""
        return self._record("info", message, title)

    def show_warning(self, message: str, title: str = "Warning") -> dict[str, Any]:
        """Emit a warning toast message."""
        return self._record("warning", message, title)

    def show_error(self, message: str, title: str = "Error") -> dict[str, Any]:
        """Emit an error toast message."""
        return self._record("error", message, title)

    def get_messages(self, level: str | None = None) -> list[dict[str, Any]]:
        """Return recorded toast messages, optionally filtered by level."""
        if level is None:
            return [dict(m) for m in self._messages]
        require_non_empty_str(level, "level")
        normalized = level.strip().lower()
        return [dict(m) for m in self._messages if m["level"] == normalized]

    def clear(self) -> None:
        """Clear all recorded toast messages."""
        self._messages.clear()


class SYS_Dialog:
    """Pluggable interactive dialog service with deterministic headless defaults."""

    def __init__(self, bus: SYS_MessageBus | None = None) -> None:
        self._bus = bus
        self._handler: Callable[[str, dict[str, Any]], Any] | None = None

    def set_handler(
        self,
        handler: Callable[[str, dict[str, Any]], Any] | None,
    ) -> None:
        """Register or clear a custom dialog callback handler."""
        if handler is not None and not callable(handler):
            raise ValidationError("handler must be callable or None")
        self._handler = handler

    def confirm(self, title: str, message: str, default: bool = False) -> bool:
        """Display a confirmation dialog or fall back to default in headless mode."""
        require_non_empty_str(title, "title")
        require_non_empty_str(message, "message")
        context: dict[str, Any] = {
            "title": title,
            "message": message,
            "default": bool(default),
        }
        if self._bus is not None:
            self._bus.publish("ui.dialog.confirm", dict(context), source="ui")
        if self._handler is not None:
            return bool(self._handler("confirm", context))
        return bool(default)

    def prompt(self, title: str, message: str, default: str = "") -> str:
        """Display a text prompt dialog or fall back to default in headless mode."""
        require_non_empty_str(title, "title")
        require_non_empty_str(message, "message")
        context: dict[str, Any] = {
            "title": title,
            "message": message,
            "default": str(default),
        }
        if self._bus is not None:
            self._bus.publish("ui.dialog.prompt", dict(context), source="ui")
        if self._handler is not None:
            result = self._handler("prompt", context)
            return str(default) if result is None else str(result)
        return str(default)

    def alert(self, title: str, message: str) -> None:
        """Display an informational alert dialog."""
        require_non_empty_str(title, "title")
        require_non_empty_str(message, "message")
        context: dict[str, Any] = {"title": title, "message": message}
        if self._bus is not None:
            self._bus.publish("ui.dialog.alert", dict(context), source="ui")
        if self._handler is not None:
            self._handler("alert", context)
