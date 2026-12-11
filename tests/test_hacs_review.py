"""Public HA state and event-loop I/O regressions from the HACS review."""

import ast
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import current_thread, main_thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.core import State

from custom_components.tuya_recordings import alerts, media_source
from custom_components.tuya_recordings.binary_sensor import PERSON_CODES, TuyaRecordingAlertBinarySensor
from custom_components.tuya_recordings.client import TuyaRecordingsClient
from custom_components.tuya_recordings.const import DOMAIN
from custom_components.tuya_recordings.event import TuyaRecordingAlertEvent
from custom_components.tuya_recordings.sensor import TuyaRecordingsClipCountSensor


@pytest.mark.parametrize("filename", ["alerts.py", "binary_sensor.py", "event.py", "diagnostics.py"])
def test_notification_code_cannot_depend_on_core_tuya_runtime(filename):
    root = Path(alerts.__file__).parent
    text = (root / filename).read_text()
    assert "tuya_entry_update" not in text
    assert not {
        node.attr for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Attribute)
    } & {"runtime_data", "device_map", "manager"}


def test_notification_source_uses_only_public_registries(monkeypatch):
    entity = SimpleNamespace(platform="tuya", device_id="registry-device")
    device = SimpleNamespace(identifiers={("tuya", "camera")})
    monkeypatch.setattr(alerts.er, "async_get", lambda _: SimpleNamespace(async_get=lambda _: entity))
    monkeypatch.setattr(alerts.dr, "async_get", lambda _: SimpleNamespace(async_get=lambda _: device))
    hass = SimpleNamespace()
    assert alerts.tuya_notification_source(hass, "event.camera_doorbell_message") == "camera"


def test_renamed_notification_source_is_identified_by_public_event_types(monkeypatch):
    state = State("event.deurbel", "unknown", {"event_types": ["ipc_human"]})
    registry = SimpleNamespace(async_get=lambda _: SimpleNamespace(platform="tuya", unique_id="opaque"))
    monkeypatch.setattr(alerts.er, "async_get", lambda _: registry)
    hass = SimpleNamespace(states=SimpleNamespace(async_all=lambda _: [state]))
    assert alerts.tuya_camera_event_entities(hass) == ["event.deurbel"]


