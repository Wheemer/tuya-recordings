from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from custom_components.tuya_recordings.client import TuyaRecordingsClient


class DayCatalogBackend:
    name = "apk-native"
    apk_native = True
    clip_playback_available = True

    def __init__(self, clips):
        self.clips = clips
        self.queries = []

    def recordings_for_day(self, dev_id, config, auth, day):
        self.queries.append((dev_id, day))
        return list(self.clips)


def client_for_day(tmp_path, backend):
    client = TuyaRecordingsClient(
        {
            "cloud_activity_paused": False,
            "media_sync_enabled": False,
            "thumbnail_sync_enabled": False,
        },
        cache_path=tmp_path / "catalog.json",
        recordings_backend=backend,
    )
    client.set_camera_inventory({"camera": "Front"})
    client.load_cache()
    return client


def test_on_demand_day_replaces_stale_day_and_persists_catalog(tmp_path):
    backend = DayCatalogBackend(
        [{"start": 1790011833, "end": 1790011899, "date": "2026-09-21"}]
    )
    client = client_for_day(tmp_path, backend)
    client._camera_index_cache = {
        "source": "old",
        "cameras": [{
            "devId": "camera",
            "name": "Front",
            "online": True,
            "clips": [{"start": 1789963078, "end": 1789963115, "date": "2026-09-20"}],
        }],
    }

    index = client.browse_recordings("camera", date(2026, 9, 21))

    assert backend.queries == [("camera", date(2026, 9, 21))]
    camera = index["cameras"][0]
    assert "2026-09-21" in camera["catalogDays"]
    assert [clip["date"] for clip in camera["clips"]] == [
        "2026-09-21",
        "2026-09-20",
    ]
    persisted = json.loads((tmp_path / "catalog.json").read_text(encoding="utf-8"))
    assert persisted["index"]["cameras"][0]["clips"] == camera["clips"]

    reloaded = client_for_day(tmp_path, DayCatalogBackend([]))
    reloaded.load_cache()
    assert reloaded.cached_camera_index()["cameras"][0]["clips"] == camera["clips"]


def test_on_demand_offline_inventory_hint_does_not_block_catalog(tmp_path):
    import time

    day = date(2026, 9, 21)
    backend = DayCatalogBackend([])
    client = client_for_day(tmp_path, backend)
    client._camera_index_cache = {"cameras": [{"devId": "camera", "online": False, "clips": []}]}
    client._browse_devices_until = time.monotonic() + 300

    client.browse_recordings("camera", day)
    client.browse_recordings("camera", day)

    assert backend.queries == [("camera", day)]


def test_on_demand_day_replaces_old_rows_for_same_day(tmp_path):
    replacement = {
        "start": 1790011901,
        "end": 1790011938,
        "date": "2026-09-21",
    }
    backend = DayCatalogBackend([replacement])
    client = client_for_day(tmp_path, backend)
    client._camera_index_cache = {
        "source": "old",
        "cameras": [{
            "devId": "camera",
            "name": "Front",
            "online": True,
            "clips": [
                {"start": 1790010000, "end": 1790010010, "date": "2026-09-21"},
                {"start": 1789963078, "end": 1789963115, "date": "2026-09-20"},
            ],
        }],
    }

    index = client.browse_recordings("camera", date(2026, 9, 21))

    assert index["cameras"][0]["clips"] == [
        replacement,
        {"start": 1789963078, "end": 1789963115, "date": "2026-09-20"},
    ]


def test_on_demand_day_throttles_repeated_camera_queries(tmp_path):
    backend = DayCatalogBackend(
        [{"start": 1790011833, "end": 1790011899, "date": "2026-09-21"}]
    )
    client = client_for_day(tmp_path, backend)

    first = client.browse_recordings("camera", date(2026, 9, 21))
    second = client.browse_recordings("camera", date(2026, 9, 21))

    assert len(backend.queries) == 1
    assert second["cameras"][0]["clips"] == first["cameras"][0]["clips"]


