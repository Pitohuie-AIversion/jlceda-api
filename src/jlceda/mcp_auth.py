"""Multi-user authentication, RBAC scoping, rate limiting, sandboxing, and audit logging for HTTP MCP."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jlceda.core.errors import ValidationError

ALL_SCOPES: frozenset[str] = frozenset({"read", "design", "mfg", "live", "admin", "*"})
DEFAULT_ADMIN_SCOPES: frozenset[str] = frozenset({"read", "design", "mfg", "live", "admin"})
PATH_FIELDS: tuple[str, ...] = (
    "project_path",
    "src_path",
    "dst_path",
    "output_path",
    "output_csv",
    "output_dir",
    "report_path",
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_MAX_RATE_KEYS = 10_000
_RATE_WINDOW_SECONDS = 60.0
_MIN_TOKEN_CHARS = 12


def _normalize_scope_set(scopes: Sequence[str] | frozenset[str]) -> frozenset[str]:
    if isinstance(scopes, (str, bytes)):
        raise ValidationError("scopes must be a collection of scope strings, not a bare string")
    normalized: set[str] = set()
    for raw in scopes:
        if not isinstance(raw, str) or not raw.strip():
            raise ValidationError(f"Invalid empty scope entry: {raw!r}")
        item = raw.strip().lower()
        if item not in ALL_SCOPES:
            raise ValidationError(
                f"Unknown scope {raw!r}; allowed scopes are {sorted(ALL_SCOPES)}"
            )
        normalized.add(item)
    if not normalized:
        raise ValidationError("At least one scope must be specified")
    return frozenset(normalized)


def _parse_expires_at(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValidationError("expires_at must be a Unix timestamp or ISO-8601 string")
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            raise ValidationError("expires_at timestamp must be positive")
        return ts
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValidationError(f"Invalid ISO-8601 expires_at value: {value!r}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    raise ValidationError(f"Unsupported expires_at type: {type(value).__name__}")


def _validate_token_hash(token_hash: str) -> str:
    if not isinstance(token_hash, str) or not token_hash.strip():
        raise ValidationError("token_sha256 must be a non-empty hash string")
    clean = token_hash.strip()
    if clean.lower().startswith("sha256:"):
        digest = clean[7:].lower()
        if not _SHA256_HEX_RE.match(digest):
            raise ValidationError("Invalid sha256 token hash; expected 64 lowercase hex chars")
        return digest
    if clean.startswith("pbkdf2_sha256$"):
        parts = clean.split("$")
        if len(parts) != 4:
            raise ValidationError("Invalid pbkdf2_sha256 hash format")
        _, iters_s, salt_hex, digest_hex = parts
        try:
            iters = int(iters_s)
        except ValueError as exc:
            raise ValidationError("Invalid pbkdf2_sha256 iteration count") from exc
        if iters < 10_000 or iters > 2_000_000:
            raise ValidationError("pbkdf2_sha256 iterations must be in [10000, 2000000]")
        try:
            bytes.fromhex(salt_hex)
            digest_bytes = bytes.fromhex(digest_hex)
        except ValueError as exc:
            raise ValidationError("pbkdf2_sha256 salt and digest must be valid hex") from exc
        if len(salt_hex) < 16 or len(digest_bytes) != 32:
            raise ValidationError("pbkdf2_sha256 salt must be >= 8 bytes and digest 32 bytes")
        return f"pbkdf2_sha256${iters}${salt_hex.lower()}${digest_hex.lower()}"
    lowered = clean.lower()
    if _SHA256_HEX_RE.match(lowered):
        return lowered
    raise ValidationError(
        "Unsupported token_sha256 format; expected 64-hex SHA-256 digest or pbkdf2_sha256$..."
    )


def hash_api_token(
    raw_token: str,
    *,
    algorithm: str = "sha256",
    iterations: int = 200_000,
) -> str:
    """Hash a raw Bearer API token for storage in users JSON config."""
    if not isinstance(raw_token, str) or not raw_token.strip():
        raise ValidationError("raw_token must be a non-empty string")
    algo = algorithm.strip().lower()
    encoded = raw_token.encode("utf-8")
    if algo == "sha256":
        return hashlib.sha256(encoded).hexdigest()
    if algo == "pbkdf2_sha256":
        if iterations < 10_000 or iterations > 2_000_000:
            raise ValidationError("iterations must be in [10000, 2000000]")
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", encoded, salt, iterations)
        return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"
    raise ValidationError(f"Unsupported hash algorithm: {algorithm!r}")


def _verify_token_hash(raw_token: str, expected_hash: str, raw_sha256_hex: str) -> bool:
    if expected_hash.startswith("pbkdf2_sha256$"):
        _, iters_s, salt_hex, digest_hex = expected_hash.split("$")
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            raw_token.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iters_s),
        ).hex()
        return hmac.compare_digest(derived.encode("ascii"), digest_hex.encode("ascii"))
    return hmac.compare_digest(raw_sha256_hex.encode("ascii"), expected_hash.encode("ascii"))


@dataclass(frozen=True)
class JlcEdaAuthUser:
    """Authenticated API key identity and authorization policy (never holds raw tokens)."""

    user_id: str
    key_id: str
    token_sha256: str
    scopes: frozenset[str]
    workspace_root: Path | None = None
    expires_at: float | None = None
    revoked: bool = False
    rate_limit_rpm: int | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, str) or not _USER_ID_RE.match(self.user_id):
            raise ValidationError(
                f"Invalid user_id {self.user_id!r}; use 1-128 chars from [A-Za-z0-9._:@-]"
            )
        if not isinstance(self.key_id, str) or not _USER_ID_RE.match(self.key_id):
            raise ValidationError(
                f"Invalid key_id {self.key_id!r}; use 1-128 chars from [A-Za-z0-9._:@-]"
            )
        object.__setattr__(self, "token_sha256", _validate_token_hash(self.token_sha256))
        object.__setattr__(self, "scopes", _normalize_scope_set(self.scopes))
        if self.workspace_root is not None:
            resolved = Path(self.workspace_root).expanduser().resolve(strict=False)
            object.__setattr__(self, "workspace_root", resolved)
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", _parse_expires_at(self.expires_at))
        if not isinstance(self.revoked, bool):
            raise ValidationError("revoked must be a bool")
        if self.rate_limit_rpm is not None:
            if (
                isinstance(self.rate_limit_rpm, bool)
                or not isinstance(self.rate_limit_rpm, int)
                or self.rate_limit_rpm <= 0
            ):
                raise ValidationError("rate_limit_rpm must be a positive integer")

    def __repr__(self) -> str:
        return (
            f"JlcEdaAuthUser(user_id={self.user_id!r}, key_id={self.key_id!r}, "
            f"scopes={sorted(self.scopes)!r}, revoked={self.revoked!r}, "
            f"sandboxed={self.workspace_root is not None!r})"
        )

    def has_scope(self, required: str) -> bool:
        clean = required.strip().lower()
        if "admin" in self.scopes or "*" in self.scopes:
            return True
        return clean in self.scopes

    def is_expired(self, *, now: float | None = None) -> bool:
        if self.expires_at is None:
            return False
        current = time.time() if now is None else now
        return current >= self.expires_at

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "key_id": self.key_id,
            "scopes": sorted(self.scopes),
            "workspace_root": str(self.workspace_root) if self.workspace_root is not None else None,
            "expires_at": self.expires_at,
            "revoked": self.revoked,
            "rate_limit_rpm": self.rate_limit_rpm,
            "description": self.description,
        }


def generate_user_entry(
    user_id: str,
    *,
    scopes: Sequence[str] = ("read", "design", "mfg"),
    key_id: str | None = None,
    workspace_root: str | Path | None = None,
    expires_at: str | float | None = None,
    rate_limit_rpm: int | None = None,
    description: str = "",
    token: str | None = None,
    algorithm: str = "sha256",
) -> tuple[str, dict[str, Any]]:
    """Create a one-time raw Bearer token and its hashed users-file JSON entry."""
    raw_token = token if token is not None else f"jlceda_{secrets.token_urlsafe(32)}"
    if len(raw_token.strip()) < _MIN_TOKEN_CHARS:
        raise ValidationError(f"API token must be at least {_MIN_TOKEN_CHARS} characters long")
    norm_scopes = sorted(_normalize_scope_set(scopes))
    effective_key_id = key_id if key_id is not None else f"{user_id}-{secrets.token_hex(4)}"
    parsed_exp = _parse_expires_at(expires_at)
    # Validate user schema upfront before returning credentials.
    user = JlcEdaAuthUser(
        user_id=user_id,
        key_id=effective_key_id,
        token_sha256=hash_api_token(raw_token, algorithm=algorithm),
        scopes=frozenset(norm_scopes),
        workspace_root=Path(workspace_root) if workspace_root is not None else None,
        expires_at=parsed_exp,
        revoked=False,
        rate_limit_rpm=rate_limit_rpm,
        description=description,
    )
    entry: dict[str, Any] = {
        "user_id": user.user_id,
        "key_id": user.key_id,
        "token_sha256": user.token_sha256,
        "scopes": norm_scopes,
        "revoked": False,
    }
    if workspace_root is not None:
        entry["workspace_root"] = str(workspace_root)
    if expires_at is not None:
        entry["expires_at"] = expires_at
    if rate_limit_rpm is not None:
        entry["rate_limit_rpm"] = rate_limit_rpm
    if description:
        entry["description"] = description
    return raw_token, entry


def init_users_config_file(
    output_path: Path | str,
    *,
    admin_user_id: str = "admin",
    scopes: Sequence[str] = tuple(sorted(DEFAULT_ADMIN_SCOPES)),
    workspace_root: str | Path | None = None,
    expires_at: str | float | None = None,
    rate_limit_rpm: int = 120,
    algorithm: str = "sha256",
    overwrite: bool = False,
) -> tuple[Path, str, str]:
    """Write a starter multi-user auth config JSON and return ``(path, key_id, raw_token)``."""
    dest = Path(output_path)
    if dest.exists() and not overwrite:
        raise ValidationError(
            f"Auth config file already exists: {dest}. Choose a new path or pass overwrite=True."
        )
    raw_token, entry = generate_user_entry(
        admin_user_id,
        scopes=scopes,
        workspace_root=workspace_root,
        expires_at=expires_at,
        rate_limit_rpm=rate_limit_rpm,
        description="Initial bootstrap administrator key",
        algorithm=algorithm,
    )
    payload = {
        "version": 1,
        "users": [entry],
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    dest.write_text(content, encoding="utf-8")
    try:
        os.chmod(dest, 0o600)
    except OSError:
        return dest, entry["key_id"], raw_token
    return dest, entry["key_id"], raw_token


def _parse_user_entry(entry: Any, index: int) -> JlcEdaAuthUser:
    if not isinstance(entry, dict):
        raise ValidationError(f"users[{index}] must be a JSON object")
    if "token" in entry or "raw_token" in entry or "secret" in entry:
        raise ValidationError(
            f"users[{index}] must not contain plaintext token/secret; store token_sha256 instead"
        )
    user_id = entry.get("user_id")
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValidationError(f"users[{index}].user_id is required")
    key_id = entry.get("key_id") or user_id
    token_hash = entry.get("token_sha256")
    if token_hash is None:
        raise ValidationError(f"users[{index}].token_sha256 is required")
    scopes = entry.get("scopes")
    if scopes is None:
        raise ValidationError(f"users[{index}].scopes is required")
    ws_raw = entry.get("workspace_root")
    ws_path: Path | None = None
    if ws_raw is not None:
        if not isinstance(ws_raw, str) or not ws_raw.strip():
            raise ValidationError(f"users[{index}].workspace_root must be a non-empty string")
        ws_path = Path(ws_raw.strip())
    return JlcEdaAuthUser(
        user_id=user_id.strip(),
        key_id=str(key_id).strip(),
        token_sha256=str(token_hash),
        scopes=scopes,
        workspace_root=ws_path,
        expires_at=entry.get("expires_at"),
        revoked=bool(entry.get("revoked", False)),
        rate_limit_rpm=entry.get("rate_limit_rpm"),
        description=str(entry.get("description") or ""),
    )


class ApiKeyStore:
    """Thread-safe multi-user API key store supporting hashed SHA-256 / PBKDF2 secrets."""

    def __init__(
        self,
        users: Sequence[JlcEdaAuthUser],
        *,
        source_path: Path | None = None,
    ) -> None:
        if not users:
            raise ValidationError("ApiKeyStore requires at least one user entry")
        seen_keys: set[str] = set()
        validated: list[JlcEdaAuthUser] = []
        for user in users:
            if user.key_id in seen_keys:
                raise ValidationError(f"Duplicate key_id in auth config: {user.key_id!r}")
            seen_keys.add(user.key_id)
            validated.append(user)
        self._lock = threading.Lock()
        self._users: tuple[JlcEdaAuthUser, ...] = tuple(validated)
        self._source_path = source_path

    @classmethod
    def from_users(cls, users: Sequence[JlcEdaAuthUser]) -> ApiKeyStore:
        return cls(users)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], *, source_path: Path | None = None) -> ApiKeyStore:
        if not isinstance(payload, Mapping):
            raise ValidationError("Auth config root must be a JSON object")
        version = payload.get("version", 1)
        if version != 1:
            raise ValidationError(f"Unsupported auth config version: {version!r}")
        raw_users = payload.get("users")
        if not isinstance(raw_users, list) or not raw_users:
            raise ValidationError("Auth config must contain a non-empty 'users' array")
        parsed = [_parse_user_entry(item, idx) for idx, item in enumerate(raw_users)]
        return cls(parsed, source_path=source_path)

    @classmethod
    def from_json_file(cls, path: Path | str) -> ApiKeyStore:
        config_path = Path(path)
        if not config_path.is_file():
            raise ValidationError(f"Auth config file does not exist: {config_path}")
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValidationError(f"Failed to read auth config {config_path}: {exc}") from exc
        return cls.from_dict(payload, source_path=config_path)

    @classmethod
    def single_token(cls, raw_token: str, *, user_id: str = "default") -> ApiKeyStore:
        if not isinstance(raw_token, str) or not raw_token.strip():
            raise ValidationError("auth_token must not be empty or whitespace")
        user = JlcEdaAuthUser(
            user_id=user_id,
            key_id=f"{user_id}-single",
            token_sha256=hash_api_token(raw_token, algorithm="sha256"),
            scopes=DEFAULT_ADMIN_SCOPES,
            description="Single-token compatibility identity",
        )
        return cls([user])

    def reload(self) -> int:
        """Reload users atomically from ``source_path`` and return the loaded entry count."""
        if self._source_path is None:
            raise ValidationError("ApiKeyStore has no source_path to reload from")
        fresh = ApiKeyStore.from_json_file(self._source_path)
        with self._lock:
            self._users = fresh._users
            return len(self._users)

    def list_users(self) -> list[dict[str, Any]]:
        """Return redacted public metadata for all configured users."""
        with self._lock:
            return [u.to_public_dict() for u in self._users]

    def authenticate(
        self,
        raw_token: str,
        *,
        now: float | None = None,
    ) -> tuple[JlcEdaAuthUser | None, str]:
        """Validate a raw Bearer token in constant time across configured entries."""
        if not raw_token:
            return None, "missing"
        raw_sha256_hex = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with self._lock:
            snapshot = self._users

        matched: JlcEdaAuthUser | None = None
        for user in snapshot:
            if _verify_token_hash(raw_token, user.token_sha256, raw_sha256_hex):
                matched = user
        if matched is None:
            return None, "invalid"
        if matched.revoked:
            return None, "revoked"
        if matched.is_expired(now=now):
            return None, "expired"
        return matched, "ok"


def required_scope_for_tool(tool_name: str, arguments: Mapping[str, Any] | None = None) -> str:
    """Return the minimum RBAC scope required to invoke an MCP tool with given arguments."""
    args = arguments if isinstance(arguments, Mapping) else {}
    if tool_name in (
        "jlceda_catalog",
        "jlceda_verify_manifest",
        "jlceda_search_parts",
        "jlceda_inspect_project",
        "jlceda_run_erc",
        "jlceda_run_drc",
    ):
        return "read"
    if tool_name == "jlceda_fetch_lcsc_part":
        if args.get("import_to_custom_library") or args.get("project_path") or args.get("output_path"):
            return "design"
        return "read"
    if tool_name == "jlceda_fetch_lcsc_footprint":
        if args.get("project_path") or args.get("output_path"):
            return "design"
        return "read"
    if tool_name == "jlceda_export_spice":
        return "design" if args.get("output_path") else "read"
    if tool_name == "jlceda_length_tuning":
        if args.get("output_path") or args.get("tune_net"):
            return "design"
        return "read"
    if tool_name in (
        "jlceda_define_part",
        "jlceda_convert_project",
        "jlceda_create_project",
        "jlceda_autoroute",
        "jlceda_panelize",
    ):
        return "design"
    if tool_name == "jlceda_export_and_verify_mfg":
        if bool(args.get("verify_only")) and not args.get("report_path"):
            return "read"
        return "mfg"
    if tool_name in ("jlceda_export_step", "jlceda_export_viewer", "jlceda_export_sch_viewer"):
        return "mfg"
    if tool_name == "jlceda_quote_bom":
        return "mfg" if args.get("output_csv") else "read"
    if tool_name == "jlceda_live_desktop":
        return "live"
    return "admin"


def is_tool_visible_for_user(tool_name: str, user: JlcEdaAuthUser) -> bool:
    """Return True if the user holds the base scope required to discover a tool."""
    return user.has_scope(required_scope_for_tool(tool_name, {}))


def _is_within_root(candidate: Path, root_resolved: Path) -> bool:
    try:
        candidate.relative_to(root_resolved)
        return True
    except ValueError:
        return False


def enforce_workspace_sandbox(
    workspace_root: Path,
    tool_args: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and canonicalize all path fields in ``tool_args`` within ``workspace_root``."""
    root_resolved = workspace_root.expanduser().resolve(strict=False)
    sanitized: dict[str, Any] = dict(tool_args)
    for field in PATH_FIELDS:
        if field not in sanitized or sanitized[field] is None:
            continue
        raw_val = sanitized[field]
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise ValidationError(f"Sandbox rejected invalid path for {field!r}")
        if "\x00" in raw_val:
            raise ValidationError(f"Sandbox rejected null byte in {field!r}")
        raw_path = Path(raw_val.strip())
        if raw_val.strip().startswith("~"):
            raise ValidationError(f"Sandbox rejected tilde expansion in {field!r}")
        combined = raw_path if raw_path.is_absolute() else (root_resolved / raw_path)
        resolved = combined.resolve(strict=False)
        if not _is_within_root(resolved, root_resolved):
            raise ValidationError(
                f"Forbidden: path for {field!r} escapes user workspace_root",
                code="SANDBOX_VIOLATION",
            )
        # Also reject intermediate symlinks pointing outside workspace_root even if target doesn't exist yet.
        probe = combined
        while True:
            if probe.is_symlink():
                target = probe.resolve(strict=False)
                if not _is_within_root(target, root_resolved):
                    raise ValidationError(
                        f"Forbidden: symlink in {field!r} escapes user workspace_root",
                        code="SANDBOX_VIOLATION",
                    )
            if probe == probe.parent or probe == root_resolved:
                break
            probe = probe.parent
        sanitized[field] = str(resolved)
    return sanitized


