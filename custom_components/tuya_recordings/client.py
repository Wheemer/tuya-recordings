from __future__ import annotations

import json
import hashlib
import os
import queue
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from functools import lru_cache
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from homeassistant.util import dt as dt_util
from .lib.storage_budget import StorageBudget

from .const import (
    CONF_APP_PROFILE,
    CONF_NATIVE_APP_SESSION,
    CONF_DEVICE_LOCAL_KEYS,
    CONF_DEVICE_PROTOCOL_VERSIONS,
    CONF_DEVICE_INVENTORY,
    CONF_DEVICE_WAKE_CAPABILITIES,
    WAKE_CAPABILITIES,
    CONF_CATALOG_SYNC_MINUTES,
    CONF_CAMERA_ORDER,
    CONF_CLOUD_ACTIVITY_PAUSED,
    CONF_LOOKBACK_DAYS,
    CONF_MEDIA_STORAGE_PATH,
    CONF_MEDIA_SYNC_ENABLED,
    CONF_MEDIA_SYNC_HOURS,
    CONF_MEDIA_RETENTION_HOURS,
    CONF_MEDIA_VIEW_RECORDINGS_ORDER,
    CONF_REGION,
    CONF_THUMBNAIL_SYNC_ENABLED,
    DEFAULT_CATALOG_SYNC_MINUTES,
    DEFAULT_CLOUD_ACTIVITY_PAUSED,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_MEDIA_STORAGE_PATH,
    DEFAULT_MEDIA_SYNC_ENABLED,
    DEFAULT_REGION,
    DEFAULT_THUMBNAIL_SYNC_ENABLED,
    LOGGER,
)
from .lib import (
    CachedClipKey,
    MediaSyncStatus,
    extract_thumbnail_from_mp4,
    safe_segment,
)
from .lib import (
    as_epoch_seconds as _as_epoch_seconds,
)
from .lib import (
    best_clip_match as _best_clip_match,
)
from .lib import (
    finalize_mp4_for_browser as _finalize_mp4_for_browser,
)
from .lib import (
    merge_cached_clips as _merge_cached_clips,
)
from .lib.catalog import (
    catalog_queries,
    month_backfill_queries,
    next_catalog_retry_after,
)
from .lib.commands import (
    CAMERA_COMMANDS,
    CameraWorkBusy,
    CameraWorkCancelled,
    Cancellation,
    Deadline,
    camera_work_scope,
    ON_DEMAND_DAY_CATALOG,
    ON_DEMAND_OFFER_RETRIES,
    MANUAL_REFRESH_ID,
    on_demand_offer_retries,
)
from .lib.native_backend import RecordingBackend, RecordingBackendAuthError
from .lib.native_playback import native_playback_request
from .lib.native_relay_playback import NativeSdStatusTimeout
from .lib.native_session import NativePlaybackRequest
from .lib.native_setup import build_recordings_backend
from .lib.storage import write_catalog
from .lib.ffmpeg import ValidatedNativeOutput
from .lib.local_media import LocalMediaState, local_clip_key
from .lib.native_gateway import (
    CAMERA_NAME_HINTS,
    KNOWN_CAMERA_CATEGORIES,
    KNOWN_CAMERA_CATEGORY_HINTS,
    NativeAppGatewayClient,
    NativeGatewayAuthError,
    NativeGatewayDeviceOfflineError,
    is_camera_inventory_record,
)

CACHE_TTL = timedelta(minutes=10)
RECORDING_SCAN_MAX_DAYS = 31
RECORDING_SCAN_EMPTY_DAY_STOP = 7
RECENT_RECORDING_SCAN_DAYS = 2
THUMBNAIL_FAILURE_COOLDOWN = 6 * 60 * 60
THUMBNAIL_CAMERA_FAILURE_COOLDOWN = 5 * 60
THUMBNAIL_FAILURE_CACHE_LIMIT = 1024
MEDIA_FAILURE_CACHE_VERSION = 2
MEDIA_FAILURE_COOLDOWN = 15 * 60
MEDIA_MAX_ATTEMPTS_PER_CAMERA = 1  # Failures that stop the camera's pass.
MEDIA_SYNC_INTER_ATTEMPT_DELAY = 0.5
MEDIA_SYNC_MIN_CLIP_AGE = 2 * 60
MEDIA_SYNC_CAMERA_PASS_TIMEOUT = 2 * 60
THUMBNAIL_AUTOFILL_LIMIT = 10
THUMBNAIL_AUTOFILL_COOLDOWN = 45
INDEX_SOURCE = "tuya_apk_native_recordings"
CATALOG_DAYS_PER_SESSION = 2

TuyaRecordingsAuthError = RecordingBackendAuthError
TuyaRecordingsApiError = RuntimeError



def camera_inventory_from_native_devices(devices: list[dict[str, Any]]) -> dict[str, str]:
    """Select cameras from the account list captured by the APK-native setup."""
    cameras: dict[str, str] = {}
    for device in devices:
        dev_id = str(device.get("devId") or device.get("deviceId") or "").strip()
        if not dev_id:
            continue
        category = str(device.get("category") or "").strip().lower()
        name = str(device.get("name") or device.get("deviceName") or dev_id).strip()
        product = str(device.get("productId") or device.get("product_id") or "").strip()
        if is_camera_inventory_record(category, name, product):
            cameras[dev_id] = name or dev_id
    return cameras