def test_on_demand_refresh_due_tracks_the_camera_day_cooldown(tmp_path):
    backend = DayCatalogBackend(
        [{"start": 1790011833, "end": 1790011899, "date": "2026-09-21"}]
    )
    client = client_for_day(tmp_path, backend)

    assert client.browse_refresh_due("camera", date(2026, 9, 21)) is True
    client.browse_recordings("camera", date(2026, 9, 21))
    assert client.browse_refresh_due("camera", date(2026, 9, 21)) is False


def test_successful_empty_day_removes_remote_only_recordings(tmp_path):
    backend = DayCatalogBackend([])
    client = client_for_day(tmp_path, backend)
    known = {"start": 1790011833, "end": 1790011899, "date": "2026-09-21"}
    client._camera_index_cache = {
        "source": "old",
        "cameras": [{
            "devId": "camera",
            "name": "Front",
            "online": True,
            "clips": [known],
        }],
    }

    index = client.browse_recordings("camera", date(2026, 9, 21))

    assert index["cameras"][0]["clips"] == []


def test_successful_empty_day_preserves_ready_local_backup(tmp_path, monkeypatch):
    client = client_for_day(tmp_path, DayCatalogBackend([]))
    known = {"start": 1790011833, "end": 1790011899, "date": "2026-09-21"}
    monkeypatch.setattr(client, "clip_ready", lambda *args: True)
    reconciled = client._reconcile_catalog("camera", [], [known], ["2026-09-21"])
    assert reconciled == [{**known, "on_camera": False}]
    assert client._reconcile_catalog("camera", [known], reconciled, ["2026-09-21"]) == [known]


def test_failed_day_does_not_erase_known_recordings(tmp_path):
    import pytest

    class FailingBackend(DayCatalogBackend):
        def recordings_for_day(self, *args):
            raise RuntimeError("transport unavailable")

    client = client_for_day(tmp_path, FailingBackend([]))
    known = {"start": 1790011833, "end": 1790011899, "date": "2026-09-21"}
    client._camera_index_cache = {"cameras": [{
        "devId": "camera", "online": True, "clips": [known],
    }]}
    with pytest.raises(RuntimeError, match="transport unavailable"):
        client.browse_recordings("camera", date(2026, 9, 21))
    assert client._camera_index_cache["cameras"][0]["clips"] == [known]


def test_saved_completed_day_does_not_schedule_camera_query_after_restart(tmp_path):
    backend = DayCatalogBackend([])
    client = client_for_day(tmp_path, backend)
    now = datetime.now(timezone.utc)
    day = (now - timedelta(days=30)).date()
    partial_day = day + timedelta(days=1)
    client._store_cache({"cameras": [{"devId": "camera", "clips": [],
        "catalogDays": {
            day.isoformat(): (now - timedelta(days=20)).isoformat(),
            partial_day.isoformat(): datetime.combine(partial_day, datetime.min.time(), tzinfo=timezone.utc).isoformat(),
        }}]}, timedelta(minutes=5))
    reopened = client_for_day(tmp_path, backend)
    reopened.cached_camera_index()
    assert not reopened.browse_refresh_due("camera", day)
    assert reopened.browse_refresh_due("camera", day - timedelta(days=1))
    assert reopened.browse_refresh_due("camera", partial_day)
    assert backend.queries == []


