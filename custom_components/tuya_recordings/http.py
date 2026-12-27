from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
from bisect import bisect_right
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import WSCloseCode, web

from homeassistant.components import http
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .client import TuyaRecordingsAuthError, TuyaRecordingsClient
from .lib.commands import CameraWorkBusy, CameraWorkCancelled
from .lib.notification_history import PersonHistoryIncomplete
from .const import (
    DATA_INTERACTIVE_PLAYBACK_ACTIVE,
    DOMAIN,
    NAME,
    THUMBNAIL_BACKGROUND_COOLDOWN,
)

_LOGGER = logging.getLogger(__name__)

_DATA_MEDIA_SYNC_PENDING = "media_sync_pending"
_DATA_THUMBNAIL_SYNC_PENDING = "thumbnail_sync_pending"
_DATA_THUMBNAIL_SYNC_LIMIT = "thumbnail_sync_limit"
_DATA_THUMBNAIL_SYNC_REQUIRE_MEDIA = "thumbnail_sync_require_media"
_DATA_THUMBNAIL_SYNC_REFRESH_CATALOG = "thumbnail_sync_refresh_catalog"
_DATA_THUMBNAIL_SYNC_RETRY_AFTER = "thumbnail_sync_retry_after"
_DATA_PLAYBACK_GENERATION = "_playback_generation"
_DATA_PLAYBACK_LOCK = "_playback_lock"
_DATA_PLAYBACK_STOP = "_playback_stop_event"
_DATA_PLAYBACK_WS = "_playback_websocket"
_PLAYBACK_HANDOFF_TIMEOUT = 30.0


def _account_clients(hass):
    return {key: value for key, value in hass.data.get(DOMAIN, {}).items()
            if isinstance(value, dict) and isinstance(value.get("client"), TuyaRecordingsClient)}


def _select_client(hass, entry_id=None, dev_id=None):
    entries = _account_clients(hass)
    if entry_id:
        if entry_id not in entries:
            raise web.HTTPNotFound(reason="Unknown Tuya Recordings account")
        return entries[entry_id]["client"]
    if dev_id and len(entries) > 1:
        matches = [value["client"] for value in entries.values()
                   if dev_id in (value["client"]._camera_inventory or {})
                   or any(camera.get("devId") == dev_id for camera in
                          (value["client"]._camera_index_cache or {}).get("cameras", []))]
        if len(matches) != 1:
            raise web.HTTPBadRequest(reason="Select the recording account for this camera")
        return matches[0]
    if entries:
        return next(iter(entries.values()))["client"]
    raise web.HTTPNotFound(reason="Tuya Recordings is not configured")


class _TimelineCommands(queue.Queue):
    """Bound controls and replace pending seeks before they reach the camera."""

    def __init__(self):
        super().__init__(maxsize=32)

    def put(self, item, block=True, timeout=None):
        with self.not_full:
            if item[0] == "stop":
                self.unfinished_tasks -= len(self.queue)
                self.queue.clear()
            elif item[0] == "seek":
                while self.queue and self.queue[-1][0] == "seek":
                    self.queue.pop()
                    self.unfinished_tasks -= 1
            if len(self.queue) >= self.maxsize:
                raise queue.Full
            self.queue.append(item)
            self.unfinished_tasks += 1
            self.not_empty.notify()


