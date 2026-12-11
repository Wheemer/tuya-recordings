"""Tuya camera detection events backed by official Tuya notifications."""

from __future__ import annotations

from threading import current_thread, main_thread
from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .alerts import (
    NotificationSourceEntity,
    NOTIFICATION_STATUS_CODES,
    notification_event_code,
    notification_is_cleared,
    notification_unique_id,
    notification_entity_name,
    safe_unique_fragment,
    watch_camera_notification_sources,
)
from .const import DOMAIN, MANUFACTURER, NAME
from .devices import async_register_camera_device


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Tuya Recordings detection event entities."""
    def add_source(entity_id, camera_name, tuya_device_id):
        async_register_camera_device(hass, entry, tuya_device_id, camera_name, entity_id)
        entities = [
            TuyaRecordingAlertEvent(
                hass=hass,
                entry=entry,
                event_entity_id=entity_id,
                camera_name=camera_name,
                tuya_device_id=tuya_device_id,
                unique_id=notification_unique_id(hass, entry, tuya_device_id, entity_id, "_camera_events"),
            )
        ]
        async_add_entities(entities)
        return entities
    watch_camera_notification_sources(hass, entry, add_source)

class TuyaRecordingAlertEvent(NotificationSourceEntity, EventEntity):
    """Expose the camera's notifications as immutable Home Assistant events."""

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(
        self,
        *,
        hass: HomeAssistant,
        entry: ConfigEntry,
        event_entity_id: str,
        camera_name: str,
        tuya_device_id: str | None,
        unique_id: str | None = None,
    ) -> None:
        self.hass = hass
        self.event_entity_id = event_entity_id
        self.tuya_device_id = tuya_device_id
        self._attr_name = f"{camera_name} Camera events"
        self._attr_unique_id = unique_id or f"{entry.entry_id}_{safe_unique_fragment(event_entity_id)}_camera_events"
        if unique_id is not None:
            self._attr_name = notification_entity_name(hass, "event", unique_id, self._attr_name)
        self._attr_event_types = ["detected", "cleared"]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{safe_unique_fragment(event_entity_id)}")},
            name=camera_name,
            manufacturer=MANUFACTURER,
            model=NAME,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "source_event_entity_id": self.event_entity_id,
            "source_tuya_device_id": self.tuya_device_id,
            "source_notification_dps": list(NOTIFICATION_STATUS_CODES),
        }

    async def async_added_to_hass(self) -> None:
        self._listen_notification_source()

    @callback
    def _handle_event_state_change(self, event: Event) -> None:
        new_state = event.data.get("new_state")
        if not isinstance(new_state, State) or new_state.state in {"unknown", "unavailable"}:
            return
        raw_code = notification_event_code(new_state.state, new_state.attributes)
        if raw_code is None:
            return
        old_state = event.data.get("old_state")
        if (
            isinstance(old_state, State)
            and old_state.state == new_state.state
            and notification_event_code(old_state.state, old_state.attributes) == raw_code
            and dict(old_state.attributes) == dict(new_state.attributes)
        ):
            return
        self._record_event(raw_code, dict(new_state.attributes))

    @callback
    def _record_event(self, raw_code: str, attributes: dict[str, Any]) -> None:
        """Write only the camera's explicit notification, never a guessed state."""
        if current_thread() is not main_thread():
            self.hass.loop.call_soon_threadsafe(
                self._record_event, raw_code, dict(attributes)
            )
            return
        event_type = "cleared" if notification_is_cleared(attributes) else "detected"
        self._trigger_event(event_type, {**attributes, "tuya_event_code": raw_code})
        self.async_write_ha_state()
