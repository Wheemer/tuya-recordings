"""Shared parsing and discovery helpers for Tuya camera notifications."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant, State, callback
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN

ALARM_MESSAGE = "alarm_message"
INITIATIVE_MESSAGE = "initiative_message"
NOTIFICATION_STATUS_CODES = (ALARM_MESSAGE, INITIATIVE_MESSAGE)
TUYA_DOMAIN = "tuya"
EVENT_ENTITY_SUFFIX = "_doorbell_message"


def decode_notification_message(value: str | bytes) -> Mapping[str, Any] | None:
    """Decode a Tuya IPC notification status value."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    text = value.strip()
    if not text:
        return None
    if not text.startswith(("{", "[")):
        try:
            padding = "=" * (-len(text) % 4)
            text = base64.b64decode(text + padding, validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return None
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError):
        return {"message": text} if text.startswith("ipc_") else None
    if isinstance(decoded, Mapping):
        return decoded
    if isinstance(decoded, str) and decoded.startswith("ipc_"):
        return {"message": decoded}
    return None


def notification_event_code(state: str, attributes: Mapping[str, Any]) -> str | None:
    """Return the raw IPC code carried by a camera notification, if present."""
    for value in _candidate_event_values(state, attributes):
        normalized = str(value).strip()
        if normalized.startswith("ipc_"):
            return normalized
    return None


def matching_ipc_alert_code(
    state: str, attributes: Mapping[str, Any], codes: frozenset[str]
) -> str | None:
    """Return a requested camera notification code, if it is present."""
    code = notification_event_code(state, attributes)
    return code if code in codes else None


def notification_is_cleared(attributes: Mapping[str, Any]) -> bool:
    """Return whether the camera explicitly marked this notification cleared."""
    return attributes.get("alarm") is False


