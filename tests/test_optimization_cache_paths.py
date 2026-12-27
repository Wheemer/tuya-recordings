import json
import sqlite3
from pathlib import Path
from unittest.mock import Mock

from custom_components.tuya_recordings import client as module
from custom_components.tuya_recordings.http import build_panel_data, _add_notification_markers
from custom_components.tuya_recordings.lib.local_media import LocalMediaState, local_clip_key


def test_readiness_reuses_unchanged_faststart_file_and_invalidates_replacement(tmp_path, monkeypatch):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"ftypmoov" + bytes(2 * 1024 * 1024))
    opened = Path.open
    reads = []

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, size=-1):
            value = self.stream.read(size)
            reads.append(len(value))
            return value

    def wrapped(value, mode="r", *args, **kwargs):
        stream = opened(value, mode, *args, **kwargs)
        return Reader(stream) if value == path and mode == "rb" else stream

    monkeypatch.setattr(Path, "open", wrapped)
    assert all(module._mp4_ready(path) for _ in range(100))
    assert reads == [4096]
    replacement = tmp_path / "replacement.mp4"
    replacement.write_bytes(b"ftyp" + bytes(2 * 1024 * 1024 + 4))
    replacement.replace(path)
    assert not module._mp4_ready(path)
    path.unlink()
    assert not module._mp4_ready(path)


def test_local_history_migrates_without_losing_deletion_intent(tmp_path):
    legacy = tmp_path / "history.json"
    legacy.write_text(json.dumps({"version": 1, "known": [["cam", 10, 20]],
                                  "deleted": [["cam", 30, 40]]}))
    state = LocalMediaState(tmp_path, legacy)
    assert state.is_deleted(local_clip_key("cam", 30, 40))
    assert state.state_path.exists()
    assert legacy.exists()
    restarted = LocalMediaState(tmp_path, legacy)
    assert restarted.is_deleted(local_clip_key("cam", 30, 40))


def test_interrupted_history_migration_rolls_back_and_retries_legacy(tmp_path, monkeypatch):
    legacy = tmp_path / "history.json"
    contents = json.dumps({"version": 1, "known": [["cam", 10, 20]],
                           "deleted": [["cam", 30, 40]]})
    legacy.write_text(contents)
    connect = sqlite3.connect

    class Interrupted(sqlite3.Connection):
        def executemany(self, sql, rows):
            for row in rows:
                self.execute(sql, row)
                raise sqlite3.OperationalError("Interrupted migration")

    with monkeypatch.context() as context:
        context.setattr(sqlite3, "connect", lambda *args, **kwargs: connect(*args, factory=Interrupted, **kwargs))
        state = LocalMediaState(tmp_path, legacy)
        try:
            state._load()
        except RuntimeError as error:
            assert "deletion history" in str(error)
        else:
            raise AssertionError("Interrupted migration must fail closed")
    assert legacy.read_text() == contents
    restarted = LocalMediaState(tmp_path, legacy)
    assert restarted.is_deleted(local_clip_key("cam", 30, 40))
    assert local_clip_key("cam", 10, 20) in restarted.known


def test_remember_uses_incremental_durable_rows(tmp_path, monkeypatch):
    state = LocalMediaState(tmp_path, tmp_path / "history.json")
    state._load()
    save = Mock(side_effect=AssertionError("No whole-history save per clip"))
    monkeypatch.setattr(state, "_save", save)
    monkeypatch.setattr(Path, "is_file", lambda _: True)
    keys = [local_clip_key("cam", 100 + i * 2, 101 + i * 2) for i in range(100)]
    for key in keys:
        state.remember(key)
    restarted = LocalMediaState(tmp_path, state.state_path)
    restarted._load()
    assert restarted.known == set(keys)
    save.assert_not_called()


def test_external_bulk_deletion_is_committed_once(tmp_path, monkeypatch):
    state = LocalMediaState(tmp_path, tmp_path / "history.json")
    (tmp_path / "videos").mkdir()
    keys = [local_clip_key("cam", 100 + i * 2, 101 + i * 2) for i in range(5)]
    for key in keys:
        state.path(key).write_bytes(b"fixture")
        state.remember(key)
    for key in keys:
        state.path(key).unlink()
    save = Mock(wraps=state._save)
    monkeypatch.setattr(state, "_save", save)
    assert all(state.is_deleted(key) for key in keys)
    assert save.call_count == 1
    restarted = LocalMediaState(tmp_path, state.state_path)
    assert all(restarted.is_deleted(key) for key in keys)


def test_maintenance_validates_folders_once_not_per_known_clip(tmp_path, monkeypatch):
    state = LocalMediaState(tmp_path, tmp_path / "history.json")
    (tmp_path / "videos").mkdir()
    for i in range(100):
        key = local_clip_key("cam", 100 + i * 2, 101 + i * 2)
        state.path(key).write_bytes(b"fixture")
        state.remember(key)
    original = Path.resolve
    calls = []

    def resolve(path, *args, **kwargs):
        calls.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert state.maintain(None, None, {}, Mock())["deleted_videos"] == 0
    assert len(calls) <= 8


def test_busy_snapshot_does_not_persist_or_renew_catalog(tmp_path, monkeypatch):
    client = module.TuyaRecordingsClient({}, cache_path=tmp_path / "catalog.json", recordings_backend=object())
    client._camera_index_cache = {"cameras": []}
    expires = client._camera_index_cache_until
    write = Mock(side_effect=AssertionError("A busy read must not write"))
    monkeypatch.setattr(module, "write_catalog", write)
    for _ in range(10):
        assert client._busy_cache()["stale"]
    assert client._camera_index_cache_until == expires
    write.assert_not_called()


def test_scoped_panel_checks_only_selected_day_and_preserves_dates(tmp_path):
    client = module.TuyaRecordingsClient({"media_sync_enabled": True},
                                       media_storage_path=tmp_path, recordings_backend=object())
    calls = []
    client.clip_ready = lambda dev, start, end: calls.append((dev, start)) or False
    client.local_recording_status = lambda *args, **kwargs: "pending"
    index = {"cameras": [{"devId": dev, "clips": [
        {"start": start, "end": start + 1, "date": day}
        for start, day in [(10, "2026-12-01"), (20, "2026-12-02")]]} for dev in ("a", "b")]}
    data = build_panel_data(client, index, selected_camera="a", selected_date="2026-12-02")
    assert data["scoped"]
    assert [clip["start"] for clip in data["cameras"][0]["clips"]] == [20]
    assert data["cameras"][1]["clips"] == []
    assert data["cameras"][1]["dates"] == ["2026-12-02", "2026-12-01"]
    assert set(calls) <= {("a", 20)}


def test_marker_join_preserves_overlaps_boundaries_and_deduplication():
    camera = {"dev_id": "cam", "ai_detections": [], "recording_ranges": [
        {"start": 10, "end": 20}, {"start": 15, "end": 30}, {"start": 40, "end": 50}]}
    _add_notification_markers(camera, lambda *_: [9, 10, 19, 20, 29, 30, 40, 49, 50, 20], 0, 60)
    assert [row["start"] for row in camera["ai_detections"]] == [10, 19, 20, 29, 40, 49]