def build_panel_data(client: TuyaRecordingsClient, index: dict[str, Any], media_root: Path = Path("/media"),
                     timeline_bounds: tuple[int, int] | None = None,
                     selected_camera: str | None = None, selected_date: str | None = None) -> dict[str, Any]:
    """Build panel data with private cache URLs independent of media mappings.

    media_root is retained for callers using the older helper signature.
    """
    cameras: list[dict[str, Any]] = []
    stats: dict[str, Any] = _empty_stats(client)
    scoped = bool(selected_camera and selected_date)
    if scoped:
        stats["scope"] = "camera_day"
    storage_root = getattr(client, "media_storage_path", None)
    video_files = thumbnail_files = None
    if storage_root and timeline_bounds is None:
        video_paths = thumbnail_paths = None
        if scoped:
            selected = [(str(camera.get("devId")), clip)
                        for camera in index.get("cameras", []) if camera.get("devId") == selected_camera
                        for clip in camera.get("clips", []) if clip.get("date") == selected_date
                        and int(clip.get("start") or 0) and int(clip.get("end") or 0)]
            video_paths = [client.clip_path(dev, int(clip["start"]), int(clip["end"]))
                           for dev, clip in selected]
            thumbnail_paths = [client.thumbnail_path(dev, int(clip["start"]), int(clip["end"]))
                               for dev, clip in selected]
        video_files = _ready_file_sizes(Path(storage_root) / "videos", "*.mp4", video_paths)
        thumbnail_files = _ready_file_sizes(Path(storage_root) / "thumbs", "*.jpg", thumbnail_paths)
    cloud_activity_paused = bool(getattr(client, "cloud_activity_paused", False))
    media_cache_only = bool(getattr(client, "media_sync_enabled", False))
    playback_mode = "clips" if media_cache_only else "timeline"
    for camera in index.get("cameras", []):
        dev_id = str(camera.get("devId") or "")
        if not dev_id:
            continue
        stats["total_cameras"] += 1
        if camera.get("online"):
            stats["online_cameras"] += 1
        live_playback_available = (
            not cloud_activity_paused
            and _uncached_playback_available(client)
        )
        clips = []
        recording_ranges = []
        ai_detections: list[dict[str, Any]] = []
        dates: set[str] = set()
        camera_stats = {
            "dev_id": dev_id,
            "name": str(camera.get("name") or dev_id),
            "indexed_clips": 0,
            "cached_videos": 0,
            "cached_thumbnails": 0,
            "ready_clips": 0,
            "pending_clips": 0,
            "video_bytes": 0,
            "thumbnail_bytes": 0,
        }
        for clip in camera.get("clips", []):
            if not media_cache_only and clip.get("on_camera") is False:
                continue
            start = int(clip.get("start") or 0)
            end = int(clip.get("end") or 0)
            clip_date = str(clip.get("date") or "")
            if not start or not end or not clip_date:
                continue
            if scoped:
                dates.add(clip_date)
                if dev_id != selected_camera or clip_date != selected_date:
                    continue
            if timeline_bounds is not None:
                dates.add(clip_date)
                if start >= timeline_bounds[1] or end <= timeline_bounds[0]:
                    continue
            stats["indexed_clips"] += 1
            camera_stats["indexed_clips"] += 1
            clip_cached = thumbnail_cached = False
            if timeline_bounds is None:
                clip_path = client.clip_path(dev_id, start, end)
                thumbnail_path = client.thumbnail_path(dev_id, start, end)
                clip_candidate = video_files is None or clip_path in video_files
                clip_cached = clip_candidate and _clip_ready(client, dev_id, start, end, clip_path)
                thumbnail_cached = media_cache_only and (
                    thumbnail_path in thumbnail_files
                    if thumbnail_files is not None
                    else _path_ready(thumbnail_path)
                )
            if clip_cached:
                stats["cached_videos"] += 1
                camera_stats["cached_videos"] += 1
                size = video_files.get(clip_path, 0) if video_files is not None else _file_size(clip_path)
                camera_stats["video_bytes"] += size
            if thumbnail_cached:
                stats["cached_thumbnails"] += 1
                camera_stats["cached_thumbnails"] += 1
                size = thumbnail_files.get(thumbnail_path, 0) if thumbnail_files is not None else _file_size(thumbnail_path)
                camera_stats["thumbnail_bytes"] += size
            playback_ready = clip_cached or live_playback_available
            ready = clip_cached if media_cache_only else thumbnail_cached and playback_ready
            if ready:
                stats["ready_clips"] += 1
                camera_stats["ready_clips"] += 1
            item = {
                "dev_id": dev_id,
                "date": clip_date,
                "start": start,
                "end": end,
                "duration": max(0, end - start),
                "title": str(clip.get("title") or _clip_title(start, end)),
                "cached": clip_cached,
                "thumbnail_cached": thumbnail_cached,
                "thumbnail_url": f"/api/{DOMAIN}/thumb/{quote(dev_id, safe='')}/{start}/{end}" if thumbnail_cached else "",
            }
            event_type = clip.get("event_type")
            event_types = clip.get("event_types")
            if type(event_type) is int:
                item["event_type"] = event_type
            if isinstance(event_types, (list, tuple)) and all(
                type(value) is int for value in event_types
            ):
                item["event_types"] = list(event_types)
            for detection in _native_ai_detections(clip.get("raw"), start, end):
                ai_detections.append(detection)
            if media_cache_only:
                dates.add(clip_date)
                status_method = getattr(client, "local_recording_status", None)
                item["local_status"] = status_method(dev_id, start, end, cached=clip_cached) if callable(status_method) else ("cached" if clip_cached else "pending")
                item["pending"] = item["local_status"] == "pending"
                camera_stats["pending_clips"] += int(item["pending"])
                item["playback_url"] = f"/api/{DOMAIN}/play/{quote(dev_id, safe='')}/{start}/{end}?transport=file" if clip_cached else ""
                item["stream_transport"] = "file"
                clips.append(item)
            else:
                # Timeline ranges describe what exists on the camera. They stay
                # visible while paused/offline and do not pretend to be files.
                if timeline_bounds is None:
                    item["locally_cached"] = clip_cached
                item["cached"] = False
                item["playback_url"] = (
                    _timeline_socket_url(dev_id) if live_playback_available else ""
                )
                item["stream_transport"] = "native"
                recording_ranges.append(item)
                dates.add(clip_date)
            _update_latest_clip(stats, dev_id, str(camera.get("name") or dev_id), start, end)
            stats["visible_clips"] += 1
        if not media_cache_only:
            camera_stats["pending_clips"] = max(0, camera_stats["indexed_clips"] - camera_stats["ready_clips"])
        stats["pending_clips"] += camera_stats["pending_clips"]
        stats["camera_stats"].append(camera_stats)
        clips.sort(key=lambda item: int(item["start"]), reverse=True)
        recording_ranges.sort(key=lambda item: int(item["start"]))
        if not media_cache_only and isinstance(months := camera.get("recordingMonths"), dict):
            for available in months.values():
                if isinstance(available, list):
                    dates.update(value for value in available if isinstance(value, str))
        ai_detections = list({(item["start"], item.get("end"), item["ai_code"]): item for item in ai_detections}.values())
        cameras.append(
            {
                "dev_id": dev_id,
                "name": str(camera.get("name") or dev_id),
                "online": camera.get("online"),
                "catalog_status": camera.get("bridgeStatus", {}).get("status", ""),
                "dates": sorted(dates, reverse=True),
                "playback_mode": playback_mode,
                "clips": clips,
                "recording_ranges": recording_ranges,
                "ai_detections": ai_detections,
            }
        )
    if timeline_bounds is None:
        if scoped:
            _add_scoped_storage_stats(stats, client)
        else:
            _add_storage_stats(stats, client, video_files, thumbnail_files)
    _add_sync_stats(stats, client)
    order = getattr(client, "camera_order", [])
    ranks = {dev_id: rank for rank, dev_id in enumerate(order)}
    cameras.sort(key=lambda camera: ranks.get(camera["dev_id"], len(ranks)))
    return {
        "scoped": scoped,
        "scope": {"camera": selected_camera, "date": selected_date} if scoped else None,
        "title": NAME,
        "generated_at": index.get("generatedAt"),
        "warning": index.get("warning"),
        "stats": stats,
        "cameras": cameras,
        "camera_order": [camera["dev_id"] for camera in cameras] if any(camera["dev_id"] in ranks for camera in cameras) else [],
    }


def _native_ai_detections(
    raw: Any, recording_start: int, recording_end: int
) -> list[dict[str, Any]]:
    """Project only exact AI intervals returned in the camera SD catalog."""
    if not isinstance(raw, dict):
        return []
    values = raw.get("aiDetectList", [])
    if not isinstance(values, list):
        values = []
    detections: list[dict[str, Any]] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        start = value.get("startTime")
        end = value.get("endTime")
        code = value.get("aiCode")
        icon = value.get("aiCodeIcon", "")
        if (
            type(start) is not int
            or type(end) is not int
            or not isinstance(code, str)
            or not code
            or not isinstance(icon, str)
            or end <= start
            or start < recording_start
            or end > recording_end
        ):
            continue
        detections.append(
            {
                "start": start,
                "end": end,
                "ai_code": code,
                "ai_code_icon": icon,
            }
        )
    events = raw.get("cameraEvents", [])
    person_ids = raw.get("person_event_ids")
    person_ids = {value for value in person_ids if type(value) is int} if isinstance(person_ids, list) else set()
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict):
            continue
        start, end = event.get("time"), event.get("endTime")
        types = event.get("eventTypes")
        if type(start) is not int or not recording_start <= start < recording_end or not isinstance(types, list):
            continue
        if end is not None and (type(end) is not int or not start < end <= recording_end):
            continue
        for event_type in types:
            if type(event_type) is not int or event_type <= 0:
                continue
            code = "person" if event_type in person_ids else f"camera_event_{event_type}"
            detection = {"start": start, "ai_code": code, "ai_code_icon": ""}
            if end is not None:
                detection["end"] = end
            detections.append(detection)
    return detections


def _empty_stats(client: TuyaRecordingsClient) -> dict[str, Any]:
    media_storage_path = getattr(client, "media_storage_path", None)
    backend = getattr(client, "_recordings_backend", None)
    backend_name = str(getattr(backend, "name", "unknown"))
    backend_reason = str(getattr(backend, "reason", ""))
    return {
        "indexed_clips": 0,
        "cached_videos": 0,
        "cached_thumbnails": 0,
        "ready_clips": 0,
        "pending_clips": 0,
        "visible_clips": 0,
        "total_cameras": 0,
        "online_cameras": 0,
        "latest_clip": None,
        "video_files": 0,
        "thumbnail_files": 0,
        "video_bytes": 0,
        "thumbnail_bytes": 0,
        "total_bytes": 0,
        "media_storage_path": str(media_storage_path) if media_storage_path else "",
        "sync": {},
        "camera_stats": [],
        "cache_only": bool(getattr(client, "media_sync_enabled", False)),
        "thumbnail_cache_only": bool(getattr(client, "media_sync_enabled", False)),
        "cloud_activity_paused": bool(getattr(client, "cloud_activity_paused", False)),
        "recordings_backend": {
            "name": backend_name,
            "available": _backend_available(client),
            "clip_playback_available": _uncached_playback_available(client),
            "reason": backend_reason,
        },
    }


