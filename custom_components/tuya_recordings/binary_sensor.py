"""Tuya camera motion and person sensors backed by camera notifications."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import timedelta
from threading import current_thread, main_thread
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .alerts import (
    NotificationSourceEntity,
    NOTIFICATION_STATUS_CODES,
    matching_ipc_alert_code,
    notification_is_cleared,
    notification_unique_id,
    notification_entity_name,
    safe_unique_fragment,
    watch_camera_notification_sources,
)
from .const import (
    CONF_ALERT_RESET_SECONDS,
    DEFAULT_ALERT_RESET_SECONDS,
    DOMAIN,
    MANUFACTURER,
    NAME,
)
from .devices import async_register_camera_device

PERSON_CODES = frozenset({"ipc_human", "ipc_linger", "ipc_passby"})
MOTION_CODES = frozenset(
    {"ipc_car", "ipc_cat", "ipc_human", "ipc_linger", "ipc_motion", "ipc_passby"}
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up detection sensors from the official Tuya event sources."""
    def add_source(entity_id, camera_name, tuya_device_id):
        async_register_camera_device(hass, entry, tuya_device_id, camera_name, entity_id)
        entities = (
            TuyaRecordingAlertBinarySensor(
                hass=hass,
                entry=entry,
                event_entity_id=entity_id,
                camera_name=camera_name,
                key="motion",
                label="Motion detected",
                codes=MOTION_CODES,
                device_class=BinarySensorDeviceClass.MOTION,
                tuya_device_id=tuya_device_id,
                unique_id=notification_unique_id(hass, entry, tuya_device_id, entity_id, "_motion_alert"),
            ),
            TuyaRecordingAlertBinarySensor(
                hass=hass,
                entry=entry,
                event_entity_id=entity_id,
                camera_name=camera_name,
                key="person",
                label="Person detected",
                codes=PERSON_CODES,
                device_class=BinarySensorDeviceClass.OCCUPANCY,
                tuya_device_id=tuya_device_id,
                unique_id=notification_unique_id(hass, entry, tuya_device_id, entity_id, "_person_alert"),
            ),
        )
        async_add_entities(entities)
        return entities
    watch_camera_notification_sources(hass, entry, add_source)


class TuyaRecordingAlertBinarySensor(NotificationSourceEntity, BinarySensorEntity):
    """Expose a recent camera detection as a resettable binary sensor."""

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(
        self,
        *,
        hass: HomeAssistant,
        entry: ConfigEntry,
        event_entity_id: str,
        camera_name: str,
        key: str,
        label: str,
        codes: frozenset[str],
        device_class: BinarySensorDeviceClass,
        tuya_device_id: str | None,
        unique_id: str | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.event_entity_id = event_entity_id
        self.codes = codes
        self.tuya_device_id = tuya_device_id
        self._attr_name = f"{camera_name} {label}"
        self._attr_unique_id = unique_id or (
            f"{entry.entry_id}_{safe_unique_fragment(event_entity_id)}_{key}_alert"
        )
        if unique_id is not None:
            self._attr_name = notification_entity_name(hass, "binary_sensor", unique_id, self._attr_name)
        self._attr_device_class = device_class
        self._attr_device_info = DeviceInfo(
            identifiers={
                (DOMAIN, f"{entry.entry_id}_{safe_unique_fragment(event_entity_id)}")
            },
            name=camera_name,
            manufacturer=MANUFACTURER,
            model=NAME,
        )
        self._is_on = False
        self._last_event_at: str | None = None
        self._last_event_type: str | None = None
        self._last_event_attributes: dict[str, Any] = {}
        self._reset_cancel: Callable[[], None] | None = None
        self._reset_generation = 0

    @property
    def is_on(self) -> bool:
        return self._is_on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "source_event_entity_id": self.event_entity_id,
            "source_tuya_device_id": self.tuya_device_id,
            "source_notification_dps": list(NOTIFICATION_STATUS_CODES),
            "alert_codes": sorted(self.codes),
            "last_event_at": self._last_event_at,
            "last_event_type": self._last_event_type,
            "last_event_attributes": self._last_event_attributes,
            "reset_after_seconds": self._reset_seconds,
        }

    async def async_added_to_hass(self) -> None:
        self._listen_notification_source()
        self.async_write_ha_state()
        self.async_on_remove(self._cancel_reset)

    @property
    def _reset_seconds(self) -> int:
        """Return the configured recent-detection interval within safe bounds."""
        value = self.entry.options.get(
            CONF_ALERT_RESET_SECONDS,
            self.entry.data.get(CONF_ALERT_RESET_SECONDS, DEFAULT_ALERT_RESET_SECONDS),
        )
        try:
            return max(5, min(3600, int(value)))
        except (TypeError, ValueError):
            return DEFAULT_ALERT_RESET_SECONDS

    @callback
    def _handle_event_state_change(self, event: Event) -> None:
        new_state = event.data.get("new_state")
        if not isinstance(new_state, State) or new_state.state in {"unknown", "unavailable"}:
            return
        code = matching_ipc_alert_code(
            new_state.state, new_state.attributes, self.codes
        )
        if code is None:
            return
        old_state = event.data.get("old_state")
        if (
            isinstance(old_state, State)
            and old_state.state == new_state.state
            and matching_ipc_alert_code(
                old_state.state, old_state.attributes, self.codes
            ) == code
            and dict(old_state.attributes) == dict(new_state.attributes)
        ):
            return
        self._record_notification(code, dict(new_state.attributes))

    @callback
    def _record_notification(self, code: str, attributes: Mapping[str, Any]) -> None:
        """Record a detection, or honor an explicit clear from the camera."""
        if current_thread() is not main_thread():
            self.hass.loop.call_soon_threadsafe(
                self._record_notification, code, dict(attributes)
            )
            return
        self._cancel_reset()
        self._last_event_at = dt_util.utcnow().isoformat()
        self._last_event_type = code
        self._last_event_attributes = dict(attributes)
        if notification_is_cleared(attributes):
            self._is_on = False
            self.async_write_ha_state()
            return
        self._is_on = True
        self._reset_generation += 1
        generation = self._reset_generation
        self._reset_cancel = async_call_later(
            self.hass,
            timedelta(seconds=self._reset_seconds),
            lambda _now: self._async_reset_after_timeout(generation),
        )
        self.async_write_ha_state()

    @callback
    def _async_reset_after_timeout(self, generation: int) -> None:
        """Clear a detection indicator unless a newer event replaced it."""
        if current_thread() is not main_thread():
            self.hass.loop.call_soon_threadsafe(
                self._async_reset_after_timeout, generation
            )
            return
        if generation != self._reset_generation:
            return
        self._reset_cancel = None
        self._is_on = False
        self.async_write_ha_state()

    @callback
    def _cancel_reset(self) -> None:
        """Cancel the currently scheduled clear, if any."""
        if self._reset_cancel is not None:
            self._reset_cancel()
            self._reset_cancel = None
