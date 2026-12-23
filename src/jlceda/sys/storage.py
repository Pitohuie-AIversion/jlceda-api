"""Atomic JSON key-value persistent storage for jlceda."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from jlceda.core.errors import ValidationError
from jlceda.core.validation import require_non_empty_str


def _reject_json_constant(constant: str) -> Any:
    raise ValidationError(f"Non-finite JSON constant is not allowed: {constant}")


def _replace_with_retry(src: str | Path, dst: str | Path, retries: int = 5) -> None:
    """Atomically replace dst with src, retrying transient Windows PermissionError locks."""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(0.02 * (attempt + 1))


class SYS_Storage:
    """Persistent or in-memory key-value store with atomic UTF-8 JSON writes."""

    def __init__(self, storage_path: Path | str | None = None) -> None:
        self._data: dict[str, Any] = {}
        self._path: Path | None = None
        if storage_path is not None:
            resolved = Path(storage_path).resolve()
            if resolved.exists():
                if resolved.is_dir():
                    raise ValidationError(
                        f"Storage path is a directory: {resolved}",
                        details={"path": str(resolved)},
                    )
                raw = resolved.read_text(encoding="utf-8")
                try:
                    loaded = json.loads(raw, parse_constant=_reject_json_constant)
                except json.JSONDecodeError as exc:
                    raise ValidationError(
                        f"Malformed JSON in storage file {resolved}: {exc}"
                    ) from exc
                if not isinstance(loaded, dict):
                    raise ValidationError(
                        f"Storage JSON root must be an object, got {type(loaded).__name__}"
                    )
                self._data = loaded
            self._path = resolved

    def _serialize(self, payload: Any) -> str:
        try:
            return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"Storage value is not valid finite JSON: {exc}"
            ) from exc

    def _persist(self) -> None:
        serialized = self._serialize(self._data)
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=self._path.parent,
                delete=False,
                encoding="utf-8",
                suffix=".tmp",
            ) as tmp_file:
                tmp_name = tmp_file.name
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            _replace_with_retry(tmp_name, self._path)
            tmp_name = None
        finally:
            if tmp_name is not None and os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def set_item(self, key: str, value: Any) -> None:
        """Store a JSON-serializable value under a non-empty key."""
        require_non_empty_str(key, "key")
        serialized_value = self._serialize(value)
        parsed_copy = json.loads(serialized_value, parse_constant=_reject_json_constant)
        previous = self._data.get(key)
        had_key = key in self._data
        self._data[key] = parsed_copy
        try:
            self._persist()
        except Exception:
            if had_key:
                self._data[key] = previous
            else:
                self._data.pop(key, None)
            raise

    def get_item(self, key: str, default: Any = None) -> Any:
        """Retrieve a deep copy of the value for key, or default if missing."""
        require_non_empty_str(key, "key")
        if key not in self._data:
            return default
        return copy.deepcopy(self._data[key])

    def remove_item(self, key: str) -> bool:
        """Delete key from storage; returns True if key existed."""
        require_non_empty_str(key, "key")
        if key not in self._data:
            return False
        previous = self._data.pop(key)
        try:
            self._persist()
        except Exception:
            self._data[key] = previous
            raise
        return True

    def has_key(self, key: str) -> bool:
        """Return True if key exists in storage."""
        require_non_empty_str(key, "key")
        return key in self._data

    def keys(self, prefix: str = "") -> list[str]:
        """Return sorted keys matching prefix."""
        if not isinstance(prefix, str):
            raise ValidationError("prefix must be a string")
        return sorted(k for k in self._data if k.startswith(prefix))

    def clear(self) -> None:
        """Remove all entries from storage and persist."""
        snapshot = dict(self._data)
        self._data.clear()
        try:
            self._persist()
        except Exception:
            self._data.update(snapshot)
            raise