def _backend_available(client: TuyaRecordingsClient) -> bool:
    backend = getattr(client, "_recordings_backend", None)
    if backend is None:
        return True
    return getattr(backend, "name", "") != "apk-native-not-configured"


def _uncached_playback_available(client: TuyaRecordingsClient) -> bool:
    backend = getattr(client, "_recordings_backend", None)
    if backend is None:
        return bool(getattr(client, "clip_playback_available", False))
    return bool(getattr(backend, "clip_playback_available", False))


def _raise_native_playback_unavailable(client: TuyaRecordingsClient) -> None:
    if getattr(client, "cloud_activity_paused", False):
        raise web.HTTPServiceUnavailable(reason="Tuya Recordings camera activity is paused")
    if not _uncached_playback_available(client):
        raise web.HTTPServiceUnavailable(reason="Tuya Recordings native playback is not available")


def _update_latest_clip(stats: dict[str, Any], dev_id: str, camera_name: str, start: int, end: int) -> None:
    latest = stats.get("latest_clip")
    if isinstance(latest, dict) and int(latest.get("start") or 0) >= start:
        return
    stats["latest_clip"] = {
        "dev_id": dev_id,
        "camera_name": camera_name,
        "start": start,
        "end": end,
        "duration": max(0, end - start),
    }


def _add_storage_stats(
    stats: dict[str, Any],
    client: TuyaRecordingsClient,
    video_files: dict[Path, int] | None = None,
    thumbnail_files: dict[Path, int] | None = None,
) -> None:
    media_storage_path = getattr(client, "media_storage_path", None)
    if not media_storage_path:
        return
    root = Path(media_storage_path)
    if video_files is None:
        video_count, video_bytes = _folder_stats(root / "videos", "*.mp4")
    else:
        video_count, video_bytes = len(video_files), sum(video_files.values())
    if thumbnail_files is None:
        thumbnail_count, thumbnail_bytes = _folder_stats(root / "thumbs", "*.jpg")
    else:
        thumbnail_count, thumbnail_bytes = len(thumbnail_files), sum(thumbnail_files.values())
    stats["video_files"] = video_count
    stats["thumbnail_files"] = thumbnail_count
    stats["video_bytes"] = video_bytes
    stats["thumbnail_bytes"] = thumbnail_bytes
    stats["total_bytes"] = video_bytes + thumbnail_bytes
    captured_at = dt_util.utcnow().isoformat()
    stats["storage_stats"] = {"scope": "library", "status": "current", "captured_at": captured_at}
    client._panel_storage_stats = (root.resolve(), captured_at, {
        key: stats[key] for key in _STORAGE_STAT_FIELDS})


_STORAGE_STAT_FIELDS = ("video_files", "thumbnail_files", "video_bytes", "thumbnail_bytes", "total_bytes")


def _add_scoped_storage_stats(stats, client):
    """Never label selected-day totals as global library storage usage."""
    root = getattr(client, "media_storage_path", None)
    snapshot = getattr(client, "_panel_storage_stats", None)
    if snapshot is not None and root and snapshot[0] == Path(root).resolve():
        stats.update(snapshot[2])
        stats["storage_stats"] = {"scope": "library", "status": "snapshot", "captured_at": snapshot[1]}
    else:
        stats.update(dict.fromkeys(_STORAGE_STAT_FIELDS))
        stats["storage_stats"] = {"scope": "library", "status": "unavailable", "captured_at": None}


def _ready_file_sizes(folder: Path, pattern: str, paths=None) -> dict[Path, int]:
    """List ready media files once instead of statting every catalog row."""
    ready: dict[Path, int] = {}
    if paths is not None:
        for path in paths:
            try:
                if path.is_file() and (size := path.stat().st_size) > 0:
                    ready[path] = size
            except OSError:
                continue
        return ready
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not fnmatchcase(entry.name, pattern):
                    continue
                try:
                    if entry.is_file() and (size := entry.stat().st_size) > 0:
                        ready[Path(entry.path)] = size
                except OSError:
                    continue
    except OSError:
        pass
    return ready


def _add_sync_stats(stats: dict[str, Any], client: TuyaRecordingsClient) -> None:
    diagnostics = {}
    if hasattr(client, "diagnostics"):
        try:
            diagnostics = client.diagnostics()
        except Exception:  # pragma: no cover - defensive status only
            diagnostics = {}
    sync = diagnostics.get("media_sync_status") if isinstance(diagnostics, dict) else {}
    if isinstance(sync, dict):
        stats["sync"] = sync


def _folder_stats(folder: Path, pattern: str) -> tuple[int, int]:
    if not folder.exists():
        return 0, 0
    count = 0
    size = 0
    for path in folder.glob(pattern):
        if not path.is_file():
            continue
        count += 1
        size += _file_size(path)
    return count, size


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _path_ready(path: Path) -> bool:
    return path.exists() and path.stat().st_size > 0


def _clip_ready(client: TuyaRecordingsClient, dev_id: str, start: int, end: int, path: Path) -> bool:
    ready = getattr(client, "clip_ready", None)
    if callable(ready):
        return bool(ready(dev_id, start, end))
    cached = getattr(client, "clip_cached", None)
    if callable(cached):
        return bool(cached(dev_id, start, end))
    return _path_ready(path)


def _timeline_socket_url(dev_id: str) -> str:
    return f"/api/{DOMAIN}/timeline/{quote(dev_id)}"


def _claim_playback_handoff(
    domain_data: dict[str, Any],
) -> tuple[int, threading.Event]:
    """Give the newest browser request ownership before it waits for the lock."""
    generation = int(domain_data.get(_DATA_PLAYBACK_GENERATION, 0)) + 1
    domain_data[_DATA_PLAYBACK_GENERATION] = generation
    stop_event = threading.Event()
    active_stop = domain_data.get(_DATA_PLAYBACK_STOP)
    domain_data[_DATA_PLAYBACK_STOP] = stop_event
    if isinstance(active_stop, threading.Event):
        active_stop.set()
    return generation, stop_event


def _timeline_range_for_time(index: dict[str, Any], dev_id: str, position: int) -> tuple[int, int] | None:
    """Resolve a wall-clock position to a real catalog range for one camera."""
    ranges: list[tuple[int, int]] = []
    for camera in index.get("cameras", []):
        if camera.get("devId") != dev_id:
            continue
        for clip in camera.get("clips", []):
            if clip.get("on_camera") is False:
                continue
            start = int(clip.get("start") or 0)
            end = int(clip.get("end") or 0)
            if start > 0 and end > start:
                ranges.append((start, end))
        break
    ranges.sort()
    for start, end in ranges:
        if start <= position < end:
            return start, end
    for start, end in ranges:
        if start >= position:
            return start, end
    return ranges[-1] if ranges else None