@pytest.mark.parametrize("known_day_backlog", [False, True])
def test_background_backfill_uses_month_bitmaps_across_restart(tmp_path, monkeypatch, known_day_backlog):
    from homeassistant.util import dt as dt_util

    today = dt_util.now().date()
    this_month = today.replace(day=1)
    empty_month = (this_month - timedelta(days=1)).replace(day=1)
    old_month = (empty_month - timedelta(days=1)).replace(day=1)
    old_day = old_month + timedelta(days=4)
    known_day = empty_month + timedelta(days=10)
    calls = []

    class MonthBackend(DayCatalogBackend):
        def recording_days_for_month(self, dev_id, month, *, cancel_event):
            assert not cancel_event.is_set()
            calls.append(("month", month))
            if month == old_month:
                return [old_day]
            return [known_day] if known_day_backlog and month == empty_month else []

        def recordings_for_day(self, dev_id, config, auth, day):
            calls.append(("day", day))
            if day not in (old_day, known_day):
                return []
            from custom_components.tuya_recordings.http import _panel_day_bounds
            start, _ = _panel_day_bounds(day)
            return [{"start": start + 10, "end": start + 40, "date": day.isoformat()}]

    backend = MonthBackend([])

    def configured():
        client = client_for_day(tmp_path, backend)
        client.cached_camera_index()
        monkeypatch.setattr(client, "_camera_devices", lambda: [{"id": "camera", "name": "Front", "online": True}])
        return client

    client = configured()
    if known_day_backlog:
        client._store_cache({"cameras": [{"devId": "camera", "online": True, "clips": [],
            "recordingMonths": {empty_month.strftime("%Y-%m"): [known_day.isoformat()]}}]}, timedelta(days=1))
    for _ in range(3):
        before = len(calls)
        client.refresh_background_catalog(1)
        assert len(calls) == before + 1
    assert calls == [("day", today), ("month", this_month),
                     ("day", known_day) if known_day_backlog else ("month", empty_month)]
    client = configured()
    if known_day_backlog:
        client.refresh_background_catalog(1)
        assert calls[-1] == ("month", empty_month)
    client.refresh_background_catalog(1)
    index = client.refresh_background_catalog(1)
    assert calls[-2:] == [("month", old_month), ("day", old_day)]
    assert old_day.isoformat() in {clip["date"] for clip in index["cameras"][0]["clips"]}
    assert index["cameras"][0]["recordingMonths"][empty_month.strftime("%Y-%m")] == (
        [known_day.isoformat()] if known_day_backlog else []
    )


def test_background_pass_fills_missing_older_range_before_rechecking_cached_day(tmp_path, monkeypatch):
    from homeassistant.util import dt as dt_util

    from custom_components.tuya_recordings.http import _panel_day_bounds

    today = dt_util.now().date()
    newer = today - timedelta(days=1)
    older = today - timedelta(days=40)
    start, _ = _panel_day_bounds(older)
    recording = {"start": start + 10, "end": start + 40, "date": older.isoformat()}

    class Backend(DayCatalogBackend):
        def recording_days_for_month(self, *args, **kwargs):
            pytest.fail("This pass should give the historical slot to a missing day")

        def recordings_for_day(self, dev_id, config, auth, day):
            self.queries.append(day)
            return [recording] if day == older else []

    backend = Backend([])
    client = client_for_day(tmp_path, backend)
    monkeypatch.setattr(client, "_camera_devices", lambda: [{"id": "camera", "online": True}])
    cached_start, _ = _panel_day_bounds(newer)
    checked = datetime.fromtimestamp(cached_start + 60, timezone.utc).isoformat()
    client._store_cache({"cameras": [{
        "devId": "camera",
        "online": True,
        "clips": [{"start": cached_start + 10, "end": cached_start + 40, "date": newer.isoformat()}],
        "catalogDays": {newer.isoformat(): checked},
        "recordingMonths": {newer.strftime("%Y-%m"): [newer.isoformat()],
                            older.strftime("%Y-%m"): [older.isoformat()]},
        "recordingMonthScans": {today.strftime("%Y-%m"): dt_util.now().isoformat()},
    }]}, timedelta(days=1))

    index = client.refresh_background_catalog(2)
    assert backend.queries == [today, older]
    camera = index["cameras"][0]
    assert {clip["date"] for clip in camera["clips"]} == {newer.isoformat(), older.isoformat()}
    assert older.isoformat() in camera["catalogDays"]
    assert camera["catalogDays"][newer.isoformat()] == checked


