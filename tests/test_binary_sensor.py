import base64
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.core import State

from custom_components.tuya_recordings.binary_sensor import (
    MOTION_CODES,
    PERSON_CODES,
    TuyaRecordingAlertBinarySensor,
)


def _sensor(
    *, key: str, codes: frozenset[str], raw_value: str, reset_seconds: int = 60
):
    device = SimpleNamespace(status={"initiative_message": raw_value})
    sensor = TuyaRecordingAlertBinarySensor(
        hass=SimpleNamespace(),
        entry=SimpleNamespace(
            entry_id="test", data={}, options={"alert_reset_seconds": reset_seconds}
        ),
        event_entity_id="event.camera_doorbell_message",
        camera_name="Test camera",
        key=key,
        label=f"{key.title()} detected",
        codes=codes,
        device_class=BinarySensorDeviceClass.MOTION,
        tuya_device_id="camera-id",
    )
    sensor.async_write_ha_state = Mock()
    return sensor, device


def _notify(sensor, device, timestamp=None):
    attributes = json.loads(base64.b64decode(device.status["initiative_message"]))
    attributes["event_type"] = attributes["cmd"]
    state = State(sensor.event_entity_id, str(timestamp or attributes.get("time", 0)), attributes)
    sensor._handle_event_state_change(SimpleNamespace(data={
        "old_state": getattr(sensor, "_test_previous_source_state", None), "new_state": state,
    }))
    sensor._test_previous_source_state = state


def test_worker_notification_is_rescheduled_on_the_ha_event_loop(monkeypatch):
    raw_value = base64.b64encode(json.dumps({"cmd": "ipc_human"}).encode()).decode()
    sensor, _ = _sensor(key="person", codes=PERSON_CODES, raw_value=raw_value)
    loop = Mock()
    sensor.hass.loop = loop
    worker = object()
    main = object()
    monkeypatch.setattr(
        "custom_components.tuya_recordings.binary_sensor.current_thread", lambda: worker
    )
    monkeypatch.setattr(
        "custom_components.tuya_recordings.binary_sensor.main_thread", lambda: main
    )

    sensor._record_notification("ipc_human", {"alarm": True})

    loop.call_soon_threadsafe.assert_called_once_with(
        sensor._record_notification, "ipc_human", {"alarm": True}
    )
    sensor.async_write_ha_state.assert_not_called()


def test_public_notification_marks_motion_and_person_detected(monkeypatch):
    monkeypatch.setattr(
        "custom_components.tuya_recordings.binary_sensor.async_call_later",
        Mock(return_value=Mock()),
    )
    raw_value = base64.b64encode(
        json.dumps({"cmd": "ipc_human", "alarm": True, "time": 12345}).encode()
    ).decode()
    motion, device = _sensor(key="motion", codes=MOTION_CODES, raw_value=raw_value)
    person, _ = _sensor(key="person", codes=PERSON_CODES, raw_value=raw_value)

    _notify(motion, device, 456)
    _notify(person, device, 456)

    assert motion.is_on is True
    assert person.is_on is True
    assert motion.extra_state_attributes["last_event_type"] == "ipc_human"
    assert person.extra_state_attributes["last_event_attributes"]["time"] == 12345


def test_non_person_motion_notification_does_not_set_person_sensor(monkeypatch):
    monkeypatch.setattr(
        "custom_components.tuya_recordings.binary_sensor.async_call_later",
        Mock(return_value=Mock()),
    )
    raw_value = base64.b64encode(json.dumps({"cmd": "ipc_car"}).encode()).decode()
    motion, device = _sensor(key="motion", codes=MOTION_CODES, raw_value=raw_value)
    person, _ = _sensor(key="person", codes=PERSON_CODES, raw_value=raw_value)

    _notify(motion, device)
    _notify(person, device)

    assert motion.is_on is True
    assert person.is_on is False


def test_newer_public_event_timestamp_refreshes_an_identical_notification(monkeypatch):
    scheduled: list[tuple[timedelta, object, Mock]] = []

    def schedule(_hass, delay, action):
        cancel = Mock()
        scheduled.append((delay, action, cancel))
        return cancel

    monkeypatch.setattr(
        "custom_components.tuya_recordings.binary_sensor.async_call_later", schedule
    )
    raw_value = base64.b64encode(json.dumps({"cmd": "ipc_human"}).encode()).decode()
    sensor, device = _sensor(key="person", codes=PERSON_CODES, raw_value=raw_value)

    _notify(sensor, device, 100)
    _notify(sensor, device, 101)
    _notify(sensor, device, 101)

    assert len(scheduled) == 2
    scheduled[0][2].assert_called_once_with()
    assert sensor.is_on is True
    assert sensor.extra_state_attributes["last_event_attributes"]["event_type"] == "ipc_human"


def test_explicit_camera_clear_turns_off_the_matching_sensor(monkeypatch):
    monkeypatch.setattr(
        "custom_components.tuya_recordings.binary_sensor.async_call_later",
        Mock(return_value=Mock()),
    )
    detected = base64.b64encode(
        json.dumps({"cmd": "ipc_human", "alarm": True}).encode()
    ).decode()
    cleared = base64.b64encode(
        json.dumps({"cmd": "ipc_human", "alarm": False}).encode()
    ).decode()
    sensor, device = _sensor(key="person", codes=PERSON_CODES, raw_value=detected)

    _notify(sensor, device)
    device.status["initiative_message"] = cleared
    _notify(sensor, device)

    assert sensor.is_on is False


def test_newer_detection_keeps_sensor_on_when_the_older_reset_fires(monkeypatch):
    scheduled: list[tuple[timedelta, object, Mock]] = []

    def schedule(_hass, delay, action):
        cancel = Mock()
        scheduled.append((delay, action, cancel))
        return cancel

    monkeypatch.setattr(
        "custom_components.tuya_recordings.binary_sensor.async_call_later", schedule
    )
    first = base64.b64encode(
        json.dumps({"cmd": "ipc_human", "time": 100}).encode()
    ).decode()
    second = base64.b64encode(
        json.dumps({"cmd": "ipc_human", "time": 200}).encode()
    ).decode()
    sensor, device = _sensor(
        key="person", codes=PERSON_CODES, raw_value=first, reset_seconds=90
    )

    _notify(sensor, device)
    device.status["initiative_message"] = second
    _notify(sensor, device)

    assert len(scheduled) == 2
    assert scheduled[0][0] == timedelta(seconds=90)
    scheduled[0][2].assert_called_once()
    scheduled[0][1](None)
    assert sensor.is_on is True
    scheduled[1][1](None)
    assert sensor.is_on is False


def test_notification_without_alarm_field_resets_after_configured_interval(monkeypatch):
    raw_value = base64.b64encode(json.dumps({"cmd": "ipc_human"}).encode()).decode()
    scheduled: list[tuple[timedelta, object]] = []

    def schedule(_hass, delay, action):
        scheduled.append((delay, action))
        return Mock()

    monkeypatch.setattr(
        "custom_components.tuya_recordings.binary_sensor.async_call_later", schedule
    )
    sensor, device = _sensor(
        key="person",
        codes=PERSON_CODES,
        raw_value=raw_value,
        reset_seconds=90,
    )

    _notify(sensor, device)

    assert sensor.is_on is True
    assert scheduled[0][0] == timedelta(seconds=90)
    scheduled[0][1](None)
    assert sensor.is_on is False