def _pause_background_camera_work(
    hass: HomeAssistant,
    client: TuyaRecordingsClient,
    generation: int,
) -> None:
    """Suspend only camera-facing background work for native playback."""
    entry_map = hass.data.get(DOMAIN, {}) if hasattr(hass, "data") else {}
    retry_after = (
        float(hass.loop.time()) + THUMBNAIL_BACKGROUND_COOLDOWN
        if getattr(hass, "loop", None) is not None and hasattr(hass.loop, "time")
        else THUMBNAIL_BACKGROUND_COOLDOWN
    )
    for entry_data in entry_map.values():
        if not isinstance(entry_data, dict) or entry_data.get("client") is not client:
            continue
        entry_data[DATA_INTERACTIVE_PLAYBACK_ACTIVE] = generation
        entry_data[_DATA_MEDIA_SYNC_PENDING] = False
        entry_data[_DATA_THUMBNAIL_SYNC_PENDING] = False
        entry_data.pop(_DATA_THUMBNAIL_SYNC_LIMIT, None)
        entry_data.pop(_DATA_THUMBNAIL_SYNC_REQUIRE_MEDIA, None)
        entry_data.pop(_DATA_THUMBNAIL_SYNC_REFRESH_CATALOG, None)
        entry_data[_DATA_THUMBNAIL_SYNC_RETRY_AFTER] = retry_after
    client.pause_background_work()


def _resume_background_camera_work(
    hass: HomeAssistant,
    client: TuyaRecordingsClient,
    generation: int,
) -> None:
    """Resume background work only for the playback generation that owns it."""
    domain_data = hass.data.get(DOMAIN, {}) if hasattr(hass, "data") else {}
    owns_entry = False
    for entry_data in domain_data.values():
        if not isinstance(entry_data, dict) or entry_data.get("client") is not client:
            continue
        if entry_data.get(DATA_INTERACTIVE_PLAYBACK_ACTIVE) == generation:
            entry_data.pop(DATA_INTERACTIVE_PLAYBACK_ACTIVE, None)
            owns_entry = True
    if owns_entry:
        client.resume_background_work()


async def _acquire_playback_lock(hass, client, domain_data, lock, generation, stop_event):
    """A cancelled handoff must not strand its background-pause generation."""
    try:
        async with asyncio.timeout(_PLAYBACK_HANDOFF_TIMEOUT):
            active_ws = domain_data.get(_DATA_PLAYBACK_WS)
            if isinstance(active_ws, web.WebSocketResponse) and not active_ws.closed:
                await active_ws.close(
                    code=WSCloseCode.GOING_AWAY,
                    message=b"Playback moved to a newer request",
                )
            await lock.acquire()
    except BaseException:
        stop_event.set()
        if domain_data.get(_DATA_PLAYBACK_STOP) is stop_event:
            domain_data.pop(_DATA_PLAYBACK_STOP, None)
        _resume_background_camera_work(hass, client, generation)
        raise


def _clip_title(start: int, end: int) -> str:
    return f"{datetime.fromtimestamp(start):%H:%M:%S} - {datetime.fromtimestamp(end):%H:%M:%S}"


def _add_notification_markers(camera, lookup, start, end):
    detections = camera["ai_detections"]
    ranges = [(item["start"], item["end"]) for item in camera["recording_ranges"]
              if item["start"] < end and item["end"] > start]
    if not ranges:
        return
    merged = []
    for left, right in sorted(ranges):
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
        else:
            merged.append((left, right))
    starts = [left for left, _ in merged]
    known = {item["start"] for item in detections if item["ai_code"] == "person"}
    for stamp in lookup(camera["dev_id"], start, end):
        position = bisect_right(starts, stamp) - 1
        if stamp not in known and position >= 0 and stamp < merged[position][1]:
            detections.append({"start": stamp, "ai_code": "person", "ai_code_icon": ""})
            known.add(stamp)


_MARKER_FIRST_PAINT_WAIT = 0.75
_MARKER_RECENT_TTL = 300
_MARKER_HISTORY_SETTLE_SECONDS = 86400


def _panel_day_bounds(day: date) -> tuple[int, int]:
    zone = dt_util.DEFAULT_TIME_ZONE
    return (int(datetime.combine(day, time.min, zone).timestamp()),
            int(datetime.combine(day + timedelta(days=1), time.min, zone).timestamp()))


