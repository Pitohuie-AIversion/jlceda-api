"""Opt-in read-only smoke tests against a live EasyEDA Pro desktop session.

Set ``JLCEDA_LIVE_TEST=1`` with EasyEDA Pro and ``SYS_RpcServer`` running on
``http://127.0.0.1:8765`` to execute these non-destructive probes.
"""

from __future__ import annotations

import os

import pytest

from jlceda import LiveEdaClient

_RUN_LIVE = os.environ.get("JLCEDA_LIVE_TEST") == "1"


@pytest.mark.live_desktop
@pytest.mark.skipif(
    not _RUN_LIVE,
    reason="Set JLCEDA_LIVE_TEST=1 to run live EasyEDA Pro desktop smoke tests",
)
def test_live_desktop_readonly_probe() -> None:
    bridge_url = os.environ.get("JLCEDA_LIVE_URL", "http://127.0.0.1:8765")
    with LiveEdaClient(base_url=bridge_url, timeout=10.0) as client:
        health = client.health()
        assert health.ok is True
        assert health.canvas_connected is True

        ping = client.ping()
        assert ping.ok is True
        assert ping.has_eda is True

        proj = client.get_project_info()
        assert proj is None or isinstance(proj.name, str)

        doc = client.get_current_document()
        if doc is not None:
            if doc.document_type == 1:
                comps = client.sch.get_components()
                assert isinstance(comps, list)
            elif doc.document_type == 3:
                layers_all = client.pcb.get_layers(enabled_only=False)
                assert len(layers_all) > 0
                layers_enabled = client.pcb.get_layers(enabled_only=True)
                assert len(layers_enabled) > 0
                comps = client.pcb.get_components()
                assert isinstance(comps, list)
                tracks = client.pcb.get_tracks(layer=1)
                assert isinstance(tracks, list)
                outlines = client.pcb.get_board_outline()
                assert isinstance(outlines, list)
                for outline in outlines:
                    assert isinstance(outline.source, list) and len(outline.source) > 0
