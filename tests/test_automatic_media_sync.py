"""Drive real catalog/work scheduling with a virtual clock, never manual refresh."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components import tuya_recordings as integration
from custom_components.tuya_recordings import client as module
from custom_components.tuya_recordings.const import DOMAIN
from custom_components.tuya_recordings.lib.commands import CameraCommandQueue
from custom_components.tuya_recordings.lib.commands import (
    MANUAL_REFRESH_ID, ON_DEMAND_DAY_CATALOG, ON_DEMAND_OFFER_RETRIES,
)


@pytest.fixture
def automatic_sync(monkeypatch, tmp_path):
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "time", lambda: 10000 + clock[0])
    monkeypatch.setattr(module, "MEDIA_SYNC_INTER_ATTEMPT_DELAY", 0)
    monkeypatch.setattr(module, "MEDIA_SYNC_CAMERA_PASS_TIMEOUT", 25)
    commands = CameraCommandQueue()
    monkeypatch.setattr(module, "CAMERA_COMMANDS", commands)
    client = module.TuyaRecordingsClient({"media_sync_enabled": True}, media_storage_path=tmp_path)
    today = module.dt_util.now().date().isoformat()
    index = {"cameras": [{"devId": "camera", "online": True,
                         "catalogDays": {today: "cached"}, "clips": []}]}
    client._camera_index_cache = index
    client._camera_index_cache_until = datetime.now(timezone.utc) + timedelta(hours=1)
    monkeypatch.setattr(client, "refresh_recent_recordings",
                        Mock(side_effect=AssertionError("No duplicate recent-catalog scan")))
    monkeypatch.setattr(client, "ensure_thumbnail", Mock())
    queries = []

    def catalog(limit):
        queries.append(limit)
        return index

    monkeypatch.setattr(client, "refresh_background_catalog", catalog)
    timers = []
    periodic = []
    entry = SimpleNamespace(entry_id="entry")
    entry_data = {"client": client, "entry": entry}

    async def executor(function, *args):
        return function(*args)

    hass = SimpleNamespace(data={DOMAIN: {"entry": entry_data}},
                           loop=SimpleNamespace(time=lambda: clock[0]),
                           async_add_executor_job=executor,
                           async_create_task=asyncio.create_task)

    def later(_hass, delay, callback):
        timer = SimpleNamespace(due=clock[0] + delay, callback=callback, cancelled=False)
        timers.append(timer)

        def cancel():
            timer.cancelled = True
        return cancel

    monkeypatch.setattr(integration, "async_call_later", later)
    monkeypatch.setattr(integration, "async_track_time_interval",
                        lambda hass, callback, interval: periodic.append((callback, interval)) or (lambda: None))
    monkeypatch.setattr(integration, "async_dispatcher_send", lambda *args: None)
    monkeypatch.setattr(integration, "_client_recording_backend_available", lambda client: True)
    downloads = []

    def download(dev, start, end, path, **kwargs):
        assert not ON_DEMAND_DAY_CATALOG.get() and not ON_DEMAND_OFFER_RETRIES.get()
        assert MANUAL_REFRESH_ID.get() == "-"
        downloads.append((dev, start, clock[0]))
        clock[0] += 10
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"ftypmoov" + bytes(2048))

    monkeypatch.setattr(client, "download_clip", download)

    async def tick():
        active = [timer for timer in timers if not timer.cancelled]
        assert active, "Automatic work lost its continuation"
        timer = min(active, key=lambda timer: timer.due)
        timer.cancelled = True
        clock[0] = max(clock[0], timer.due)
        await timer.callback(None)
        for key in (integration.DATA_CATALOG_REFRESH_TASK, integration.DATA_CAMERA_WORK_TASK):
            if task := entry_data.get(key):
                await task

    return SimpleNamespace(client=client, clock=clock, commands=commands, index=index,
                           today=today, hass=hass, entry=entry, data=entry_data,
                           timers=timers, periodic=periodic, queries=queries,
                           downloads=downloads, tick=tick, download=download)


@pytest.mark.asyncio
async def test_automatic_passes_drain_16_clips_without_refresh(automatic_sync):
    env = automatic_sync
    env.index["cameras"][0]["clips"] = [
        {"start": start, "end": start + 5} for start in range(100, 1700, 100)
    ]
    integration._async_schedule_media_sync(env.hass, env.entry)
    for _ in range(6):
        await env.tick()
    assert [start for _, start, _ in env.downloads] == list(range(1600, 0, -100))
    assert len(env.queries) == 1
    assert all(limit == 2 for limit in env.queries)
    assert not [timer for timer in env.timers if not timer.cancelled]
    assert env.periodic[0][1].total_seconds() == 900
    assert env.client._media_sync_status.to_dict()["last_result"]["pending"] == 0


@pytest.mark.asyncio
async def test_initial_catalog_budget_continues_to_third_camera(automatic_sync, monkeypatch):
    env = automatic_sync
    env.index["cameras"] = [
        {"devId": dev, "online": True, "clips": [], "catalogDays": {}}
        for dev in ("first", "second", "third")
    ]
    queried = []

    def catalog(limit):
        pending = [camera for camera in env.index["cameras"] if not camera["catalogDays"]]
        assert limit == 2
        for camera in pending[:limit]:
            queried.append(camera["devId"])
            camera["catalogDays"][env.today] = "cached"
        return env.index

    monkeypatch.setattr(env.client, "refresh_background_catalog", catalog)
    integration._async_schedule_media_sync(env.hass, env.entry)
    await env.tick()
    assert queried == ["first", "second"]
    await env.tick()
    assert queried == ["first", "second", "third"]
    assert not [timer for timer in env.timers if not timer.cancelled]


@pytest.mark.asyncio
async def test_wake_cooldown_expires_without_manual_refresh(automatic_sync):
    env = automatic_sync
    env.index["cameras"][0]["clips"] = [{"start": 100, "end": 110}]
    assert env.commands.reserve_wake("camera")
    env.commands.mark_wake_report_missing("camera")
    integration._async_schedule_media_sync(env.hass, env.entry)
    await env.tick()
    assert env.downloads == []
    await env.tick()
    assert env.downloads == [("camera", 100, 60)]
    assert len(env.queries) == 1
    assert not env.commands.wake_report_on_cooldown("camera")


@pytest.mark.asyncio
async def test_catalog_failure_expires_without_sticky_unavailable_status(automatic_sync):
    env = automatic_sync
    camera = env.index["cameras"][0]
    camera.update(
        clips=[{"start": 100, "end": 110}],
        bridgeStatus={"status": "not_responding"},
        catalogRetryAfter=datetime.fromtimestamp(10120, timezone.utc).isoformat(),
    )
    integration._async_schedule_media_sync(env.hass, env.entry)
    await env.tick()
    assert env.downloads == []
    await env.tick()
    assert env.downloads == [("camera", 100, 120)]
    assert len(env.queries) == 1


@pytest.mark.asyncio
async def test_failed_clip_cools_while_another_camera_progresses(automatic_sync, monkeypatch):
    env = automatic_sync
    env.index["cameras"] = [
        {"devId": dev, "online": True, "catalogDays": {env.today: "cached"},
         "clips": [{"start": start, "end": start + 5}]}
        for dev, start in (("camera", 200), ("other", 100))
    ]
    attempts = []

    def download(dev, start, end, path, **kwargs):
        attempts.append((dev, env.clock[0]))
        if len(attempts) == 1:
            raise RuntimeError("remux failed")
        return env.download(dev, start, end, path, **kwargs)

    monkeypatch.setattr(env.client, "download_clip", download)
    integration._async_schedule_media_sync(env.hass, env.entry)
    await env.tick()
    assert [dev for dev, _ in attempts] == ["camera", "other"]
    await env.tick()
    assert attempts[-1] == ("camera", 930)
    assert len(attempts) == 3 and len(env.queries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["pause", "disable", "unload", "playback"])
async def test_followups_respect_lifecycle_and_playback(automatic_sync, action):
    env = automatic_sync
    env.index["cameras"][0]["clips"] = [
        {"start": start, "end": start + 5} for start in (100, 200, 300, 400)
    ]
    integration._async_schedule_media_sync(env.hass, env.entry)
    await env.tick()
    assert len(env.downloads) == 3


    if action == "pause":
        await integration.async_pause_camera_work(env.hass, env.entry.entry_id)
        assert not [timer for timer in env.timers if not timer.cancelled]
    elif action == "disable":
        env.client._media_cancel_event.set()
        env.client.update_options({"media_sync_enabled": False})
        await env.tick()
    elif action == "unload":
        env.hass.data[DOMAIN].pop("entry")
        await env.tick()
    else:
        env.data[integration.DATA_INTERACTIVE_PLAYBACK_ACTIVE] = True
        await env.tick()
        assert len(env.downloads) == 3
        env.data[integration.DATA_INTERACTIVE_PLAYBACK_ACTIVE] = False
        await env.tick()
        assert len(env.downloads) == 4
        return
    assert len(env.downloads) == 3


@pytest.mark.asyncio
async def test_followup_does_not_inherit_manual_wake_and_offer_permissions(automatic_sync):
    env = automatic_sync
    env.index["cameras"][0]["clips"] = [{"start": 100, "end": 110}]
    tokens = [(variable, variable.set(value)) for variable, value in (
        (MANUAL_REFRESH_ID, "manual"), (ON_DEMAND_DAY_CATALOG, True),
        (ON_DEMAND_OFFER_RETRIES, True),
    )]
    try:
        integration._async_schedule_sync_followup(env.hass, "entry", 30)
        await env.tick()
        assert len(env.downloads) == 1
        assert MANUAL_REFRESH_ID.get() == "manual"
        assert ON_DEMAND_DAY_CATALOG.get() and ON_DEMAND_OFFER_RETRIES.get()
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


@pytest.mark.asyncio
async def test_manual_lock_does_not_lose_initial_catalog_followup(automatic_sync, monkeypatch):
    env = automatic_sync
    env.index["cameras"][0]["catalogDays"] = {}
    locked = [True]
    env.data[integration.DATA_MANUAL_REFRESH_LOCK] = SimpleNamespace(locked=lambda: locked[0])

    def catalog(limit):
        env.queries.append(limit)
        env.index["cameras"][0]["catalogDays"][env.today] = "cached"
        return env.index

    monkeypatch.setattr(env.client, "refresh_background_catalog", catalog)
    integration._async_schedule_sync_followup(env.hass, "entry", 30, catalog=True)
    await env.tick()
    assert env.queries == []
    locked[0] = False
    await env.tick()
    assert env.queries == [2]
    assert not [timer for timer in env.timers if not timer.cancelled]
