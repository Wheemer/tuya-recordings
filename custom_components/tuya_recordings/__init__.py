from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from contextvars import copy_context
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import voluptuous as vol
from homeassistant.components import frontend as ha_frontend
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_interval,
)

from .client import TuyaRecordingsAuthError, TuyaRecordingsClient
from .storage_repairs import STORAGE_REPAIRS, StorageRepairMonitor, async_refresh_storage_repairs
from .const import (
    CATALOG_SYNC_DAYS_PER_PASS,
    CATALOG_SYNC_STARTUP_DELAY,
    CONF_APP_PROFILE,
    CONF_CLOUD_ACTIVITY_PAUSED,
    CONF_DEVICE_INVENTORY,
    CONF_DEVICE_LOCAL_KEYS,
    CONF_DEVICE_PROTOCOL_VERSIONS,
    CONF_MEDIA_SYNC_ENABLED,
    CONF_NATIVE_APP_SESSION,
    CONF_THUMBNAIL_SYNC_ENABLED,
    DATA_INTERACTIVE_PLAYBACK_ACTIVE,
    DEFAULT_MEDIA_SYNC_ENABLED,
    DOMAIN,
    MEDIA_SYNC_INTERVAL,
    MEDIA_SYNC_STARTUP_DELAY,
    PLATFORMS,
    SIGNAL_RECORDINGS_UPDATED,
    THUMBNAIL_BACKGROUND_COOLDOWN,
    THUMBNAIL_BACKGROUND_LIMIT,
    THUMBNAIL_SYNC_LIMIT,
)
from .frontend import FRONTEND_URL_PATH, async_register_frontend
from .devices import async_setup_camera_devices
from .http import (
    TuyaRecordingsDebugView,
    TuyaRecordingsPanelDataView,
    TuyaRecordingsPlaybackView,
    TuyaRecordingsThumbnailView,
    TuyaRecordingsTimelineView,
)
from .lib.commands import (
    CameraWorkBusy, CameraWorkCancelled, MANUAL_REFRESH_ID,
    ON_DEMAND_DAY_CATALOG, ON_DEMAND_OFFER_RETRIES, manual_catalog_refresh,
    camera_work_scope,
)
from .lib.native_setup import NativeBackendSetupError, native_app_session

CONF_ENTRY_ID = "entry_id"
CONF_LIMIT = "limit"
SERVICE_REFRESH = "refresh_recordings"
SERVICE_CLEAR_CACHE = "clear_cache"
SERVICE_CLEAR_VIDEO_CACHE = "clear_video_cache"
SERVICE_SYNC_MEDIA = "sync_media"
SERVICE_POPULATE_THUMBNAILS = "populate_thumbnails"
DATA_CAMERA_WORK_TASK = "camera_work_task"
DATA_CATALOG_REFRESH_TASK = "catalog_refresh_task"
DATA_INVENTORY_REFRESH_TASK = "inventory_refresh_task"
DATA_INVENTORY_REFRESH_CANCEL = "inventory_refresh_cancel"
DATA_UNLOADING = "unloading"
DATA_MANUAL_REFRESH_LOCK = "manual_refresh_lock"
DATA_MEDIA_SYNC_RUNNING = "media_sync_running"
DATA_MEDIA_SYNC_PENDING = "media_sync_pending"
DATA_MEDIA_SYNC_SCHEDULE = "media_sync_schedule"
DATA_MEDIA_SYNC_REFRESH_CATALOG = "media_sync_refresh_catalog"
DATA_MEDIA_SYNC_FOLLOWUP = "media_sync_followup"
DATA_CATALOG_SYNC_FOLLOWUP = "catalog_sync_followup"
DATA_LOCAL_RETENTION_SCHEDULE = "local_retention_schedule"
DATA_THUMBNAIL_SYNC_RUNNING = "thumbnail_sync_running"
DATA_THUMBNAIL_SYNC_PENDING = "thumbnail_sync_pending"
DATA_THUMBNAIL_SYNC_LIMIT = "thumbnail_sync_limit"
DATA_THUMBNAIL_SYNC_REQUIRE_MEDIA = "thumbnail_sync_require_media"
DATA_THUMBNAIL_SYNC_REFRESH_CATALOG = "thumbnail_sync_refresh_catalog"
DATA_THUMBNAIL_SYNC_RETRY_AFTER = "thumbnail_sync_retry_after"
DATA_CAMERA_RESUME_TIMER = "camera_resume_timer"
CAMERA_RESUME_BACKGROUND_DELAY = 30
NATIVE_SESSION_IMPORT_FILE = ".tuya_recordings_native_session_import.json"
STALE_ENTRY_KEYS = {
    "client_id",
    "client_secret",
    "cookies",
    "go2rtc_url",
    "login_result",
    "protect_base_url",
    "protect_cookie",
    "protect_csrf",
    "rtsp_port",
    "server_host",
}

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _monotonic(hass: HomeAssistant) -> float:
    loop = getattr(hass, "loop", None)
    if loop is not None and hasattr(loop, "time"):
        return float(loop.time())
    return time.monotonic()


def _thumbnail_background_cooldown_until(hass: HomeAssistant) -> float:
    return _monotonic(hass) + THUMBNAIL_BACKGROUND_COOLDOWN


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up Tuya Recordings."""
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate older Tuya Recordings config entries."""
    stale_keys = STALE_ENTRY_KEYS
    data = dict(entry.data)
    changed = entry.version < 7 or bool(stale_keys.intersection(data))
    if CONF_APP_PROFILE not in data:
        data[CONF_APP_PROFILE] = "smart_life"
        changed = True
    if changed:
        for key in stale_keys:
            data.pop(key, None)
        if entry.version < 5:
            # Version 4 populated this from moduleMap.wifi.pv, which is not
            # DeviceBean's MQTT communication version.
            data.pop(CONF_DEVICE_PROTOCOL_VERSIONS, None)

    config = getattr(hass, "config", None)
    if CONF_NATIVE_APP_SESSION not in data and config is not None:
        import_path = Path(config.path(NATIVE_SESSION_IMPORT_FILE))
        try:
            imported = await hass.async_add_executor_job(
                _read_native_session_import, import_path
            )
        except (OSError, ValueError) as err:
            _LOGGER.error("Could not import the saved Tuya mobile app session: %s", err)
            return False
        if imported is not None:
            data.update(imported)
            try:
                native_app_session(data)
            except NativeBackendSetupError as err:
                _LOGGER.error("Saved Tuya mobile app session import is incomplete: %s", err)
                return False
            await hass.async_add_executor_job(import_path.unlink)
            changed = True

    if changed:
        hass.config_entries.async_update_entry(entry, data=data, version=7)
    return True