def notification_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return useful, non-media metadata from a camera notification."""
    metadata: dict[str, Any] = {}
    for key in ("cmd", "type", "time", "timestamp", "msgCode", "msg_code", "id", "alarm"):
        value = payload.get(key)
        if isinstance(value, (str, int, float, bool)):
            metadata[key] = value
    return metadata


def tuya_camera_event_entities(hass: HomeAssistant) -> list[str]:
    """Return the official Tuya camera notification entities."""
    registry = er.async_get(hass)
    return sorted(
        state.entity_id
        for state in hass.states.async_all("event")
        if state.entity_id.endswith(EVENT_ENTITY_SUFFIX)
        or ((entity := registry.async_get(state.entity_id)) is not None
            and entity.platform == TUYA_DOMAIN
            and (
                entity.unique_id.endswith(EVENT_ENTITY_SUFFIX)
                or any(isinstance(value, str) and value.startswith("ipc_")
                       for value in state.attributes.get("event_types", []))
                or notification_event_code(state.state, state.attributes) is not None
            ))
    )


def tuya_notification_source(hass: HomeAssistant, entity_id: str) -> str | None:
    """Resolve a public Tuya entity through the entity and device registries."""
    entity_entry = er.async_get(hass).async_get(entity_id)
    if entity_entry is None or entity_entry.platform != TUYA_DOMAIN or entity_entry.device_id is None:
        return None
    device_entry = dr.async_get(hass).async_get(entity_entry.device_id)
    if device_entry is None:
        return None
    tuya_device_id = next(
        (identifier for domain, identifier in device_entry.identifiers if domain == TUYA_DOMAIN),
        None,
    )
    return tuya_device_id


def camera_name_from_event_state(state: State | None, entity_id: str) -> str:
    """Return the camera name from its official Tuya event entity."""
    friendly_name = str(state.attributes.get("friendly_name") or "") if state else ""
    if friendly_name.endswith(" Doorbell message"):
        return friendly_name.removesuffix(" Doorbell message")
    object_id = entity_id.split(".", 1)[-1]
    if object_id.endswith(EVENT_ENTITY_SUFFIX):
        object_id = object_id.removesuffix(EVENT_ENTITY_SUFFIX)
    return object_id.replace("_", " ").title()


def notification_unique_id(hass, entry, dev_id, entity_id, suffix):
    """Keep the registered identity when the public source has been renamed."""
    prefix = f"{entry.entry_id}_"
    device_registry = dr.async_get(hass)
    registry = er.async_get(hass)
    for existing in registry.entities.values():
        if (existing.platform != DOMAIN or existing.config_entry_id != entry.entry_id
                or not existing.unique_id.startswith(prefix) or not existing.unique_id.endswith(suffix)):
            continue
        device = device_registry.async_get(existing.device_id) if existing.device_id else None
        if device and (DOMAIN, f"{entry.entry_id}_camera_{dev_id}") in device.identifiers:
            return existing.unique_id
    return f"{prefix}{safe_unique_fragment(entity_id)}{suffix}"


def notification_entity_name(hass, domain, unique_id, default):
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(domain, DOMAIN, unique_id)
    entity = registry.async_get(entity_id) if entity_id else None
    return entity.original_name if entity is not None and entity.original_name else default


class NotificationSourceEntity:
    """Rebind a public event source without replacing its dependent entity."""

    _notification_unsubscribe = None

    def _listen_notification_source(self):
        self._notification_unsubscribe = async_track_state_change_event(
            self.hass, [self.event_entity_id], self._handle_event_state_change,
        )
        self.async_on_remove(self._stop_notification_listener)

    def _stop_notification_listener(self):
        if self._notification_unsubscribe is not None:
            self._notification_unsubscribe()
            self._notification_unsubscribe = None

    @callback
    def async_rebind_notification_source(self, entity_id):
        if entity_id == self.event_entity_id:
            return
        self.event_entity_id = entity_id
        if self._notification_unsubscribe is not None:
            self._stop_notification_listener()
            self._notification_unsubscribe = async_track_state_change_event(
                self.hass, [entity_id], self._handle_event_state_change,
            )
            self.async_write_ha_state()


def watch_camera_notification_sources(hass, entry, add_source):
    """Share one indexed discovery listener across platforms and accounts."""
    if not hasattr(hass, "data"):
        hass.data = {}
    data = hass.data.setdefault(DOMAIN, {})
    key = "_notification_source_discovery"
    discovery = data.get(key)
    if discovery is None:
        discovery = data[key] = _NotificationSourceDiscovery(hass)
    seen = {}

    @callback
    def discover(entity_id, dev_id):
        inventory = entry.data.get("device_inventory")
        if not dev_id or (isinstance(inventory, dict) and dev_id not in inventory):
            return
        if dev_id in seen:
            previous, entities = seen[dev_id]
            if previous != entity_id:
                for entity in entities:
                    entity.async_rebind_notification_source(entity_id)
                seen[dev_id] = (entity_id, entities)
            return
        entities = add_source(entity_id, camera_name_from_event_state(hass.states.get(entity_id), entity_id), dev_id)
        seen[dev_id] = (entity_id, tuple(entities or ()))

    discovery.subscribers.append(discover)
    for entity_id, dev_id in discovery.sources.items():
        discover(entity_id, dev_id)

    @callback
    def unsubscribe():
        if discover not in discovery.subscribers:
            return
        discovery.subscribers.remove(discover)
        if not discovery.subscribers:
            for remove in discovery.listeners:
                remove()
            if data.get(key) is discovery:
                data.pop(key, None)

    if hasattr(entry, "async_on_unload"):
        entry.async_on_unload(unsubscribe)


class _NotificationSourceDiscovery:
    """Index official sources once; resolve only the changed public entity."""

    def __init__(self, hass):
        self.hass = hass
        self.sources = {}
        self.subscribers = []
        self.listeners = []
        self._scan()
        if hasattr(hass, "bus"):
            self.listeners = [
                hass.bus.async_listen(EVENT_STATE_CHANGED, self._state_changed),
                hass.bus.async_listen("entity_registry_updated", self._registry_changed),
                hass.bus.async_listen("device_registry_updated", self._device_changed),
            ]

    def _scan(self):
        self.sources = {entity_id: dev_id for entity_id in tuya_camera_event_entities(self.hass)
                        if (dev_id := tuya_notification_source(self.hass, entity_id))}
        for entity_id, dev_id in self.sources.items():
            self._notify(entity_id, dev_id)

    def _notify(self, entity_id, dev_id):
        for subscriber in tuple(self.subscribers):
            subscriber(entity_id, dev_id)

    def _refresh(self, entity_id):
        state = self.hass.states.get(entity_id)
        entity = er.async_get(self.hass).async_get(entity_id)
        if (state is not None and entity is not None and entity.platform == TUYA_DOMAIN
                and (entity_id.endswith(EVENT_ENTITY_SUFFIX)
                     or entity.unique_id.endswith(EVENT_ENTITY_SUFFIX)
                     or any(isinstance(value, str) and value.startswith("ipc_")
                            for value in state.attributes.get("event_types", []))
                     or notification_event_code(state.state, state.attributes) is not None)
                and (dev_id := tuya_notification_source(self.hass, entity_id))):
            self.sources[entity_id] = dev_id
            self._notify(entity_id, dev_id)
        else:
            self.sources.pop(entity_id, None)

    @callback
    def _state_changed(self, event):
        entity_id = str(event.data.get("entity_id", ""))
        if not entity_id.startswith("event."):
            return
        # Existing sources already have direct entity listeners. Only a newly
        # recognizable source needs discovery, never derived event updates.
        if entity_id not in self.sources:
            self._refresh(entity_id)

    @callback
    def _registry_changed(self, event=None):
        if event is None:
            self._scan()
            return
        entity_id = str(event.data.get("entity_id", ""))
        changes = event.data.get("changes") or {}
        old_id = changes.get("entity_id")
        if old_id:
            self.sources.pop(old_id, None)
        if entity_id.startswith("event."):
            self._refresh(entity_id)

    @callback
    def _device_changed(self, event):
        device_id = event.data.get("device_id")
        if not device_id:
            return
        registry = er.async_get(self.hass)
        for entity in er.async_entries_for_device(registry, device_id):
            if entity.platform == TUYA_DOMAIN and entity.entity_id.startswith("event."):
                self._refresh(entity.entity_id)


def safe_unique_fragment(value: str) -> str:
    """Return a registry-safe identifier fragment."""
    return "".join(character if character.isalnum() else "_" for character in value.lower()).strip("_")


def _candidate_event_values(state: str, attributes: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("event_type", "event", "type", "msgCode", "msg_code", "code", "cmd", "message"):
        value = attributes.get(key)
        if isinstance(value, str):
            values.append(value)
    if state not in {"unknown", "unavailable"}:
        values.append(state)
    for key, value in attributes.items():
        if key == "event_types":
            continue
        values.extend(_extract_ipc_codes(value))
    return values


def _extract_ipc_codes(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(("{", "[")):
            try:
                return _extract_ipc_codes(json.loads(text))
            except (TypeError, ValueError):
                pass
        return [text] if text.startswith("ipc_") else []
    if isinstance(value, Mapping):
        return [code for nested in value.values() for code in _extract_ipc_codes(nested)]
    if isinstance(value, list):
        return [code for nested in value for code in _extract_ipc_codes(nested)]
    return []
