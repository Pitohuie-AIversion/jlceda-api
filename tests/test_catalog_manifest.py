"""Tests for jlceda.catalog, AST stub detection, manifest verification, and docs sync."""

from __future__ import annotations

from pathlib import Path

import pytest

from jlceda import INTERFACE_CATALOG, CatalogEntry, eda, get_interface_catalog, verify_manifest
from jlceda.catalog import _scan_ast_stubs, render_interface_catalog_markdown
from jlceda.core.errors import ValidationError


def test_catalog_covers_all_domains_with_unique_ids() -> None:
    entries = eda.catalog()
    assert len(entries) == len(INTERFACE_CATALOG)
    assert len(entries) >= 180

    domains = {entry.domain for entry in entries}
    assert domains == {"eda", "sys", "dmt", "lib", "sch", "pcb"}

    ids = [entry.interface_id for entry in entries]
    assert len(ids) == len(set(ids))

    for dom in domains:
        filtered = get_interface_catalog(domain=dom)
        assert filtered
        assert all(isinstance(item, CatalogEntry) and item.domain == dom for item in filtered)

    with pytest.raises(ValidationError):
        get_interface_catalog(domain="   ")


def test_verify_manifest_strict_passes_with_zero_stubs() -> None:
    report = verify_manifest(strict=True)
    assert report["ok"] is True
    assert report["verified_entries"] == report["total_entries"]
    assert report["missing"] == []
    assert report["signature_mismatches"] == []
    assert report["stubs"] == []
    assert report["missing_eda_attrs"] == []
    assert report["duplicate_interface_ids"] == []
    assert eda.verify_manifest(strict=True) == report


def test_ast_stub_detector_catches_stubs_and_ignores_valid_classes(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        '''
class DataModelPass:
    pass

def real_func(x: int) -> int:
    """Real function."""
    return x + 1

def stub_pass() -> None:
    """Docstring only."""
    pass

def stub_ellipsis() -> None:
    ...

def stub_not_implemented() -> None:
    raise NotImplementedError("todo")

async def stub_empty() -> None:
    """Empty after docstring."""
''',
        encoding="utf-8",
    )
    found = _scan_ast_stubs(tmp_path)
    flagged_names = {item["function"]: item["reason"] for item in found}
    assert "DataModelPass" not in flagged_names
    assert "real_func" not in flagged_names
    assert set(flagged_names.keys()) == {
        "stub_pass",
        "stub_ellipsis",
        "stub_not_implemented",
        "stub_empty",
    }


def test_docs_interface_catalog_synchronized_with_eda_catalog() -> None:
    docs_path = Path(__file__).resolve().parent.parent / "docs" / "INTERFACE_CATALOG.md"
    assert docs_path.exists(), "docs/INTERFACE_CATALOG.md must exist"
    content = docs_path.read_text(encoding="utf-8")
    expected = render_interface_catalog_markdown()
    assert content == expected
    for entry in eda.catalog():
        assert f"`{entry.interface_id}`" in content