def _read_native_session_import(path: Path) -> dict | None:
    """Read and validate one explicitly staged beta-session migration file."""
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        raise ValueError("session import is not valid JSON") from err
    if not isinstance(payload, dict):
        raise ValueError("session import must be an object")
    session = payload.get(CONF_NATIVE_APP_SESSION)
    local_keys = payload.get(CONF_DEVICE_LOCAL_KEYS)
    protocols = payload.get(CONF_DEVICE_PROTOCOL_VERSIONS, {})
    if not isinstance(session, dict):
        raise ValueError("session import has no native app session")
    if not isinstance(local_keys, dict) or not local_keys or any(
        not isinstance(device_id, str)
        or not device_id.strip()
        or not isinstance(local_key, str)
        or not local_key.strip()
        for device_id, local_key in local_keys.items()
    ):
        raise ValueError("session import has no valid camera keys")
    if not isinstance(protocols, dict):
        raise ValueError("session import camera protocols are invalid")
    return {
        CONF_NATIVE_APP_SESSION: session,
        CONF_DEVICE_LOCAL_KEYS: local_keys,
        CONF_DEVICE_PROTOCOL_VERSIONS: protocols,
    }


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    _async_update_camera_repair_issues(hass)

    cache_path = Path(hass.config.path(".storage", DOMAIN, f"{entry.entry_id}_recordings.json"))
    entry_data = _entry_runtime_data(entry)
    _async_scrub_legacy_entry_data(hass, entry, entry_data)
    try:
        native_app_session(entry_data)
    except NativeBackendSetupError:
        raise ConfigEntryAuthFailed("Tuya mobile app camera playback authorization is required")
    client = TuyaRecordingsClient(
        entry_data,
        cache_path=cache_path,
        hass=hass,
        ffmpeg_binary=get_ffmpeg_manager(hass).binary,
    )
    native_inventory = _native_camera_inventory(entry_data)
    if native_inventory is not None:
        client.set_camera_inventory(native_inventory, source="native_app_inventory")
    else:
        # Entries created before v7 lack this setup-time inventory. Retain their
        # legacy registry behavior until reauthorization records it.
        @callback
        def update_legacy_camera_inventory(event=None):
            device_registry = dr.async_get(hass)
            entity_entries = list(er.async_get(hass).entities.values())
            inventory = _official_tuya_camera_device_ids(
                entity_entries,
                [device_registry.async_get(entity.device_id) for entity in entity_entries if entity.device_id],
            )
            changed = inventory != client.camera_inventory
            client.set_camera_inventory(inventory, source="legacy_official_tuya_registry")
            if changed:
                async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry.entry_id)

        update_legacy_camera_inventory()
        entry.async_on_unload(hass.bus.async_listen("entity_registry_updated", update_legacy_camera_inventory))
        entry.async_on_unload(hass.bus.async_listen("device_registry_updated", update_legacy_camera_inventory))

    await hass.async_add_executor_job(client.load_cache)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"client": client, "entry": entry}
    async_setup_camera_devices(hass, entry, client)
    entry.async_on_unload(entry.add_update_listener(_async_update_options))
    _async_register_services(hass)
    _async_register_views(hass)
    await async_update_panel_visibility(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    monitor = StorageRepairMonitor(hass, entry.entry_id, client)
    hass.data[DOMAIN][entry.entry_id][STORAGE_REPAIRS] = monitor
    monitor.start()
    entry.async_on_unload(monitor.close)
    _async_schedule_media_sync(hass, entry)
    return True


def _async_scrub_legacy_entry_data(hass: HomeAssistant, entry: ConfigEntry, entry_data: dict) -> None:
    clean_data = {
        key: value
        for key, value in entry.data.items()
        if key not in STALE_ENTRY_KEYS and key != CONF_THUMBNAIL_SYNC_ENABLED
    }
    clean_options = {
        key: value
        for key, value in entry.options.items()
        if key not in STALE_ENTRY_KEYS and key != CONF_THUMBNAIL_SYNC_ENABLED
    }
    if clean_data != dict(entry.data) or clean_options != dict(entry.options):
        hass.config_entries.async_update_entry(entry, data=clean_data, options=clean_options)


def _entry_runtime_data(entry: ConfigEntry) -> dict:
    """Combine persisted setup and options for one runtime client."""
    runtime = {**entry.data, **entry.options}
    # Inventory refresh owns this field; options must not resurrect old PVs.
    runtime.pop(CONF_DEVICE_PROTOCOL_VERSIONS, None)
    if CONF_DEVICE_PROTOCOL_VERSIONS in entry.data:
        runtime[CONF_DEVICE_PROTOCOL_VERSIONS] = entry.data[CONF_DEVICE_PROTOCOL_VERSIONS]
    media_sync_enabled = bool(runtime.get(CONF_MEDIA_SYNC_ENABLED, DEFAULT_MEDIA_SYNC_ENABLED))
    runtime[CONF_THUMBNAIL_SYNC_ENABLED] = media_sync_enabled
    # Pausing camera work is meaningful in both modes. In the default
    # timeline mode it stops catalog refresh and live SD playback; with
    # caching enabled it also stops cache and thumbnail work.
    runtime[CONF_CLOUD_ACTIVITY_PAUSED] = bool(
        runtime.get(CONF_CLOUD_ACTIVITY_PAUSED, False)
    )
    return runtime


def _async_update_camera_repair_issues(hass: HomeAssistant) -> None:
    # Older releases incorrectly warned that cameras needed LocalTuya entries.
    ir.async_delete_issue(hass, DOMAIN, "localtuya_camera_setup_incomplete")


def _native_camera_inventory(entry_data: dict) -> dict[str, str] | None:
    value = entry_data.get(CONF_DEVICE_INVENTORY)
    if not isinstance(value, dict):
        return None
    inventory = {
        str(device_id): str(name)
        for device_id, name in value.items()
        if isinstance(device_id, str)
        and device_id.strip()
        and isinstance(name, str)
        and name.strip()
    }
    return inventory or None


def _official_tuya_camera_device_ids(entity_entries, device_entries) -> dict[str, str]:
    camera_registry_ids = {
        entry.device_id
        for entry in entity_entries
        if getattr(entry, "platform", "") == "tuya"
        and str(getattr(entry, "entity_id", "")).startswith("camera.")
        and getattr(entry, "device_id", None)
        and getattr(entry, "disabled_by", None) is None
    }
    cameras: dict[str, str] = {}
    for device in device_entries:
        if getattr(device, "id", None) not in camera_registry_ids:
            continue
        for domain, device_id in getattr(device, "identifiers", set()):
            if domain == "tuya" and device_id:
                cameras[str(device_id)] = getattr(device, "name_by_user", None) or getattr(device, "name", None) or str(device_id)
    return cameras


async def _async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not isinstance(entry_data, dict) or not isinstance(entry_data.get("client"), TuyaRecordingsClient):
        return
    client: TuyaRecordingsClient = entry_data["client"]
    was_paused = client.cloud_activity_paused
    await hass.async_add_executor_job(client.update_options, _entry_runtime_data(entry))
    await async_refresh_storage_repairs(entry_data)
    _async_schedule_media_sync(hass, entry)
    if client.cloud_activity_paused:
        await async_pause_camera_work(hass, entry.entry_id)
    elif was_paused:
        await async_resume_camera_work(hass, entry.entry_id)
    await async_update_panel_visibility(hass)
    async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry.entry_id)


