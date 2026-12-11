"""Storage checks and real HA issue-registry lifecycle, without camera access."""

import asyncio
import errno
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components import tuya_recordings as integration
from custom_components.tuya_recordings import storage_repairs as module
from custom_components.tuya_recordings.client import TuyaRecordingsClient
from custom_components.tuya_recordings.const import DOMAIN
from custom_components.tuya_recordings.lib.commands import CameraWorkBusy


@pytest_asyncio.fixture
async def environment(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    await ir.async_load(hass, load_empty=True)
    root = tmp_path / "cache"
    root.mkdir()
    client = SimpleNamespace(
        media_storage_path=root, media_sync_enabled=True, _closed=False,
        cloud_activity_paused=True,
    )
    monitor = module.StorageRepairMonitor(hass, "entry", client)
    try:
        yield hass, client, monitor
    finally:
        monitor.close()
        await hass.async_stop(force=True)


def issue(hass, entry="entry", key="storage_low_space"):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{entry}_{key}")


def test_probe_preserves_existing_media_and_does_not_create_directories(tmp_path):
    root = tmp_path / "new"
    assert module.inspect_storage(root, False) == "unused"
    assert module.inspect_storage(root, True) == "storage_unavailable"
    assert not root.exists()
    root.mkdir()
    (root / "videos").mkdir()
    clip = root / "videos" / "recording.mp4"
    clip.write_bytes(b"existing media")
    before = set(root.rglob("*"))
    assert module.inspect_storage(root, True) == "healthy"
    assert set(root.rglob("*")) == before
    assert clip.read_bytes() == b"existing media"


@pytest.mark.parametrize("folder", ["root", "videos", "thumbs"])
def test_probe_checks_all_existing_cache_filesystems(monkeypatch, tmp_path, folder):
    (tmp_path / "videos").mkdir()
    (tmp_path / "thumbs").mkdir()
    low = tmp_path if folder == "root" else tmp_path / folder
    monkeypatch.setattr(module.shutil, "disk_usage", lambda path: SimpleNamespace(
        free=0 if path == low else module.MIN_FREE_BYTES * 2))
    assert module.inspect_storage(tmp_path, True) == "storage_low_space"


@pytest.mark.parametrize(("number", "expected"), [
    (errno.EACCES, "storage_unwritable"), (errno.EPERM, "storage_unwritable"),
    (errno.EROFS, "storage_unwritable"), (errno.ENOSPC, "storage_low_space"),
    (errno.EDQUOT, "storage_low_space"), (errno.EIO, "storage_unavailable"),
])
def test_probe_classifies_actual_write_errors(monkeypatch, tmp_path, number, expected):
    monkeypatch.setattr(module.shutil, "disk_usage",
                        lambda path: SimpleNamespace(free=module.MIN_FREE_BYTES * 2))
    monkeypatch.setattr(module.tempfile, "TemporaryFile", Mock(side_effect=OSError(number, "fixture")))
    assert module.inspect_storage(tmp_path, True) == expected


def test_probe_rejects_files_and_escaped_child_directories(tmp_path):
    root = tmp_path / "file"
    root.write_bytes(b"not a directory")
    assert module.inspect_storage(root, True) == "storage_unavailable"
    root = tmp_path / "root"
    root.mkdir()
    (root / "videos").symlink_to(tmp_path, target_is_directory=True)
    assert module.inspect_storage(root, True) == "storage_unavailable"


@pytest.mark.asyncio
async def test_low_space_warning_and_automatic_recovery(environment, monkeypatch):
    hass, client, monitor = environment
    free = [0]
    monkeypatch.setattr(module.shutil, "disk_usage", lambda path: SimpleNamespace(free=free[0]))
    await monitor.async_refresh()
    warning = issue(hass)
    assert warning.severity == ir.IssueSeverity.WARNING
    assert warning.translation_key == "storage_low_space"
    assert warning.translation_placeholders == {"storage_path": str(client.media_storage_path)}
    assert not warning.is_fixable and not warning.is_persistent
    create = Mock(wraps=module.ir.async_create_issue)
    monkeypatch.setattr(module.ir, "async_create_issue", create)
    await monitor.async_refresh()
    create.assert_not_called()
    free[0] = module.MIN_FREE_BYTES
    await monitor.async_refresh()
    assert issue(hass) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["storage_unavailable", "storage_unwritable"])
