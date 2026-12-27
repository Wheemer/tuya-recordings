"""Offline scoping, shared source discovery and owned inventory regressions."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import State
from homeassistant.components.media_source.error import Unresolvable

from custom_components import tuya_recordings as integration
from custom_components.tuya_recordings import alerts
from custom_components.tuya_recordings.client import TuyaRecordingsClient
from custom_components.tuya_recordings.const import DOMAIN
from custom_components.tuya_recordings.lib.commands import (
    CameraCommandQueue, CameraWorkCancelled, camera_work_scope,
)
from custom_components.tuya_recordings.lib.native_gateway import (
    NativeAppGatewayClient, NativeGatewayError,
)
from custom_components.tuya_recordings.media_source import (
    TuyaRecordingsMediaSource, build_identifier,
)


def test_media_browse_scopes_before_readiness_and_root_stops_early(tmp_path):
    checked = []
    clips = [{"start": i + 1, "end": i + 2, "date": "2026-06-25"}
             for i in range(1000)]
    clips[-1]["date"] = "2026-06-26"
    camera = {"devId": "camera", "name": "Camera", "clips": clips}
    client = SimpleNamespace(
        cached_camera_index=lambda: {"cameras": [camera]},
        clip_path=lambda *args: tmp_path / "clip.mp4",
        thumbnail_path=lambda *args: tmp_path / "missing.jpg",
        clip_ready=lambda dev_id, start, end: checked.append(start) or start != 500,
        media_view_recordings_order="Ascending", cloud_activity_paused=True,
    )

    async def execute(fn, *args):
        return fn(*args)

    hass = SimpleNamespace(data={DOMAIN: {"entry": {"client": client}}},
                           async_add_executor_job=execute)
    source = TuyaRecordingsMediaSource(hass)
    source._use_12h_time = lambda: True

    async def browse(**query):
        return await source.async_browse_media(SimpleNamespace(
            identifier=build_identifier(query) if query else ""))

    async def scenario():
        assert len((await browse()).children) == 1
        assert checked == [1]
        checked.clear()
        day = await browse(dev_id="camera", date="2026-06-26")
        assert len(day.children) == 1 and checked == [1000]
        checked.clear()
        assert (await browse(dev_id="camera", start="700", end="701")).can_play
        assert checked == [700]
        checked.clear()
        for query in ({"start": "500", "end": "501"},
                      {"start": "2000", "end": "2001"},
                      {"date": "2026-06-26", "start": "700", "end": "701"}):
            with pytest.raises(Unresolvable, match="not cached"):
                await browse(dev_id="camera", **query)
        assert checked == [500]
        checked.clear()
        assert not (await browse(dev_id="camera", date="missing")).children
        assert checked == []

    asyncio.run(scenario())


def test_notification_index_is_shared_filtered_rebinding_and_unloaded(monkeypatch):
    states, entities, devices, listeners = {}, {}, {}, {}
    removals, unloads, discoveries = [], [], []
    registry = SimpleNamespace(async_get=entities.get, entities=entities)
    monkeypatch.setattr(alerts.er, "async_get", lambda _: registry)
    monkeypatch.setattr(alerts.er, "async_entries_for_device",
                        lambda _, dev: [e for e in entities.values() if e.device_id == dev])
    monkeypatch.setattr(alerts.dr, "async_get", lambda _: SimpleNamespace(async_get=devices.get))
    original = alerts.tuya_camera_event_entities

    def scan(hass):
        discoveries.append(True)
        return original(hass)

    monkeypatch.setattr(alerts, "tuya_camera_event_entities", scan)

    def listen(kind, fn):
        assert kind not in listeners
        listeners[kind] = fn
        return lambda: removals.append(kind)

    hass = SimpleNamespace(data={}, states=SimpleNamespace(
        get=states.get, async_all=lambda _: list(states.values())),
        bus=SimpleNamespace(async_listen=listen))

    def source(entity_id, dev_id="camera", platform="tuya", device_id="device"):
        states[entity_id] = State(entity_id, "unknown", {"event_types": ["ipc_human"]})
        entities[entity_id] = SimpleNamespace(entity_id=entity_id, platform=platform,
            unique_id="stable_doorbell_message", device_id=device_id)
        devices[device_id] = SimpleNamespace(identifiers={("tuya", dev_id)})

    source("event.original")
    added = [[], [], []]
    rebound = [Mock(), Mock()]
    for index in range(3):
        entry = SimpleNamespace(data={"device_inventory": {"camera": "Camera", "late": "Late"}
                                     if index < 2 else {"other": "Other"}},
                                async_on_unload=unloads.append)

        def add(entity_id, name, dev_id, index=index):
            added[index].append((entity_id, dev_id))
            return [SimpleNamespace(async_rebind_notification_source=rebound[index])] if index < 2 else []

        alerts.watch_camera_notification_sources(hass, entry, add)

    assert len(discoveries) == 1 and len(listeners) == 3
    assert added == [[("event.original", "camera")], [("event.original", "camera")], []]
    source("event.unrelated", platform="other", device_id="unrelated")
    source("event.derived_doorbell_message", platform=DOMAIN, device_id="derived")
    for entity_id in ("event.unrelated", "event.derived_doorbell_message", "event.original"):
        listeners["state_changed"](SimpleNamespace(data={"entity_id": entity_id}))
    assert len(discoveries) == 1 and [len(a) for a in added] == [1, 1, 0]
    source("event.late", "late", device_id="late-device")
    listeners["state_changed"](SimpleNamespace(data={"entity_id": "event.late"}))
    assert [len(a) for a in added] == [2, 2, 0]
    states["event.renamed"] = State("event.renamed", "unknown", {"event_types": ["ipc_human"]})
    entities["event.renamed"] = entities.pop("event.original")
    entities["event.renamed"].entity_id = "event.renamed"
    states.pop("event.original")
    listeners["entity_registry_updated"](SimpleNamespace(data={
        "entity_id": "event.renamed", "changes": {"entity_id": "event.original"}}))
    for rebind in rebound:
        rebind.assert_called_once_with("event.renamed")
    # A device-registry identifier arriving after its entity must also discover.
    source("event.rebound", "pending", device_id="pending-device")
    listeners["state_changed"](SimpleNamespace(data={"entity_id": "event.rebound"}))
    devices["pending-device"].identifiers = {("tuya", "other")}
    listeners["device_registry_updated"](SimpleNamespace(data={"device_id": "pending-device"}))
    assert added[2] == [("event.rebound", "other")]
    assert len(discoveries) == 1
    unloads[0]()
    assert not removals
    unloads[1]()
    unloads[2]()
    unloads[2]()
    assert set(removals) == set(listeners) and len(removals) == 3
    assert "_notification_source_discovery" not in hass.data[DOMAIN]


SAVED = {key: key for key in ("sid", "ecode", "uid", "partner_identity",
                             "mobile_mqtts_url", "device_fingerprint")}


@pytest.mark.parametrize("fail", [False, True])
def test_inventory_cancellation_keeps_slot_until_active_request_finishes(monkeypatch, fail):
    gateway = NativeAppGatewayClient()
    queue = CameraCommandQueue(wait_timeout=3)
    entered, release, finished, played = (threading.Event() for _ in range(4))
    calls, errors = [], []

    def call(*args):
        calls.append(args[0])
        entered.set()
        assert release.wait(3)
        if fail:
            raise NativeGatewayError("request failed")
        return [{"gid": 1}]

    monkeypatch.setattr(NativeAppGatewayClient, "call", lambda self, *args: call(*args))

    def inventory():
        try:
            with queue.slot() as queued_cancel, camera_work_scope(queued_cancel):
                gateway.device_connection_inventory_data(SAVED, cancel_event=queued_cancel)
        except CameraWorkCancelled:
            errors.append("cancelled")
        finally:
            finished.set()

    def playback():
        with queue.slot(playback=True):
            assert finished.wait(1)
            played.set()

    worker = threading.Thread(target=inventory)
    player = threading.Thread(target=playback)
    worker.start()
    try:
        assert entered.wait(2)
        player.start()
        # Wait for the real queue interrupt, not a sleep-based timing guess.
        with queue._condition:
            assert queue._condition.wait_for(lambda: bool(queue._waiting), 2)
            assert queue._owner_cancel.is_set()
        assert not finished.is_set() and not played.is_set()
    finally:
        release.set()
        worker.join(4)
        if player.ident:
            player.join(4)
    assert not worker.is_alive() and not player.is_alive()
    assert played.is_set() and errors == ["cancelled"]
    assert calls == ["tuya.m.location.list"]


@pytest.mark.parametrize("method,args", [
    ("device_connection_inventory_data", (SAVED,)),
    ("_product_wake_capabilities", ({"product"}, None)),
    ("_enrich_camera_wake_from_home", (1, [], None, {})),
    ("_resolve_product_schemas", ([({"devId": "camera"}, {"productId": "product"})], None)),
])
@pytest.mark.parametrize("when", ["before", "after", "error"])
def test_inventory_optional_enrichment_honors_cancellation(monkeypatch, method, args, when):
    gateway = NativeAppGatewayClient()
    cancel = threading.Event()
    if when == "before":
        cancel.set()

    def request(*args):
        cancel.set()
        if when == "error":
            raise NativeGatewayError("optional request failed")
        return []

    call = Mock(side_effect=request)
    monkeypatch.setattr(NativeAppGatewayClient, "call", call)
    with pytest.raises(CameraWorkCancelled):
        getattr(gateway, method)(*args, cancel_event=cancel)
    assert call.call_count == (0 if when == "before" else 1)


@pytest.mark.parametrize("cancel_service", [False, True])
def test_inventory_unload_joins_executor_and_prevents_late_entry_updates(monkeypatch, cancel_service):
    frontend = AsyncMock()
    monkeypatch.setattr(integration, "async_register_frontend", frontend)
    client = TuyaRecordingsClient({})
    entered, release = threading.Event(), threading.Event()
    entry = SimpleNamespace(entry_id="entry", data={"native_app_session": SAVED}, options={})
    data = {"client": client, "entry": entry}
    updates = Mock()

    def inventory(_):
        entered.set()
        assert release.wait(3)
        return {"device_inventory": {"camera": "Camera"}}

    async def execute(fn, *args):
        return await asyncio.to_thread(fn, *args)

    hass = SimpleNamespace(data={DOMAIN: {"entry": data, "other": {"client": TuyaRecordingsClient({})}}},
        config_entries=SimpleNamespace(async_update_entry=updates,
            async_unload_platforms=AsyncMock(return_value=True)),
        async_add_executor_job=execute)
    monkeypatch.setattr(client, "refresh_inventory", inventory)

    async def scenario():
        service = asyncio.create_task(integration._async_refresh_inventory(hass, data))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            owned = data[integration.DATA_INVENTORY_REFRESH_TASK]
            cancel = data[integration.DATA_INVENTORY_REFRESH_CANCEL]
            if cancel_service:
                service.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await service
                assert not owned.done() and cancel.is_set()
            unloading = asyncio.create_task(integration.async_unload_entry(hass, entry))
            while not data.get(integration.DATA_UNLOADING):
                await asyncio.sleep(0)
            assert cancel.is_set() and not unloading.done()
            assert "entry" in hass.data[DOMAIN] and not owned.done()
            release.set()
            assert await asyncio.wait_for(unloading, 3)
            if not cancel_service:
                with pytest.raises(CameraWorkCancelled):
                    await service
            assert owned.done() and "entry" not in hass.data[DOMAIN]
            updates.assert_not_called()
            frontend.assert_awaited_once_with(hass, enabled=True)
        finally:
            release.set()
            await asyncio.gather(service, return_exceptions=True)

    asyncio.run(scenario())


def test_unload_timeout_retains_inventory_ownership_and_blocks_new_work(monkeypatch):
    client = TuyaRecordingsClient({})
    entered, release = threading.Event(), threading.Event()
    entry = SimpleNamespace(entry_id="entry", data={}, options={})
    data = {"client": client, "entry": entry}

    def inventory(_):
        entered.set()
        assert release.wait(3)
        return {}

    async def execute(fn, *args):
        return await asyncio.to_thread(fn, *args)

    async def timeout(tasks, timeout):
        assert timeout == 10
        return set(), set(tasks)

    hass = SimpleNamespace(data={DOMAIN: {"entry": data}},
        config_entries=SimpleNamespace(async_update_entry=Mock(),
            async_unload_platforms=AsyncMock(return_value=True)),
        async_add_executor_job=execute)
    monkeypatch.setattr(client, "refresh_inventory", inventory)
    monkeypatch.setattr(integration.asyncio, "wait", timeout)

    async def scenario():
        service = asyncio.create_task(integration._async_refresh_inventory(hass, data))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            owned = data[integration.DATA_INVENTORY_REFRESH_TASK]
            assert not await integration.async_unload_entry(hass, entry)
            assert hass.data[DOMAIN]["entry"] is data
            assert data[integration.DATA_INVENTORY_REFRESH_TASK] is owned and not owned.done()
            with pytest.raises(CameraWorkCancelled, match="unloading"):
                await integration._async_refresh_inventory(hass, data)
        finally:
            release.set()
            with pytest.raises(CameraWorkCancelled):
                await service
        hass.config_entries.async_update_entry.assert_not_called()

    asyncio.run(scenario())


def test_manual_service_expected_inventory_cancellation_has_no_followup(monkeypatch, caplog):
    entry = SimpleNamespace(entry_id="entry", data={"native_app_session": SAVED}, options={})
    client = TuyaRecordingsClient({})
    monkeypatch.setattr(client, "refresh_inventory", Mock(side_effect=CameraWorkCancelled("playback interrupt")))
    dispatch, catalog = Mock(), AsyncMock()
    monkeypatch.setattr(integration, "async_dispatcher_send", dispatch)
    monkeypatch.setattr(integration, "_async_request_catalog_refresh", catalog)

    async def execute(fn, *args):
        return await asyncio.to_thread(fn, *args)

    services = SimpleNamespace(has_service=Mock(return_value=False), async_register=Mock())
    hass = SimpleNamespace(services=services,
        data={DOMAIN: {"entry": {"entry": entry, "client": client}}},
        config_entries=SimpleNamespace(async_update_entry=Mock()), async_add_executor_job=execute)
    integration._async_register_services(hass)
    handler = next(args[2] for args, _ in services.async_register.call_args_list
                   if args[:2] == (DOMAIN, "refresh_recordings"))
    asyncio.run(handler(SimpleNamespace(data={"entry_id": "entry"})))
    hass.config_entries.async_update_entry.assert_not_called()
    dispatch.assert_not_called()
    catalog.assert_not_awaited()
    assert not [record for record in caplog.records if record.levelname == "ERROR"]