async def async_update_panel_visibility(hass: HomeAssistant) -> None:
    """Keep the shared panel available only while an account is active."""
    await async_register_frontend(hass, enabled=any(
        not item["client"].cloud_activity_paused for item in _configured_entries(hass)
    ))


async def async_pause_camera_work(hass: HomeAssistant, entry_id: str) -> None:
    """Clear queued Tuya camera work for an entry while camera activity is paused."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    if not isinstance(entry_data, dict):
        return
    entry_data[DATA_MEDIA_SYNC_PENDING] = False
    _async_cancel_sync_followups(entry_data)
    entry_data.pop(DATA_MEDIA_SYNC_REFRESH_CATALOG, None)
    entry_data[DATA_THUMBNAIL_SYNC_PENDING] = False
    entry_data.pop(DATA_THUMBNAIL_SYNC_LIMIT, None)
    entry_data.pop(DATA_THUMBNAIL_SYNC_REQUIRE_MEDIA, None)
    entry_data.pop(DATA_THUMBNAIL_SYNC_REFRESH_CATALOG, None)
    entry_data[DATA_THUMBNAIL_SYNC_RETRY_AFTER] = _thumbnail_background_cooldown_until(hass)
    if timer := entry_data.pop(DATA_CAMERA_RESUME_TIMER, None):
        timer()


async def async_resume_camera_work(hass: HomeAssistant, entry_id: str) -> None:
    """Clear camera backoff when explicitly enabled cache work resumes."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    if not isinstance(entry_data, dict):
        return
    client = entry_data.get("client")
    if not isinstance(client, TuyaRecordingsClient) or client.cloud_activity_paused:
        return
    await hass.async_add_executor_job(client.reset_camera_work_backoff)
    if timer := entry_data.pop(DATA_CAMERA_RESUME_TIMER, None):
        timer()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if isinstance(entry_data, dict) and isinstance(entry_data.get("client"), TuyaRecordingsClient):
        entry_data[DATA_UNLOADING] = True
        if cancellation := entry_data.get(DATA_INVENTORY_REFRESH_CANCEL):
            cancellation.set()
        if monitor := entry_data.get(STORAGE_REPAIRS):
            monitor.close()
        _async_cancel_media_sync_schedule(entry_data)
        await hass.async_add_executor_job(entry_data["client"].close)
        await async_pause_camera_work(hass, entry.entry_id)
        tasks = [task for key in (DATA_CAMERA_WORK_TASK, DATA_CATALOG_REFRESH_TASK, DATA_INVENTORY_REFRESH_TASK)
                 if isinstance(task := entry_data.get(key), asyncio.Task) and not task.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=10)
            if pending:
                _LOGGER.error("Tuya Recordings unload is waiting for cancelled camera work to finish")
                return False
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if _configured_entries(hass):
        await async_update_panel_visibility(hass)
    if not _configured_entries(hass):
        hass.services.async_remove(DOMAIN, SERVICE_REFRESH)
        hass.services.async_remove(DOMAIN, SERVICE_CLEAR_CACHE)
        hass.services.async_remove(DOMAIN, SERVICE_CLEAR_VIDEO_CACHE)
        hass.services.async_remove(DOMAIN, SERVICE_SYNC_MEDIA)
        hass.services.async_remove(DOMAIN, SERVICE_POPULATE_THUMBNAILS)
        hass.services.async_remove(DOMAIN, "delete_local_recording")
        hass.services.async_remove(DOMAIN, "allow_local_recording_downloads")
        hass.services.async_remove(DOMAIN, "set_camera_order")
        ha_frontend.async_remove_panel(hass, FRONTEND_URL_PATH, warn_if_unknown=False)
        hass.data.get(DOMAIN, {}).pop("_panel_registered", None)
    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Reload Tuya Recordings."""
    if not await async_unload_entry(hass, entry):
        return False
    return await async_setup_entry(hass, entry)


async def _async_refresh_inventory(hass: HomeAssistant, entry_data: dict) -> None:
    """Own the executor work independently of the service caller's lifetime."""
    if entry_data.get(DATA_UNLOADING):
        raise CameraWorkCancelled("Entry is unloading")
    task = entry_data.get(DATA_INVENTORY_REFRESH_TASK)
    if task is not None and not task.done():
        raise CameraWorkBusy("Inventory refresh is already running")
    cancel_event = threading.Event()
    entry_data[DATA_INVENTORY_REFRESH_CANCEL] = cancel_event
    entry = entry_data["entry"]
    runtime_data = _entry_runtime_data(entry)

    def refresh():
        with camera_work_scope(cancel_event):
            if cancel_event.is_set():
                raise CameraWorkCancelled("Inventory refresh cancelled")
            return entry_data["client"].refresh_inventory(runtime_data)

    async def run():
        updates = await hass.async_add_executor_job(copy_context().run, refresh)
        if (cancel_event.is_set() or entry_data.get(DATA_UNLOADING)
                or hass.data.get(DOMAIN, {}).get(entry.entry_id) is not entry_data):
            raise CameraWorkCancelled("Inventory refresh cancelled")
        hass.config_entries.async_update_entry(entry, data={**entry.data, **updates})

    task = asyncio.create_task(run())
    entry_data[DATA_INVENTORY_REFRESH_TASK] = task

    def finished(done):
        if entry_data.get(DATA_INVENTORY_REFRESH_TASK) is done:
            entry_data.pop(DATA_INVENTORY_REFRESH_TASK, None)
            entry_data.pop(DATA_INVENTORY_REFRESH_CANCEL, None)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(finished)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel_event.set()
        raise


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_REFRESH):
        return

    async def refresh_recordings(call) -> None:
        entries = _entries_for_call(hass, call.data.get(CONF_ENTRY_ID))
        for entry_data in entries:
            if entry_data.get(DATA_UNLOADING):
                continue
            if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE):
                _LOGGER.info("Skipping Tuya Recordings refresh during interactive playback")
                continue
            if _entry_cloud_paused(entry_data):
                _LOGGER.info("Skipping Tuya Recordings refresh because camera activity is paused")
                continue
            request_token = None
            started = time.monotonic()
            try:
                lock = entry_data.setdefault(DATA_MANUAL_REFRESH_LOCK, asyncio.Lock())
                if lock.locked():
                    _LOGGER.info("Tuya Recordings manual refresh is already running")
                    continue
                async with lock:
                    request_token = MANUAL_REFRESH_ID.set(uuid4().hex[:12])
                    _LOGGER.info(
                        "Tuya Recordings manual refresh started request_id=%s",
                        MANUAL_REFRESH_ID.get(),
                    )
                    task = entry_data.get(DATA_CATALOG_REFRESH_TASK)
                    if task is not None and not task.done():
                        _LOGGER.info(
                            "Tuya Recordings manual refresh interrupting catalog pass and waiting for cleanup request_id=%s",
                            MANUAL_REFRESH_ID.get(),
                        )
                        entry_data["client"].interrupt_catalog_refresh()
                        await asyncio.shield(task)
                    if (entry_data.get(DATA_UNLOADING)
                            or entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE) or _entry_cloud_paused(entry_data)):
                        _LOGGER.info(
                            "Tuya Recordings manual refresh deferred request_id=%s reason=playback_or_pause",
                            MANUAL_REFRESH_ID.get(),
                        )
                        continue
                    client = entry_data["client"]
                    entry = entry_data["entry"]
                    if CONF_NATIVE_APP_SESSION in getattr(entry, "data", {}):
                        await _async_refresh_inventory(hass, entry_data)
                    if entry_data.get(DATA_UNLOADING):
                        continue
                    if client.media_sync_enabled:
                        await hass.async_add_executor_job(
                            copy_context().run, manual_catalog_refresh()(client.refresh_recent_recordings),
                        )
                    else:
                        await _async_request_catalog_refresh(
                            hass, entry_data["entry"].entry_id, "service", wait=True
                        )
            except CameraWorkCancelled:
                _LOGGER.info("Tuya Recordings manual refresh cancelled request_id=%s", MANUAL_REFRESH_ID.get())
                continue
            except TuyaRecordingsAuthError as exc:
                if entry_data.get(DATA_UNLOADING):
                    continue
                _LOGGER.warning(
                    "Tuya Recordings manual refresh needs reauthentication request_id=%s",
                    MANUAL_REFRESH_ID.get(),
                )
                entry_data["entry"].async_start_reauth(hass)
                raise ConfigEntryAuthFailed("Tuya Recordings session expired") from exc
            except Exception as exc:
                _LOGGER.error(
                    "Tuya Recordings manual refresh failed request_id=%s error_type=%s",
                    MANUAL_REFRESH_ID.get(), type(exc).__name__,
                )
                raise
            finally:
                if request_token is not None:
                    _LOGGER.info(
                        "Tuya Recordings manual refresh finished request_id=%s elapsed_seconds=%.2f",
                        MANUAL_REFRESH_ID.get(), time.monotonic() - started,
                    )
                    MANUAL_REFRESH_ID.reset(request_token)
            if not entry_data.get(DATA_UNLOADING):
                async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry_data["entry"].entry_id)

    async def clear_cache(call) -> None:
        entries = _entries_for_call(hass, call.data.get(CONF_ENTRY_ID))
        for entry_data in entries:
            await hass.async_add_executor_job(entry_data["client"].clear_cache)
            await _async_clear_person_history(hass, entry_data["entry"].entry_id)
            async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry_data["entry"].entry_id)

    async def clear_video_cache(call) -> None:
        entries = _entries_for_call(hass, call.data.get(CONF_ENTRY_ID))
        for entry_data in entries:
            result = await hass.async_add_executor_job(entry_data["client"].clear_video_cache)
            _LOGGER.info(
                "Deleted %s cached Tuya recording video(s) and %s temp file(s) from %s",
                result["deleted_videos"],
                result["deleted_temp_files"],
                result["path"],
            )
            async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry_data["entry"].entry_id)

    async def delete_local_recording(call) -> None:
        for entry_data in _entries_for_call(hass, call.data.get(CONF_ENTRY_ID)):
            await hass.async_add_executor_job(entry_data["client"].delete_local_recording,
                call.data["dev_id"], call.data["start"], call.data["end"])
            async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry_data["entry"].entry_id)

    async def allow_local_recording_downloads(call) -> None:
        for entry_data in _entries_for_call(hass, call.data.get(CONF_ENTRY_ID)):
            await hass.async_add_executor_job(entry_data["client"].allow_local_recording_downloads,
                call.data.get("dev_id"), call.data.get("start"), call.data.get("end"))
            async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry_data["entry"].entry_id)

    async def sync_media(call) -> None:
        entries = _entries_for_call(hass, call.data.get(CONF_ENTRY_ID))
        for entry_data in entries:
            if _entry_cloud_paused(entry_data):
                _LOGGER.info("Skipping Tuya Recordings media sync because camera activity is paused")
                continue
            await _async_request_camera_work(hass, entry_data["entry"].entry_id, "service", media=True, thumbnails=True, wait=True)

    async def set_camera_order(call) -> None:
        for entry_data in _entries_for_call(hass, call.data["entry_id"]):
            client = entry_data["client"]
            order = call.data["camera_order"]
            known = set(client._camera_inventory or {}) | {
                camera["devId"] for camera in (client._camera_index_cache or {}).get("cameras", []) if camera.get("devId")}
            if any(dev_id not in known for dev_id in order):
                raise ValueError("Camera order contains a camera not discovered in this account")
            entry = entry_data["entry"]
            hass.config_entries.async_update_entry(entry, options={**entry.options, "camera_order": list(order)})
            client.camera_order = list(order)
            async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry.entry_id)

    async def populate_thumbnails(call) -> None:
        entries = _entries_for_call(hass, call.data.get(CONF_ENTRY_ID))
        limit = int(call.data.get(CONF_LIMIT) or THUMBNAIL_SYNC_LIMIT)
        for entry_data in entries:
            if _entry_cloud_paused(entry_data):
                _LOGGER.info("Skipping Tuya Recordings thumbnail sync because camera activity is paused")
                continue
            await _async_request_camera_work(
                hass,
                entry_data["entry"].entry_id,
                "service",
                thumbnails=True,
                thumbnail_limit=limit,
                require_media_sync=True,
                refresh_catalog=False,
                wait=True,
            )

    schema = vol.Schema({vol.Optional(CONF_ENTRY_ID): str})
    thumbnail_schema = vol.Schema(
        {
            vol.Optional(CONF_ENTRY_ID): str,
            vol.Optional(CONF_LIMIT, default=THUMBNAIL_SYNC_LIMIT): vol.All(vol.Coerce(int), vol.Range(min=1, max=50)),
        }
    )
    hass.services.async_register(DOMAIN, SERVICE_REFRESH, refresh_recordings, schema=schema)
    hass.services.async_register(DOMAIN, SERVICE_CLEAR_CACHE, clear_cache, schema=schema)
    hass.services.async_register(DOMAIN, SERVICE_CLEAR_VIDEO_CACHE, clear_video_cache, schema=schema)
    hass.services.async_register(DOMAIN, SERVICE_SYNC_MEDIA, sync_media, schema=schema)
    hass.services.async_register(DOMAIN, SERVICE_POPULATE_THUMBNAILS, populate_thumbnails, schema=thumbnail_schema)
    hass.services.async_register(DOMAIN, "delete_local_recording", delete_local_recording, schema=vol.Schema({
        vol.Required(CONF_ENTRY_ID): vol.All(str, vol.Length(min=1)), vol.Required("dev_id"): str,
        vol.Required("start"): cv.positive_int, vol.Required("end"): cv.positive_int,
    }))
    hass.services.async_register(DOMAIN, "allow_local_recording_downloads", allow_local_recording_downloads, schema=vol.Schema({
        vol.Optional(CONF_ENTRY_ID): str, vol.Optional("dev_id"): str,
        vol.Optional("start"): cv.positive_int, vol.Optional("end"): cv.positive_int,
    }))
    hass.services.async_register(DOMAIN, "set_camera_order", set_camera_order, schema=vol.Schema({
        vol.Required(CONF_ENTRY_ID): vol.All(str, vol.Length(min=1)),
        vol.Required("camera_order"): vol.All([vol.All(str, vol.Length(min=1))], vol.Unique()),
    }))