class TuyaRecordingsPanelDataView(http.HomeAssistantView):
    """Serve cache-backed data for the Tuya Recordings panel."""

    url = f"/api/{DOMAIN}/panel"
    name = f"api:{DOMAIN}:panel"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._catalog_refresh_tasks: dict[tuple[int, str, str], asyncio.Task[None]] = {}
        self._notification_refresh_task: asyncio.Task[None] | None = None
        self._notification_refresh_key: tuple[str, str, int, int] | None = None
        self._notification_markers: dict[tuple, tuple[float, tuple[int, ...]]] = {}
        self._notification_disk: dict[tuple, tuple[float | None, tuple[int, ...]]] = {}
        self._notification_store: Store | None = None
        self._notification_load_lock = asyncio.Lock()
        self._notification_loaded = False
        self._notification_invalidations: dict[str, int] = {}
        self._notification_offsets: dict[tuple, int] = {}

    async def get(self, request: web.Request) -> web.Response:
        client = self._client(request.query.get("entry_id"), request.query.get("camera"))
        cache_only = request.query.get("cache_only") == "1"
        month = None
        day_refresh_pending = False
        if month_text := request.query.get("month"):
            try:
                month = date.fromisoformat(f"{month_text}-01")
            except ValueError as err:
                raise web.HTTPBadRequest(reason="Invalid recording month") from err
            if month > dt_util.now().date() or month.year < 1970:
                raise web.HTTPBadRequest(reason="Invalid recording month")
        if not client.media_sync_enabled and not client.thumbnail_sync_enabled:
            try:
                day = date.fromisoformat(request.query.get("date", dt_util.now().date().isoformat()))
                bounds = _panel_day_bounds(day)
            except (ValueError, OverflowError) as exc:
                raise web.HTTPBadRequest(reason="Invalid recording date") from exc
            dev_id = request.query.get("camera", "")
            index = await self.hass.async_add_executor_job(client.cached_camera_index)
            if dev_id and not any(camera.get("devId") == dev_id for camera in index.get("cameras", [])):
                raise web.HTTPNotFound(reason="Unknown camera")
            data = await self.hass.async_add_executor_job(build_panel_data, client, index, Path("/media"), bounds)
            saved_ranges = any(camera["dev_id"] == dev_id and camera["recording_ranges"] for camera in data["cameras"])
            if not cache_only and not saved_ranges:
                day_refresh_pending = self._schedule_catalog_refresh(client, dev_id, day, index)
            refresh_pending = day_refresh_pending
            if month is not None and dev_id and not cache_only:
                refresh_pending |= self._schedule_catalog_refresh(client, dev_id, month, index, month_query=True)
            data["on_demand"] = True
            data["continuous_timeline"] = True
            data["selected_date"] = day.isoformat()
            data["catalog_refresh_pending"] = refresh_pending
            data["catalog_refresh_failed"] = client.browse_refresh_failed(dev_id)
        else:
            selected_camera = request.query.get("camera")
            selected_date = request.query.get("date")
            if selected_date and not selected_camera:
                available = client.cached_camera_index().get("cameras", [])
                order = getattr(client, "camera_order", [])
                ranks = {dev: rank for rank, dev in enumerate(order)}
                available = sorted(available, key=lambda row: ranks.get(row.get("devId"), len(ranks)))
                selected_camera = next((row.get("devId") for row in available if row.get("devId")), None)
            if selected_camera and selected_date:
                try:
                    date.fromisoformat(selected_date)
                except ValueError as err:
                    raise web.HTTPBadRequest(reason="Invalid recording date") from err
                data = await self.hass.async_add_executor_job(
                    self._build_data, client, selected_camera, selected_date)
            else:
                data = await self.hass.async_add_executor_job(self._build_data, client)
            if client.background_work_paused:
                data["selected_date"] = request.query.get("date", dt_util.now().date().isoformat())
        entries = _account_clients(self.hass)
        entry_id = next(key for key, value in entries.items() if value["client"] is client)
        data["entry_id"] = entry_id
        data["accounts"] = [{"entry_id": key, "name": getattr(value.get("entry"), "title", None) or f"Account {number}"}
                            for number, (key, value) in enumerate(entries.items(), 1)]
        try:
            data["pause_entity_id"] = er.async_get(self.hass).async_get_entity_id("switch", DOMAIN, f"{entry_id}_cloud_activity_paused")
        except (AttributeError, KeyError):
            data["pause_entity_id"] = None
        for camera in data.get("cameras", []):
            for clip in [*camera.get("clips", []), *camera.get("recording_ranges", [])]:
                for key in ("playback_url", "thumbnail_url"):
                    path = clip.get(key) or ""
                    if path.startswith(f"/api/{DOMAIN}/"):
                        clip[key] = f"{path}{'&' if '?' in path else '?'}entry_id={quote(entry_id, safe='')}"
        try:
            selected_day = date.fromisoformat(data.get("selected_date") or request.query.get("date") or dt_util.now().date().isoformat())
        except ValueError as err:
            raise web.HTTPBadRequest(reason="Invalid recording date") from err
        zone = dt_util.DEFAULT_TIME_ZONE
        data["selected_date"] = selected_day.isoformat()
        data["time_zone"] = str(zone)
        try:
            data["day_start"], data["day_end"] = _panel_day_bounds(selected_day)
        except OverflowError as err:
            raise web.HTTPBadRequest(reason="Invalid recording date") from err
        if data.get("on_demand"):
            camera = next((row for row in data["cameras"] if row["dev_id"] == request.query.get("camera")), None)
            lookup = getattr(getattr(client, "_backend", None), "person_notification_times", None)
            if camera and callable(lookup):
                await self._load_notification_history()
                allow_fetch = not cache_only and not client.background_work_paused and not client.cloud_activity_paused
                catalog_pending = data.get("catalog_refresh_pending", False)
                self._populate_notification_markers(
                    data, entry_id, camera, lookup, day_refresh_pending=day_refresh_pending,
                    allow_fetch=allow_fetch,
                )
                if allow_fetch and data.get("notification_refresh_pending"):
                    await self._wait_for_first_markers(data, entry_id, camera)
                    data["catalog_refresh_pending"] = catalog_pending or data["notification_refresh_pending"]
        return web.json_response(data)

    async def _load_notification_history(self) -> None:
        if self._notification_loaded:
            return
        async with self._notification_load_lock:
            if self._notification_loaded:
                return
            store = Store(self.hass, 1, f"{DOMAIN}.person_history", private=True, atomic_writes=True)
            rows = await store.async_load() or []
            now = dt_util.utcnow().timestamp()
            monotonic = asyncio.get_running_loop().time()
            for row in rows if isinstance(rows, list) else ():
                if not isinstance(row, list) or len(row) not in (6, 7):
                    continue
                account, camera, start, end, expires, stamps = row[:6]
                if (not isinstance(account, str) or not isinstance(camera, str)
                    or type(start) is not int or type(end) is not int or end <= start
                    or (expires is not None and type(expires) not in (float, int))
                    or not isinstance(stamps, list)):
                    continue
                key = (account, camera, start, end)
                timestamps = tuple(sorted({stamp for stamp in stamps if type(stamp) is int and start <= stamp < end}))
                self._notification_disk[key] = (expires, timestamps)
                if len(row) == 7 and type(row[6]) is int and row[6] > 0 and row[6] % 500 == 0:
                    self._notification_offsets[key] = row[6]
                deadline = float("inf") if expires is None else monotonic + max(0, expires - now)
                self._notification_markers[key] = (deadline, timestamps)
            self._notification_store = store
            self._notification_loaded = True

    def _save_notification_history(self) -> list[list[Any]]:
        return [[*key, expires, list(stamps), self._notification_offsets.get(key, 0)]
                for key, (expires, stamps) in self._notification_disk.items()]

    async def async_clear_notification_history(self, entry_id: str) -> None:
        await self._load_notification_history()
        self._notification_invalidations[entry_id] = self._notification_invalidations.get(entry_id, 0) + 1
        for entries in (self._notification_markers, self._notification_disk, self._notification_offsets):
            for key in tuple(entries):
                if key[0] == entry_id:
                    del entries[key]
        if self._notification_store is not None:
            await self._notification_store.async_save(self._save_notification_history())

    async def _wait_for_first_markers(self, data, entry_id, camera):
        start, end = data["day_start"], data["day_end"]
        key = (entry_id, camera["dev_id"], start, end)
        task = self._notification_refresh_task
        if (task is None or self._notification_refresh_key != key or key in self._notification_markers
                or not any(row["start"] < end and row["end"] > start for row in camera["recording_ranges"])):
            return
        # A slow cloud request remains owned by the cache, not this HTTP request.
        await asyncio.wait({task}, timeout=_MARKER_FIRST_PAINT_WAIT)
        if cached := self._notification_markers.get(key):
            _add_notification_markers(camera, lambda *_: cached[1], start, end)
            data["notification_refresh_pending"] = False

    def _populate_notification_markers(self, data, entry_id, camera, lookup, *, day_refresh_pending, allow_fetch):
        start, end = data["day_start"], data["day_end"]
        # Fetch history alongside a cold day catalog, but only render timestamps
        # that intersect recording ranges once those ranges are known.
        if not day_refresh_pending and not any(
            row["start"] < end and row["end"] > start for row in camera["recording_ranges"]
        ):
            return
        pending = self._notification_data(entry_id, camera, lookup, start, end, allow_fetch=allow_fetch)
        data["catalog_refresh_pending"] = data.get("catalog_refresh_pending", False) or pending
        data["notification_refresh_pending"] = pending

    def _notification_data(self, entry_id, camera, lookup, start, end, *, allow_fetch=True):
        key = (entry_id, camera["dev_id"], start, end)
        loop = asyncio.get_running_loop()
        cached = self._notification_markers.get(key)
        if cached:
            _add_notification_markers(camera, lambda *_: cached[1], start, end)
            if cached[0] > loop.time():
                return False
        if self._notification_refresh_task and not self._notification_refresh_task.done():
            return allow_fetch or self._notification_refresh_key == key
        if not allow_fetch:
            return False

        generation = self._notification_invalidations.get(entry_id, 0)

        async def refresh():
            started = loop.time()
            persist = True
            settled = end <= dt_util.utcnow().timestamp() - _MARKER_HISTORY_SETTLE_SECONDS
            offset = self._notification_offsets.get(key, 0)
            next_offset = 0
            try:
                args = (key[1], start, end, offset) if offset else (key[1], start, end)
                timestamps = await self.hass.async_add_executor_job(lookup, *args)
                if offset and cached:
                    timestamps = tuple(sorted(set(timestamps).union(cached[1])))
            except PersonHistoryIncomplete as err:
                next_offset = err.next_offset if settled else 0
                settled = False
                _LOGGER.debug("Person notification history is incomplete for %s", key[1])
                timestamps = tuple(sorted(set(err.timestamps).union(cached[1] if cached else ())))
            except Exception:
                persist = False
                settled = False
                _LOGGER.debug("Person notification history unavailable", exc_info=True)
                timestamps = cached[1] if cached else ()
            if generation != self._notification_invalidations.get(entry_id, 0):
                return
            deadline = float("inf") if settled else loop.time() + _MARKER_RECENT_TTL
            self._notification_markers[key] = (deadline, timestamps)
            if persist and self._notification_store is not None:
                if next_offset:
                    self._notification_offsets[key] = next_offset
                else:
                    self._notification_offsets.pop(key, None)
                expires = None if settled else dt_util.utcnow().timestamp() + _MARKER_RECENT_TTL
                self._notification_disk[key] = (expires, timestamps)
                self._notification_store.async_delay_save(self._save_notification_history, 5)
            _LOGGER.debug("Person history refresh completed in %.2fs; markers=%d settled=%s",
                          loop.time() - started, len(timestamps), settled)

        self._notification_refresh_key = key
        self._notification_refresh_task = self.hass.async_create_task(refresh())
        return True

    def _schedule_catalog_refresh(
        self,
        client: TuyaRecordingsClient,
        dev_id: str,
        day: date,
        index: dict[str, Any],
        *, month_query: bool = False,
    ) -> bool:
        """Run one request-driven catalog refresh without delaying panel paint."""
        target = dev_id
        if not target and index.get("cameras"):
            return False
        key = (id(client), target, ("month:" if month_query else "") + day.isoformat())
        existing = self._catalog_refresh_tasks.get(key)
        if existing is not None and not existing.done():
            return True
        due = client.browse_month_refresh_due if month_query else client.browse_refresh_due
        if not due(target, day):
            return False

        async def _refresh() -> None:
            try:
                query = client.browse_recording_month if month_query else client.browse_recordings
                await self.hass.async_add_executor_job(query, target, day)
            except (CameraWorkBusy, CameraWorkCancelled):
                _LOGGER.debug(
                    "Tuya Recordings catalog refresh deferred for %s on %s",
                    target or "camera discovery",
                    day,
                )
            except Exception:
                status = client.camera_catalog_status(target)
                if status in {"offline", "not_responding"}:
                    _LOGGER.info("Tuya Recordings catalog unavailable for %s on %s: %s",
                                 target, day, status)
                else:
                    _LOGGER.exception(
                        "Tuya Recordings catalog refresh failed for %s on %s",
                        target or "camera discovery", day,
                    )
            finally:
                self._catalog_refresh_tasks.pop(key, None)

        self._catalog_refresh_tasks[key] = self.hass.async_create_task(_refresh())
        return True

    @staticmethod
    def _build_data(client: TuyaRecordingsClient, selected_camera=None, selected_date=None) -> dict[str, Any]:
        return build_panel_data(client, client.cached_camera_index(),
                                selected_camera=selected_camera, selected_date=selected_date)

    def _client(self, entry_id=None, dev_id=None) -> TuyaRecordingsClient:
        return _select_client(self.hass, entry_id, dev_id)


