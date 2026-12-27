from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from homeassistant.components import frontend as ha_frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from .const import DOMAIN, NAME

FRONTEND_URL_PATH = "tuya-recordings"
STATIC_URL_PATH = f"/{DOMAIN}_static"
PANEL_ELEMENT_NAME = "tuya-recordings-panel-v2"


def _asset_revision(frontend_path: Path) -> str:
    digest = hashlib.sha256()
    paths = [frontend_path.parent / "manifest.json", *sorted(
        path for path in frontend_path.rglob("*") if path.suffix in {".js", ".mjs", ".css"}
    )]
    for path in paths:
        digest.update(path.relative_to(frontend_path.parent).as_posix().encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


async def async_register_frontend(hass: HomeAssistant, *, enabled: bool = True) -> None:
    lock = hass.data.setdefault(DOMAIN, {}).setdefault("_frontend_registration_lock", asyncio.Lock())
    async with lock:
        if not enabled:
            if hass.data[DOMAIN].pop("_panel_registered", False):
                ha_frontend.async_remove_panel(hass, FRONTEND_URL_PATH, warn_if_unknown=False)
            return
        await _async_register_frontend(hass)


async def _async_register_frontend(hass: HomeAssistant) -> None:
    data = hass.data.setdefault(DOMAIN, {})
    frontend_path = Path(__file__).parent / "frontend"
    revision = await asyncio.to_thread(_asset_revision, frontend_path)
    previous_revision = data.get("_frontend_revision")
    revisions = data.setdefault("_frontend_registered_revisions", set())
    if data.get("_static_registered") and previous_revision:
        revisions.add(previous_revision)
    if revision not in revisions:
        paths = [
            StaticPathConfig(f"{STATIC_URL_PATH}/panel-{revision}.js", str(frontend_path / "panel.js"), cache_headers=False),
            StaticPathConfig(f"{STATIC_URL_PATH}/camera-player-{revision}.js", str(frontend_path / "camera-player.js"), cache_headers=False),
            StaticPathConfig(f"{STATIC_URL_PATH}/player-controls-{revision}.js", str(frontend_path / "player-controls.js"), cache_headers=False),
        ]
        if not data.get("_static_registered"):
            paths.append(StaticPathConfig(STATIC_URL_PATH, str(frontend_path), cache_headers=False))
        await hass.http.async_register_static_paths(paths)
        revisions.add(revision)
        data["_static_registered"] = True
    if data.get("_panel_registered"):
        if revision == previous_revision:
            return
        ha_frontend.async_remove_panel(hass, FRONTEND_URL_PATH, warn_if_unknown=False)
    data["_frontend_revision"] = revision
    await panel_custom.async_register_panel(
        hass=hass,
        frontend_url_path=FRONTEND_URL_PATH,
        webcomponent_name=f"{PANEL_ELEMENT_NAME}-{revision}",
        sidebar_title=NAME,
        sidebar_icon="mdi:video",
        module_url=f"{STATIC_URL_PATH}/panel-{revision}.js",
        embed_iframe=False,
    )
    hass.data[DOMAIN]["_panel_registered"] = True