async def _async_clear_person_history(hass: HomeAssistant, entry_id: str) -> None:
    view = hass.data.setdefault(DOMAIN, {}).get("_panel_data_view")
    if view is None:
        view = TuyaRecordingsPanelDataView(hass)
    await view.async_clear_notification_history(entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await _async_clear_person_history(hass, entry.entry_id)


def _async_register_views(hass: HomeAssistant) -> None:
    if hass.data.setdefault(DOMAIN, {}).get("_playback_view_registered"):
        return
    view = TuyaRecordingsPanelDataView(hass)
    hass.http.register_view(view)
    hass.data[DOMAIN]["_panel_data_view"] = view
    hass.http.register_view(TuyaRecordingsDebugView(hass))
    hass.http.register_view(TuyaRecordingsPlaybackView(hass))
    hass.http.register_view(TuyaRecordingsTimelineView(hass))
    hass.http.register_view(TuyaRecordingsThumbnailView(hass))
    hass.data[DOMAIN]["_playback_view_registered"] = True


def _async_schedule_media_sync(hass: HomeAssistant, entry: ConfigEntry) -> None:
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if not isinstance(entry_data, dict):
        return
    _async_cancel_media_sync_schedule(entry_data)
    client = entry_data.get("client")
    if isinstance(client, TuyaRecordingsClient) and client.media_retention_hours > 0:
        async def _run_local_retention(now):
            del now
            if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE) or client._closed:
                return
            try:
                result = await hass.async_add_executor_job(client.maintain_local_media)
                if result.get("deleted_videos") or result.get("deleted_thumbnails"):
                    async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry.entry_id)
            except Exception:
                _LOGGER.exception("Local recording retention failed for %s", entry.entry_id)
            finally:
                await async_refresh_storage_repairs(entry_data)
        entry_data[DATA_LOCAL_RETENTION_SCHEDULE] = [
            async_track_time_interval(hass, _run_local_retention, MEDIA_SYNC_INTERVAL),
            async_call_later(hass, CATALOG_SYNC_STARTUP_DELAY, _run_local_retention),
        ]
    if (
        not isinstance(client, TuyaRecordingsClient)
        or client.cloud_activity_paused
        or not _client_recording_backend_available(client)
    ):
        return

    if not client.media_sync_enabled:
        async def _run_catalog_cycle(now) -> None:
            del now
            if _entry_cloud_paused(_entry_data(hass, entry.entry_id)):
                return
            await _async_request_catalog_refresh(hass, entry.entry_id, "catalog_cycle")

        entry_data[DATA_MEDIA_SYNC_SCHEDULE] = [
            async_track_time_interval(
                hass,
                _run_catalog_cycle,
                timedelta(minutes=client.catalog_sync_minutes),
            ),
            async_call_later(hass, CATALOG_SYNC_STARTUP_DELAY, _run_catalog_cycle),
        ]
        return

    async def _run_cache_cycle(now) -> None:
        if _entry_cloud_paused(_entry_data(hass, entry.entry_id)):
            return
        # Discover older days before selecting downloads, on the same bounded
        # catalog queue used without caching. Never overlap catalog and transfer.
        await _async_request_catalog_refresh(hass, entry.entry_id, "cache_cycle", wait=True)
        await _async_request_camera_work(
            hass,
            entry.entry_id,
            "cache_cycle",
            media=True,
            thumbnails=True,
            thumbnail_limit=THUMBNAIL_BACKGROUND_LIMIT,
            require_media_sync=True,
            refresh_catalog=False,
        )

    entry_data[DATA_MEDIA_SYNC_SCHEDULE] = [
        async_track_time_interval(hass, _run_cache_cycle, MEDIA_SYNC_INTERVAL),
        async_call_later(hass, MEDIA_SYNC_STARTUP_DELAY, _run_cache_cycle),
    ]