async def test_unavailable_and_unwritable_recover(environment, monkeypatch, state):
    hass, client, monitor = environment
    if state == "storage_unavailable":
        client.media_storage_path.rmdir()
    else:
        original = module.tempfile.TemporaryFile
        monkeypatch.setattr(module.tempfile, "TemporaryFile", Mock(side_effect=PermissionError(errno.EACCES, "fixture")))
    await monitor.async_refresh()
    assert issue(hass, key=state)
    if state == "storage_unavailable":
        client.media_storage_path.mkdir()
    else:
        monkeypatch.setattr(module.tempfile, "TemporaryFile", original)
    await monitor.async_refresh()
    assert issue(hass, key=state) is None


@pytest.mark.asyncio
async def test_entry_isolation_and_path_changes(environment, monkeypatch, tmp_path):
    hass, client, monitor = environment
    monkeypatch.setattr(module, "inspect_storage", lambda *args: "storage_low_space")
    other = module.StorageRepairMonitor(hass, "other", client)
    try:
        await monitor.async_refresh()
        await other.async_refresh()
        client.media_storage_path = tmp_path / "different"
        await monitor.async_refresh()
        assert issue(hass).translation_placeholders["storage_path"] == str(client.media_storage_path)
        monitor.close()
        assert issue(hass) is None
        assert issue(hass, "other")
    finally:
        other.close()


@pytest.mark.asyncio
async def test_executor_io_and_loop_only_registry_updates(environment, monkeypatch):
    hass, client, monitor = environment
    loop_thread = threading.get_ident()
    real_create = module.ir.async_create_issue

    def probe(*args):
        assert threading.get_ident() != loop_thread
        return "storage_unwritable"

    def create(*args, **kwargs):
        assert threading.get_ident() == loop_thread
        return real_create(*args, **kwargs)

    monkeypatch.setattr(module, "inspect_storage", probe)
    monkeypatch.setattr(module.ir, "async_create_issue", create)
    await monitor.async_refresh()
    assert issue(hass, key="storage_unwritable")