class TuyaRecordingsDebugView(http.HomeAssistantView):
    """Log frontend playback milestones without touching camera resources."""

    url = f"/api/{DOMAIN}/debug"
    name = f"api:{DOMAIN}:debug"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def post(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(reason="Expected a JSON object")
        _LOGGER.debug(
            "Tuya Recordings frontend event phase=%s dev=%s start=%s end=%s detail=%s",
            data.get("phase"),
            data.get("dev_id"),
            data.get("start"),
            data.get("end"),
            data.get("detail"),
        )
        return web.json_response({"ok": True})


class TuyaRecordingsPlaybackView(http.HomeAssistantView):
    """Serve selected SD clips through the APK-native playback stream path."""

    url = f"/api/{DOMAIN}/play/{{dev_id}}/{{start}}/{{end}}"
    name = f"api:{DOMAIN}:play"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def head(self, request: web.Request, dev_id: str, start: str, end: str) -> web.StreamResponse:
        """Allow file metadata requests without ever starting camera playback."""
        if request.query.get("transport") != "file" or request.query.get("mode", "clip") != "clip":
            raise web.HTTPMethodNotAllowed("HEAD", ["GET"])
        return await self.get(request, dev_id, start, end)

    async def get(self, request: web.Request, dev_id: str, start: str, end: str) -> web.StreamResponse:
        try:
            start_int = int(start)
            end_int = int(end)
        except ValueError as exc:
            raise web.HTTPBadRequest(reason="Invalid recording time") from exc

        client = self._client(request.query.get("entry_id"), dev_id)
        if start_int <= 0 or end_int <= start_int:
            raise web.HTTPBadRequest(reason="Invalid recording time range")
        playback_mode = request.query.get("mode", "clip")
        if playback_mode not in {"clip", "timeline"}:
            raise web.HTTPBadRequest(reason="Unsupported playback mode")
        play_time = None
        if "position" in request.query:
            try:
                play_time = int(request.query["position"])
            except (TypeError, ValueError) as exc:
                raise web.HTTPBadRequest(reason="Invalid playback position") from exc
            if playback_mode == "clip" and not start_int <= play_time < end_int:
                raise web.HTTPBadRequest(reason="Playback position is outside the recording")
        index = await self.hass.async_add_executor_job(client.cached_camera_index)
        if playback_mode == "timeline" and play_time is not None:
            resolved = _timeline_range_for_time(index, dev_id, play_time)
            if resolved is None:
                raise web.HTTPNotFound(reason="No recording is available at this time")
            start_int, end_int = resolved
            play_time = max(start_int, min(end_int - 1, play_time))
        clip_path = client.clip_path(dev_id, start_int, end_int)
        clip_cached = await self.hass.async_add_executor_job(
            _clip_ready,
            client,
            dev_id,
            start_int,
            end_int,
            clip_path,
        )
        # A locally cached clip never needs a camera session, even when an old
        # frontend has retained a native transport query parameter.
        transport = "file" if clip_cached and playback_mode == "clip" else (request.query.get("transport") or "native")
        _LOGGER.debug(
            "Tuya Recordings playback request dev=%s start=%s end=%s transport=%s cached=%s position=%s media_sync=%s paused=%s",
            dev_id,
            start_int,
            end_int,
            transport,
            clip_cached,
            play_time,
            client.media_sync_enabled,
            client.cloud_activity_paused,
        )
        if transport not in {"file", "native"}:
            raise web.HTTPBadRequest(reason="Unsupported Tuya Recordings playback transport")
        if not any(
            camera.get("devId") == dev_id
            and any(int(clip.get("start") or 0) == start_int and int(clip.get("end") or 0) == end_int for clip in camera.get("clips", []))
            for camera in index.get("cameras", [])
        ):
            raise web.HTTPNotFound(reason="Unknown recording")
        if transport == "file":
            size = await self.hass.async_add_executor_job(_file_size, clip_path)
            if not clip_cached or size <= 0:
                raise web.HTTPNotFound(reason="Tuya recording is not cached")
            protect = getattr(client, "protect_local_clip", None)
            if callable(protect):
                try:
                    await self.hass.async_add_executor_job(protect, dev_id, start_int, end_int)
                except FileNotFoundError as error:
                    raise web.HTTPNotFound(reason="Tuya recording is no longer cached") from error
            _LOGGER.debug(
                "Tuya Recordings cached video response dev=%s start=%s end=%s bytes=%s range_requested=%s",
                dev_id, start_int, end_int, size, bool(request.headers.get("Range")),
            )
            return web.FileResponse(
                clip_path,
                headers={
                    "Cache-Control": "private, max-age=3600",
                    "Content-Type": "video/mp4",
                },
            )
        _raise_native_playback_unavailable(client)
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        lock = domain_data.setdefault(_DATA_PLAYBACK_LOCK, asyncio.Lock())
        # Claim ownership before waiting. This is the same handoff discipline as
        # the timeline websocket: a newer request cancels an older producer and
        # a superseded waiter can never start a stale camera transaction.
        generation, stop_event = _claim_playback_handoff(domain_data)
        _pause_background_camera_work(self.hass, client, generation)
        try:
            await _acquire_playback_lock(self.hass, client, domain_data, lock, generation, stop_event)
        except TimeoutError as err:
            raise web.HTTPServiceUnavailable(
                reason="Previous Tuya recording playback did not close cleanly"
            ) from err
        if stop_event.is_set():
            lock.release()
            _resume_background_camera_work(self.hass, client, generation)
            raise web.HTTPConflict(reason="Playback request was replaced by a newer clip")
        try:
            return await self._stream_native_clip(
                request,
                client,
                dev_id,
                start_int,
                end_int,
                play_time,
                stop_event=stop_event,
            )
        except TuyaRecordingsAuthError as err:
            self._start_reauth(client)
            raise web.HTTPUnauthorized(
                reason="Tuya mobile app camera playback authorization expired"
            ) from err
        except Exception:
            _LOGGER.exception(
                "Tuya Recordings APK-native playback stream failed dev=%s start=%s end=%s",
                dev_id,
                start_int,
                end_int,
            )
            raise
        finally:
            stop_event.set()
            if domain_data.get(_DATA_PLAYBACK_STOP) is stop_event:
                domain_data.pop(_DATA_PLAYBACK_STOP, None)
            lock.release()
            _resume_background_camera_work(self.hass, client, generation)

    def _client(self, entry_id=None, dev_id=None) -> TuyaRecordingsClient:
        return _select_client(self.hass, entry_id, dev_id)

    def _start_reauth(self, client: TuyaRecordingsClient) -> None:
        for entry_data in self.hass.data.get(DOMAIN, {}).values():
            if not isinstance(entry_data, dict) or entry_data.get("client") is not client:
                continue
            entry = entry_data.get("entry")
            if entry is not None:
                entry.async_start_reauth(self.hass)
            return

    async def _stream_native_clip(
        self,
        request: web.Request,
        client: TuyaRecordingsClient,
        dev_id: str,
        start: int,
        end: int,
        play_time: int | None,
        *,
        stop_event: threading.Event,
    ) -> web.StreamResponse:
        chunks: queue.Queue[bytes | Exception | object] = queue.Queue(maxsize=8)
        sentinel = object()
        loop = asyncio.get_running_loop()
        available = asyncio.Event()

        def put_chunk(chunk: bytes) -> None:
            while not stop_event.is_set():
                try:
                    chunks.put(chunk, timeout=0.25)
                    loop.call_soon_threadsafe(available.set)
                    return
                except queue.Full:
                    continue
            raise CameraWorkCancelled("Browser ended Tuya recording playback")

        def put_result(item: Exception | object) -> None:
            while not stop_event.is_set():
                try:
                    chunks.put(item, timeout=0.25)
                    loop.call_soon_threadsafe(available.set)
                    return
                except queue.Full:
                    continue

        def produce() -> None:
            try:
                client.stream_clip(
                    dev_id,
                    start,
                    end,
                    put_chunk,
                    play_time=play_time,
                    cancel_event=stop_event,
                )
            except Exception as err:  # noqa: BLE001 - executor boundary transports failures
                if not stop_event.is_set():
                    put_result(err)
            finally:
                put_result(sentinel)
                loop.call_soon_threadsafe(available.set)

        async def next_chunk():
            while True:
                available.clear()
                if stop_event.is_set():
                    raise CameraWorkCancelled("Browser ended Tuya recording playback")
                try:
                    return chunks.get_nowait()
                except queue.Empty:
                    # A replaced request can stop without a final queue item.
                    # Never leave a blocking executor queue read behind.
                    try:
                        await asyncio.wait_for(available.wait(), timeout=0.25)
                    except TimeoutError:
                        continue

        producer = None
        try:
            producer = asyncio.ensure_future(self.hass.async_add_executor_job(produce))
            first = await next_chunk()
            if first is sentinel:
                raise web.HTTPServiceUnavailable(reason="Tuya recording playback produced no video")
            if isinstance(first, Exception):
                raise first

            response = web.StreamResponse(
                status=200,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Type": "application/vnd.tuya-recordings.stream",
                    "Accept-Ranges": "none",
                },
            )
            await response.prepare(request)
            await response.write(first)
            while True:
                item = await next_chunk()
                if item is sentinel:
                    break
                if isinstance(item, Exception):
                    raise item
                await response.write(item)
        except (asyncio.CancelledError, ConnectionError):
            stop_event.set()
            raise
        except Exception:
            stop_event.set()
            _LOGGER.exception("Tuya Recordings native playback response failed dev=%s start=%s end=%s", dev_id, start, end)
            raise
        finally:
            stop_event.set()
            if producer is not None:
                # Cancellation must not cancel the executor future: ownership
                # remains here until the underlying camera producer has exited.
                cancelled = False
                while True:
                    try:
                        await asyncio.shield(producer)
                        break
                    except asyncio.CancelledError:
                        if producer.cancelled():
                            raise
                        cancelled = True
                if cancelled:
                    raise asyncio.CancelledError
        await response.write_eof()
        return response


