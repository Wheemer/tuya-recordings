"""Focused offline regressions from the independent storage safety review."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.tuya_recordings import client as module
from custom_components.tuya_recordings import http
from custom_components.tuya_recordings.lib.local_media import LocalMediaState, local_clip_key
from custom_components.tuya_recordings.lib import storage_budget as budget_module
from custom_components.tuya_recordings.lib.commands import CameraWorkBusy, _WORK_CANCEL
from custom_components.tuya_recordings.lib.ffmpeg import _check_cancelled


@pytest.mark.parametrize("operation", ["maintain", "is_deleted"])
@pytest.mark.parametrize("failure", ["open", "partial", "stat"])
def test_incomplete_storage_scan_does_not_persist_deletions(tmp_path, monkeypatch, operation, failure):
    state = LocalMediaState(tmp_path, tmp_path / "history.json")
    videos = tmp_path / "videos"
    videos.mkdir()
    keys = [local_clip_key("cam", 10, 20), local_clip_key("cam", 30, 40)]
    for key in keys:
        state.path(key).write_bytes(b"fixture")
        state.remember(key)
    if operation == "is_deleted":
        state.path(keys[0]).unlink()
    original = os.scandir

    class BrokenScan:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def __iter__(self):
            with original(videos) as entries:
                entry = next(entries)
                if failure == "partial":
                    yield entry
                    raise PermissionError("Interrupted enumeration")
                yield type("BadEntry", (), {
                    "name": entry.name, "path": entry.path,
                    "is_symlink": lambda self: False,
                    "stat": lambda self, **kwargs: (_ for _ in ()).throw(OSError("Transient stat failure")),
                })()

    def scan(path):
        if Path(path) != videos:
            return original(path)
        if failure == "open":
            raise PermissionError("Cannot list directory")
        return BrokenScan()

    with monkeypatch.context() as context:
        context.setattr(os, "scandir", scan)
        with pytest.raises(OSError):
            if operation == "maintain":
                state.maintain(None, None, {}, Mock())
            else:
                state.is_deleted(keys[0])
    assert state.known == set(keys) and not state.deleted
    restarted = LocalMediaState(tmp_path, state.state_path)
    restarted._load()
    assert restarted.known == set(keys) and not restarted.deleted


def test_retargeted_root_rebinds_history_and_manual_deletion(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    for root in (first, second):
        (root / "videos").mkdir(parents=True)
        (root / "videos" / "cam_10_20.mp4").write_bytes(b"fixture")
    link = tmp_path / "storage"
    link.symlink_to(first, target_is_directory=True)
    client = module.TuyaRecordingsClient({}, media_storage_path=link, recordings_backend=object())
    key = local_clip_key("cam", 10, 20)
    before = client._local_policy()
    before.remember(key)
    link.unlink()
    link.symlink_to(second, target_is_directory=True)
    after = client._local_policy()
    assert after is not before and after.root == second.resolve()
    assert before.state_path != after.state_path
    client.delete_local_recording("cam", 10, 20)
    assert (first / "videos" / "cam_10_20.mp4").exists()
    assert not (second / "videos" / "cam_10_20.mp4").exists()
    assert after.is_deleted(key)
    assert not before.is_deleted(key)


@pytest.mark.parametrize("failure", ["open", "read", "fstat", "identity"])
def test_readiness_retries_transient_failure_without_stat_change(tmp_path, monkeypatch, failure):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"ftypmoov" + bytes(2048))
    signature = module._mp4_stat_key(path.stat())
    original_open, original_fstat = Path.open, os.fstat
    attempts = []
    failed = False

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, *args):
            nonlocal failed
            if failure == "read" and not failed:
                failed = True
                raise OSError("Transient read failure")
            return self.stream.read(*args)

    def opened(value, mode="r", *args, **kwargs):
        nonlocal failed
        if value == path and mode == "rb":
            attempts.append(True)
            if failure == "open" and not failed:
                failed = True
                raise OSError("Transient open failure")
            return Reader(original_open(value, mode, *args, **kwargs))
        return original_open(value, mode, *args, **kwargs)

    def fstat(fd):
        nonlocal failed
        info = original_fstat(fd)
        if failure in {"fstat", "identity"} and not failed:
            failed = True
            if failure == "fstat":
                raise OSError("Transient fstat failure")
            fields = list(info)
            fields[1] += 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(os, "fstat", fstat)
    assert not module._mp4_ready(path)
    assert module._mp4_stat_key(path.stat()) == signature
    assert module._mp4_ready(path)
    assert module._mp4_ready(path)
    assert len(attempts) == 2


@pytest.mark.parametrize("initial_snapshot", [False, True])
def test_scoped_panel_never_enumerates_library_or_fabricates_global_totals(tmp_path, monkeypatch, initial_snapshot):
    client = module.TuyaRecordingsClient({"media_sync_enabled": True},
        media_storage_path=tmp_path, recordings_backend=object())
    client.diagnostics = lambda: {}
    index = {"cameras": [{"devId": dev, "clips": [
        {"start": start, "end": start + 1, "date": day}
        for start, day in [(10, "2026-12-01"), (20, "2026-12-02")]]} for dev in ("a", "b")]}
    for camera in index["cameras"]:
        for clip in camera["clips"]:
            for path, data in ((client.clip_path(camera["devId"], clip["start"], clip["end"]),
                                b"ftypmoov" + bytes(2048)),
                               (client.thumbnail_path(camera["devId"], clip["start"], clip["end"]), b"jpg")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
    (tmp_path / "videos" / "orphan_100_200.mp4").write_bytes(b"orphan")
    if initial_snapshot:
        full = http.build_panel_data(client, index)
        assert full["stats"]["video_files"] == 5
        assert full["stats"]["storage_stats"]["status"] == "current"
    original_stat = Path.stat
    probed = []

    def stat(path, *args, **kwargs):
        if path.parent in (tmp_path / "videos", tmp_path / "thumbs"):
            probed.append(path.name)
        return original_stat(path, *args, **kwargs)

    def forbidden(*args):
        raise AssertionError("Scoped request must not enumerate media directories")

    monkeypatch.setattr(os, "scandir", forbidden)
    monkeypatch.setattr(Path, "stat", stat)
    data = http.build_panel_data(client, index, selected_camera="a", selected_date="2026-12-02")
    stats = data["stats"]
    assert data["scoped"] and stats["indexed_clips"] == 1
    assert set(probed) == {"a_20_21.mp4", "a_20_21.jpg"}
    assert stats["storage_stats"]["scope"] == "library"
    if initial_snapshot:
        assert stats["storage_stats"]["status"] == "snapshot"
        assert stats["storage_stats"]["captured_at"] == full["stats"]["storage_stats"]["captured_at"]
        assert stats["video_files"] == 5 and stats["total_bytes"] == full["stats"]["total_bytes"]
    else:
        assert stats["storage_stats"]["status"] == "unavailable"
        assert all(stats[key] is None for key in http._STORAGE_STAT_FIELDS)


def test_download_finalizer_inherits_storage_cancellation_and_cleans_partials(tmp_path, monkeypatch):
    free, clock = [budget_module.MIN_FREE_BYTES + 8192], [0]
    monkeypatch.setattr(budget_module.shutil, "disk_usage", lambda _: SimpleNamespace(free=free[0]))
    monkeypatch.setattr(budget_module.time, "monotonic", lambda: clock[0])
    calls = []

    def receive(dev, config, session, start, end, output, **kwargs):
        output.write_bytes(b"partial input")
        calls.append("receive")

    def finalize(source, output, *, require_audio, ffmpeg_binary):
        assert not require_audio and _WORK_CANCEL.get() is not None
        assert not _WORK_CANCEL.get().is_set()
        calls.append("finalize")
        assert source.exists() and not output.exists()
        free[0], clock[0] = 0, 2
        # The actual media helper reads the combined cancellation from context.
        _check_cancelled()
        raise AssertionError("Storage exhaustion must interrupt finalization")

    backend = SimpleNamespace(apk_native=True, clip_playback_available=True, receive_clip=receive)
    client = module.TuyaRecordingsClient({}, recordings_backend=backend, media_storage_path=tmp_path)
    monkeypatch.setattr(client, "_clip_playback_metadata", lambda *args: {})
    monkeypatch.setattr(module, "_finalize_mp4_for_browser", finalize)
    thumbnail = Mock(side_effect=AssertionError("No thumbnail after cancelled publication"))
    monkeypatch.setattr(client, "ensure_thumbnail", thumbnail)
    output = tmp_path / "videos" / "cam_100_110.mp4"
    with pytest.raises(CameraWorkBusy, match="storage"):
        client.download_clip("cam", 100, 110, output)
    assert calls == ["receive", "finalize"]
    assert not output.exists() and not output.with_suffix(".tmp.mp4").exists()
    assert _WORK_CANCEL.get() is None
    thumbnail.assert_not_called()


@pytest.mark.parametrize("failed_unlink", [False, True])
def test_scoped_ui_uses_maintenance_global_snapshot_after_retention(tmp_path, monkeypatch, failed_unlink):
    now = 2_000_000_000
    monkeypatch.setattr(module.time, "time", lambda: now)
    client = module.TuyaRecordingsClient({"media_sync_enabled": True},
        media_storage_path=tmp_path, recordings_backend=object())
    client.diagnostics = lambda: {}
    recent = now - 100
    index = {"cameras": [{"devId": "a", "clips": [
        {"start": recent, "end": recent + 1, "date": "2026-12-02"},
        {"start": 10, "end": 20, "date": "2026-12-01"}]},
        {"devId": "b", "clips": [{"start": recent, "end": recent + 1, "date": "2026-12-02"}]}]}
    video_size = 2056
    for camera in index["cameras"]:
        for clip in camera["clips"]:
            for path, data in ((client.clip_path(camera["devId"], clip["start"], clip["end"]),
                                b"ftypmoov" + bytes(2048)),
                               (client.thumbnail_path(camera["devId"], clip["start"], clip["end"]), b"jpg")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
    (tmp_path / "videos" / "unindexed.mp4").write_bytes(b"orphan!")
    (tmp_path / "videos" / "empty.mp4").touch()
    scandir = os.scandir
    scans = []

    def scan(path):
        scans.append(Path(path))
        return scandir(path)

    def forbidden(*args):
        raise AssertionError("Cold and warm scoped UI loads must not enumerate the library")

    def scoped():
        with monkeypatch.context() as context:
            context.setattr(os, "scandir", forbidden)
            return http.build_panel_data(client, index,
                selected_camera="a", selected_date="2026-12-02")["stats"]

    cold = scoped()
    assert cold["total_bytes"] is None and cold["storage_stats"]["status"] == "unavailable"
    monkeypatch.setattr(os, "scandir", scan)
    client.maintain_local_media()
    first = scoped()
    assert first["storage_stats"]["status"] == "snapshot"
    assert first["storage_stats"]["captured_at"] == client._panel_storage_stats[1]
    assert first["video_files"] == 4 and first["thumbnail_files"] == 3
    assert first["total_bytes"] == 3 * video_size + 7 + 9
    assert scans == [tmp_path / "videos", tmp_path / "thumbs"]

    original_unlink = Path.unlink
    expired = client.clip_path("a", 10, 20)

    def unlink(path, *args, **kwargs):
        if failed_unlink and path == expired:
            raise PermissionError("Retention unlink denied")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    client.media_retention_hours = 1
    result = client.maintain_local_media()
    after = scoped()
    remaining_videos = 3 if failed_unlink else 2
    assert after["video_files"] == remaining_videos + 1
    assert after["thumbnail_files"] == 2
    assert after["total_bytes"] == remaining_videos * video_size + 7 + 6
    assert result["deleted_videos"] == (0 if failed_unlink else 1)
    assert result["deleted_thumbnails"] == 1
    assert after["storage_stats"]["status"] == "snapshot"
    assert scans == [tmp_path / "videos", tmp_path / "thumbs"] * 2