def _async_cancel_media_sync_schedule(entry_data: dict) -> None:
    """Cancel every timer owned by optional local media caching."""
    for cancel in entry_data.pop(DATA_MEDIA_SYNC_SCHEDULE, []):
        cancel()
    for cancel in entry_data.pop(DATA_LOCAL_RETENTION_SCHEDULE, []):
        cancel()
    _async_cancel_sync_followups(entry_data)


def _async_cancel_sync_followups(entry_data: dict) -> None:
    for key in (DATA_MEDIA_SYNC_FOLLOWUP, DATA_CATALOG_SYNC_FOLLOWUP):
        if state := entry_data.pop(key, None):
            state[0]()


def _async_schedule_sync_followup(hass: HomeAssistant, entry_id: str,
                                  delay: float | None, *, catalog: bool = False) -> None:
    """Continue bounded work without resetting its camera safety clocks."""
    entry_data = _entry_data(hass, entry_id)
    if not isinstance(entry_data, dict):
        return
    client = entry_data.get("client")
    if (not isinstance(client, TuyaRecordingsClient) or client._closed
            or client.cloud_activity_paused or not client.media_sync_enabled):
        return
    key = DATA_CATALOG_SYNC_FOLLOWUP if catalog else DATA_MEDIA_SYNC_FOLLOWUP
    previous = entry_data.get(key)
    if delay is None:
        if previous:
            entry_data.pop(key)[0]()
        return
    delay = max(30.0, float(delay))
    due = _monotonic(hass) + delay
    if previous and previous[1] <= due:
        return
    if previous:
        previous[0]()

    async def resume_work():
        if _entry_data(hass, entry_id) is not entry_data or entry_data.get(key) is not state:
            return
        entry_data.pop(key, None)
        if client._closed or client.cloud_activity_paused or not client.media_sync_enabled:
            return
        if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE) or client.background_work_paused:
            _async_schedule_sync_followup(hass, entry_id, 30, catalog=catalog)
            return
        if catalog:
            await _async_request_catalog_refresh(hass, entry_id, "initial_catalog_continuation", wait=True)
            _async_schedule_sync_followup(
                hass, entry_id, client.initial_catalog_retry_delay(), catalog=True,
            )
        await _async_request_camera_work(
            hass, entry_id, "sync_continuation", media=True, refresh_catalog=False,
        )

    async def resume(_now):
        tokens = [(variable, variable.set(value)) for variable, value in (
            (MANUAL_REFRESH_ID, "-"), (ON_DEMAND_DAY_CATALOG, False),
            (ON_DEMAND_OFFER_RETRIES, False),
        )]
        try:
            await resume_work()
        finally:
            for variable, token in reversed(tokens):
                variable.reset(token)

    state = (async_call_later(hass, delay, resume), due)
    entry_data[key] = state
    _LOGGER.debug("Tuya Recordings queued %s continuation entry=%s delay_seconds=%.1f",
                  "initial catalog" if catalog else "Media Sync", entry_id, delay)


