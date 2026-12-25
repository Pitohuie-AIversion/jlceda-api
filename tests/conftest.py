"""Shared pytest configuration for portable non-elevated Windows runs."""

from __future__ import annotations

import atexit
import getpass
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from typing import Any

import pytest
from _pytest.cacheprovider import Cache
from _pytest.tmpdir import TempPathFactory

_FALLBACK_CLEANUP_DIRS: list[Path] = []
_ATEXIT_REGISTERED = False


def _cleanup_fallback_dirs() -> None:
    while _FALLBACK_CLEANUP_DIRS:
        target = _FALLBACK_CLEANUP_DIRS.pop()
        try:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            pass


def _probe_dir_writable(target: Path) -> bool:
    """Return True if *target* (or its parent if absent) is readable and writable."""
    probe_name = f".jlceda-probe-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        if target.exists():
            with os.scandir(target) as it:
                next(it, None)
            probe_dir = target / probe_name
            probe_dir.mkdir()
            probe_dir.rmdir()
            return True
        parent = target.parent
        if not parent.exists():
            return False
        probe_dir = parent / probe_name
        probe_dir.mkdir()
        probe_dir.rmdir()
        return True
    except OSError:
        return False


def _probe_cache_dir_writable(cache_dir: Path) -> bool:
    """Return True if pytest can create and write files inside *cache_dir*/v/cache."""
    probe_name = f".jlceda-cache-probe-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        v_cache = cache_dir / "v" / "cache"
        v_cache.mkdir(parents=True, exist_ok=True)
        probe_file = v_cache / probe_name
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink()
        return True
    except OSError:
        return False


def _ensure_cleanup_registered(path: Path) -> None:
    global _ATEXIT_REGISTERED
    if path not in _FALLBACK_CLEANUP_DIRS:
        _FALLBACK_CLEANUP_DIRS.append(path)
    if not _ATEXIT_REGISTERED:
        atexit.register(_cleanup_fallback_dirs)
        _ATEXIT_REGISTERED = True


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    if os.environ.get("JLCEDA_LIVE_TEST") != "1":
        os.environ.setdefault("JLCEDA_LCSC_OFFLINE", "1")

    # 1. Ensure .venv/Scripts (or current interpreter bin dir) leads PATH so
    # subprocesses invoking "jlceda" or "jlceda-mcp" never hit global Anaconda residue.
    scripts_dir = str(Path(sys.executable).parent)
    current_path = os.environ.get("PATH", "")
    parts = [p for p in current_path.split(os.pathsep) if p]
    norm_scripts = os.path.normcase(os.path.normpath(scripts_dir))
    if not parts or os.path.normcase(os.path.normpath(parts[0])) != norm_scripts:
        filtered = [
            p for p in parts if os.path.normcase(os.path.normpath(p)) != norm_scripts
        ]
        os.environ["PATH"] = os.pathsep.join([scripts_dir, *filtered])

    session_root: Path | None = None

    # 2. Fallback basetemp when pytest-of-<user> is inaccessible (WinError 5).
    if config.option.basetemp is None:
        from_env = os.environ.get("PYTEST_DEBUG_TEMPROOT")
        temproot = Path(from_env or tempfile.gettempdir()).resolve()
        user = getpass.getuser() or "unknown"
        candidate_root = temproot / f"pytest-of-{user}"
        if not _probe_dir_writable(candidate_root):
            session_root = Path(tempfile.mkdtemp(prefix="jlceda-pytest-"))
            _ensure_cleanup_registered(session_root)
            fallback_basetemp = session_root / "basetemp"
            os.environ["PYTEST_DEBUG_TEMPROOT"] = str(session_root)
            config.option.basetemp = fallback_basetemp
            config._tmp_path_factory = TempPathFactory.from_config(
                config, _ispytest=True
            )

    # 3. Fallback cache_dir when .pytest_cache is inaccessible/non-writable.
    try:
        cache_dir = Cache.cache_dir_from_config(config, _ispytest=True)
        cache_ok = _probe_cache_dir_writable(cache_dir)
    except OSError:
        cache_ok = False

    if not cache_ok:
        if session_root is not None:
            fallback_cache = session_root / "cache"
            fallback_cache.mkdir(parents=True, exist_ok=True)
        else:
            fallback_cache = Path(tempfile.mkdtemp(prefix="jlceda-pytest-cache-"))
            _ensure_cleanup_registered(fallback_cache)
        config._inicache["cache_dir"] = str(fallback_cache)
        if getattr(config, "cache", None) is not None:
            config.cache = Cache(fallback_cache, config, _ispytest=True)


def pytest_unconfigure(config: pytest.Config) -> None:
    _cleanup_fallback_dirs()


@pytest.fixture(autouse=True)
def _enforce_lcsc_offline_in_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block un-mocked live LCSC/EasyEDA HTTP calls during pytest unless JLCEDA_LIVE_TEST=1."""
    if os.environ.get("JLCEDA_LIVE_TEST") == "1":
        return

    monkeypatch.setenv("JLCEDA_LCSC_OFFLINE", "1")
    from jlceda.core.errors import OnlineFetchError
    import jlceda.lib.lcsc_online as lcsc_online_mod

    def _blocked_http_request(
        method: str,
        url: str,
        headers: Any,
        body: Any,
        timeout: float,
    ) -> Any:
        raise OnlineFetchError(
            "Offline mode enforced by pytest conftest (JLCEDA_LCSC_OFFLINE=1)",
            code="NETWORK_ERROR",
            details={"url": url},
        )

    monkeypatch.setattr(lcsc_online_mod, "default_http_request", _blocked_http_request)
