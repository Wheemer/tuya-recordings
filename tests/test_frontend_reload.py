import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock

from custom_components.tuya_recordings import frontend


def test_paused_panel_is_removed_and_resume_reuses_static_assets(monkeypatch):
    panel = AsyncMock()
    remove = Mock()
    static = AsyncMock()
    hass = SimpleNamespace(data={}, http=SimpleNamespace(async_register_static_paths=static))
    monkeypatch.setattr(frontend.panel_custom, "async_register_panel", panel)
    monkeypatch.setattr(frontend.ha_frontend, "async_remove_panel", remove)

    async def lifecycle():
        await frontend.async_register_frontend(hass, enabled=False)
        panel.assert_not_called()
        await frontend.async_register_frontend(hass)
        await frontend.async_register_frontend(hass, enabled=False)
        await frontend.async_register_frontend(hass, enabled=False)
        assert not hass.data[frontend.DOMAIN].get("_panel_registered")
        await frontend.async_register_frontend(hass)

    asyncio.run(lifecycle())
    remove.assert_called_once_with(hass, frontend.FRONTEND_URL_PATH, warn_if_unknown=False)
    assert panel.await_count == 2
    assert static.await_count == 1


def test_panel_reload_does_not_register_static_route_twice(monkeypatch):
    register = AsyncMock()
    panel = AsyncMock()
    hass = SimpleNamespace(data={}, http=SimpleNamespace(async_register_static_paths=register))
    monkeypatch.setattr(frontend.panel_custom, "async_register_panel", panel)

    async def lifecycle():
        await frontend.async_register_frontend(hass)
        hass.data[frontend.DOMAIN].pop("_panel_registered")
        await frontend.async_register_frontend(hass)

    asyncio.run(lifecycle())
    assert register.await_count == 1
    assert panel.await_count == 2
    revision = hass.data[frontend.DOMAIN]["_frontend_revision"]
    assert len(revision) == 16
    assets = register.await_args.args[0]
    assert assets[0].url_path.endswith(f"/panel-{revision}.js")
    assert assets[1].url_path.endswith(f"/camera-player-{revision}.js")
    assert assets[2].url_path.endswith(f"/player-controls-{revision}.js")
    assert panel.await_args.kwargs["module_url"] == assets[0].url_path
    assert panel.await_args.kwargs["webcomponent_name"].endswith(f"-{revision}")


def test_frontend_revision_changes_with_version_and_assets(tmp_path):
    folder = tmp_path / "frontend"
    folder.mkdir()
    vendor = folder / "vendor"
    vendor.mkdir()
    files = (tmp_path / "manifest.json", folder / "panel.js", folder / "camera-player.js",
             folder / "player-controls.js", vendor / "videojs.js")
    for file in files:
        file.write_text("before")
    for file in files:
        before = frontend._asset_revision(folder)
        file.write_text("after")
        assert frontend._asset_revision(folder) != before