async def _async_run_sync_cycle(hass: HomeAssistant, entry_id: str, reason: str) -> None:
    await _async_request_camera_work(hass, entry_id, reason, media=True, thumbnails=True, wait=True)


async def _async_request_catalog_refresh(
    hass: HomeAssistant,
    entry_id: str,
    reason: str,
    *,
    wait: bool = False,
) -> None:
    """Queue one lightweight, newest-first recording catalog pass.

    This is deliberately separate from optional local media caching. The
    native backend's shared command queue keeps it behind active playback and
    other camera commands.
    """
    entry_data = _entry_data(hass, entry_id)
    if not isinstance(entry_data, dict) or not isinstance(entry_data.get("client"), TuyaRecordingsClient):
        return
    client: TuyaRecordingsClient = entry_data["client"]
    if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE):
        _LOGGER.debug("Skipping Tuya Recordings catalog refresh during interactive playback")
        _async_schedule_sync_followup(hass, entry_id, 30, catalog=True)
        return
    if client.cloud_activity_paused or not _client_recording_backend_available(client):
        return

    task = entry_data.get(DATA_CATALOG_REFRESH_TASK)
    manual_lock = entry_data.get(DATA_MANUAL_REFRESH_LOCK)
    if reason != "service" and manual_lock is not None and manual_lock.locked():
        return
    if reason == "service" and task is not None and not task.done():
        # Cooperatively stop the worker and join its transport cleanup before
        # beginning a distinct manual request. Do not cancel the executor task.
        client.interrupt_catalog_refresh()
        await asyncio.shield(task)
        if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE) or client.cloud_activity_paused:
            return
        return await _async_request_catalog_refresh(hass, entry_id, reason, wait=wait)
    if task is None or task.done():
        task = hass.async_create_task(_async_run_catalog_refresh(hass, entry_id, reason))
        entry_data[DATA_CATALOG_REFRESH_TASK] = task
    if wait:
        await task