def test_month_bitmap_is_cached_without_querying_daily_clips(tmp_path):
    from custom_components.tuya_recordings.lib.commands import ON_DEMAND_OFFER_RETRIES

    class MonthBackend(DayCatalogBackend):
        def recording_days_for_month(self, dev_id, month, *, cancel_event=None):
            self.queries.append((dev_id, month))
            assert not cancel_event.is_set()
            assert ON_DEMAND_OFFER_RETRIES.get()
            return [date(2025, 1, 2), date(2025, 1, 28)]

    backend = MonthBackend([])
    client = client_for_day(tmp_path, backend)
    client._camera_index_cache = {"cameras": [{"devId": "camera", "clips": []}]}
    month = date(2025, 1, 1)
    client.browse_recording_month("camera", month)
    index = client.browse_recording_month("camera", month)
    assert not ON_DEMAND_OFFER_RETRIES.get()
    assert backend.queries == [("camera", month)]
    assert index["cameras"][0]["recordingMonths"]["2025-01"] == ["2025-01-02", "2025-01-28"]


def test_failed_month_keeps_old_calendar_and_only_applies_short_cooldown(tmp_path, monkeypatch):
    from custom_components.tuya_recordings import client as client_module

    class MonthBackend(DayCatalogBackend):
        def recording_days_for_month(self, dev_id, month, *, cancel_event=None):
            self.queries.append((dev_id, month))
            if len(self.queries) == 1:
                raise RuntimeError("transport unavailable")
            return [date(2025, 1, 12)]

    clock = [100.0]
    monkeypatch.setattr(client_module.time, "monotonic", lambda: clock[0])
    backend = MonthBackend([])
    client = client_for_day(tmp_path, backend)
    camera = {"devId": "camera", "clips": [], "recordingMonths": {"2025-01": ["2025-01-02"]}}
    client._camera_index_cache = {"cameras": [camera]}
    month = date(2025, 1, 1)
    with pytest.raises(RuntimeError, match="transport unavailable"):
        client.browse_recording_month("camera", month)
    assert camera["recordingMonths"]["2025-01"] == ["2025-01-02"]
    assert not client.browse_month_refresh_due("camera", month)
    clock[0] += 31
    assert client.browse_month_refresh_due("camera", month)
    client.browse_recording_month("camera", month)
    assert camera["recordingMonths"]["2025-01"] == ["2025-01-12"]
    assert not client.browse_month_refresh_due("camera", month)


@pytest.mark.parametrize("first_query", ["day", "month"])
def test_failed_catalog_query_cools_down_all_dates_for_only_that_camera(
    tmp_path, monkeypatch, first_query,
):
    from custom_components.tuya_recordings import client as client_module

    clock = [100.0]
    monkeypatch.setattr(client_module.time, "monotonic", lambda: clock[0])

    class Backend(DayCatalogBackend):
        def recordings_for_day(self, dev_id, config, auth, day):
            self.queries.append((dev_id, day))
            if len(self.queries) == 1:
                clock[0] += 25  # The cooldown starts when the connection fails.
                raise RuntimeError("private backend details")
            return []

        def recording_days_for_month(self, dev_id, month, *, cancel_event=None):
            return self.recordings_for_day(dev_id, {}, {}, month)

    backend = Backend([])
    client = client_for_day(tmp_path, backend)
    client.set_camera_inventory({"camera": "Front", "other": "Back"})
    day, month = date(2026, 9, 21), date(2026, 9, 1)
    client.browse_recordings()
    with pytest.raises(RuntimeError, match="private backend details"):
        if first_query == "day":
            client.browse_recordings("camera", day)
        else:
            client.browse_recording_month("camera", month)
    other_day, other_month = date(2026, 9, 22), date(2026, 8, 1)
    clock[0] += 6
    assert client.browse_refresh_failed("camera") is True
    assert client.browse_refresh_failed("other") is False
    assert not client.browse_refresh_due("camera", other_day)
    assert not client.browse_month_refresh_due("camera", other_month)
    client.browse_recordings("camera", other_day)
    client.browse_recording_month("camera", other_month)
    assert len(backend.queries) == 1
    assert client.browse_refresh_due("other", other_day)
    client.browse_recordings("other", other_day)
    assert backend.queries[-1] == ("other", other_day)
    clock[0] += 25
    assert client.browse_refresh_due("camera", other_day)
    client.browse_recordings("camera", other_day)
    assert client.browse_refresh_failed("camera") is False