def normalize_origin(origin: str) -> str:
    """Normalize an HTTP(S) Origin string to ``scheme://host[:port]``."""
    if not isinstance(origin, str) or not origin.strip():
        raise ValidationError("Origin must be a non-empty string")
    clean = origin.strip()
    if any(ch.isspace() for ch in clean):
        raise ValidationError(f"Origin must not contain whitespace: {origin!r}")
    parsed = urlsplit(clean)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValidationError(f"Origin scheme must be http or https: {origin!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError(f"Origin must not contain credentials: {origin!r}")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValidationError(f"Origin must not contain path, query, or fragment: {origin!r}")
    hostname = parsed.hostname
    if not hostname:
        raise ValidationError(f"Origin missing hostname: {origin!r}")
    host_l = hostname.lower()
    if ":" in host_l:
        host_fmt = f"[{host_l}]"
    else:
        host_fmt = host_l
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError(f"Origin has invalid port: {origin!r}") from exc
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host_fmt}"
    return f"{scheme}://{host_fmt}:{port}"


def normalize_host_pattern(pattern: str) -> str:
    """Normalize an allowed HTTP ``Host`` header pattern (exact host or ``*.domain.tld``)."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValidationError("Host pattern must be a non-empty string")
    clean = pattern.strip().lower()
    if any(ch.isspace() for ch in clean) or "/" in clean or "?" in clean or "#" in clean:
        raise ValidationError(f"Invalid host pattern: {pattern!r}")
    if clean.startswith("*."):
        suffix = clean[2:]
        if not suffix or "." not in suffix or "*" in suffix:
            raise ValidationError(f"Invalid wildcard host pattern: {pattern!r}")
        return clean
    if "*" in clean:
        raise ValidationError(f"Unsupported wildcard host pattern: {pattern!r}")
    if clean.startswith("[") and clean.endswith("]"):
        inner = clean[1:-1]
        ipaddress.ip_address(inner)
        return inner
    return extract_hostname_from_host_header(clean)


def extract_hostname_from_host_header(host_header: str) -> str:
    """Extract normalized lowercase hostname (without port) from an HTTP Host header."""
    clean = host_header.strip().lower()
    if not clean:
        return ""
    if clean.startswith("["):
        end = clean.find("]")
        if end == -1:
            return ""
        return clean[1:end]
    if clean.count(":") == 1:
        host_part, port_part = clean.split(":", 1)
        if port_part.isdigit():
            return host_part
        return ""
    if clean.count(":") > 1:
        try:
            ipaddress.ip_address(clean)
            return clean
        except ValueError:
            return ""
    return clean


def matches_host_pattern(host_header: str, allowed_patterns: frozenset[str]) -> bool:
    """Return True if an HTTP Host header matches one of ``allowed_patterns``."""
    hostname = extract_hostname_from_host_header(host_header)
    if not hostname:
        return False
    for pattern in allowed_patterns:
        if pattern.startswith("*."):
            suffix = pattern[1:]  # keeps leading dot
            if hostname.endswith(suffix) and len(hostname) > len(suffix):
                return True
        elif hostname == pattern:
            return True
    return False


class SlidingWindowRateLimiter:
    """Thread-safe per-key sliding-window rate limiter (requests per 60 seconds)."""

    def __init__(self, *, window_seconds: float = _RATE_WINDOW_SECONDS) -> None:
        self._window = float(window_seconds)
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str, limit_rpm: int) -> tuple[bool, int]:
        if limit_rpm <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            if len(self._hits) > _MAX_RATE_KEYS:
                stale_keys = [
                    k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff
                ]
                for stale in stale_keys:
                    del self._hits[stale]
            dq = self._hits.get(key)
            if dq is None:
                dq = deque()
                self._hits[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit_rpm:
                retry_after = max(1, int(dq[0] + self._window - now) + 1)
                return False, retry_after
            dq.append(now)
            return True, 0


class AuditLogger:
    """Thread-safe structured JSONL audit logger that never records credentials or raw args."""

    def __init__(
        self,
        log_path: Path | str | None = None,
        sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._log_path = Path(log_path) if log_path is not None else None
        self._sink = sink
        self._lock = threading.Lock()
        if self._log_path is not None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def enabled(self) -> bool:
        return self._log_path is not None or self._sink is not None

    def record(
        self,
        event: str,
        *,
        status: int,
        outcome: str,
        client_ip: str | None = None,
        user: JlcEdaAuthUser | None = None,
        method: str | None = None,
        tool: str | None = None,
        arg_keys: Sequence[str] | None = None,
        session_id: str | None = None,
        error_code: str | int | None = None,
        duration_ms: float | None = None,
        reason: str | None = None,
    ) -> None:
        if not self.enabled:
            return
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "status": status,
            "outcome": outcome,
        }
        if client_ip:
            entry["client_ip"] = client_ip
        if user is not None:
            entry["user_id"] = user.user_id
            entry["key_id"] = user.key_id
        if method:
            entry["method"] = method
        if tool:
            entry["tool"] = tool
        if arg_keys is not None:
            entry["arg_keys"] = sorted(str(k) for k in arg_keys)
        if session_id:
            entry["session_id"] = session_id[:16]
        if error_code is not None:
            entry["error_code"] = error_code
        if duration_ms is not None:
            entry["duration_ms"] = round(float(duration_ms), 2)
        if reason:
            entry["reason"] = reason

        if self._log_path is not None:
            line = json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n"
            with self._lock:
                with self._log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
        if self._sink is not None:
            self._sink(entry)