async def _async_run_catalog_refresh(hass: HomeAssistant, entry_id: str, reason: str) -> None:
    """Run one bounded metadata-only catalog pass without media transfer."""
    entry_data = _entry_data(hass, entry_id)
    if not isinstance(entry_data, dict) or not isinstance(entry_data.get("client"), TuyaRecordingsClient):
        return
    client: TuyaRecordingsClient = entry_data["client"]
    # Timers may inherit the context that registered them during a service call.
    background_tokens = []
    if reason != "service":
        for variable, value in ((MANUAL_REFRESH_ID, "-"), (ON_DEMAND_DAY_CATALOG, False), (ON_DEMAND_OFFER_RETRIES, False)):
            background_tokens.append((variable, variable.set(value)))
    try:
        if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE) or client.cloud_activity_paused:
            return
        refresh = client.refresh_background_catalog
        if reason == "service":
            refresh = manual_catalog_refresh()(refresh)
        refresh = camera_work_scope(client.catalog_work_cancellation())(refresh)
        result = await hass.async_add_executor_job(copy_context().run, refresh, CATALOG_SYNC_DAYS_PER_PASS)
        cameras = result.get("cameras", []) if isinstance(result, dict) else []
        _LOGGER.info(
            "Tuya Recordings catalog pass finished entry=%s source=%s request_id=%s cameras=%s failures=%s offline=%s",
            entry_id, reason, MANUAL_REFRESH_ID.get(), len(cameras),
            sum(bool(camera.get("bridgeStatus", {}).get("error")) for camera in cameras),
            sum(camera.get("bridgeStatus", {}).get("status") == "offline" for camera in cameras),
        )
        if not client.cloud_activity_paused:
            async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry_id)
            _async_schedule_sync_followup(
                hass, entry_id, client.initial_catalog_retry_delay(), catalog=True,
            )
    except (CameraWorkBusy, CameraWorkCancelled):
        _LOGGER.debug("Tuya Recordings catalog refresh deferred for %s", entry_id)
    except TuyaRecordingsAuthError as exc:
        if not client.cloud_activity_paused:
            entry_data["entry"].async_start_reauth(hass)
        raise ConfigEntryAuthFailed("Tuya Recordings session expired") from exc
    finally:
        if entry_data.get(DATA_CATALOG_REFRESH_TASK) is asyncio.current_task():
            entry_data.pop(DATA_CATALOG_REFRESH_TASK, None)
        for variable, token in reversed(background_tokens):
            variable.reset(token)


async def _async_request_camera_work(
    hass: HomeAssistant,
    entry_id: str,
    reason: str,
    *,
    media: bool = False,
    thumbnails: bool = False,
    thumbnail_limit: int = THUMBNAIL_SYNC_LIMIT,
    require_media_sync: bool = True,
    refresh_catalog: bool = True,
    wait: bool = False,
) -> None:
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    if not isinstance(entry_data, dict) or not isinstance(entry_data.get("client"), TuyaRecordingsClient):
        return
    client: TuyaRecordingsClient = entry_data["client"]
    if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE):
        _LOGGER.debug("Skipping Tuya Recordings %s work during interactive playback", reason)
        if media:
            _async_schedule_sync_followup(hass, entry_id, 30)
        return
    if client.cloud_activity_paused:
        entry_data[DATA_MEDIA_SYNC_PENDING] = False
        entry_data[DATA_THUMBNAIL_SYNC_PENDING] = False
        return
    if not _client_recording_backend_available(client):
        entry_data.pop(DATA_MEDIA_SYNC_PENDING, None)
        entry_data.pop(DATA_THUMBNAIL_SYNC_PENDING, None)
        entry_data.pop(DATA_THUMBNAIL_SYNC_LIMIT, None)
        entry_data.pop(DATA_THUMBNAIL_SYNC_REQUIRE_MEDIA, None)
        entry_data.pop(DATA_THUMBNAIL_SYNC_REFRESH_CATALOG, None)
        _LOGGER.debug("Skipping Tuya Recordings %s work because APK-native playback backend is not available", reason)
        return
    queued = False
    if media and client.media_sync_enabled:
        entry_data[DATA_MEDIA_SYNC_PENDING] = True
        entry_data[DATA_MEDIA_SYNC_REFRESH_CATALOG] = bool(
            entry_data.get(DATA_MEDIA_SYNC_REFRESH_CATALOG, False) or refresh_catalog
        )
        queued = True
    thumbnail_cooling = (
        refresh_catalog
        and float(entry_data.get(DATA_THUMBNAIL_SYNC_RETRY_AFTER) or 0) > _monotonic(hass)
    )
    if thumbnails and client.media_sync_enabled and not thumbnail_cooling:
        if refresh_catalog:
            entry_data.pop(DATA_THUMBNAIL_SYNC_RETRY_AFTER, None)
        if not entry_data.get(DATA_THUMBNAIL_SYNC_RUNNING):
            entry_data[DATA_THUMBNAIL_SYNC_PENDING] = True
            previous_limit = entry_data.get(DATA_THUMBNAIL_SYNC_LIMIT)
            thumbnail_limit = max(1, int(thumbnail_limit or THUMBNAIL_BACKGROUND_LIMIT))
            entry_data[DATA_THUMBNAIL_SYNC_LIMIT] = (
                thumbnail_limit if previous_limit is None else
                min(int(previous_limit), thumbnail_limit)
            )
            entry_data[DATA_THUMBNAIL_SYNC_REQUIRE_MEDIA] = bool(
                entry_data.get(DATA_THUMBNAIL_SYNC_REQUIRE_MEDIA, True) and require_media_sync
            )
            entry_data[DATA_THUMBNAIL_SYNC_REFRESH_CATALOG] = bool(
                entry_data.get(DATA_THUMBNAIL_SYNC_REFRESH_CATALOG, False) or refresh_catalog
            )
        queued = True
    if not queued:
        return

    task = entry_data.get(DATA_CAMERA_WORK_TASK)
    if task is None or task.done():
        task = hass.async_create_task(_async_run_camera_work(hass, entry_id, reason))
        entry_data[DATA_CAMERA_WORK_TASK] = task
    if wait:
        await task


