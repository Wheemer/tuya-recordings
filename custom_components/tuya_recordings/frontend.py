from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from homeassistant.components import panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from .const import DOMAIN, NAME

FRONTEND_URL_PATH = "tuya-recordings"
STATIC_URL_PATH = f"/{DOMAIN}_static"
PANEL_ELEMENT_NAME = "tuya-recordings-panel-v2"


def _asset_revision(frontend_path: Path) -> str:
    digest = hashlib.sha256()
    for path in (frontend_path.parent / "manifest.json", frontend_path / "panel.js", frontend_path / "camera-player.js"):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


async def async_register_frontend(hass: HomeAssistant) -> None:
    if hass.data.setdefault(DOMAIN, {}).get("_panel_registered"):
        return
    frontend_path = Path(__file__).parent / "frontend"
    revision = hass.data[DOMAIN].get("_frontend_revision")
    if not hass.data[DOMAIN].get("_static_registered"):
        revision = await asyncio.to_thread(_asset_revision, frontend_path)
        await hass.http.async_register_static_paths([
            StaticPathConfig(f"{STATIC_URL_PATH}/panel-{revision}.js", str(frontend_path / "panel.js"), cache_headers=False),
            StaticPathConfig(f"{STATIC_URL_PATH}/camera-player-{revision}.js", str(frontend_path / "camera-player.js"), cache_headers=False),
            StaticPathConfig(STATIC_URL_PATH, str(frontend_path), cache_headers=False),
        ])
        hass.data[DOMAIN]["_frontend_revision"] = revision
        hass.data[DOMAIN]["_static_registered"] = True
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