def camera_wake_capabilities_from_native_devices(devices: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    cameras = camera_inventory_from_native_devices(devices)
    return {
        dev_id: {
            "capability": wake if isinstance(wake := device.get("wakeCapability"), str)
            and wake in WAKE_CAPABILITIES else "unknown",
            "direct": device.get("wakeDirect") is True,
            "lan_signaling_capable": device.get("lanSignalingCapable") is True,
            **({"person_event_ids": device["personPlaybackEventIds"]}
               if isinstance(device.get("personPlaybackEventIds"), list) else {}),
            **({"evidence": device["sdWakeEvidence"]} if isinstance(device.get("sdWakeEvidence"), dict) else {}),
            **({"detail_lookup": device["sdWakeDetailLookup"]} if isinstance(device.get("sdWakeDetailLookup"), str) else {}),
            **({"schema_lookup": device["sdSchemaLookup"]} if isinstance(device.get("sdSchemaLookup"), str) else {}),
            **({"home_lookup": device["sdWakeHomeLookup"]} if isinstance(device.get("sdWakeHomeLookup"), str) else {}),
            **({"sd_low_power": eligible} if type(eligible) is bool else {}),
            **({"sd_status_mqtt_capable": device["sdStatusMqttCapable"]}
               if type(device.get("sdStatusMqttCapable")) is bool else {}),
            **({"sd_status_mqtt_dp": dp} if isinstance(dp := device.get("sdStatusMqttDp"), str) else {}),
            **({"sd_status_http_dp": dp} if isinstance(dp := device.get("sdStatusHttpDp"), str) else {}),
            **({"sd_status_lan_dp": dp} if isinstance(dp := device.get("sdStatusLanDp"), str) else {}),
            **({"sd_status_lan_error_route": route}
               if isinstance(route := device.get("sdStatusLanErrorRoute"), str) else {}),
            **({"sd_status_mqtt_device_id": device["sdStatusMqttDeviceId"]}
               if type(device.get("sdStatusMqttDeviceId")) is bool else {}),
        } for device in devices
        if isinstance(dev_id := device.get("devId"), str) and dev_id in cameras
        and (type(eligible := device.get("sdLowPowerWake")) is bool
             or isinstance(device.get("sdWakeEvidence"), dict)
             or isinstance(device.get("personPlaybackEventIds"), list)
             or isinstance(device.get("wakeCapability"), str))
    }


class TuyaRecordingsClient:
    def __init__(
        self,
        entry_data: dict[str, Any],
        cache_path: Path | None = None,
        media_storage_path: Path | None = None,
        recordings_backend: RecordingBackend | None = None,
        hass: Any | None = None,
        ffmpeg_binary: str = "ffmpeg",
    ) -> None:
        self._closed = False
        self._hass = hass
        self._ffmpeg_binary = ffmpeg_binary
        self._camera_inventory: dict[str, str] | None = None
        self._camera_availability: dict[str, tuple[float, bool]] = {}
        self._camera_inventory_source = "unconfigured"
        self._lifecycle_lock = threading.RLock()
        self._cloud_pause_event = threading.Event()
        self._background_pause_event = threading.Event()
        self._catalog_cancel_event = threading.Event()
        self._media_cancel_event = threading.Event()
        self._thumbnail_cancel_event = threading.Event()
        self._media_sync_lock = threading.Lock()
        self._media_camera_after: dict[str, float] = {}
        self.region = str(entry_data.get(CONF_REGION) or DEFAULT_REGION)
        self._media_storage_path_override = media_storage_path
        self.update_options(entry_data)
        self._cache_path = cache_path
        self._cache_write_lock = threading.RLock()
        self._camera_index_cache: dict[str, Any] | None = None
        self._camera_index_cache_until = datetime.min.replace(tzinfo=timezone.utc)
        self._refresh_lock = threading.Lock()
        self._browse_devices_until = 0.0
        self._browse_days: dict[tuple[str, str], float] = {}
        self._browse_months: dict[tuple[str, str], float] = {}
        self._browse_camera_failures: dict[str, float] = {}
        self._manual_catalog_after: dict[str, float] = {}
        self._browse_discovery_error = ""
        self._thumbnail_autofill_lock = threading.Lock()
        self._thumbnail_create_lock = threading.Lock()
        self._thumbnail_autofill_after = 0.0
        self._thumbnail_failures: dict[tuple[str, int, int], float] = {}
        self._thumbnail_camera_failures: dict[str, float] = {}
        self._media_failures: dict[tuple[str, int, int], float] = {}
        self._media_sync_status = MediaSyncStatus()
        self._local_state = None
        self._local_state_configured_root: Path | None = None
        self._local_state_guard = threading.RLock()
        self._local_playback_leases = {}
        self._backend = recordings_backend or self._build_backend(entry_data)

    def _build_backend(self, entry_data: dict[str, Any]) -> RecordingBackend:
        return build_recordings_backend(entry_data, ffmpeg_binary=self._ffmpeg_binary)

    @property
    def _recordings_backend(self) -> RecordingBackend:
        """Current recordings backend.

        This is injectable for tests; production setup selects only the
        in-process APK-native direct-ICE playback backend.
        """
        return self._backend

    @property
    def _native_clip_playback_available(self) -> bool:
        return bool(getattr(self._recordings_backend, "clip_playback_available", False))

    @property
    def clip_playback_available(self) -> bool:
        """Return whether uncached clip playback can be attempted."""
        return self._native_clip_playback_available

    @property
    def cloud_activity_paused(self) -> bool:
        return self._cloud_pause_event.is_set()

    @cloud_activity_paused.setter
    def cloud_activity_paused(self, paused: bool) -> None:
        with self._lifecycle_lock:
            if paused or self._closed:
                self._cloud_pause_event.set()
            elif self._cloud_pause_event.is_set():
                # Keep cancellation latched for already queued/active operations.
                self._cloud_pause_event = threading.Event()

    def close(self) -> None:
        """Latch cancellation for an unloaded entry without changing its options."""
        with self._lifecycle_lock:
            self._closed = True
            self.cloud_activity_paused = True
        close_backend = getattr(self._recordings_backend, "close", None)
        if callable(close_backend):
            close_backend()

    @property
    def background_work_paused(self) -> bool:
        """Return whether camera-facing background work is suspended for playback."""
        return self._background_pause_event.is_set()

    def pause_background_work(self) -> None:
        """Cancel the current generation of background camera work."""
        with self._lifecycle_lock:
            self._background_pause_event.set()

    def resume_background_work(self) -> None:
        """Allow a new generation of background work after playback finishes."""
        with self._lifecycle_lock:
            if self._background_pause_event.is_set() and not self._closed:
                # Running jobs retain the set event they captured. New jobs get
                # a clean generation and cannot revive cancelled camera work.
                self._background_pause_event = threading.Event()

    def background_work_cancellation(self, *events: object) -> Cancellation:
        """Capture playback suspension with any mode-specific cancellation."""
        with self._lifecycle_lock:
            return Cancellation(self._cloud_pause_event, self._background_pause_event, *events)

    def interrupt_catalog_refresh(self) -> None:
        """Cancel only the captured catalog generation, not playback or caching."""
        with self._lifecycle_lock:
            self._catalog_cancel_event.set()
            self._catalog_cancel_event = threading.Event()

    def catalog_work_cancellation(self) -> Cancellation:
        with self._lifecycle_lock:
            return self.background_work_cancellation(self._catalog_cancel_event)

    @property
    def media_sync_enabled(self) -> bool:
        return not self._media_cancel_event.is_set()

    @media_sync_enabled.setter
    def media_sync_enabled(self, enabled: bool) -> None:
        with self._lifecycle_lock:
            if not enabled or self._closed:
                self._media_cancel_event.set()
            elif self._media_cancel_event.is_set():
                self._media_cancel_event = threading.Event()

    @property
    def thumbnail_sync_enabled(self) -> bool:
        return not self._thumbnail_cancel_event.is_set()

    @thumbnail_sync_enabled.setter
    def thumbnail_sync_enabled(self, enabled: bool) -> None:
        with self._lifecycle_lock:
            if not enabled or self._closed:
                self._thumbnail_cancel_event.set()
            elif self._thumbnail_cancel_event.is_set():
                self._thumbnail_cancel_event = threading.Event()

    def update_options(self, entry_data: dict[str, Any]) -> None:
        self.lookback_days = int(entry_data.get(CONF_LOOKBACK_DAYS, DEFAULT_LOOKBACK_DAYS) or 0)
        self.catalog_sync_minutes = max(
            15,
            min(
                1440,
                int(
                    entry_data.get(
                        CONF_CATALOG_SYNC_MINUTES, DEFAULT_CATALOG_SYNC_MINUTES
                    )
                    or DEFAULT_CATALOG_SYNC_MINUTES
                ),
            ),
        )
        self.cloud_activity_paused = bool(entry_data.get(CONF_CLOUD_ACTIVITY_PAUSED, DEFAULT_CLOUD_ACTIVITY_PAUSED))
        self.media_sync_enabled = bool(entry_data.get(CONF_MEDIA_SYNC_ENABLED, DEFAULT_MEDIA_SYNC_ENABLED))
        self.thumbnail_sync_enabled = bool(entry_data.get(CONF_THUMBNAIL_SYNC_ENABLED, DEFAULT_THUMBNAIL_SYNC_ENABLED))
        self.media_sync_hours = int(entry_data.get(CONF_MEDIA_SYNC_HOURS, 0) or 0)
        order = entry_data.get(CONF_CAMERA_ORDER, [])
        self.camera_order = list(dict.fromkeys(dev_id for dev_id in order if isinstance(dev_id, str) and dev_id)) if isinstance(order, list) else []
        # Preserve bounded legacy caching, while allowing retention to be
        # configured independently once the explicit option is saved.
        self.media_retention_hours = int(entry_data.get(CONF_MEDIA_RETENTION_HOURS, self.media_sync_hours) or 0)
        self.media_view_recordings_order = entry_data.get(CONF_MEDIA_VIEW_RECORDINGS_ORDER, "Descending")
        configured_media_path = entry_data.get(CONF_MEDIA_STORAGE_PATH, DEFAULT_MEDIA_STORAGE_PATH)
        self.media_storage_path = self._media_storage_path_override or Path(str(configured_media_path))

    def camera_index(self, force_refresh: bool = False) -> dict[str, Any]:
        if self.cloud_activity_paused:
            return self._paused_index()
        if self.background_work_paused:
            return self._busy_cache()
        if not self._refresh_lock.acquire(blocking=False):
            return self._busy_cache()
        try:
            with camera_work_scope(self.background_work_cancellation()):
                return self._camera_index_locked(force_refresh)
        finally:
            self._refresh_lock.release()

    def _camera_index_locked(self, force_refresh: bool = False) -> dict[str, Any]:
        cancellation = self._cloud_pause_event
        now = datetime.now(timezone.utc)
        if not force_refresh and self._camera_index_cache and now < self._camera_index_cache_until:
            cached = dict(self._camera_index_cache)
            cached["cached"] = True
            cached["cacheExpiresAt"] = self._camera_index_cache_until.isoformat()
            return cached
        try:
            devices = self._camera_devices()
        except (CameraWorkBusy, CameraWorkCancelled, TuyaRecordingsAuthError):
            raise
        except Exception as exc:
            if self._camera_index_cache:
                return self._stale_cache(now, str(exc))
            raise
        cameras: list[dict[str, Any]] = []
        previous_by_dev_id = {
            str(camera.get("devId")): camera
            for camera in (self._camera_index_cache or {}).get("cameras", [])
            if camera.get("devId")
        }
        generated_at = now.isoformat()
        camera_devices = self._camera_candidates(devices)
        if not camera_devices:
            camera_devices = self._camera_candidates_fallback(devices, previous_by_dev_id)
        if not camera_devices:
            LOGGER.warning("Tuya Recordings found no camera candidates; no devices will be probed")
        for device in camera_devices:
            if cancellation.is_set():
                raise CameraWorkCancelled("Recording catalog refresh cancelled")
            dev_id = self._device_id(device)
            if not dev_id:
                continue
            clips: list[dict[str, Any]] = []
            error = ""
            days_checked: list[str] = []
            if device.get("online") is False:
                error = "Camera is offline; using cached recordings."
            else:
                try:
                    clips, days_checked = self.sd_recordings(dev_id)
                except (CameraWorkBusy, CameraWorkCancelled, TuyaRecordingsAuthError):
                    raise
                except TuyaRecordingsApiError as exc:
                    error = str(exc)
                except Exception as exc:
                    error = str(exc)
            if error and not clips and (previous := previous_by_dev_id.get(str(dev_id))):
                clips = list(previous.get("clips") or [])
            elif previous := previous_by_dev_id.get(str(dev_id)):
                clips = self._reconcile_catalog(dev_id, clips, previous.get("clips") or [], days_checked)
            cameras.append(
                {
                    "devId": dev_id,
                    "name": device.get("name") or device.get("deviceName") or dev_id,
                    "category": device.get("category"),
                    "productId": device.get("productId") or device.get("product_id") or device.get("productKey"),
                    "online": device.get("online"),
                    "clips": clips,
                    "recordingMonths": previous_by_dev_id.get(str(dev_id), {}).get("recordingMonths", {}),
                    "bridgeStatus": {
                        "error": error,
                        "listedCount": len(clips),
                        "daysChecked": days_checked,
                    },
                }
            )
        index = {
            "source": INDEX_SOURCE,
            "generatedAt": generated_at,
            "recordingScanMaxDays": RECORDING_SCAN_MAX_DAYS,
            "recordingScanEmptyDayStop": RECORDING_SCAN_EMPTY_DAY_STOP,
            "cameras": cameras,
        }
        if cancellation.is_set():
            raise CameraWorkCancelled("Recording catalog refresh cancelled")
        self._store_cache(index, CACHE_TTL)
        LOGGER.info("Refreshed Tuya recordings cache for %s camera(s)", len(cameras))
        return index

    def _busy_cache(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        if self._camera_index_cache:
            return self._stale_cache(now, "A Tuya recordings refresh is already running.")
        return {
            "source": INDEX_SOURCE,
            "generatedAt": now.isoformat(),
            "warning": "A Tuya recordings refresh is already running.",
            "cameras": [],
        }

    def cached_camera_index(self) -> dict[str, Any]:
        """Return the parsed in-memory index without filesystem access."""
        now = datetime.now(timezone.utc)
        if self._camera_index_cache:
            cached = dict(self._camera_index_cache)
            cached["cached"] = True
            cached["cacheExpiresAt"] = self._camera_index_cache_until.isoformat()
            if now >= self._camera_index_cache_until:
                cached["stale"] = True
            return cached
        return {
            "source": INDEX_SOURCE,
            "generatedAt": now.isoformat(),
            "warning": "No cached recordings yet. Run the Tuya Recordings refresh_recordings service.",
            "cameras": [],
        }

    def _paused_index(self) -> dict[str, Any]:
        cached = self.cached_camera_index()
        cached["cloudPaused"] = True
        cached["warning"] = "Tuya Recordings camera activity is paused; using cached recordings only."
        return cached

    def clear_cache(self) -> None:
        if not self._refresh_lock.acquire(blocking=False):
            LOGGER.info("Skipping Tuya recordings cache clear because a refresh is running")
            return
        try:
            self._camera_index_cache = None
            self._camera_index_cache_until = datetime.min.replace(tzinfo=timezone.utc)
            if self._cache_path is not None:
                try:
                    self._cache_path.unlink(missing_ok=True)
                except OSError:
                    pass
        finally:
            self._refresh_lock.release()

    def browse_recordings(self, dev_id: str = "", day: date | None = None) -> dict[str, Any]:
        """Read a camera list or one day on demand, without a disk catalog scan."""
        if self.cloud_activity_paused:
            return self._paused_index()
        if self.background_work_paused:
            return self._busy_cache()
        with camera_work_scope(self.background_work_cancellation()):
            return self._browse_recordings(dev_id, day)

    def browse_month_refresh_due(self, dev_id: str, month: date) -> bool:
        return (not self.cloud_activity_paused and not self.background_work_paused
                and time.monotonic() >= self._browse_camera_failures.get(dev_id, 0)
                and time.monotonic() >= self._browse_months.get((dev_id, month.strftime("%Y-%m")), 0))

    def browse_refresh_failed(self, dev_id: str) -> bool:
        """Expose a sanitized status, never the raw backend exception."""
        return dev_id in self._browse_camera_failures if dev_id else bool(self._browse_discovery_error)

    def camera_catalog_status(self, dev_id: str) -> str:
        for camera in (self._camera_index_cache or {}).get("cameras", []):
            if camera.get("devId") == dev_id:
                return camera.get("bridgeStatus", {}).get("status", "")
        return ""

    def _set_camera_catalog_status(self, dev_id: str, status: str, *, persist: bool = True) -> None:
        """Update status under the caller's refresh lock without replacing recordings."""
        index = self._camera_index_cache
        if index is None:
            return
        for camera in index.get("cameras", []):
            if camera.get("devId") == dev_id:
                previous = camera.get("bridgeStatus", {})
                if previous.get("status") == status and not previous.get("error"):
                    break
                camera["bridgeStatus"] = {
                    **previous, "status": status, "error": "",
                }
                if persist:
                    self._store_cache(index, CACHE_TTL)
                break

    @contextmanager
    def _browse_camera_query(self, dev_id: str):
        """Give a failed camera a quiet period across day and month requests."""
        try:
            yield
        except (CameraWorkBusy, CameraWorkCancelled):
            raise
        except Exception as error:
            self._browse_camera_failures.pop(dev_id, None)
            self._browse_camera_failures[dev_id] = time.monotonic() + 30
            if len(self._browse_camera_failures) > 64:
                self._browse_camera_failures.pop(next(iter(self._browse_camera_failures)))
            self._set_camera_catalog_status(dev_id, _camera_unavailable_status(error) or "error")
            raise
        else:
            self._browse_camera_failures.pop(dev_id, None)
            if self.camera_catalog_status(dev_id):
                self._set_camera_catalog_status(dev_id, "ready", persist=False)

    def browse_recording_month(self, dev_id: str, month: date) -> dict[str, Any]:
        """Read one APK month bitmap, never scan every day to paint a calendar."""
        self._raise_if_cloud_paused()
        cancellation = self.background_work_cancellation()
        with self._refresh_lock, camera_work_scope(cancellation):
            index = self._camera_index_cache or {"cameras": []}
            camera = next((item for item in index.get("cameras", []) if item.get("devId") == dev_id), None)
            if camera is None:
                raise ValueError("Unknown recording camera")
            if not self.browse_month_refresh_due(dev_id, month):
                return index
            key = (dev_id, month.strftime("%Y-%m"))
            # Throttle actual failures without treating them as fresh results.
            self._browse_months.pop(key, None)
            self._browse_months[key] = time.monotonic() + 30
            if len(self._browse_months) > 64:
                self._browse_months.pop(next(iter(self._browse_months)))
            with self._browse_camera_query(dev_id), on_demand_offer_retries():
                days = self._recordings_backend.recording_days_for_month(dev_id, month, cancel_event=cancellation)
            months = dict(camera.get("recordingMonths") or {})
            months[key[1]] = [value.isoformat() for value in days]
            camera["recordingMonths"] = months
            self._store_cache(index, self._camera_index_cache_until - datetime.now(timezone.utc))
            self._browse_months[key] = time.monotonic() + 300
            return index

    def browse_refresh_due(self, dev_id: str = "", day: date | None = None) -> bool:
        """Return whether an on-demand browse may contact a camera now."""
        if self.cloud_activity_paused or self.background_work_paused:
            return False
        now = time.monotonic()
        if not dev_id:
            return now >= self._browse_devices_until
        if day is None:
            return False
        if day < dt_util.now().date():
            camera = next((row for row in (self._camera_index_cache or {}).get("cameras", [])
                           if row.get("devId") == dev_id), {})
            completed = (camera.get("catalogDays") or {}).get(day.isoformat())
            if isinstance(completed, str):
                try:
                    refreshed = datetime.fromisoformat(completed)
                    if (refreshed.tzinfo is not None and refreshed <= datetime.now(timezone.utc)
                            and dt_util.as_local(refreshed).date() > day):
                        return False
                except ValueError:
                    pass
        return (now >= self._browse_camera_failures.get(dev_id, 0)
                and now >= self._browse_days.get((dev_id, day.isoformat()), 0))

    def _browse_recordings(self, dev_id: str, day: date | None) -> dict[str, Any]:
        """Run one cancellable on-demand catalog operation."""
        if not self._refresh_lock.acquire(blocking=False):
            return self._busy_cache()
        try:
            now = time.monotonic()
            index = self._camera_index_cache or {"source": INDEX_SOURCE, "cameras": []}
            discovery_refreshed = False
            if now >= self._browse_devices_until:
                # Cache failed discovery briefly too; a UI refresh is not a retry loop.
                self._browse_devices_until = now + 30
                try:
                    devices = self._camera_devices()
                except Exception as exc:
                    self._browse_discovery_error = str(exc)
                    raise
                self._browse_discovery_error = ""
                previous = {camera["devId"]: camera for camera in index.get("cameras", [])}
                candidates = self._camera_candidates(devices)
                if not candidates:
                    candidates = self._camera_candidates_fallback(devices, previous)
                index = {"source": INDEX_SOURCE, "cameras": [
                    {**previous.get(self._device_id(device), {}),
                     "devId": self._device_id(device),
                     "name": device.get("name") or device.get("deviceName") or self._device_id(device),
                     "online": device.get("online"),
                     "clips": list(previous.get(self._device_id(device), {}).get("clips", []))}
                    for device in candidates if self._device_id(device)
                ]}
                self._browse_devices_until = now + 300
                self._camera_index_cache = index
                discovery_refreshed = True
            if self._browse_discovery_error:
                raise RuntimeError(self._browse_discovery_error)
            day_refreshed = False
            if dev_id and day is not None:
                camera = next((item for item in index["cameras"] if item["devId"] == dev_id), None)
                if camera is None:
                    raise ValueError("Unknown camera")
                key = (dev_id, day.isoformat())
                # Inventory presence is not a test of native SD reachability.
                if self.browse_refresh_due(dev_id, day):
                    self._browse_days.pop(key, None)
                    self._browse_days[key] = now + 30
                    if len(self._browse_days) > 64:
                        self._browse_days.pop(next(iter(self._browse_days)))
                    with self._browse_camera_query(dev_id):
                        wake_scope = ON_DEMAND_DAY_CATALOG.set(True)
                        try:
                            clips = self._recordings_for_day(dev_id, day)
                        finally:
                            ON_DEMAND_DAY_CATALOG.reset(wake_scope)
                    previous_clips = list(camera.get("clips", []))
                    camera["clips"] = self._reconcile_catalog(dev_id, clips, previous_clips, [day.isoformat()])
                    refreshed_at = datetime.now(timezone.utc).isoformat()
                    catalog_days = dict(camera.get("catalogDays") or {})
                    catalog_days[day.isoformat()] = refreshed_at
                    camera["catalogDays"] = catalog_days
                    day_refreshed = True
                    self._browse_days[key] = time.monotonic() + 60
            if discovery_refreshed or day_refreshed:
                index["generatedAt"] = datetime.now(timezone.utc).isoformat()
            if day_refreshed:
                self._store_cache(index, CACHE_TTL)
            else:
                self._camera_index_cache = index
            return index
        finally:
            self._refresh_lock.release()

    def _local_policy(self) -> LocalMediaState:
        configured = Path(self.media_storage_path)
        with self._local_state_guard:
            root = configured.resolve()
            if (self._local_state is None or self._local_state_configured_root != configured
                    or self._local_state.root != root):
                digest = hashlib.sha256(str(root).encode()).hexdigest()[:12]
                state_path = (self._cache_path.with_name(f"{self._cache_path.stem}.local-{digest}.json")
                              if self._cache_path else root / ".local_media.json")
                self._local_state = LocalMediaState(root, state_path)
                self._local_state_configured_root = configured
            return self._local_state

    def _owned_local_devices(self):
        if self._camera_inventory is None and self._cache_path is None:
            return None  # Standalone clients explicitly own their supplied folder.
        return set(self._camera_inventory or {}) | {
            str(camera["devId"]) for camera in (self._camera_index_cache or {}).get("cameras", []) if camera.get("devId")}

    def protect_local_clip(self, dev_id: str, start: int, end: int) -> None:
        key = local_clip_key(dev_id, start, end)
        with self._local_state_guard:
            if not self._local_policy().path(key).is_file():
                raise FileNotFoundError("Local recording is no longer available")
            self._local_playback_leases[key] = time.monotonic() + max(1800, end - start + 300)

    def local_recording_status(self, dev_id: str, start: int, end: int, *, cached=False) -> str:
        if cached:
            return "cached"
        key = local_clip_key(dev_id, start, end)
        if self._local_policy().is_deleted(key):
            return "deleted"
        now = time.time()
        if self.media_retention_hours > 0 and end < now - self.media_retention_hours * 3600:
            return "expired"
        if self.media_sync_hours > 0 and end < now - self.media_sync_hours * 3600:
            return "outside_download_window"
        if (dev_id, start, end) in self._media_failures:
            return "download_failed"
        if CAMERA_COMMANDS.wake_report_on_cooldown(dev_id):
            return "deferred"
        return "pending"

    def _maintain_local_media_locked(self) -> dict[str, Any]:
        if self.background_work_paused:
            return {"deleted_videos": 0, "deleted_thumbnails": 0, "retention_deferred": 1}
        with self._local_state_guard, self._thumbnail_create_lock:
            now = time.monotonic()
            self._local_playback_leases = {key: until for key, until in self._local_playback_leases.items() if until > now}
            cutoff = time.time() - self.media_retention_hours * 3600 if self.media_retention_hours > 0 else None
            policy = self._local_policy()
            result = policy.maintain(cutoff, self._owned_local_devices(), self._local_playback_leases, LOGGER)
            if not result.get("storage_unavailable") and policy.storage_stats is not None:
                self._panel_storage_stats = (
                    policy.root, datetime.now(timezone.utc).isoformat(), dict(policy.storage_stats))
            if result.get("deleted_videos") or result.get("deleted_thumbnails"):
                LOGGER.info("Local recording retention removed videos=%s thumbnails=%s; protected=%s",
                            result["deleted_videos"], result["deleted_thumbnails"], result.get("retention_deferred", 0))
            return result

    def maintain_local_media(self) -> dict[str, Any]:
        """Local-only maintenance, independent of camera availability and Sync."""
        if self._closed:
            return {"closed": True}
        if not self._media_sync_lock.acquire(blocking=False):
            return {"busy": True}
        try:
            return self._maintain_local_media_locked()
        finally:
            self._media_sync_lock.release()

    def delete_local_recording(self, dev_id: str, start: int, end: int) -> dict[str, Any]:
        key = local_clip_key(dev_id, start, end)
        owned = self._owned_local_devices()
        if owned is not None and dev_id not in owned:
            raise ValueError("Unknown recording camera for this account")
        if not self._media_sync_lock.acquire(blocking=False):
            raise CameraWorkBusy("Media Sync is running; retry deletion when this pass finishes")
        try:
            with self._local_state_guard, self._thumbnail_create_lock:
                return {"deleted_files": self._local_policy().delete(key), "remembered": True}
        finally:
            self._media_sync_lock.release()

    def allow_local_recording_downloads(self, dev_id: str | None = None, start: int | None = None, end: int | None = None) -> int:
        """Allow normal Sync to fetch deliberately deleted local copies again."""
        with self._local_state_guard:
            return self._local_policy().restore(dev_id, start, end)

    def clear_video_cache(self) -> dict[str, Any]:
        """Delete cached video files while preserving the index and thumbnails."""
        if not self._media_sync_lock.acquire(blocking=False):
            raise CameraWorkBusy("Media Sync is running; retry clearing the cache when this pass finishes")
        try:
            with self._local_state_guard, self._thumbnail_create_lock:
                return self._clear_video_cache_locked()
        finally:
            self._media_sync_lock.release()

    def _clear_video_cache_locked(self) -> dict[str, Any]:
        video_folder = Path(self.media_storage_path) / "videos"
        if video_folder.resolve().parent != Path(self.media_storage_path).resolve():
            raise ValueError("Local media folder leaves the configured storage folder")
        result = {
            "path": str(video_folder),
            "deleted_videos": 0,
            "deleted_temp_files": 0,
            "deleted_bytes": 0,
        }
        if not video_folder.exists() or not video_folder.is_dir():
            return result

        patterns = ("*.mp4", "*.tmp.mp4")
        candidates: set[Path] = set()
        for pattern in patterns:
            for path in video_folder.glob(pattern):
                if path.is_file():
                    candidates.add(path)

        from .lib.media import parse_cached_media_name
        owned = self._owned_local_devices()
        eligible = []
        for path in candidates:
            is_video = path.suffix == ".mp4" and not path.name.endswith(".tmp.mp4")
            key = parse_cached_media_name(path.name, ".mp4") if is_video else None
            if path.is_symlink() or (owned is not None and (key is None or key.dev_id not in owned)):
                continue
            if key is not None:
                try:
                    local_clip_key(key.dev_id, key.start, key.end)
                except ValueError:
                    continue
            eligible.append((path, is_video, key))
        self._local_policy().mark_deleted(key for _, _, key in eligible if key is not None)

        for path, is_video, _ in eligible:
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError as exc:
                LOGGER.warning("Failed to delete cached Tuya recording file %s: %s", path, exc)
                continue
            result["deleted_bytes"] += size
            if is_video:
                result["deleted_videos"] += 1
            else:
                result["deleted_temp_files"] += 1
        return result

    def diagnostics(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        return {
            "camera_inventory_source": self._camera_inventory_source,
            "region": self.region,
            "camera_inventory_count": len(self._camera_inventory or {}),
            "lookback_days": self.lookback_days,
            "cloud_activity_paused": self.cloud_activity_paused,
            "recording_scan_max_days": RECORDING_SCAN_MAX_DAYS,
            "recording_scan_empty_day_stop": RECORDING_SCAN_EMPTY_DAY_STOP,
            "media_sync_enabled": self.media_sync_enabled,
            "thumbnail_sync_enabled": self.thumbnail_sync_enabled,
            "media_sync_hours": self.media_sync_hours,
            "media_retention_hours": self.media_retention_hours,
            "media_storage_path": str(self.media_storage_path),
            "has_cache": self._camera_index_cache is not None,
            "cache_expires_at": self._camera_index_cache_until.isoformat(),
            "cache_fresh": self._camera_index_cache is not None and now < self._camera_index_cache_until,
            "cache_path_configured": self._cache_path is not None,
            "refresh_running": self._refresh_lock.locked(),
            "media_sync_status": self._media_sync_status.to_dict(),
            "recordings_backend": {
                "name": getattr(self._recordings_backend, "name", "unknown"),
                "apk_native": bool(getattr(self._recordings_backend, "apk_native", False)),
                "available": getattr(self._recordings_backend, "name", "") != "apk-native-not-configured",
                "reason": str(getattr(self._recordings_backend, "reason", "")),
            },
        }

    def clip_path(self, dev_id: str, start: int, end: int) -> Path:
        return Path(self.media_storage_path) / "videos" / f"{_safe_segment(dev_id)}_{start}_{end}.mp4"

    def clip_cached(self, dev_id: str, start: int, end: int) -> bool:
        return self.clip_ready(dev_id, start, end)

    def clip_ready(self, dev_id: str, start: int, end: int) -> bool:
        return _mp4_ready(self.clip_path(dev_id, start, end))

    def thumbnail_path(self, dev_id: str, start: int, end: int) -> Path:
        return Path(self.media_storage_path) / "thumbs" / f"{_safe_segment(dev_id)}_{start}_{end}.jpg"

    def ensure_thumbnail(self, dev_id: str, start: int, end: int) -> Path | None:
        """Render a JPEG from a cached recording without opening a camera session."""
        thumbnail_path = self.thumbnail_path(dev_id, start, end)
        if thumbnail_path.exists() and thumbnail_path.stat().st_size > 0:
            return thumbnail_path
        if not self.clip_ready(dev_id, start, end):
            return None
        return self.create_thumbnail(dev_id, start, end)

    def _indexed_clip(
        self, dev_id: str, start: int, end: int
    ) -> dict[str, Any] | None:
        """Find one clip in the current normal recording catalog."""
        for camera in (self.cached_camera_index().get("cameras") or []):
            if str(camera.get("devId") or "") != dev_id:
                continue
            for clip in camera.get("clips") or []:
                if (
                    int(clip.get("start") or 0) == int(start)
                    and int(clip.get("end") or 0) == int(end)
                ):
                    return clip
        return None

    def sd_recordings(self, dev_id: str) -> tuple[list[dict[str, Any]], list[str]]:
        cancellation = self.background_work_cancellation()
        self._raise_if_cloud_paused()
        if not self._native_clip_playback_available:
            raise RuntimeError("Smart Life APK-native recording catalog is not available")
        today = dt_util.now().date()
        all_clips: list[dict[str, Any]] = []
        days_checked: list[str] = []
        empty_days = 0
        scan_days = self.lookback_days if self.lookback_days > 0 else RECORDING_SCAN_MAX_DAYS
        offset = 0
        while offset < scan_days:
            if cancellation.is_set():
                raise CameraWorkCancelled("Recording catalog scan cancelled")
            batch_size = min(CATALOG_DAYS_PER_SESSION, scan_days - offset)
            if self.lookback_days <= 0:
                batch_size = min(batch_size, RECORDING_SCAN_EMPTY_DAY_STOP - empty_days)
            days = [today - timedelta(days=offset + index) for index in range(batch_size)]
            queried = self._recordings_backend.recordings_for_days(
                dev_id, {}, {}, days, cancel_event=cancellation,
            )
            if not queried:
                raise RuntimeError("Recording catalog batch returned no days")
            for day, day_clips in queried:
                days_checked.append(day.isoformat())
                empty_days = 0 if day_clips else empty_days + 1
                all_clips.extend(day_clips)
            offset += len(queried)
            if self.lookback_days <= 0 and empty_days >= RECORDING_SCAN_EMPTY_DAY_STOP:
                break

        all_clips.sort(key=lambda clip: int(clip.get("start", 0)), reverse=True)
        return all_clips, days_checked

    def refresh_recent_recordings(self) -> dict[str, Any]:
        """Refresh the cached index by scanning only the newest recording days."""
        if self.cloud_activity_paused:
            return self._paused_index()
        if self.background_work_paused:
            return self._busy_cache()
        if not self._camera_index_cache:
            return self.camera_index(True)
        if not self._refresh_lock.acquire(blocking=False):
            return self._busy_cache()
        try:
            return self._refresh_recent_recordings_locked()
        finally:
            self._refresh_lock.release()

    def thumbnail_work_cancellation(self, require_media_sync: bool = False) -> Cancellation:
        """Capture the enabling switch before submitting work to HA's executor."""
        with self._lifecycle_lock:
            mode = self._media_cancel_event if require_media_sync or not self.thumbnail_sync_enabled else self._thumbnail_cancel_event
            return Cancellation(self._cloud_pause_event, self._background_pause_event, mode)

    def sync_thumbnails(
        self,
        limit: int,
        cancellation: Cancellation,
        refresh_catalog: bool = True,
    ) -> dict[str, Any]:
        """Render thumbnails from already cached clips without touching cameras."""
        limit = max(1, int(limit or 1))
        if cancellation.is_set():
            raise CameraWorkCancelled("Thumbnail sync cancelled before local thumbnail work")
        return self.populate_thumbnails(
            limit,
            ignore_catalog_backoff=True,
        )

    def reset_camera_work_backoff(self) -> None:
        """Allow one explicit resume attempt without stale failure delays."""
        with self._refresh_lock:
            self._thumbnail_failures.clear()
            self._thumbnail_camera_failures.clear()
            self._thumbnail_autofill_after = 0.0
            index = self._camera_index_cache
            if not isinstance(index, dict):
                return
            changed = False
            for camera in index.get("cameras", []):
                if not isinstance(camera, dict):
                    continue
                for key in ("catalogErrorAt", "catalogErrorCount", "catalogRetryAfter"):
                    if key in camera:
                        camera.pop(key, None)
                        changed = True
                status = camera.get("bridgeStatus")
                if isinstance(status, dict) and (status.get("error") or status.get("retryAfter")):
                    camera["bridgeStatus"] = {
                        key: value
                        for key, value in status.items()
                        if key not in {"error", "retryAfter"}
                    }
                    changed = True
            if changed:
                self._store_cache(index, CACHE_TTL)

    def refresh_background_catalog(self, limit: int = 2) -> dict[str, Any]:
        """Persist a small catalog pass before the background image worker runs."""
        cancellation = self.catalog_work_cancellation()
        self._raise_if_cloud_paused()
        if not self._refresh_lock.acquire(blocking=False):
            raise CameraWorkBusy("Recording catalog refresh is already active")
        try:
            with camera_work_scope(cancellation) as active:
                now = datetime.now(timezone.utc)
                today = dt_util.now().date()
                devices = self._camera_devices()
                previous = {str(camera.get("devId")): camera for camera in (self._camera_index_cache or {}).get("cameras", [])}
                cameras = []
                for device in self._camera_candidates(devices) or self._camera_candidates_fallback(devices, previous):
                    dev_id = self._device_id(device)
                    if not dev_id:
                        continue
                    old = previous.get(dev_id, {})
                    cameras.append({**old, "devId": dev_id, "name": device.get("name") or device.get("deviceName") or dev_id,
                                    "online": device.get("online"), "clips": list(old.get("clips") or [])})
                days = self.lookback_days if self.lookback_days > 0 else RECORDING_SCAN_MAX_DAYS
                index = {"source": INDEX_SOURCE, "generatedAt": now.isoformat(), "cameras": cameras}
                by_id = {camera["devId"]: camera for camera in cameras}
                manual = ON_DEMAND_DAY_CATALOG.get()
                observed_at = time.monotonic()
                for camera in cameras:
                    evidence = self._camera_availability.get(camera["devId"])
                    if evidence is not None and observed_at < evidence[0]:
                        # Preserve reported state in the displayed snapshot.
                        # Explicit manual queries still bypass this hint.
                        camera["online"] = evidence[1]
                eligible = cameras
                if manual:
                    eligible = [camera for camera in cameras if time.monotonic() >= self._manual_catalog_after.get(camera["devId"], 0)]
                queries = catalog_queries(eligible, today=today, now=now, days=days, limit=limit, manual=manual)
                plan = [(dev_id, day, False) for dev_id, day in queries]
                month_lookup = getattr(self._recordings_backend, "recording_days_for_month", None)
                if not manual and callable(month_lookup) and limit > 0:
                    cutoff = today - timedelta(days=self.lookback_days - 1) if self.lookback_days > 0 else date(1970, 1, 1)
                    recent = catalog_queries(eligible, today=today, now=now, days=1, limit=limit)
                    current = []
                    for dev_id, day in recent:
                        scan = (by_id[dev_id].get("catalogDays") or {}).get(day.isoformat())
                        try:
                            age = now - datetime.fromisoformat(scan)
                        except (TypeError, ValueError):
                            age = None
                        if limit > 1 or age is None or age >= timedelta(minutes=10):
                            current.append((dev_id, day, False))
                    unseen = sum(not (by_id[dev_id].get("catalogDays") or {}).get(day.isoformat()) for dev_id, day, _ in current)
                    reserved = min(len(current), max(unseen, limit - 1))
                    historical = month_backfill_queries(eligible, today=today, now=now, cutoff=cutoff,
                                                        zone=dt_util.DEFAULT_TIME_ZONE, limit=limit - reserved)
                    plan = (current[:reserved] + historical + current[reserved:])[:limit]
                    if not historical and len(plan) < limit:
                        fallback = []
                        for camera in eligible:
                            retry = camera.get("catalogMonthRetryAfter")
                            try:
                                cooling = datetime.fromisoformat(retry) > now
                            except (TypeError, ValueError):
                                cooling = False
                            if cooling:
                                fallback.append(camera)
                        for dev_id, day in catalog_queries(fallback, today=today, now=now, days=days, limit=limit):
                            item = (dev_id, day, False)
                            if item not in plan and len(plan) < limit:
                                plan.append(item)
                request_id = MANUAL_REFRESH_ID.get()
                log = LOGGER.info if request_id != "-" else LOGGER.debug
                queried = {dev_id for dev_id, _, _ in plan}
                for camera in cameras:
                    if camera["devId"] not in queried:
                        log(
                            "Tuya Recordings catalog query skipped request_id=%s dev=%s reason=%s "
                            "retained_error=%s last_error_at=%s retry_after=%s",
                            request_id, camera["devId"],
                            "reported_offline" if not manual and camera.get("online") is False else
                            "manual_cooldown" if manual and time.monotonic() < self._manual_catalog_after.get(camera["devId"], 0) else "cache_or_backoff",
                            bool(camera.get("bridgeStatus", {}).get("error")),
                            camera.get("catalogErrorAt", "none"), camera.get("catalogRetryAfter", "none"),
                        )
                failed_cameras = set()
                for dev_id, day, month_query in plan:
                    if active.is_set():
                        raise CameraWorkCancelled("Recording catalog pass cancelled")
                    if CAMERA_COMMANDS.wake_report_on_cooldown(dev_id):
                        log(
                            "Tuya Recordings catalog query skipped request_id=%s dev=%s day=%s "
                            "reason=sd_status_timeout_cooldown fresh_attempt=False",
                            request_id, dev_id, day.isoformat(),
                        )
                        continue
                    if dev_id in failed_cameras:
                        log(
                            "Tuya Recordings catalog query skipped request_id=%s dev=%s day=%s reason=failed_this_pass fresh_attempt=False",
                            request_id, dev_id, day.isoformat(),
                        )
                        continue
                    camera = by_id[dev_id]
                    if month_query:
                        try:
                            available = month_lookup(dev_id, day, cancel_event=active)
                            if active.is_set():
                                raise CameraWorkCancelled("Recording catalog pass cancelled")
                        except (CameraWorkBusy, CameraWorkCancelled, TuyaRecordingsAuthError):
                            raise
                        except Exception:
                            if active.is_set():
                                raise CameraWorkCancelled("Recording catalog pass interrupted") from None
                            camera["catalogMonthRetryAfter"] = (now + timedelta(minutes=15)).isoformat()
                            failed_cameras.add(dev_id)
                            LOGGER.debug("Tuya recording month query failed for %s month=%s", dev_id, day, exc_info=True)
                        else:
                            key = day.strftime("%Y-%m")
                            camera["recordingMonths"] = {**(camera.get("recordingMonths") or {}), key: [
                                value.isoformat() for value in available if value.replace(day=1) == day and value <= today
                            ]}
                            camera["recordingMonthScans"] = {**(camera.get("recordingMonthScans") or {}),
                                                             key: datetime.now(timezone.utc).isoformat()}
                            camera.pop("catalogMonthRetryAfter", None)
                        self._store_cache(index, CACHE_TTL)
                        continue
                    log(
                        "Tuya Recordings catalog query started request_id=%s dev=%s day=%s "
                        "wake_scope_enabled=%s offer_resend_enabled=%s",
                        request_id, dev_id, day.isoformat(),
                        True, ON_DEMAND_OFFER_RETRIES.get(),
                    )
                    try:
                        clips = self._recordings_for_day(dev_id, day)
                        if active.is_set():
                            raise CameraWorkCancelled("Recording catalog pass cancelled")
                        # A real native response supersedes account availability.
                        camera["online"] = True
                        self._camera_availability[dev_id] = (
                            time.monotonic() + CACHE_TTL.total_seconds(), True,
                        )
                        camera["clips"] = self._reconcile_catalog(dev_id, clips, camera["clips"], [day.isoformat()])
                        saved_days = camera.get("catalogDays")
                        scanned = dict(saved_days) if isinstance(saved_days, dict) else {}
                        scanned[day.isoformat()] = now.isoformat()
                        camera["catalogDays"] = scanned
                        camera.pop("catalogErrorAt", None)
                        camera.pop("catalogErrorCount", None)
                        camera.pop("catalogRetryAfter", None)
                        camera["bridgeStatus"] = {"error": "", "listedCount": len(camera["clips"]), "daysChecked": sorted(camera["catalogDays"], reverse=True)}
                        ranges = [(start, end) for clip in clips
                                  if type(start := clip.get("start")) is int
                                  and type(end := clip.get("end")) is int and end > start]
                        log(
                            "Tuya Recordings catalog query succeeded request_id=%s dev=%s day=%s "
                            "ranges=%s range_seconds=%s first_start=%s last_end=%s",
                            request_id, dev_id, day.isoformat(), len(clips),
                            sum(end - start for start, end in ranges),
                            min((start for start, _ in ranges), default=None),
                            max((end for _, end in ranges), default=None),
                        )
                    except (CameraWorkBusy, CameraWorkCancelled, TuyaRecordingsAuthError):
                        raise
                    except Exception as error:
                        if active.is_set():
                            raise CameraWorkCancelled("Recording catalog pass interrupted") from error
                        unavailable = _camera_unavailable_status(error)
                        offline = unavailable == "offline"
                        if offline:
                            camera["online"] = False
                            self._camera_availability[dev_id] = (time.monotonic() + CACHE_TTL.total_seconds(), False)
                        if unavailable:
                            LOGGER.info(
                                "Tuya Recordings catalog unavailable request_id=%s dev=%s day=%s reason=%s retained_clips=%s",
                                request_id, dev_id, day.isoformat(),
                                "DEVICE_OFFLINE" if offline else "SD_STATUS_TIMEOUT", len(camera["clips"]),
                            )
                        else:
                            LOGGER.exception(
                                "Tuya Recordings catalog query failed request_id=%s dev=%s day=%s fresh_attempt=True",
                                request_id, dev_id, day.isoformat(),
                            )
                        failed_cameras.add(dev_id)
                        failed_at = datetime.now(timezone.utc)
                        failure_count, retry_after = next_catalog_retry_after(camera, failed_at)
                        camera["catalogErrorAt"] = failed_at.isoformat()
                        camera["catalogErrorCount"] = failure_count
                        camera["catalogRetryAfter"] = retry_after.isoformat()
                        camera["bridgeStatus"] = {
                            "error": "" if unavailable else str(error),
                            "status": unavailable or "error",
                            "listedCount": len(camera["clips"]),
                            "retryAfter": camera["catalogRetryAfter"],
                        }
                        self._store_cache(index, CACHE_TTL)
                        continue
                    finally:
                        if manual:
                            self._manual_catalog_after[dev_id] = time.monotonic() + 30
                    self._store_cache(index, CACHE_TTL)
                if active.is_set():
                    raise CameraWorkCancelled("Recording catalog pass cancelled")
                if self._camera_index_cache is not index:
                    self._store_cache(index, CACHE_TTL)
                return index
        finally:
            self._refresh_lock.release()

    def _refresh_recent_recordings_locked(self) -> dict[str, Any]:
        cancellation = self.background_work_cancellation()
        now = datetime.now(timezone.utc)
        try:
            devices = self._camera_devices()
        except (CameraWorkBusy, CameraWorkCancelled, TuyaRecordingsAuthError):
            raise
        except Exception as exc:
            return self._stale_cache(now, str(exc))

        previous_by_dev_id = {
            str(camera.get("devId")): camera
            for camera in (self._camera_index_cache or {}).get("cameras", [])
            if camera.get("devId")
        }
        cameras: list[dict[str, Any]] = []
        today = dt_util.now().date()
        recent_days = [today - timedelta(days=offset) for offset in range(RECENT_RECORDING_SCAN_DAYS)]
        generated_at = now.isoformat()

        camera_devices = self._camera_candidates(devices)
        if not camera_devices:
            camera_devices = self._camera_candidates_fallback(devices, previous_by_dev_id)
        if not camera_devices:
            LOGGER.warning("Tuya Recordings found no camera candidates for recent refresh; no devices will be probed")
        for device in camera_devices:
            if cancellation.is_set():
                raise CameraWorkCancelled("Recording catalog refresh cancelled")
            dev_id = self._device_id(device)
            if not dev_id:
                continue
            previous = previous_by_dev_id.get(dev_id)
            previous_clips = list(previous.get("clips") or []) if previous else []
            clips: list[dict[str, Any]] = []
            error = ""
            days_checked: list[str] = []
            if device.get("online") is False:
                error = "Camera is offline; using cached recordings."
                clips = previous_clips
            else:
                try:
                    if not self._native_clip_playback_available:
                        raise RuntimeError("Smart Life APK-native recording catalog is not available")
                    remaining_days = list(recent_days)
                    while remaining_days:
                        LOGGER.debug(
                            "Tuya Recordings recent catalog query request_id=%s dev=%s days=%s "
                            "wake_scope_enabled=%s offer_resend_enabled=%s",
                            MANUAL_REFRESH_ID.get(), dev_id, [day.isoformat() for day in remaining_days],
                            ON_DEMAND_DAY_CATALOG.get(), ON_DEMAND_OFFER_RETRIES.get(),
                        )
                        queried = self._recordings_backend.recordings_for_days(
                            dev_id, {}, {}, remaining_days, cancel_event=cancellation,
                        )
                        if not queried:
                            raise RuntimeError("Recording catalog batch returned no days")
                        for day, day_clips in queried:
                            LOGGER.debug("Tuya Recordings day catalog received request_id=%s dev=%s day=%s clips=%s",
                                         MANUAL_REFRESH_ID.get(), dev_id, day, len(day_clips))
                            days_checked.append(day.isoformat())
                            clips.extend(day_clips)
                        remaining_days = remaining_days[len(queried):]
                    clips = self._reconcile_catalog(dev_id, clips, previous_clips, days_checked)
                except (CameraWorkCancelled, CameraWorkBusy, TuyaRecordingsAuthError):
                    raise
                except TuyaRecordingsApiError as exc:
                    LOGGER.exception(
                        "Tuya Recordings recent catalog query failed request_id=%s dev=%s fresh_attempt=True",
                        MANUAL_REFRESH_ID.get(), dev_id,
                    )
                    error = str(exc)
                    clips = previous_clips
                except Exception as exc:
                    LOGGER.exception(
                        "Tuya Recordings recent catalog query failed request_id=%s dev=%s fresh_attempt=True",
                        MANUAL_REFRESH_ID.get(), dev_id,
                    )
                    error = str(exc)
                    clips = previous_clips
            cameras.append(
                {
                    "devId": dev_id,
                    "name": device.get("name") or device.get("deviceName") or dev_id,
                    "category": device.get("category"),
                    "productId": device.get("productId") or device.get("product_id") or device.get("productKey"),
                    "online": device.get("online"),
                    "clips": clips,
                    "bridgeStatus": {
                        "error": error,
                        "listedCount": len(clips),
                        "daysChecked": days_checked,
                        "recentRefresh": True,
                    },
                }
            )

        index = {
            "source": INDEX_SOURCE,
            "generatedAt": generated_at,
            "recordingScanMaxDays": RECORDING_SCAN_MAX_DAYS,
            "recordingScanEmptyDayStop": RECORDING_SCAN_EMPTY_DAY_STOP,
            "recentRecordingScanDays": RECENT_RECORDING_SCAN_DAYS,
            "cameras": cameras,
        }
        if cancellation.is_set():
            raise CameraWorkCancelled("Recording catalog refresh cancelled")
        self._store_cache(index, CACHE_TTL)
        LOGGER.info("Refreshed recent Tuya recordings cache for %s camera(s)", len(cameras))
        return index

    def download_clip(self, dev_id: str, start: int, end: int, output_path: Path, *,
                      verify_clip: bool = True, log_traceback: bool = True) -> Path:
        with camera_work_scope(self._cloud_pause_event) as cancellation:
            return self._download_clip(dev_id, start, end, output_path, verify_clip=verify_clip,
                                       log_traceback=log_traceback, cancellation=cancellation)

    def _download_clip(
        self,
        dev_id: str,
        start: int,
        end: int,
        output_path: Path,
        *,
        verify_clip: bool = True,
        log_traceback: bool = True,
        cancellation: Cancellation,
    ) -> Path:
        output_path = Path(output_path)
        if _mp4_ready(output_path):
            try:
                self.ensure_thumbnail(dev_id, start, end)
            except Exception as exc:
                LOGGER.debug("Could not create cached Tuya recording thumbnail for %s %s-%s: %s", dev_id, start, end, exc)
            LOGGER.info("Using cached Tuya recording for %s %s-%s at %s", dev_id, start, end, output_path)
            return output_path
        self._raise_if_cloud_paused()
        if CAMERA_COMMANDS.wake_report_on_cooldown(dev_id):
            raise CameraWorkBusy("Recording download deferred during SD-status cooldown")
        if output_path.exists():
            LOGGER.warning("Removing invalid cached Tuya recording for %s %s-%s at %s", dev_id, start, end, output_path)
            output_path.unlink(missing_ok=True)
        if not self._native_clip_playback_available:
            raise RuntimeError("Smart Life APK-native playback is not available")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        storage_budget = StorageBudget(output_path.parent)
        if storage_budget.is_set():
            raise CameraWorkBusy("Recording download deferred: less than 1 GiB free storage")
        cancellation = Cancellation(cancellation, storage_budget)
        playback_metadata = self._clip_playback_metadata(dev_id, start, end)
        temp_output_path = output_path.with_suffix(".tmp.mp4")
        output_path.unlink(missing_ok=True)
        temp_output_path.unlink(missing_ok=True)

        LOGGER.info("Downloading APK-native Tuya recording for %s %s-%s to %s", dev_id, start, end, output_path)
        try:
            if cancellation.is_set():
                raise CameraWorkCancelled("Recording download cancelled")
            with camera_work_scope(cancellation):
                validated_output = self._recordings_backend.receive_clip(
                    dev_id,
                    {},
                    {},
                    int(start),
                    int(end),
                    temp_output_path,
                    verify_clip=verify_clip,
                    cancel_event=cancellation,
                    **playback_metadata,
                )
            if cancellation.is_set():
                raise CameraWorkCancelled("Recording download cancelled")
            if not storage_budget.can_fit(temp_output_path.stat().st_size):
                storage_budget.exhausted = True
                raise CameraWorkBusy("Recording finalization deferred: insufficient free storage")
            finalization = {"validated_output": validated_output} if isinstance(validated_output, ValidatedNativeOutput) else {}
            with camera_work_scope(cancellation):
                _finalize_mp4_for_browser(temp_output_path, output_path, require_audio=False,
                                         ffmpeg_binary=self._ffmpeg_binary, **finalization)
            temp_output_path.unlink(missing_ok=True)
        except (CameraWorkCancelled, CameraWorkBusy, TuyaRecordingsAuthError):
            self._cleanup_failed_download(temp_output_path, output_path)
            if storage_budget.exhausted:
                raise CameraWorkBusy("Recording download deferred: insufficient free storage") from None
            raise
        except Exception as exc:
            if storage_budget.exhausted:
                self._cleanup_failed_download(temp_output_path, output_path)
                raise CameraWorkBusy("Recording download deferred: insufficient free storage") from exc
            if cancellation.is_set():
                self._cleanup_failed_download(temp_output_path, output_path)
                raise CameraWorkCancelled("Recording download cancelled") from exc
            if CAMERA_COMMANDS.wake_report_on_cooldown(dev_id):
                self._cleanup_failed_download(temp_output_path, output_path)
                raise CameraWorkBusy("Recording download deferred during SD-status cooldown") from exc
            self._log_download_failure(dev_id, start, end, temp_output_path, output_path, log_traceback)
            raise
        try:
            self.ensure_thumbnail(dev_id, start, end)
        except Exception as exc:
            LOGGER.debug("Could not create Tuya recording thumbnail for %s %s-%s: %s", dev_id, start, end, exc)
        LOGGER.info(
            "Downloaded APK-native Tuya recording for %s %s-%s; mp4_bytes=%s",
            dev_id,
            start,
            end,
            output_path.stat().st_size,
        )
        return output_path

    def stream_clip(
        self,
        dev_id: str,
        start: int,
        end: int,
        chunk_callback: Callable[[bytes], None],
        *,
        play_time: int | None = None,
        cancel_event: threading.Event | None = None,
        log_traceback: bool = True,
    ) -> None:
        with on_demand_offer_retries(), camera_work_scope(
            Cancellation(self._cloud_pause_event, cancel_event)
        ) as cancellation:
            self._stream_clip(
                dev_id,
                start,
                end,
                chunk_callback,
                play_time=play_time,
                log_traceback=log_traceback,
                cancellation=cancellation,
            )

    def _stream_clip(
        self,
        dev_id: str,
        start: int,
        end: int,
        chunk_callback: Callable[[bytes], None],
        *,
        play_time: int | None,
        log_traceback: bool,
        cancellation: Cancellation,
    ) -> None:
        self._raise_if_cloud_paused()
        if not self._native_clip_playback_available:
            raise RuntimeError("Smart Life APK-native playback is not available")
        playback_metadata = self._clip_playback_metadata(dev_id, start, end)
        if play_time is not None:
            playback_metadata["play_time"] = play_time
        LOGGER.info("Streaming APK-native Tuya recording for %s %s-%s", dev_id, start, end)
        try:
            if cancellation.is_set():
                raise CameraWorkCancelled("Recording stream cancelled")
            stream = getattr(self._recordings_backend, "stream_clip", None)
            if not callable(stream):
                raise RuntimeError("Smart Life APK-native streaming playback is not available")
            stream(
                dev_id,
                {},
                {},
                int(start),
                int(end),
                chunk_callback,
                cancel_event=cancellation,
                **playback_metadata,
            )
        except (CameraWorkCancelled, CameraWorkBusy, TuyaRecordingsAuthError):
            raise
        except Exception:
            message = "Failed to stream APK-native Tuya recording for %s %s-%s"
            if log_traceback:
                LOGGER.exception(message, dev_id, start, end)
            else:
                LOGGER.warning(message, dev_id, start, end)
            raise

    def timeline_request(
        self,
        dev_id: str,
        start: int,
        end: int,
        play_time: int,
    ) -> NativePlaybackRequest:
        """Build a validated APK playback request for one catalog range."""
        metadata = self._clip_playback_metadata(dev_id, start, end)
        return native_playback_request(
            int(start),
            int(end),
            play_time=int(play_time),
            **metadata,
        )

    def stream_timeline(
        self,
        dev_id: str,
        request: NativePlaybackRequest,
        commands: queue.Queue[tuple[str, NativePlaybackRequest | None]],
        chunk_callback: Callable[[bytes | dict[str, Any]], None],
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Run one persistent APK-style SD-card timeline session."""
        with on_demand_offer_retries(), camera_work_scope(
            Cancellation(self._cloud_pause_event, cancel_event)
        ) as cancellation:
            self._raise_if_cloud_paused()
            stream = getattr(self._recordings_backend, "stream_timeline", None)
            if not callable(stream):
                raise RuntimeError("Smart Life timeline playback is not available")
            stream(
                dev_id,
                {},
                {},
                request,
                commands,
                chunk_callback,
                cancel_event=cancellation,
            )

    def _clip_playback_metadata(self, dev_id: str, start: int, end: int) -> dict[str, Any]:
        clip = self._find_cached_clip(dev_id, start, end)
        raw = clip.get("raw") if isinstance(clip, dict) else {}
        if not isinstance(raw, dict):
            raw = {}
        encrypted = _truthy(raw.get("encrypt")) or bool(
            raw.get("uuid")
            and (raw.get("encryptMD5") or raw.get("encrypt_md5"))
        )
        metadata: dict[str, Any] = {"encrypted": encrypted}
        encryption_uuid = raw.get("uuid")
        if isinstance(encryption_uuid, str) and encryption_uuid.strip():
            metadata["encryption_uuid"] = encryption_uuid.strip()
        if isinstance(clip, dict) and isinstance(clip.get("date"), str):
            try:
                metadata["catalog_day"] = date.fromisoformat(clip["date"])
            except ValueError:
                pass
        # Smart Life constructs play-mode JSON from the selected TimePieceBean,
        # not from an optional nested field in the catalog response.
        metadata["fragments_json"] = _playback_fragments_json(start, end)
        return metadata

    def _find_cached_clip(self, dev_id: str, start: int, end: int) -> dict[str, Any] | None:
        index = self.cached_camera_index()
        for camera in index.get("cameras", []):
            if str(camera.get("devId") or "") != str(dev_id):
                continue
            clips = camera.get("clips")
            if isinstance(clips, list):
                return _best_clip_match(clips, int(start), int(end))
        return None

    @staticmethod
    def _cleanup_failed_download(
        temp_output_path: Path,
        output_path: Path,
    ) -> None:
        temp_output_path.unlink(missing_ok=True)
        if output_path.exists() and output_path.stat().st_size <= 0:
            output_path.unlink(missing_ok=True)

    def _log_download_failure(
        self,
        dev_id: str,
        start: int,
        end: int,
        temp_output_path: Path,
        output_path: Path,
        log_traceback: bool,
    ) -> None:
        output_size = temp_output_path.stat().st_size if temp_output_path.exists() else output_path.stat().st_size if output_path.exists() else 0
        message = "Failed to transfer APK-native Tuya recording for %s %s-%s; output_bytes=%s"
        if log_traceback:
            LOGGER.exception(message, dev_id, start, end, output_size)
        else:
            LOGGER.warning(message, dev_id, start, end, output_size)
        self._cleanup_failed_download(temp_output_path, output_path)

    def media_work_cancellation(self) -> Cancellation:
        with self._lifecycle_lock:
            return Cancellation(self._cloud_pause_event, self._background_pause_event, self._media_cancel_event)

    @staticmethod
    def _catalog_retry_delay(camera: dict[str, Any]) -> float:
        retry = camera.get("catalogRetryAfter") or camera.get("bridgeStatus", {}).get("retryAfter")
        try:
            return max(0.0, datetime.fromisoformat(retry).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return 0.0

    def initial_catalog_retry_delay(self) -> float | None:
        """Finish first-day discovery without repeatedly scanning cached days."""
        today = dt_util.now().date().isoformat()
        delays = [
            max(30.0, self._catalog_retry_delay(camera),
                CAMERA_COMMANDS.wake_delay(str(camera["devId"])))
            for camera in (self._camera_index_cache or {}).get("cameras", [])
            if camera.get("devId") and camera.get("online") is not False
            and not (camera.get("catalogDays") or {}).get(today)
        ]
        return min(delays) if delays else None

    def _media_retry_plan(self, index: dict, completed: set[tuple[str, int, int]]) -> dict:
        """Plan from local state only; never shorten a camera/clip cooldown."""
        now = time.time()
        windows = [value for value in (self.media_sync_hours, self.media_retention_hours) if value > 0]
        cutoff = now - min(windows) * 3600 if windows else None
        delays = []
        for camera in index.get("cameras", []):
            dev = str(camera.get("devId") or "")
            if not dev or camera.get("online") is False:
                continue
            camera_delay = max(self._catalog_retry_delay(camera),
                               self._media_camera_after.get(dev, 0) - now,
                               CAMERA_COMMANDS.wake_delay(dev)
                               if CAMERA_COMMANDS.wake_report_on_cooldown(dev) else 0)
            for clip in camera.get("clips", []):
                start, end = int(clip.get("start") or 0), int(clip.get("end") or 0)
                key = (dev, start, end)
                if (start <= 0 or end <= start or key in completed
                        or (cutoff is not None and end < cutoff)
                        or _mp4_ready(self.clip_path(dev, start, end))
                        or self._local_policy().is_deleted(local_clip_key(dev, start, end))):
                    continue
                failed_at = self._media_failures.get(key)
                delays.append(max(30.0, camera_delay, end + MEDIA_SYNC_MIN_CLIP_AGE - now,
                                  failed_at + MEDIA_FAILURE_COOLDOWN - now if failed_at is not None else 0))
        return {"pending": len(delays), "retry_after": min(delays) if delays else None}

    def sync_recordings(self, cancellation: Cancellation | None = None,
                        refresh_catalog: bool = True) -> dict[str, Any]:
        if not self._media_sync_lock.acquire(blocking=False):
            return {"enabled": self.media_sync_enabled, "running": True, "retry_after": 30.0}
        deadline = Deadline(MEDIA_SYNC_CAMERA_PASS_TIMEOUT)
        try:
            maintenance = self._maintain_local_media_locked()
            if maintenance.get("storage_unavailable"):
                result = {"enabled": self.media_sync_enabled, "downloaded": 0, "failed": 0, **maintenance}
                self._set_media_sync_status("storage_unavailable", current=None, last_result=result)
                return result
            with camera_work_scope(Cancellation(cancellation, self.media_work_cancellation())) as cancellation:
                result = self._sync_recordings(cancellation, deadline, refresh_catalog=refresh_catalog)
                result.update(maintenance)
                self._media_sync_status.update(self._media_sync_status.state, last_result=result,
                    deleted_videos=result.get("deleted_videos", 0), deleted_thumbnails=result.get("deleted_thumbnails", 0))
                return result
        finally:
            self._media_sync_lock.release()

    def _sync_recordings(self, cancellation: Cancellation, deadline: Deadline,
                         *, refresh_catalog: bool = True) -> dict[str, Any]:
        result = {"enabled": self.media_sync_enabled, "downloaded": 0, "skipped": 0, "failed": 0, "deferred": 0,
                  "deleted_videos": 0, "deleted_thumbnails": 0, "recovered_partials": 0, "stalled_cameras": [],
                  "unavailable_cameras": [], "failed_cameras": []}
        if self.cloud_activity_paused:
            result.update(enabled=False, paused=True)
            self._set_media_sync_status("paused", last_result=result)
            return result
        if not self.media_sync_enabled:
            self._set_media_sync_status("disabled", last_result=result)
            return result

        def check_cancelled() -> None:
            if cancellation.is_set():
                raise CameraWorkCancelled("Media sync cancelled")

        current_device = None
        failures_changed = False
        state = "idle"
        operation_deadline = deadline
        completed: set[tuple[str, int, int]] = set()
        index: dict[str, Any] = {}
        try:
            check_cancelled()
            result["recovered_partials"] = self._recover_interrupted_media_sync()
            with camera_work_scope(deadline):
                index = self.refresh_recent_recordings() if refresh_catalog else self.cached_camera_index()
            unavailable_cameras = {
                str(camera["devId"]) for camera in index.get("cameras", [])
                if camera.get("devId") and (
                    camera.get("bridgeStatus", {}).get("status") == "offline"
                    or self._catalog_retry_delay(camera) > 0
                    or (camera.get("online") is False and camera.get("bridgeStatus", {}).get("status") != "ready")
                )
            }
            result["unavailable_cameras"] = sorted(unavailable_cameras)

            def defer_camera(dev_id: str, status: str) -> None:
                unavailable_cameras.add(dev_id)
                result["unavailable_cameras"] = sorted(unavailable_cameras)
                with self._refresh_lock:
                    self._set_camera_catalog_status(dev_id, status)
                self._set_media_sync_status("running", unavailable_cameras=sorted(unavailable_cameras),
                                            deferred=result["deferred"])
            check_cancelled()
            # Catalog failures must not consume the transfer's time allowance.
            deadline = Deadline(MEDIA_SYNC_CAMERA_PASS_TIMEOUT)
            operation_deadline = deadline

            def download_order(item: tuple[str, dict]) -> tuple[bool, float, int]:
                dev_id, clip = item
                start, end = int(clip["start"]), int(clip["end"])
                failed_at = self._media_failures.get((dev_id, start, end))
                # Keep fresh work newest first. Retry failed clips after other work,
                # least recently attempted first, without adding attempts per pass.
                return failed_at is not None, failed_at or 0.0, -start

            clips = sorted(
                [(str(camera["devId"]), clip) for camera in index.get("cameras", []) if camera.get("devId")
                 for clip in camera.get("clips", [])
                 if int(clip.get("start") or 0) > 0 and int(clip.get("end") or 0) > int(clip.get("start") or 0)],
                key=download_order,
            )
            windows = [value for value in (self.media_sync_hours, self.media_retention_hours) if value > 0]
            cutoff = time.time() - min(windows) * 3600 if windows else None
            desired_clips = {
                CachedClipKey.from_raw(dev_id, int(clip["start"]), int(clip["end"]))
                for dev_id, clip in clips if cutoff is None or int(clip["end"]) >= cutoff
            }
            self._set_media_sync_status("running", downloaded=0, skipped=0, failed=0, deferred=0,
                                        total=len(desired_clips), current=None, last_error=None,
                                        unavailable_cameras=sorted(unavailable_cameras), failed_cameras=[])
            newest_sync_end = int(time.time()) - MEDIA_SYNC_MIN_CLIP_AGE
            attempts: dict[str, int] = {}
            failed_cameras: set[str] = set()
            skipped_stalls: set[str] = set()
            busy_cameras: set[str] = set()
            transfer_attempted = False
            for position, (dev_id, clip) in enumerate(clips, start=1):
                check_cancelled()
                if deadline.is_set():
                    result["yielded"] = True
                    break
                current_device = dev_id
                start, end = int(clip["start"]), int(clip["end"])
                key = (dev_id, start, end)
                if dev_id in failed_cameras:
                    result["skipped"] += 1
                    continue
                if (cutoff is not None and end < cutoff) or end > newest_sync_end:
                    result["skipped"] += 1
                    continue
                output_path = self.clip_path(dev_id, start, end)
                if _mp4_ready(output_path):
                    self._local_policy().remember(local_clip_key(dev_id, start, end))
                    try:
                        self.ensure_thumbnail(dev_id, start, end)
                    except (CameraWorkCancelled, CameraWorkBusy, TuyaRecordingsAuthError):
                        raise
                    except Exception as exc:
                        LOGGER.warning("Could not render cached recording thumbnail for %s %s-%s: %s",
                                       dev_id, start, end, exc)
                    failures_changed |= self._media_failures.pop(key, None) is not None
                    result["skipped"] += 1
                    continue
                if self._local_policy().is_deleted(local_clip_key(dev_id, start, end)):
                    result["skipped"] += 1
                    continue
                if dev_id in busy_cameras:
                    result["deferred"] += 1
                    continue
                if not refresh_catalog and time.time() < self._media_camera_after.get(dev_id, 0):
                    result["deferred"] += 1
                    continue
                if dev_id in unavailable_cameras or CAMERA_COMMANDS.wake_report_on_cooldown(dev_id):
                    result["deferred"] += 1
                    if dev_id not in unavailable_cameras:
                        defer_camera(dev_id, "not_responding")
                    LOGGER.debug("Media Sync deferred recording for %s during SD-status cooldown", dev_id)
                    continue
                failed_at = self._media_failures.get(key)
                if attempts.get(dev_id, 0) >= MEDIA_MAX_ATTEMPTS_PER_CAMERA or (
                    failed_at is not None and time.time() - failed_at < MEDIA_FAILURE_COOLDOWN
                ):
                    result["skipped"] += 1
                    continue
                if transfer_attempted and MEDIA_SYNC_INTER_ATTEMPT_DELAY > 0:
                    time.sleep(MEDIA_SYNC_INTER_ATTEMPT_DELAY)
                check_cancelled()
                if deadline.is_set():
                    result["yielded"] = True
                    break
                transfer_attempted = True
                self._set_media_sync_status("running", **{key: result[key] for key in ("downloaded", "skipped", "failed")},
                                           current={"dev_id": dev_id, "start": start, "end": end,
                                                    "position": position, "total": len(desired_clips)})
                try:
                    # Playback-backed caching may run in real time. The native
                    # first-frame/idle guards still bound a silent camera.
                    operation_deadline = Deadline(max(MEDIA_SYNC_CAMERA_PASS_TIMEOUT, end - start + MEDIA_SYNC_CAMERA_PASS_TIMEOUT))
                    with camera_work_scope(operation_deadline):
                        self.download_clip(dev_id, start, end, output_path, verify_clip=False, log_traceback=False)
                    check_cancelled()
                except CameraWorkBusy as exc:
                    check_cancelled()
                    result["deferred"] += 1
                    self._set_media_sync_status("running", last_error=str(exc))
                    if CAMERA_COMMANDS.wake_report_on_cooldown(dev_id):
                        defer_camera(dev_id, "not_responding")
                    else:
                        busy_cameras.add(dev_id)
                    continue
                except CameraWorkCancelled:
                    check_cancelled()
                    if not operation_deadline.is_set():
                        raise
                    self._media_failures[key] = time.time()
                    failures_changed = True
                    result["failed"] += 1
                    failed_cameras.add(dev_id)
                    self._media_camera_after[dev_id] = time.time() + MEDIA_FAILURE_COOLDOWN
                    result["failed_cameras"] = sorted(failed_cameras)
                    self._set_media_sync_status("running", last_error="Recording download timed out")
                    LOGGER.warning("Media Sync download deadline expired for %s %s-%s; deferring this camera and continuing other cameras", dev_id, start, end)
                    continue
                except TuyaRecordingsAuthError:
                    raise
                except Exception as exc:
                    check_cancelled()
                    unavailable = _camera_unavailable_status(exc)
                    if unavailable:
                        result["deferred"] += 1
                        defer_camera(dev_id, unavailable)
                        LOGGER.info("Media Sync deferred unavailable camera %s reason=%s", dev_id, unavailable)
                        continue
                    self._media_failures[key] = time.time()
                    failures_changed = True
                    result["failed"] += 1
                    if dev_id not in skipped_stalls and _recording_media_stalled(exc):
                        skipped_stalls.add(dev_id)
                        attempts.setdefault(dev_id, 0)
                        self._set_media_sync_status("running", last_error=str(exc))
                        LOGGER.warning(
                            "Media Sync skipped stalled clip %s-%s for %s; continuing within the current pass: %s",
                            start, end, dev_id, exc,
                        )
                        continue
                    attempts[dev_id] = attempts.get(dev_id, 0) + 1
                    failed_cameras.add(dev_id)
                    self._media_camera_after[dev_id] = time.time() + MEDIA_FAILURE_COOLDOWN
                    result["failed_cameras"] = sorted(failed_cameras)
                    self._set_media_sync_status("running", last_error=str(exc), failed_cameras=result["failed_cameras"])
                    LOGGER.warning(
                        "Media Sync stopped this pass for %s after clip %s-%s failed; "
                        "other clips will take priority over retrying it next pass: %s",
                        dev_id, start, end, exc,
                    )
                    continue
                self._media_failures.pop(key, None)
                failures_changed = True
                result["downloaded"] += 1
                completed.add(key)
                self._local_policy().remember(local_clip_key(dev_id, start, end))
            check_cancelled()
        except CameraWorkCancelled:
            result["cancelled"] = True
            if operation_deadline.is_set():
                state = "stalled"
                result["timed_out"] = True
                result["stalled_cameras"] = [current_device] if current_device else []
            else:
                state = "paused" if self.cloud_activity_paused else ("disabled" if not self.media_sync_enabled else "cancelled")
        except (CameraWorkBusy, TuyaRecordingsAuthError):
            self._set_media_sync_status("idle", current=None)
            raise
        finally:
            if failures_changed:
                self._store_media_failures()

        if not result.get("cancelled") and state == "idle":
            result.update(self._media_retry_plan(index, completed))
        if (result["deferred"] or result["unavailable_cameras"] or result.get("pending")) and not result["failed"] and state == "idle":
            state = "deferred"
        self._set_media_sync_status(state, downloaded=result["downloaded"], skipped=result["skipped"], deferred=result["deferred"],
                                    failed=result["failed"], current=None,
                                    deleted_videos=result["deleted_videos"], deleted_thumbnails=result["deleted_thumbnails"],
                                    recovered_partials=result["recovered_partials"],
                                    unavailable_cameras=result["unavailable_cameras"],
                                    failed_cameras=result["failed_cameras"],
                                    stalled_cameras=result["stalled_cameras"], last_result=result)
        return result

    def cleanup_cached_media(self, desired_clips: set[CachedClipKey], cutoff: int | None) -> dict[str, int]:
        return self.maintain_local_media()

    def _recover_interrupted_media_sync(self) -> int:
        video_folder = Path(self.media_storage_path) / "videos"
        if not video_folder.exists():
            return 0
        recovered = 0
        for temp_path in video_folder.glob("*.tmp.mp4"):
            if not _mp4_ready(temp_path):
                continue
            output_name = temp_path.name[: -len(".tmp.mp4")] + ".mp4"
            output_path = temp_path.with_name(output_name)
            try:
                temp_path.replace(output_path)
            except OSError as exc:
                LOGGER.debug("Could not recover interrupted Tuya recording %s: %s", temp_path, exc)
                continue
            try:
                dev_id, start, end = output_path.stem.rsplit("_", 2)
                CachedClipKey.from_raw(dev_id, int(start), int(end))
            except (TypeError, ValueError):
                LOGGER.debug("Recovered Tuya recording has an unrecognized cache name: %s", output_path)
                recovered += 1
                continue
            recovered += 1
            LOGGER.info("Recovered interrupted Tuya recording cache file %s", output_path)
        return recovered

    def _set_media_sync_status(self, state: str, **updates: Any) -> None:
        self._media_sync_status.update(state, **updates)

    def populate_thumbnails(
        self,
        limit: int = 3,
        *,
        ignore_catalog_backoff: bool = False,
    ) -> dict[str, Any]:
        index = self.cached_camera_index()
        candidates = [(camera["devId"], clip)
                      for camera in index.get("cameras", []) if camera.get("devId")
                      for clip in camera.get("clips", [])]
        return self._populate_thumbnail_candidates(
            candidates,
            limit,
            ignore_catalog_backoff=ignore_catalog_backoff,
        )

    def _thumbnail_failure_is_recent(self, key: tuple[str, int, int]) -> bool:
        failed_at = self._thumbnail_failures.get(key)
        if failed_at is None:
            return False
        if time.monotonic() - failed_at < THUMBNAIL_FAILURE_COOLDOWN:
            return True
        self._thumbnail_failures.pop(key, None)
        return False

    def _thumbnail_camera_failure_is_recent(self, dev_id: str) -> bool:
        failed_at = self._thumbnail_camera_failures.get(dev_id)
        if failed_at is None:
            return False
        if time.monotonic() - failed_at < THUMBNAIL_CAMERA_FAILURE_COOLDOWN:
            return True
        self._thumbnail_camera_failures.pop(dev_id, None)
        return False

    def populate_thumbnails_for_clips(
        self,
        dev_id: str,
        clips: list[dict[str, Any]],
        limit: int = THUMBNAIL_AUTOFILL_LIMIT,
    ) -> dict[str, Any]:
        return self._populate_thumbnail_candidates([(dev_id, clip) for clip in clips], limit, autofill=True)

    def _populate_thumbnail_candidates(
        self,
        candidates,
        limit: int,
        *,
        autofill: bool = False,
        ignore_catalog_backoff: bool = False,
    ) -> dict[str, Any]:
        cancellation = self.background_work_cancellation(
            self._thumbnail_cancel_event if self.thumbnail_sync_enabled else None
        )
        return self._populate_thumbnail_candidates_inner(
            candidates,
            limit,
            autofill,
            cancellation,
            ignore_catalog_backoff,
        )

    def _populate_thumbnail_candidates_inner(
        self,
        candidates,
        limit,
        autofill,
        cancellation,
        ignore_catalog_backoff,
    ) -> dict[str, Any]:
        result = {"created": 0, "skipped": 0, "failed": 0, "checked": 0, "limit": limit}
        if self.cloud_activity_paused:
            return {**result, "paused": True}
        if not self._thumbnail_autofill_lock.acquire(blocking=False):
            return {**result, "running": True}
        try:
            now = time.monotonic()
            if autofill:
                if now < self._thumbnail_autofill_after:
                    return {**result, "throttled": True}
                self._thumbnail_autofill_after = now + THUMBNAIL_AUTOFILL_COOLDOWN
            max_checks = max(0, int(limit or 0))
            for dev_id, clip in sorted(candidates, key=lambda item: int(item[1].get("start") or 0), reverse=True):
                if cancellation.is_set() or self.cloud_activity_paused or (max_checks and result["checked"] >= max_checks):
                    break
                start = int(clip.get("start") or 0)
                end = int(clip.get("end") or 0)
                if not start or end <= start:
                    result["skipped"] += 1
                    continue
                key = (dev_id, start, end)
                thumbnail_path = self.thumbnail_path(dev_id, start, end)
                if thumbnail_path.exists() and thumbnail_path.stat().st_size > 0:
                    self._thumbnail_failures.pop(key, None)
                    result["skipped"] += 1
                    continue
                if self._thumbnail_failure_is_recent(key):
                    result["skipped"] += 1
                    continue
                local_source_ready = self.clip_ready(dev_id, start, end)
                if not local_source_ready:
                    result["skipped"] += 1
                    continue
                result["checked"] += 1
                try:
                    if cancellation.is_set():
                        break
                    if self.media_sync_enabled:
                        if not self.create_thumbnail(
                            dev_id, start, end, cancel_event=cancellation
                        ):
                            raise ValueError("Thumbnail request produced no image")
                        result["created"] += 1
                    else:
                        result["skipped"] += 1
                    self._thumbnail_failures.pop(key, None)
                except (CameraWorkBusy, CameraWorkCancelled, TuyaRecordingsAuthError):
                    raise
                except Exception as exc:
                    if cancellation.is_set():
                        break
                    LOGGER.debug("Could not render local Tuya recording thumbnail for %s %s-%s: %s", dev_id, start, end, exc)
                    self._thumbnail_failures.pop(key, None)
                    if len(self._thumbnail_failures) >= THUMBNAIL_FAILURE_CACHE_LIMIT:
                        self._thumbnail_failures.pop(next(iter(self._thumbnail_failures)))
                    self._thumbnail_failures[key] = time.monotonic()
                    result["failed"] += 1
            if cancellation.is_set() or self.cloud_activity_paused:
                result["paused"] = True
            return result
        finally:
            self._thumbnail_autofill_lock.release()

    def create_thumbnail(
        self,
        dev_id: str,
        start: int,
        end: int,
        *,
        cancel_event: Cancellation | threading.Event | None = None,
    ) -> Path | None:
        """Obtain a recording thumbnail through the safest available native path."""
        with self._thumbnail_create_lock:
            return self._create_thumbnail_locked(
                dev_id, start, end, cancel_event=cancel_event
            )

    def _create_thumbnail_locked(
        self,
        dev_id: str,
        start: int,
        end: int,
        *,
        cancel_event: Cancellation | threading.Event | None = None,
    ) -> Path | None:
        """Create one JPEG from a local MP4 after concurrent callers collapse."""
        thumbnail_path = self.thumbnail_path(dev_id, start, end)
        if thumbnail_path.exists() and thumbnail_path.stat().st_size > 0:
            return thumbnail_path
        if int(end) <= int(start):
            return None
        clip_path = self.clip_path(dev_id, start, end)
        if not _mp4_ready(clip_path):
            return None
        thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            extract_thumbnail_from_mp4(clip_path, thumbnail_path, ffmpeg_binary=self._ffmpeg_binary)
            return thumbnail_path
        except BaseException:
            thumbnail_path.unlink(missing_ok=True)
            raise

    def _recordings_for_day(self, dev_id: str, day: date) -> list[dict[str, Any]]:
        return self._recordings_backend.recordings_for_day(dev_id, {}, {}, day)

    def validate_session(self) -> dict[str, Any]:
        return {
            "source": self._camera_inventory_source,
            "devices": len(self._camera_inventory or {}),
        }

    def load_cache(self) -> None:
        """Load persisted state from an executor before entities are added."""
        if self._cache_path is None or not self._cache_path.exists():
            return
        try:
            payload = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                return
            index = payload.get("index")
            expires_at = _parse_datetime(payload.get("expiresAt"))
            media_failures = payload.get("mediaFailures") if payload.get("mediaFailureVersion") == MEDIA_FAILURE_CACHE_VERSION else None
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(index, dict):
            return
        self._camera_index_cache = index
        self._camera_index_cache_until = expires_at or datetime.now(timezone.utc)
        if isinstance(media_failures, dict):
            self._media_failures = _parse_media_failures(media_failures)

    def _store_cache(self, index: dict[str, Any], ttl: timedelta) -> None:
        with self._cache_write_lock:
            self._store_cache_locked(index, ttl)

    def _store_cache_locked(self, index: dict[str, Any], ttl: timedelta) -> None:
        previous_cameras = {camera.get("devId"): camera
                            for camera in (self._camera_index_cache or {}).get("cameras", [])}
        for camera in index.get("cameras", []):
            previous = previous_cameras.get(camera.get("devId"), {})
            for key in ("recordingMonths", "recordingMonthScans", "catalogDays"):
                if key not in camera and isinstance(previous.get(key), dict):
                    camera[key] = previous[key]
        self._camera_index_cache = index
        self._camera_index_cache_until = datetime.now(timezone.utc) + ttl
        if self._cache_path is None:
            return
        payload = {
            "expiresAt": self._camera_index_cache_until.isoformat(),
            "index": index,
            "mediaFailureVersion": MEDIA_FAILURE_CACHE_VERSION,
            "mediaFailures": _serialize_media_failures(self._media_failures),
        }
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            write_catalog(self._cache_path, payload)
        except OSError as exc:
            LOGGER.warning("Could not persist Tuya recording catalog; keeping the in-memory index: %s", exc)

    def _store_media_failures(self) -> None:
        with self._cache_write_lock:
            if self._camera_index_cache is not None:
                self._store_cache_locked(self._camera_index_cache,
                    self._camera_index_cache_until - datetime.now(timezone.utc))

    def _stale_cache(self, now: datetime, reason: str) -> dict[str, Any]:
        with self._cache_write_lock:
            if not self._camera_index_cache:
                return {"source": INDEX_SOURCE, "generatedAt": now.isoformat(), "warning": reason, "cameras": []}
            stale = {**self._camera_index_cache, "cached": True, "stale": True, "warning": reason}
            # Failure/busy responses must not renew the catalog's freshness.
            expiry = self._camera_index_cache_until
            stale["cacheExpiresAt"] = expiry.isoformat()
            return stale

    @property
    def camera_inventory(self) -> dict[str, str]:
        """Return a local snapshot without account or camera requests."""
        return dict(self._camera_inventory or {})

    def set_camera_inventory(
        self, cameras: dict[str, str], *, source: str = "native_app_inventory"
    ) -> None:
        """Replace the setup-time camera inventory without accessing HA from workers."""
        snapshot = dict(cameras)
        if snapshot != self._camera_inventory or source != self._camera_inventory_source:
            self._camera_inventory = snapshot
            self._camera_inventory_source = source
            self._camera_index_cache_until = datetime.min.replace(tzinfo=timezone.utc)
            self._browse_devices_until = 0.0

    def refresh_inventory(self, entry_data: dict[str, Any]) -> dict[str, Any]:
        """Refresh account inventory/rotated keys only on explicit user refresh."""
        self._raise_if_cloud_paused()
        cancellation = self.background_work_cancellation()
        with self._refresh_lock, CAMERA_COMMANDS.slot(cancellation) as queued_cancel:
            session = entry_data[CONF_NATIVE_APP_SESSION]
            gateway = NativeAppGatewayClient(region=self.region,
                app_profile_id=entry_data.get(CONF_APP_PROFILE, "smart_life"),
                device_fingerprint=session["device_fingerprint"])
            try:
                keys, protocols, devices = gateway.device_connection_inventory_data(
                    session, refresh_protocols=True, cancel_event=queued_cancel,
                )
            except NativeGatewayAuthError as err:
                raise RecordingBackendAuthError("Camera account authorization expired") from err
            finally:
                gateway.session.close()
            if queued_cancel.is_set() or self._closed:
                raise CameraWorkCancelled("Inventory refresh cancelled")
            updates = {CONF_DEVICE_LOCAL_KEYS: keys, CONF_DEVICE_PROTOCOL_VERSIONS: protocols,
                       CONF_DEVICE_INVENTORY: camera_inventory_from_native_devices(devices),
                       CONF_DEVICE_WAKE_CAPABILITIES: camera_wake_capabilities_from_native_devices(devices)}
            replacement = self._build_backend({**entry_data, **updates})
            try:
                self._recordings_backend.close()
            except BaseException:
                replacement.close()
                raise
            with self._lifecycle_lock:
                if queued_cancel.is_set() or self._closed:
                    replacement.close()
                    raise CameraWorkCancelled("Inventory refresh cancelled")
                self._backend = replacement
            self.set_camera_inventory(updates[CONF_DEVICE_INVENTORY])
            # Keep only fresh account evidence, never persisted offline locks.
            expiry = time.monotonic() + CACHE_TTL.total_seconds()
            retained_availability = {
                dev_id: value for dev_id, value in self._camera_availability.items()
                if dev_id in updates[CONF_DEVICE_INVENTORY] and value[0] > time.monotonic()
            }
            self._camera_availability = {**retained_availability, **{
                device["devId"]: (expiry, device["online"])
                for device in devices
                if device.get("devId") in updates[CONF_DEVICE_INVENTORY]
                and type(device.get("online")) is bool
            }}
            for identity in devices:
                LOGGER.info(
                    "Tuya Recordings camera identity dev=%s camera_name=%r product_id=%r "
                    "category=%r mqtt_pv=%s",
                    identity["devId"], identity.get("name"), identity.get("productId"),
                    identity.get("category"), protocols.get(identity["devId"], "unknown"),
                )
            for dev_id, wake in updates[CONF_DEVICE_WAKE_CAPABILITIES].items():
                LOGGER.info(
                    "Tuya Recordings refreshed SD wake metadata request_id=%s dev=%s mqtt_pv=%s "
                    "eligible=%s direct=%s home_lookup=%s detail_lookup=%s schema_lookup=%s evidence=%s",
                    MANUAL_REFRESH_ID.get(), dev_id, protocols.get(dev_id, "unknown"),
                    wake.get("sd_low_power"), wake["direct"], wake.get("home_lookup", "not_needed"),
                    wake.get("detail_lookup", "not_needed"), wake.get("schema_lookup", "not_needed"),
                    wake.get("evidence", {}),
                )
            return updates

    def _camera_devices(self) -> list[dict[str, Any]]:
        self._raise_if_cloud_paused()
        inventory = self._camera_inventory
        if not inventory:
            return []
        return [
            {"devId": dev_id, "name": name, "online": None}
            for dev_id, name in inventory.items()
        ]

    def _reconcile_catalog(self, dev_id, fresh, previous, scanned_days):
        """Replace successful remote days without deleting retained local clips."""
        previous_by_key = {(clip.get("start"), clip.get("end")): clip for clip in previous}
        enriched = []
        for clip in fresh:
            raw = clip.get("raw") or {}
            old_raw = previous_by_key.get((clip.get("start"), clip.get("end")), {}).get("raw") or {}
            if raw.get("event_catalog_status") != "received" and not raw.get("cameraEvents") and old_raw.get("cameraEvents"):
                carried = {key: old_raw[key] for key in ("cameraEvents", "person_event_ids") if key in old_raw}
                clip = {**clip, "raw": {**carried, **raw, "cameraEvents": carried["cameraEvents"]}}
            enriched.append(clip)
        fresh = enriched
        days = set(scanned_days)
        fresh_keys = {(clip.get("start"), clip.get("end")) for clip in fresh}
        retained = []
        for clip in previous:
            if clip.get("date") not in days or (clip.get("start"), clip.get("end")) in fresh_keys:
                retained.append(clip)
            elif self.clip_ready(dev_id, int(clip.get("start") or 0), int(clip.get("end") or 0)):
                retained.append({**clip, "on_camera": False})
        return _merge_cached_clips(
            [{key: value for key, value in clip.items() if key != "on_camera"} for clip in fresh],
            retained,
        )

    def _camera_candidates(self, devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._camera_inventory is not None:
            return self._unique_devices([device for device in devices if self._device_id(device) in self._camera_inventory])
        return self._unique_devices(
            [device for device in devices if self._is_camera_category_device(device) or self._is_camera_name_device(device)]
        )

    def _camera_candidates_fallback(self, devices: list[dict[str, Any]], previous_by_dev_id: dict[str, Any]) -> list[dict[str, Any]]:
        if previous_by_dev_id:
            candidates = [device for device in devices if self._device_id(device) in previous_by_dev_id]
            if candidates:
                return self._unique_devices(candidates)
        return []

    @staticmethod
    def _is_camera_category_device(device: dict[str, Any]) -> bool:
        category = str(device.get("category") or "").strip().lower()
        if not category:
            return False
        if category in KNOWN_CAMERA_CATEGORIES:
            return True
        return any(fragment in category for fragment in KNOWN_CAMERA_CATEGORY_HINTS)

    @staticmethod
    def _is_camera_name_device(device: dict[str, Any]) -> bool:
        fields = (
            str(device.get("name") or ""),
            str(device.get("product_name") or device.get("productName") or device.get("product") or ""),
            str(device.get("device_name") or ""),
            str(device.get("product_id") or ""),
        )
        text = " ".join(fields).lower()
        return any(hint in text for hint in CAMERA_NAME_HINTS)

    @staticmethod
    def _unique_devices(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        unique_devices = []
        for device in devices:
            dev_id = str(device.get("devId") or device.get("deviceId") or device.get("device_id") or device.get("id") or "")
            if not dev_id or dev_id in seen:
                continue
            seen.add(dev_id)
            unique_devices.append(device)
        return unique_devices

    @staticmethod
    def _device_id(device: dict[str, Any]) -> str:
        for key in ("id", "deviceId", "device_id", "devId"):
            value = device.get(key)
            if value:
                return str(value)
        return str(device.get("id", ""))

    def _raise_if_cloud_paused(self) -> None:
        if self.cloud_activity_paused:
            raise RuntimeError("Tuya Recordings camera activity is paused")

def _safe_segment(value: str) -> str:
    return safe_segment(value)


def _mp4_ready(path: Path) -> bool:
    try:
        info = path.stat()
        if info.st_size < 1024:
            return False
        return _mp4_ready_for_stat(path, _mp4_stat_key(info))
    except OSError:
        return False


def _mp4_stat_key(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=4096)
def _mp4_ready_for_stat(path: Path, signature: tuple[int, ...]) -> bool:
    # Exceptions must reach the uncached wrapper so transient storage failures
    # are retried even when the file's identity and timestamps stay unchanged.
    with path.open("rb") as file:
        if _mp4_stat_key(os.fstat(file.fileno())) != signature:
            raise OSError("Recording changed before readiness validation")
        head = file.read(4096)
        ready = b"ftyp" in head and b"moov" in head
        if not ready and b"ftyp" in head:
            file.seek(max(signature[2] - 1024 * 1024, 0))
            ready = b"moov" in file.read()
        if _mp4_stat_key(os.fstat(file.fileno())) != signature:
            raise OSError("Recording changed during readiness validation")
        return ready


def _mp4_cached(path: Path) -> bool:
    try:
        if not path.exists() or path.stat().st_size < 1024:
            return False
        with path.open("rb") as file:
            head = file.read(4096)
    except OSError:
        return False
    return b"ftyp" in head


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return False


def _clip_has_event_thumbnail(clip: dict[str, Any]) -> bool:
    """Match ``TimePieceBean.hasEvents()`` from Smart Life's SD event list."""
    raw = clip.get("raw") if isinstance(clip, dict) else None
    if not isinstance(raw, dict):
        return False
    for name in ("eventTypeArr", "event_types", "event_type_arr"):
        value = raw.get(name)
        if isinstance(value, (list, tuple)) and value:
            return True
    return False


def _playback_fragments_json(start: int, end: int) -> str:
    """Serialize one Smart Life ``TimePieceBean`` for play-mode playback."""
    start = _as_epoch_seconds(start)
    end = _as_epoch_seconds(end)
    if start <= 0 or end <= start:
        raise ValueError("Playback fragment bounds are invalid")
    return json.dumps(
        {"fragments": [{"start": start, "end": end}]},
        separators=(",", ":"),
    )


def _serialize_media_failures(failures: dict[tuple[str, int, int], float]) -> dict[str, float]:
    return {f"{dev_id}|{start}|{end}": failed_at for (dev_id, start, end), failed_at in failures.items()}


def _parse_media_failures(raw: dict[str, Any]) -> dict[tuple[str, int, int], float]:
    failures: dict[tuple[str, int, int], float] = {}
    for key, value in raw.items():
        try:
            dev_id, start, end = str(key).split("|", 2)
            failures[(dev_id, int(start), int(end))] = float(value)
        except (TypeError, ValueError):
            continue
    return failures


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _recording_media_stalled(error: BaseException) -> bool:
    from .lib.native_relay_runtime import NativeRecordingMediaStall

    seen = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, NativeRecordingMediaStall):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


def _camera_unavailable_status(error: BaseException) -> str:
    """Classify explicit camera evidence, never infer power loss from silence."""
    seen = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, NativeGatewayDeviceOfflineError):
            return "offline"
        if isinstance(cause, NativeSdStatusTimeout):
            return "not_responding"
        cause = cause.__cause__
    return ""
