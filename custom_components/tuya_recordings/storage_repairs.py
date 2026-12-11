"""Local cache health checks and entry-scoped Home Assistant Repairs."""

import asyncio
import errno
import logging
from pathlib import Path
import shutil
import stat
import tempfile

from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .const import CATALOG_SYNC_STARTUP_DELAY, DOMAIN, MEDIA_SYNC_INTERVAL
from .lib.storage_budget import MIN_FREE_BYTES

STORAGE_REPAIRS = "storage_repairs"
STORAGE_ISSUES = ("storage_low_space", "storage_unavailable", "storage_unwritable")
STORAGE_CHECK_TIMEOUT = 5.0
_LOGGER = logging.getLogger(__name__)


def inspect_storage(root: Path, required: bool, expect_videos: bool = False) -> str:
    """Probe only local storage; never create missing cache directories."""
    try:
        try:
            root_stat = root.stat()
        except FileNotFoundError:
            return "storage_unavailable" if required else "unused"
        if not stat.S_ISDIR(root_stat.st_mode):
            return "storage_unavailable"
        directories = [root]
        for name in ("videos", "thumbs"):
            directory = root / name
            try:
                info = directory.stat()
            except FileNotFoundError:
                if name == "videos" and expect_videos:
                    return "storage_unavailable"
                continue
            if not stat.S_ISDIR(info.st_mode) or directory.resolve().parent != root.resolve():
                return "storage_unavailable"
            directories.append(directory)
        for directory in directories:
            if shutil.disk_usage(directory).free < MIN_FREE_BYTES:
                return "storage_low_space"
            # A real short write catches read-only mounts and permissions that
            # os.access alone cannot reliably check. TemporaryFile cleans up.
            with tempfile.TemporaryFile(dir=directory, prefix=".tuya_storage_check_") as probe:
                probe.write(b"\0")
                probe.flush()
        return "healthy"
    except OSError as error:
        if error.errno in {errno.ENOSPC, errno.EDQUOT}:
            return "storage_low_space"
        if error.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
            return "storage_unwritable"
        return "storage_unavailable"


class StorageRepairMonitor:
    """Check in an executor, then update Repairs only on the HA event loop."""

    def __init__(self, hass, entry_id, client):
        self.hass = hass
        self.entry_id = entry_id
        self.client = client
        self._closed = False
        self._lock = asyncio.Lock()
        self._seen_path = None
        self._last_result = None
        self._unsubscribers = []
        self._probe = None

    def start(self):
        self._unsubscribers = [
            async_track_time_interval(self.hass, self.async_refresh, MEDIA_SYNC_INTERVAL),
            async_call_later(self.hass, CATALOG_SYNC_STARTUP_DELAY, self.async_refresh),
        ]

    async def async_refresh(self, _now=None):
        async with self._lock:
            if self._closed or self.client._closed:
                return
            root = self.client.media_storage_path
            enabled = self.client.media_sync_enabled
            local_state = getattr(self.client, "_local_state", None)
            expect_videos = bool(local_state is not None and local_state.root == root and local_state.known)
            required = enabled or self._seen_path == root or expect_videos
            if self._probe is not None and not self._probe.done():
                return
            try:
                self._probe = asyncio.ensure_future(
                    self.hass.async_add_executor_job(inspect_storage, root, required, expect_videos)
                )
                self._probe.add_done_callback(_consume_probe_error)
                done, _ = await asyncio.wait({self._probe}, timeout=STORAGE_CHECK_TIMEOUT)
                state = self._probe.result() if done else "storage_unavailable"
            except Exception:
                _LOGGER.exception("Could not check Tuya Recordings cache storage for %s", self.entry_id)
                return
            if (self._closed or self.client._closed or root != self.client.media_storage_path
                    or enabled != self.client.media_sync_enabled):
                return
            if state != "unused":
                self._seen_path = root
            result = (root, state)
            if result == self._last_result:
                return
            self._last_result = result
            for key in STORAGE_ISSUES:
                issue_id = f"{self.entry_id}_{key}"
                if key == state:
                    ir.async_create_issue(
                        self.hass, DOMAIN, issue_id,
                        is_fixable=False, is_persistent=False,
                        severity=ir.IssueSeverity.WARNING,
                        translation_key=key,
                        translation_placeholders={"storage_path": str(root)},
                    )
                else:
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def close(self):
        if self._closed:
            return
        self._closed = True
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        for key in STORAGE_ISSUES:
            ir.async_delete_issue(self.hass, DOMAIN, f"{self.entry_id}_{key}")


def _consume_probe_error(future):
    # Timed-out filesystem work may finish after unload. Retrieve any error
    # without changing Repairs from a stale result or starting another probe.
    if not future.cancelled():
        future.exception()


async def async_refresh_storage_repairs(entry_data):
    """Refresh storage health after local maintenance, Sync, or option changes."""
    if monitor := entry_data.get(STORAGE_REPAIRS):
        await monitor.async_refresh()