def _client_recording_backend_available(client: TuyaRecordingsClient) -> bool:
    backend = getattr(client, "_recordings_backend", None)
    if backend is None:
        return True
    if getattr(backend, "name", "") == "apk-native-not-configured":
        return False
    return bool(getattr(backend, "clip_playback_available", True))


async def _async_run_camera_work(hass: HomeAssistant, entry_id: str, reason: str) -> None:
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    if not isinstance(entry_data, dict) or not isinstance(entry_data.get("client"), TuyaRecordingsClient):
        return
    client: TuyaRecordingsClient = entry_data["client"]
    while True:
        if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE):
            entry_data[DATA_MEDIA_SYNC_PENDING] = False
            entry_data.pop(DATA_MEDIA_SYNC_REFRESH_CATALOG, None)
            entry_data[DATA_THUMBNAIL_SYNC_PENDING] = False
            _async_schedule_sync_followup(hass, entry_id, 30)
            return
        if client.cloud_activity_paused:
            await async_pause_camera_work(hass, entry_id)
            return
        if entry_data.pop(DATA_MEDIA_SYNC_PENDING, False):
            if (client.media_sync_enabled and not client.cloud_activity_paused
                    and not entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE)):
                entry_data[DATA_MEDIA_SYNC_RUNNING] = True
                try:
                    cancellation = client.media_work_cancellation()
                    refresh_catalog = bool(entry_data.pop(DATA_MEDIA_SYNC_REFRESH_CATALOG, True))
                    result = await hass.async_add_executor_job(client.sync_recordings, cancellation, refresh_catalog)
                    _LOGGER.info("Tuya Recordings media sync result for %s via %s: %s", entry_id, reason, result)
                    _async_schedule_sync_followup(
                        hass, entry_id, 30 if result.get("cancelled") else result.get("retry_after"),
                    )
                except (CameraWorkBusy, CameraWorkCancelled):
                    _LOGGER.debug("Tuya Recordings media work stopped for %s", entry_id)
                    _async_schedule_sync_followup(hass, entry_id, 30)
                    return
                except TuyaRecordingsAuthError as exc:
                    entry_data["entry"].async_start_reauth(hass)
                    raise ConfigEntryAuthFailed("Tuya Recordings session expired") from exc
                finally:
                    entry_data[DATA_MEDIA_SYNC_RUNNING] = False
                    await async_refresh_storage_repairs(entry_data)
                async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry_id)
            continue

        if entry_data.pop(DATA_THUMBNAIL_SYNC_PENDING, False):
            limit = max(1, int(entry_data.pop(DATA_THUMBNAIL_SYNC_LIMIT, THUMBNAIL_SYNC_LIMIT) or THUMBNAIL_BACKGROUND_LIMIT))
            require_media_sync = bool(entry_data.pop(DATA_THUMBNAIL_SYNC_REQUIRE_MEDIA, True))
            refresh_catalog = bool(entry_data.pop(DATA_THUMBNAIL_SYNC_REFRESH_CATALOG, True))
            if client.cloud_activity_paused or entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE):
                continue
            if require_media_sync and not client.media_sync_enabled:
                continue
            if not client.media_sync_enabled:
                continue
            entry_data[DATA_THUMBNAIL_SYNC_RUNNING] = True
            try:
                cancellation = client.thumbnail_work_cancellation(require_media_sync)
                result = await hass.async_add_executor_job(
                    client.sync_thumbnails,
                    limit,
                    cancellation,
                    refresh_catalog,
                )
                if client.cloud_activity_paused:
                    return
                if result.get("checked") or result.get("failed"):
                    entry_data[DATA_THUMBNAIL_SYNC_RETRY_AFTER] = _thumbnail_background_cooldown_until(hass)
                else:
                    entry_data.pop(DATA_THUMBNAIL_SYNC_RETRY_AFTER, None)
                _LOGGER.info("Tuya Recordings thumbnail sync result for %s via %s: %s", entry_id, reason, result)
            except (CameraWorkBusy, CameraWorkCancelled):
                _LOGGER.debug("Tuya Recordings thumbnail work stopped for %s", entry_id)
                return
            except TuyaRecordingsAuthError as exc:
                if not client.cloud_activity_paused:
                    entry_data["entry"].async_start_reauth(hass)
                raise ConfigEntryAuthFailed("Tuya Recordings session expired") from exc
            finally:
                entry_data[DATA_THUMBNAIL_SYNC_RUNNING] = False
            if not client.cloud_activity_paused:
                async_dispatcher_send(hass, SIGNAL_RECORDINGS_UPDATED, entry_id)
            continue

        return


def _entries_for_call(hass: HomeAssistant, entry_id: str | None) -> list[dict]:
    entries = hass.data.get(DOMAIN, {})
    if entry_id:
        entry_data = entries.get(entry_id)
        if isinstance(entry_data, dict) and isinstance(entry_data.get("client"), TuyaRecordingsClient):
            return [entry_data]
        return []
    return [
        entry_data
        for entry_data in entries.values()
        if isinstance(entry_data, dict) and isinstance(entry_data.get("client"), TuyaRecordingsClient)
    ]


def _configured_entries(hass: HomeAssistant) -> list[dict]:
    return _entries_for_call(hass, None)


def _entry_data(hass: HomeAssistant, entry_id: str) -> dict | None:
    entry_data = hass.data.get(DOMAIN, {}).get(entry_id)
    return entry_data if isinstance(entry_data, dict) else None


def _entry_cloud_paused(entry_data: dict | None) -> bool:
    if not isinstance(entry_data, dict):
        return False
    client = entry_data.get("client")
    return isinstance(client, TuyaRecordingsClient) and bool(client.cloud_activity_paused)