class TuyaRecordingsTimelineView(http.HomeAssistantView):
    """Expose one APK-style, bidirectional SD-card timeline session."""

    url = f"/api/{DOMAIN}/timeline/{{dev_id}}"
    name = f"api:{DOMAIN}:timeline"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, dev_id: str) -> web.WebSocketResponse:
        client = self._client(request.query.get("entry_id"), dev_id)
        _raise_native_playback_unavailable(client)
        try:
            position = int(request.query["position"])
        except (KeyError, TypeError, ValueError) as err:
            raise web.HTTPBadRequest(reason="Invalid playback position") from err
        index = await self.hass.async_add_executor_job(client.cached_camera_index)
        resolved = _timeline_range_for_time(index, dev_id, position)
        if resolved is None:
            raise web.HTTPNotFound(reason="No recording is available at this time")
        start, end = resolved
        position = max(start, min(end - 1, position))
        initial = client.timeline_request(dev_id, start, end, position)
        _LOGGER.debug(
            "Tuya Recordings timeline playback requested dev=%s start=%s end=%s position=%s",
            dev_id,
            start,
            end,
            position,
        )

        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        lock = domain_data.setdefault(_DATA_PLAYBACK_LOCK, asyncio.Lock())
        generation, stop_event = _claim_playback_handoff(domain_data)
        _pause_background_camera_work(self.hass, client, generation)
        try:
            await _acquire_playback_lock(self.hass, client, domain_data, lock, generation, stop_event)
        except TimeoutError:
            await ws.send_json({"type": "error", "message": "Previous playback did not close"})
            await ws.close()
            return ws
        except BaseException:
            await ws.close()
            raise

        # A newer browser request may have superseded this one while it was
        # waiting for the older session to release the serialized camera.
        # Do not start an already-obsolete camera transaction.
        if stop_event.is_set():
            lock.release()
            _resume_background_camera_work(self.hass, client, generation)
            await ws.close()
            return ws

        commands: queue.Queue[tuple[str, Any]] = _TimelineCommands()
        chunks: queue.Queue[bytes | Exception | object] = queue.Queue(maxsize=8)
        sentinel = object()
        domain_data[_DATA_PLAYBACK_STOP] = stop_event
        domain_data[_DATA_PLAYBACK_WS] = ws

        def put_chunk(chunk: bytes | dict[str, Any]) -> None:
            while not stop_event.is_set():
                try:
                    chunks.put(chunk, timeout=0.25)
                    return
                except queue.Full:
                    continue
            raise CameraWorkCancelled("Browser ended Tuya timeline playback")

        def put_result(item: Exception | object) -> None:
            while True:
                try:
                    chunks.put(item, timeout=0.25)
                    return
                except queue.Full:
                    if stop_event.is_set():
                        try:
                            chunks.get_nowait()
                        except queue.Empty:
                            pass

        def produce() -> None:
            try:
                client.stream_timeline(
                    dev_id,
                    initial,
                    commands,
                    put_chunk,
                    cancel_event=stop_event,
                )
            except Exception as err:  # noqa: BLE001 - executor handoff
                if not stop_event.is_set():
                    put_result(err)
            finally:
                put_result(sentinel)

        async def send_chunks() -> None:
            loop = asyncio.get_running_loop()
            try:
                while True:
                    item = await loop.run_in_executor(None, chunks.get)
                    if item is sentinel:
                        return
                    if isinstance(item, Exception):
                        _LOGGER.error(
                            "Tuya Recordings timeline playback failed dev=%s",
                            dev_id,
                            exc_info=(type(item), item, item.__traceback__),
                        )
                        await ws.send_json({"type": "error", "message": str(item)})
                        return
                    if isinstance(item, dict):
                        await ws.send_json(item)
                    else:
                        await ws.send_bytes(item)
            finally:
                # Producer completion must also wake the WebSocket receive
                # loop, otherwise the handler retains the playback lock.
                if not ws.closed:
                    await ws.close()

        producer = asyncio.ensure_future(self.hass.async_add_executor_job(produce))
        sender = self.hass.async_create_task(send_chunks())
        try:
            await ws.send_json({"type": "ready", "position": position})
            async for message in ws:
                if message.type != web.WSMsgType.TEXT:
                    if message.type in {
                        web.WSMsgType.CLOSE,
                        web.WSMsgType.CLOSING,
                        web.WSMsgType.CLOSED,
                        web.WSMsgType.ERROR,
                    }:
                        break
                    continue
                try:
                    payload = message.json()
                except ValueError:
                    await ws.send_json({"type": "command-rejected", "message": "Invalid command"})
                    continue
                if not isinstance(payload, dict):
                    await ws.send_json({"type": "command-rejected", "message": "Expected a command object"})
                    continue
                action = str(payload.get("action") or "")
                if action in {"pause", "resume"}:
                    try:
                        commands.put((action, None))
                    except queue.Full:
                        await ws.send_json({"type": "command-rejected", "action": action, "message": "Camera command queue is full"})
                    continue
                if action != "seek":
                    await ws.send_json({"type": "command-rejected", "message": "Invalid command"})
                    continue
                seek_id = payload.get("seek_id")
                if type(seek_id) is not int or not 0 < seek_id <= 2**53 - 1:
                    seek_id = None
                try:
                    wanted = int(payload["position"])
                except (KeyError, OverflowError, TypeError, ValueError):
                    await ws.send_json({"type": "command-rejected", "action": "seek", "seek_id": seek_id, "message": "Invalid position"})
                    continue
                requested = wanted
                current_index = await self.hass.async_add_executor_job(client.cached_camera_index)
                resolved = _timeline_range_for_time(current_index, dev_id, wanted)
                if resolved is None:
                    await ws.send_json({"type": "command-rejected", "action": "seek", "seek_id": seek_id, "message": "No recording at that time"})
                    continue
                start, end = resolved
                wanted = max(start, min(end - 1, wanted))
                try:
                    request_for_seek = client.timeline_request(dev_id, start, end, wanted)
                    if seek_id is not None:
                        request_for_seek = replace(request_for_seek, seek_id=seek_id)
                    commands.put(("seek", request_for_seek))
                except queue.Full:
                    await ws.send_json({"type": "command-rejected", "action": "seek", "seek_id": seek_id, "message": "Camera command queue is full"})
                    continue
                await ws.send_json({"type": "seeking", "position": wanted, "requested": requested, "seek_id": seek_id})
        finally:
            stop_event.set()
            commands.put(("stop", None))
            cleanup = asyncio.gather(producer, sender, return_exceptions=True)

            def _release_playback(_: asyncio.Future) -> None:
                if domain_data.get(_DATA_PLAYBACK_STOP) is stop_event:
                    domain_data.pop(_DATA_PLAYBACK_STOP, None)
                if domain_data.get(_DATA_PLAYBACK_WS) is ws:
                    domain_data.pop(_DATA_PLAYBACK_WS, None)
                lock.release()
                _resume_background_camera_work(self.hass, client, generation)

            cleanup.add_done_callback(_release_playback)
            await asyncio.shield(cleanup)
            if not ws.closed:
                await ws.close()
        return ws

    def _client(self, entry_id=None, dev_id=None) -> TuyaRecordingsClient:
        return _select_client(self.hass, entry_id, dev_id)