@pytest.mark.asyncio
async def test_public_state_changes_drive_detection_reset_and_event_history(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(entry_id="test", data={}, options={"alert_reset_seconds": 90})
    source = "event.camera_doorbell_message"
    sensor = TuyaRecordingAlertBinarySensor(
        hass=hass, entry=entry, event_entity_id=source, camera_name="Camera",
        key="person", label="Person detected", codes=PERSON_CODES,
        device_class=BinarySensorDeviceClass.OCCUPANCY, tuya_device_id="camera",
    )
    event = TuyaRecordingAlertEvent(
        hass=hass, entry=entry, event_entity_id=source, camera_name="Camera",
        tuya_device_id="camera",
    )
    unsubs = []
    for entity in (sensor, event):
        entity.async_on_remove = unsubs.append
        entity.async_write_ha_state = Mock()
    event._trigger_event = Mock()
    try:
        await sensor.async_added_to_hass()
        await event.async_added_to_hass()
        advertised = {"event_types": ["ipc_human", "ipc_motion"]}
        hass.states.async_set(source, "unknown", advertised)
        await hass.async_block_till_done()
        assert not sensor.is_on
        event._trigger_event.assert_not_called()
        attrs = {**advertised, "event_type": "ipc_human", "alarm": True}
        for timestamp in ("2026-12-10T10:00:00+00:00", "2026-12-10T10:01:00+00:00"):
            hass.states.async_set(source, timestamp, attrs)
            await hass.async_block_till_done()
        assert sensor.is_on
        assert event._trigger_event.call_count == 2
        assert sensor.unique_id == "test_event_camera_doorbell_message_person_alert"
        assert sensor.name == "Camera Person detected"
        assert sensor.extra_state_attributes["reset_after_seconds"] == 90
        hass.states.async_set(source, "2026-12-10T10:02:00+00:00", {**attrs, "alarm": False})
        await hass.async_block_till_done()
        assert not sensor.is_on
        assert event._trigger_event.call_args.args[0] == "cleared"
    finally:
        for unsub in reversed(unsubs):
            unsub()
        await hass.async_stop()


@pytest.mark.asyncio
async def test_sensor_and_timeline_cache_reads_cannot_touch_disk(tmp_path):
    client = TuyaRecordingsClient({}, cache_path=tmp_path / "catalog.json")
    client._camera_index_cache = {"cameras": [{"devId": "camera", "clips": [
        {"start": 100, "end": 110, "raw": {"encrypt": True, "uuid": "recording"}},
    ]}]}
    client._camera_index_cache_until = datetime.now(timezone.utc) + timedelta(hours=1)
    forbidden = Mock(side_effect=AssertionError("Event-loop filesystem access"))
    client._cache_path = SimpleNamespace(exists=forbidden, stat=forbidden, read_text=forbidden)
    hass = SimpleNamespace(data={DOMAIN: {"entry": {"client": client}}})
    sensor = TuyaRecordingsClipCountSensor(hass, SimpleNamespace(entry_id="entry", title="Account"))
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes["camera_count"] == 1
    request = client.timeline_request("camera", 100, 110, 105)
    assert request.encrypted and request.encryption_uuid == "recording"
    forbidden.assert_not_called()


@pytest.mark.asyncio
async def test_executor_load_restores_the_persisted_index_before_reads(tmp_path):
    path = tmp_path / "catalog.json"
    original = TuyaRecordingsClient({}, cache_path=path)
    index = {"cameras": [{"devId": "camera", "clips": [{"start": 100, "end": 110}],
                          "catalogDays": {"2026-12-01": "2026-12-02T00:00:00+00:00"}}]}
    await asyncio.to_thread(original._store_cache, index, timedelta(days=1))
    restarted = TuyaRecordingsClient({}, cache_path=path)
    assert restarted.cached_camera_index()["cameras"] == []
    await asyncio.to_thread(restarted.load_cache)
    assert restarted.cached_camera_index()["cameras"] == index["cameras"]
    assert restarted.cached_camera_index()["cameras"][0]["catalogDays"] == index["cameras"][0]["catalogDays"]


def test_clip_titles_use_cached_ha_timezone(monkeypatch):
    monkeypatch.setattr(media_source.dt_util, "get_default_time_zone",
                        lambda: timezone(timedelta(hours=-3, minutes=-30)))
    source = media_source.TuyaRecordingsMediaSource(SimpleNamespace())
    assert source._clip_title(0, 3600, use_12h=False) == "20:30:00 - 21:30:00"


@pytest.mark.asyncio
async def test_media_browse_batches_thumbnail_io_in_executor():
    checks = []
    jobs = []
    clips = [{"start": 100, "end": 110, "date": "2026-12-10"},
             {"start": 200, "end": 210, "date": "2026-12-10"}]

    class Thumbnail:
        def exists(self):
            assert current_thread() is not main_thread()
            checks.append("exists")
            return True

        def stat(self):
            assert current_thread() is not main_thread()
            checks.append("stat")
            return SimpleNamespace(st_size=100)

    class Client:
        media_view_recordings_order = "Descending"
        cloud_activity_paused = False

        def cached_camera_index(self):
            return {"cameras": [{"devId": "camera", "clips": clips}]}

        def clip_path(self, *args):
            return Path("unused.mp4")

        def clip_ready(self, *args):
            assert current_thread() is not main_thread()
            return True

        def thumbnail_path(self, *args):
            return Thumbnail()

    async def executor(function, *args):
        jobs.append(function.__name__)
        return await asyncio.to_thread(function, *args)

    hass = SimpleNamespace(
        data={DOMAIN: {"entry": {"client": Client()}}},
        config=SimpleNamespace(language="en-GB"),
        async_add_executor_job=executor,
    )
    source = media_source.TuyaRecordingsMediaSource(hass)
    item = SimpleNamespace(identifier=media_source.build_identifier({
        "dev_id": "camera", "date": "2026-12-10",
    }))
    result = await source.async_browse_media(item)
    assert len(result.children) == 2
    assert all(child.thumbnail.startswith("/api/tuya_recordings/thumb/") for child in result.children)
    assert checks == ["exists", "stat", "exists", "stat"]
    assert jobs.count("_cached_thumbnails") == 1
