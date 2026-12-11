from __future__ import annotations

from collections.abc import Mapping

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .alerts import tuya_camera_event_entities, tuya_notification_source
from .const import CONF_DEVICE_INVENTORY, DOMAIN

TO_REDACT = {
    "client_secret",
    "cookies",
    "device_local_keys",
    "login_result",
    "native_app_session",
    "protect_cookie",
    "protect_csrf",
}


def _official_tuya_notification_evidence(hass: HomeAssistant, inventory: object) -> dict[str, int]:
    """Count public notification sources belonging to this account."""
    camera_ids = set(inventory) if isinstance(inventory, Mapping) else set()
    matched: set[str] = set()
    sources = 0
    if camera_ids:
        for entity_id in tuya_camera_event_entities(hass):
            camera_id = tuya_notification_source(hass, entity_id)
            if camera_id in camera_ids:
                matched.add(camera_id)
                sources += 1
    return {
        "matched_cameras": len(matched),
        "notification_entities": sources,
    }


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry):
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    return {
        "entry": async_redact_data(dict(entry.data), TO_REDACT),
        "runtime": {
            "configured": entry.entry_id in hass.data.get(DOMAIN, {}),
            "client_loaded": bool(runtime.get("client")),
            "client": runtime["client"].diagnostics() if runtime.get("client") else None,
            "official_tuya_notifications": _official_tuya_notification_evidence(
                hass, entry.data.get(CONF_DEVICE_INVENTORY),
            ),
            "interactive_playback_active": bool(runtime.get("interactive_playback_active")),
            "camera_work_running": bool(runtime.get("camera_work_task") and not runtime["camera_work_task"].done()),
            "media_sync_running": bool(runtime.get("media_sync_running")),
            "media_sync_pending": bool(runtime.get("media_sync_pending")),
            "media_sync_scheduled": bool(runtime.get("media_sync_schedule")),
            "thumbnail_sync_running": bool(runtime.get("thumbnail_sync_running")),
            "thumbnail_sync_pending": bool(runtime.get("thumbnail_sync_pending")),
            "recording_trigger_listener": bool(runtime.get("recording_trigger_unsub")),
        },
    }