@pytest.mark.asyncio
async def test_periodic_checks_work_while_paused_and_unlimited(environment, monkeypatch):
    hass, client, monitor = environment
    client.media_sync_enabled = False
    client.media_retention_hours = 0
    callbacks = []
    cancelled = []
    monkeypatch.setattr(module, "async_track_time_interval",
                        lambda hass, callback, interval: callbacks.append((callback, interval.total_seconds())) or
                        (lambda: cancelled.append("periodic")))
    monkeypatch.setattr(module, "async_call_later",
                        lambda hass, delay, callback: callbacks.append((callback, delay)) or
                        (lambda: cancelled.append("startup")))
    monkeypatch.setattr(module, "inspect_storage", lambda *args: "storage_low_space")
    monitor.start()
    assert [value for _, value in callbacks] == [900, 30]
    await callbacks[1][0](None)
    assert issue(hass)
    monkeypatch.setattr(module, "inspect_storage", lambda *args: "healthy")
    await callbacks[0][0](None)
    assert issue(hass) is None
    monitor.close()
    monitor.close()
    assert cancelled == ["periodic", "startup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["path", "close", "client_close"])
async def test_closed_or_changed_path_discards_inflight_results(environment, monkeypatch, tmp_path, change):
    hass, client, monitor = environment
    entered, resume = asyncio.Event(), asyncio.Event()

    async def executor(*args):
        entered.set()
        await resume.wait()
        return "storage_low_space"

    monkeypatch.setattr(hass, "async_add_executor_job", executor)
    task = asyncio.create_task(monitor.async_refresh())
    await entered.wait()
    if change == "path":
        client.media_storage_path = tmp_path / "new"
    elif change == "close":
        monitor.close()
    else:
        client._closed = True
    resume.set()
    await task
    assert issue(hass) is None
    monitor.close()
    await monitor.async_refresh()
    assert issue(hass) is None


@pytest.mark.asyncio
async def test_probe_failure_keeps_existing_warning_and_does_not_break_sync(environment, monkeypatch):
    hass, client, monitor = environment
    monkeypatch.setattr(module, "inspect_storage", lambda *args: "storage_low_space")
    await monitor.async_refresh()
    monkeypatch.setattr(module, "inspect_storage", Mock(side_effect=RuntimeError("unexpected probe error")))
    await module.async_refresh_storage_repairs({module.STORAGE_REPAIRS: monitor})
    assert issue(hass)


@pytest.mark.asyncio
async def test_slow_probe_is_bounded_and_not_repeated(environment, monkeypatch):
    hass, client, monitor = environment
    resume = asyncio.Event()
    calls = []
    monkeypatch.setattr(module, "STORAGE_CHECK_TIMEOUT", 0.01)

    async def executor(*args):
        calls.append(args)
        await resume.wait()
        return "healthy"

    monkeypatch.setattr(hass, "async_add_executor_job", executor)
    await monitor.async_refresh()
    assert issue(hass, key="storage_unavailable")
    await monitor.async_refresh()
    assert len(calls) == 1
    resume.set()
    await monitor._probe
    await monitor.async_refresh()
    assert len(calls) == 2
    assert issue(hass, key="storage_unavailable") is None


@pytest.mark.asyncio
async def test_unused_cache_does_not_warn_and_previously_seen_storage_loss_does(environment):
    hass, client, monitor = environment
    client.media_sync_enabled = False
    client.media_storage_path.rmdir()
    await monitor.async_refresh()
    assert not any(issue(hass, key=key) for key in module.STORAGE_ISSUES)
    client.media_storage_path.mkdir()
    await monitor.async_refresh()
    client.media_storage_path.rmdir()
    await monitor.async_refresh()
    assert issue(hass, key="storage_unavailable")


@pytest.mark.asyncio
async def test_missing_known_video_folder_warns_without_recreating_it(environment):
    hass, client, monitor = environment
    client.media_sync_enabled = False
    root = client.media_storage_path
    client._local_state = SimpleNamespace(root=root, known={"existing-recording"})
    await monitor.async_refresh()
    assert issue(hass, key="storage_unavailable")
    assert not (root / "videos").exists()
    (root / "videos").mkdir()
    await monitor.async_refresh()
    assert issue(hass, key="storage_unavailable") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
async def test_sync_refreshes_repairs_without_breaking_queue(environment, monkeypatch, busy):
    hass, original, monitor = environment
    client = TuyaRecordingsClient({"media_sync_enabled": True}, media_storage_path=original.media_storage_path)
    monitor.client = client
    client.sync_recordings = Mock(side_effect=CameraWorkBusy("camera busy") if busy else None,
                                  return_value={"downloaded": 0})
    runtime = {
        "client": client, "entry": SimpleNamespace(entry_id="entry"),
        integration.DATA_MEDIA_SYNC_PENDING: True, module.STORAGE_REPAIRS: monitor,
    }
    hass.data[DOMAIN] = {"entry": runtime}
    monkeypatch.setattr(module, "inspect_storage", lambda *args: "storage_low_space")
    monkeypatch.setattr(integration, "_async_schedule_sync_followup", Mock())
    await integration._async_run_camera_work(hass, "entry", "scheduled")
    assert issue(hass)
    assert runtime[integration.DATA_MEDIA_SYNC_RUNNING] is False
    assert client.sync_recordings.call_count == 1


def test_repairs_have_matching_english_translations():
    root = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    strings = json.loads((root / "strings.json").read_text())["issues"]
    english = json.loads((root / "translations/en.json").read_text())["issues"]
    assert strings == english
    assert set(strings) == set(module.STORAGE_ISSUES)
    assert all("{storage_path}" in entry["description"] for entry in strings.values())
