"""Event models and wildcard publish-subscribe message bus."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from pydantic import Field

from jlceda.core.errors import ValidationError
from jlceda.core.models import JlcBaseModel
from jlceda.core.validation import require_non_empty_str, require_uuid


class SYS_Event(JlcBaseModel):
    """Structured event published over SYS_MessageBus."""

    event_id: str
    topic: str
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: str
    source: str = "sys"


def _topic_matches(pattern: str, topic: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("*"):
        return topic.startswith(pattern[:-1])
    return topic == pattern


class SYS_MessageBus:
    """In-process publish-subscribe message bus with bounded history."""

    def __init__(self, max_history: int = 500) -> None:
        if isinstance(max_history, bool) or not isinstance(max_history, int) or max_history < 0:
            raise ValidationError(
                f"max_history must be an integer >= 0, got {max_history!r}"
            )
        self._max_history = max_history
        self._history: deque[SYS_Event] = deque(maxlen=max_history)
        self._subscriptions: dict[str, tuple[str, Callable[[SYS_Event], None]]] = {}

    def subscribe(self, topic: str, handler: Callable[[SYS_Event], None]) -> str:
        """Subscribe a callback to an exact topic or trailing wildcard (e.g. 'dmt.*', '*')."""
        require_non_empty_str(topic, "topic")
        if not callable(handler):
            raise ValidationError("handler must be callable")
        sub_id = require_uuid()
        self._subscriptions[sub_id] = (topic, handler)
        return sub_id

    def unsubscribe(self, subscription_id: str) -> bool:
        """Remove a subscription by its ID; returns True if removed."""
        require_non_empty_str(subscription_id, "subscription_id")
        return self._subscriptions.pop(subscription_id, None) is not None

    def publish(
        self,
        topic: str,
        payload: dict[str, Any] | None = None,
        source: str = "sys",
    ) -> SYS_Event:
        """Publish an event to matching subscribers and record it in history."""
        require_non_empty_str(topic, "topic")
        require_non_empty_str(source, "source")
        if payload is not None and not isinstance(payload, dict):
            raise ValidationError("payload must be a dictionary or None")
        event = SYS_Event(
            event_id=require_uuid(),
            topic=topic,
            payload=dict(payload) if payload is not None else {},
            timestamp=datetime.now(timezone.utc).isoformat(),
            source=source,
        )
        if self._max_history > 0:
            self._history.append(event)
        for pattern, handler in list(self._subscriptions.values()):
            if _topic_matches(pattern, topic):
                handler(event)
        return event

    def get_history(self, topic: str | None = None, limit: int = 50) -> list[SYS_Event]:
        """Retrieve recent events optionally filtered by topic or wildcard pattern."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValidationError(f"limit must be an integer >= 0, got {limit!r}")
        events = list(self._history)
        if topic is not None:
            require_non_empty_str(topic, "topic")
            events = [ev for ev in events if _topic_matches(topic, ev.topic)]
        if limit == 0:
            return []
        return events[-limit:]

    def clear_history(self) -> None:
        """Clear all recorded events from history."""
        self._history.clear()
