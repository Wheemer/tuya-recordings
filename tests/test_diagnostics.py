import asyncio
from types import SimpleNamespace

from custom_components.tuya_recordings.const import CONF_DEVICE_INVENTORY, DOMAIN
from custom_components.tuya_recordings.diagnostics import (
    async_get_config_entry_diagnostics,
)


class FakeEntry:
    entry_id = "entry"
    data = {
        "native_app_session": {"sid": "secret-session"},
        "device_local_keys": {"camera": "secret-local-key"},
        "device_protocol_versions": {"camera": "2.3"},
    }


class FakeHass:
    data = {DOMAIN: {}}


def test_diagnostics_redact_native_credentials():
    result = asyncio.run(
        async_get_config_entry_diagnostics(FakeHass(), FakeEntry())
    )

    assert result["entry"]["native_app_session"] == "**REDACTED**"
    assert result["entry"]["device_local_keys"] == "**REDACTED**"
    assert result["entry"]["device_protocol_versions"] == {"camera": "2.3"}


def test_diagnostics_expose_camera_work_state():
    class Task:
        @staticmethod
        def done():
            return False

    class Client:
        @staticmethod
        def diagnostics():
            return {"ok": True}

    hass = FakeHass()
    hass.data = {
        DOMAIN: {
            "entry": {
                "client": Client(),
                "camera_work_task": Task(),
                "media_sync_schedule": [object()],
                "thumbnail_sync_running": True,
                "thumbnail_sync_pending": True,
                "recording_trigger_unsub": object(),
            }
        }
    }

    result = asyncio.run(async_get_config_entry_diagnostics(hass, FakeEntry()))

    assert result["runtime"]["camera_work_running"] is True
    assert result["runtime"]["media_sync_scheduled"] is True
    assert result["runtime"]["thumbnail_sync_running"] is True
    assert result["runtime"]["thumbnail_sync_pending"] is True
    assert result["runtime"]["recording_trigger_listener"] is True


def test_diagnostics_use_public_sources_for_exact_camera_ids(monkeypatch):
    import custom_components.tuya_recordings.diagnostics as module

    sources = {"event.first": "camera", "event.second": "camera", "event.other": "unrelated"}
    monkeypatch.setattr(module, "tuya_camera_event_entities", lambda _: list(sources))
    monkeypatch.setattr(module, "tuya_notification_source", lambda _, entity: sources[entity])
    entry = SimpleNamespace(entry_id="entry", data={
        **FakeEntry.data,
        CONF_DEVICE_INVENTORY: {"camera": "Camera", "missing": "Missing"},
    })
    hass = FakeHass()
    def forbidden(*args):
        raise AssertionError("Diagnostics must not inspect another integration's runtime")
    hass.config_entries = SimpleNamespace(async_entries=forbidden, async_loaded_entries=forbidden)
    result = asyncio.run(async_get_config_entry_diagnostics(hass, entry))
    assert result["runtime"]["official_tuya_notifications"] == {
        "matched_cameras": 1,
        "notification_entities": 2,
    }
    sources.clear()
    result = asyncio.run(async_get_config_entry_diagnostics(hass, entry))
    assert set(result["runtime"]["official_tuya_notifications"].values()) == {0}
