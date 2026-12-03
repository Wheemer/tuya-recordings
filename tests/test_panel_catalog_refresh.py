from __future__ import annotations

import asyncio
import threading
import json
from datetime import date
from types import SimpleNamespace

from custom_components.tuya_recordings.http import TuyaRecordingsPanelDataView


class FakeHass:
    async def async_add_executor_job(self, target, *args):
        return await asyncio.to_thread(target, *args)

    def async_create_task(self, coroutine):
        return asyncio.create_task(coroutine)


class RefreshClient:
    def __init__(self):
        self.calls = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.due = True

    def browse_refresh_due(self, _dev_id, _day):
        return self.due

    def browse_recordings(self, _dev_id, _day):
        self.calls += 1
        self.started.set()
        self.release.wait(timeout=2)


def test_panel_catalog_refresh_is_deduplicated_and_nonblocking():
    async def run():
        client = RefreshClient()
        view = TuyaRecordingsPanelDataView(FakeHass())
        day = date(2026, 9, 22)
        index = {"cameras": [{"devId": "camera"}]}

        assert view._schedule_catalog_refresh(client, "camera", day, index) is True
        assert view._schedule_catalog_refresh(client, "camera", day, index) is True
        await asyncio.to_thread(client.started.wait, 1)
        assert client.calls == 1

        client.release.set()
        await asyncio.gather(*view._catalog_refresh_tasks.values())

    asyncio.run(run())


def test_panel_catalog_refresh_respects_camera_cooldown():
    async def run():
        client = RefreshClient()
        client.due = False
        view = TuyaRecordingsPanelDataView(FakeHass())

        assert view._schedule_catalog_refresh(
            client,
            "camera",
            date(2026, 9, 22),
            {"cameras": [{"devId": "camera"}]},
        ) is False
        assert client.calls == 0

    asyncio.run(run())


def test_cached_panel_request_serves_saved_ranges_without_camera_or_history(tmp_path, monkeypatch):
    from custom_components.tuya_recordings import http
    from test_panel_data import FakeClient, FakePlayableBackend

    async def run():
        day = date(2026, 9, 22)
        start, end = http._panel_day_bounds(day)
        hass = FakeHass()
        client = FakeClient(tmp_path)
        client.media_sync_enabled = False
        client.background_work_paused = False
        client._recordings_backend = FakePlayableBackend()
        client._backend = SimpleNamespace(person_notification_times=unexpected)
        client.cached_camera_index = lambda: {"cameras": [{"devId": "camera", "clips": [
            {"date": day.isoformat(), "start": start + 10, "end": start + 40},
        ]}]}
        client.browse_refresh_failed = lambda _: False
        view = TuyaRecordingsPanelDataView(hass)
        view._notification_loaded = True
        view._notification_markers[("account", "camera", start, end)] = (float("inf"), ())
        monkeypatch.setattr(view, "_client", lambda *_: client)
        monkeypatch.setattr(view, "_schedule_catalog_refresh", unexpected)
        monkeypatch.setattr(http, "_account_clients", lambda _: {"account": {"client": client}})
        for flags in ({"cache_only": "1", "month": "2026-09"}, {}):
            request = SimpleNamespace(query={"camera": "camera", "date": day.isoformat(), **flags})
            data = json.loads((await view.get(request)).text)
            assert data["cameras"][0]["recording_ranges"][0]["start"] == start + 10
            assert not data["catalog_refresh_pending"] and not data["notification_refresh_pending"]

    def unexpected(*_args, **_kwargs):
        raise AssertionError("A warm panel must not schedule catalog work")

    asyncio.run(run())
