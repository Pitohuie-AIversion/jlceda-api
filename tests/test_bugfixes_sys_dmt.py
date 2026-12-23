"""Regression tests for sys, dmt, catalog, and cli bug fixes (#11)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jlceda import EdaAPI, get_interface_catalog
from jlceda.cli import app
from jlceda.core.errors import ValidationError
from jlceda.dmt import DMT_Project
from jlceda.sys import SYS_Storage

runner = CliRunner()


def test_sys_storage_retries_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_path = tmp_path / "store.json"
    storage = SYS_Storage(store_path)

    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise PermissionError(13, "transient lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    storage.set_item("k", "v")
    assert attempts["count"] == 3
    assert SYS_Storage(store_path).get_item("k") == "v"


def test_sys_storage_reraises_persistent_permission_error_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_path = tmp_path / "store.json"
    storage = SYS_Storage(store_path)
    storage.set_item("existing", "ok")

    attempts = {"count": 0}

    def always_fail(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        raise PermissionError(13, "locked forever")

    monkeypatch.setattr(os, "replace", always_fail)
    with pytest.raises(PermissionError):
        storage.set_item("existing", "new")
    assert attempts["count"] == 5
    assert storage.get_item("existing") == "ok"


def test_dmt_project_save_retries_transient_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = DMT_Project()
    project.create_project("RetryProj")
    target = tmp_path / "retry.epro"

    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise PermissionError(13, "transient lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    saved = project.save_project(target)
    assert attempts["count"] == 3
    assert saved.exists()
    reopened = DMT_Project().open_project(saved)
    assert reopened.name == "RetryProj"


def test_catalog_and_cli_reject_invalid_domain() -> None:
    with pytest.raises(ValidationError, match="Unknown domain"):
        get_interface_catalog(domain="nope")

    api = EdaAPI()
    with pytest.raises(ValidationError, match="Unknown domain"):
        api.catalog(domain="invalid")

    res = runner.invoke(app, ["catalog", "--domain", "bad"])
    assert res.exit_code != 0
    assert "VALIDATION_ERROR" in res.output