class TuyaRecordingsThumbnailView(http.HomeAssistantView):
    """Serve generated Tuya recording thumbnails from the private cache."""

    url = f"/api/{DOMAIN}/thumb/{{dev_id}}/{{start}}/{{end}}"
    name = f"api:{DOMAIN}:thumb"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def head(self, request: web.Request, dev_id: str, start: str, end: str) -> web.FileResponse:
        """Return cached image metadata without generating a thumbnail."""
        return await self.get(request, dev_id, start, end)

    async def get(self, request: web.Request, dev_id: str, start: str, end: str) -> web.FileResponse:
        try:
            start_int = int(start)
            end_int = int(end)
        except ValueError as exc:
            raise web.HTTPBadRequest(reason="Invalid recording time") from exc

        client = self._client(request.query.get("entry_id"), dev_id)
        if start_int <= 0 or end_int <= start_int:
            raise web.HTTPBadRequest(reason="Invalid recording time range")
        thumbnail_path = client.thumbnail_path(dev_id, start_int, end_int)
        size = await self.hass.async_add_executor_job(_file_size, thumbnail_path)
        if size <= 0:
            raise web.HTTPNotFound(reason="Tuya recording thumbnail is not cached yet")
        _LOGGER.debug(
            "Tuya Recordings cached thumbnail response dev=%s start=%s end=%s bytes=%s",
            dev_id, start_int, end_int, size,
        )
        return web.FileResponse(thumbnail_path, headers={"Cache-Control": "private, max-age=3600", "Content-Type": "image/jpeg"})

    def _client(self, entry_id=None, dev_id=None) -> TuyaRecordingsClient:
        return _select_client(self.hass, entry_id, dev_id)
