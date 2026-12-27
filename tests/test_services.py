import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import pytest


from custom_components import tuya_recordings as integration
from custom_components.tuya_recordings import (
    _entries_for_call,
    _official_tuya_camera_device_ids,
)
from custom_components.tuya_recordings.button import TuyaRecordingsRefreshButton
from custom_components.tuya_recordings.client import (
    TuyaRecordingsClient,
    camera_inventory_from_native_devices,
)
from custom_components.tuya_recordings.const import DOMAIN
from custom_components.tuya_recordings.lib.commands import (
    ON_DEMAND_DAY_CATALOG,
    ON_DEMAND_OFFER_RETRIES,
)


@pytest.mark.parametrize("states,visible", [
    ([True], False), ([False], True), ([True, False], True), ([True, True], False), ([], False),
])
def test_panel_visibility_tracks_all_loaded_accounts(monkeypatch, states, visible):
    clients = [TuyaRecordingsClient({"cloud_activity_paused": paused}) for paused in states]
    hass = SimpleNamespace(data={DOMAIN: {
        str(index): {"client": client} for index, client in enumerate(clients)
    }})
    register = AsyncMock()
    monkeypatch.setattr(integration, "async_register_frontend", register)
    asyncio.run(integration.async_update_panel_visibility(hass))
    register.assert_awaited_once_with(hass, enabled=visible)


@pytest.mark.parametrize("before,after", [(False, True), (True, False), (False, False), (True, True)])
def test_cog_pause_updates_without_unloading_notification_entities(monkeypatch, before, after):
    client = TuyaRecordingsClient({"cloud_activity_paused": before})
    cancellation = client._cloud_pause_event
    entry = SimpleNamespace(entry_id="account", data={},
                            options={"cloud_activity_paused": after})

    async def executor(func, *args):
        return func(*args)

    hass = SimpleNamespace(
        data={DOMAIN: {"account": {"client": client, "entry": entry}}},
        async_add_executor_job=executor,
        config_entries=SimpleNamespace(async_unload_platforms=AsyncMock(),
                                       async_forward_entry_setups=AsyncMock()),
    )
    pause, resume, register = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(integration, "async_pause_camera_work", pause)
    monkeypatch.setattr(integration, "async_resume_camera_work", resume)
    monkeypatch.setattr(integration, "async_register_frontend", register)
    monkeypatch.setattr(integration, "async_refresh_storage_repairs", AsyncMock())
    monkeypatch.setattr(integration, "_async_schedule_media_sync", Mock())
    monkeypatch.setattr(integration, "async_dispatcher_send", Mock())
    asyncio.run(integration._async_update_options(hass, entry))
    assert client.cloud_activity_paused is after
    if after:
        pause.assert_awaited_once_with(hass, "account")
        assert cancellation.is_set()
    else:
        pause.assert_not_called()
    assert resume.await_count == int(before and not after)
    register.assert_awaited_once_with(hass, enabled=not after)
    hass.config_entries.async_unload_platforms.assert_not_called()
    hass.config_entries.async_forward_entry_setups.assert_not_called()


def test_cache_timer_joins_bounded_backfill_before_downloads(monkeypatch):
    client = TuyaRecordingsClient({"media_sync_enabled": True})
    entry = SimpleNamespace(entry_id="entry")
    hass = SimpleNamespace(data={DOMAIN: {"entry": {"client": client}}})
    callbacks = []
    startup = []
    calls = []
    monkeypatch.setattr(integration, "_client_recording_backend_available", lambda client: True)
    monkeypatch.setattr(integration, "async_track_time_interval",
                        lambda hass, callback, interval: callbacks.append(callback) or (lambda: None))
    monkeypatch.setattr(integration, "async_call_later",
                        lambda hass, delay, callback: startup.append((delay, callback)) or (lambda: None))

    async def catalog(hass, entry_id, reason, *, wait):
        assert wait is True
        assert not ON_DEMAND_DAY_CATALOG.get() and not ON_DEMAND_OFFER_RETRIES.get()
        calls.append("catalog")
        await asyncio.sleep(0)
        calls.append("catalog_done")

    async def transfer(*args, **kwargs):
        assert kwargs["refresh_catalog"] is False
        calls.append("transfer")

    monkeypatch.setattr(integration, "_async_request_catalog_refresh", catalog)
    monkeypatch.setattr(integration, "_async_request_camera_work", transfer)
    integration._async_schedule_media_sync(hass, entry)
    assert len(callbacks) == 1
    assert startup == [(30, callbacks[0])]
    assert integration.MEDIA_SYNC_INTERVAL.total_seconds() == 15 * 60
    asyncio.run(startup[0][1](None))
    assert calls == ["catalog", "catalog_done", "transfer"]
    calls.clear()
    asyncio.run(callbacks[0](None))
    assert calls == ["catalog", "catalog_done", "transfer"]


def test_startup_registers_cached_playback_view_once():
    registered = []
    hass = SimpleNamespace(data={}, http=SimpleNamespace(register_view=registered.append))
    integration._async_register_views(hass)
    integration._async_register_views(hass)
    urls = [view.url for view in registered]
    assert "/api/tuya_recordings/play/{dev_id}/{start}/{end}" in urls
    assert len(urls) == len(set(urls)) == 5


@pytest.mark.parametrize("media_sync", [False, True])
def test_refresh_button_updates_inventory_for_its_entry_only(monkeypatch, media_sync):
    entry = SimpleNamespace(entry_id="target", title="Target", data={"native_app_session": {}}, options={})
    client = TuyaRecordingsClient({})
    other = TuyaRecordingsClient({})
    client.media_sync_enabled = media_sync
    updates = {"device_protocol_versions": {"camera": "2.3"}}
    calls = []

    def refresh_inventory(data):
        calls.append("inventory")
        assert data["native_app_session"] == {}
        return updates

    def refresh_recent():
        assert ON_DEMAND_DAY_CATALOG.get() and ON_DEMAND_OFFER_RETRIES.get()
        calls.append("catalog")

    async def refresh_catalog(hass, entry_id, reason, *, wait):
        assert (entry_id, reason, wait) == ("target", "service", True)
        calls.append("catalog")

    async def execute(function, *args):
        return await asyncio.get_running_loop().run_in_executor(None, function, *args)

    services = SimpleNamespace(has_service=Mock(return_value=False), async_register=Mock())

    async def call_action(domain, service, data, *, blocking):
        assert (domain, service, data, blocking) == (DOMAIN, "refresh_recordings", {"entry_id": "target"}, True)
        handler = next(args[2] for args, _ in services.async_register.call_args_list if args[:2] == (domain, service))
        await handler(SimpleNamespace(data=data))

    services.async_call = call_action
    hass = SimpleNamespace(
        services=services,
        data={DOMAIN: {"target": {"entry": entry, "client": client}, "other": {"client": other}}},
        config_entries=SimpleNamespace(async_update_entry=Mock()),
        async_add_executor_job=execute,
    )
    monkeypatch.setattr(client, "refresh_inventory", refresh_inventory)
    monkeypatch.setattr(client, "refresh_recent_recordings", refresh_recent)
    monkeypatch.setattr(integration, "_async_request_catalog_refresh", refresh_catalog)
    monkeypatch.setattr(integration, "async_dispatcher_send", Mock())
    integration._async_register_services(hass)

    asyncio.run(TuyaRecordingsRefreshButton(hass, entry).async_press())

    assert calls == ["inventory", "catalog"]
    hass.config_entries.async_update_entry.assert_called_once_with(entry, data={**entry.data, **updates})


def test_only_manual_catalog_service_enables_offer_resends(monkeypatch):
    client = TuyaRecordingsClient({})
    observed = []

    def refresh(limit):
        observed.append((ON_DEMAND_DAY_CATALOG.get(), ON_DEMAND_OFFER_RETRIES.get()))
        return {}

    async def execute(function, *args):
        return await asyncio.get_running_loop().run_in_executor(None, function, *args)

    monkeypatch.setattr(client, "refresh_background_catalog", refresh)
    monkeypatch.setattr(integration, "async_dispatcher_send", Mock())
    hass = SimpleNamespace(
        data={DOMAIN: {"entry": {"client": client}}},
        async_add_executor_job=execute,
    )
    for reason in ("catalog_cycle", "service", "catalog_cycle"):
        asyncio.run(integration._async_run_catalog_refresh(hass, "entry", reason))
    assert observed == [(False, False), (True, True), (False, False)]


def test_scheduled_catalog_drops_inherited_manual_context(monkeypatch):
    from custom_components.tuya_recordings.lib.commands import MANUAL_REFRESH_ID, manual_catalog_refresh
    client = TuyaRecordingsClient({})
    observed = []
    def refresh(limit):
        observed.append((MANUAL_REFRESH_ID.get(), ON_DEMAND_DAY_CATALOG.get(), ON_DEMAND_OFFER_RETRIES.get()))
        return {}
    async def execute(function, *args):
        return await asyncio.get_running_loop().run_in_executor(None, function, *args)
    monkeypatch.setattr(client, "refresh_background_catalog", refresh)
    monkeypatch.setattr(integration, "async_dispatcher_send", Mock())
    hass = SimpleNamespace(data={DOMAIN: {"entry": {"client": client}}}, async_add_executor_job=execute)
    async def scenario():
        token = MANUAL_REFRESH_ID.set("old-manual")
        try:
            with manual_catalog_refresh():
                await integration._async_run_catalog_refresh(hass, "entry", "catalog_cycle")
                assert MANUAL_REFRESH_ID.get() == "old-manual"
                assert ON_DEMAND_DAY_CATALOG.get() and ON_DEMAND_OFFER_RETRIES.get()
        finally:
            MANUAL_REFRESH_ID.reset(token)
    asyncio.run(scenario())
    assert observed == [("-", False, False)]


@pytest.mark.parametrize("queued", [False, True])
def test_manual_interrupts_catalog_and_joins_before_its_own_query(monkeypatch, tmp_path, queued):
    import threading
    from custom_components.tuya_recordings.lib.commands import camera_work_scope

    client = TuyaRecordingsClient({}, cache_path=tmp_path / "index.json")
    client.set_camera_inventory({"camera": "Camera"})
    client.lookback_days = 1
    started = threading.Event()
    calls = []
    monkeypatch.setattr(integration, "_client_recording_backend_available", lambda _: True)
    monkeypatch.setattr(integration, "async_dispatcher_send", Mock())
    def query(dev_id, day):
        if ON_DEMAND_DAY_CATALOG.get():
            calls.append("manual")
            return []
        with camera_work_scope() as cancellation:
            calls.append("automatic")
            started.set()
            for _ in range(200):
                if cancellation.is_set():
                    calls.append("cleanup")
                    raise RuntimeError("cancelled native request closed")
                threading.Event().wait(0.01)
        pytest.fail("Manual request did not interrupt the active catalog")
    monkeypatch.setattr(client, "_recordings_for_day", query)
    async def scenario():
        executor_entered = asyncio.Event()
        release_executor = asyncio.Event()
        invocations = 0
        async def execute(function, *args):
            nonlocal invocations
            invocations += 1
            if queued and invocations == 1:
                executor_entered.set()
                await release_executor.wait()
            return await asyncio.to_thread(function, *args)
        data = {"client": client}
        hass = SimpleNamespace(data={DOMAIN: {"entry": data}},
                               async_add_executor_job=execute, async_create_task=asyncio.create_task)
        await integration._async_request_catalog_refresh(hass, "entry", "catalog_cycle")
        if queued:
            await asyncio.wait_for(executor_entered.wait(), 2)
        else:
            assert await asyncio.to_thread(started.wait, 2)
        manual = asyncio.create_task(integration._async_request_catalog_refresh(hass, "entry", "service", wait=True))
        await asyncio.sleep(0)
        release_executor.set()
        await asyncio.wait_for(manual, 3)
        assert calls == (["manual"] if queued else ["automatic", "cleanup", "manual"])
        assert not client.background_work_paused
        assert not client._camera_index_cache["cameras"][0].get("catalogRetryAfter")
    asyncio.run(scenario())


def test_manual_catalog_waits_for_scheduled_pass_then_runs_with_its_own_scope(monkeypatch):
    import threading

    client = TuyaRecordingsClient({})
    observed = []
    release = threading.Event()
    data = {"client": client}
    monkeypatch.setattr(integration, "_client_recording_backend_available", lambda _: True)
    monkeypatch.setattr(integration, "async_dispatcher_send", Mock())

    async def scenario():
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def refresh(limit):
            observed.append((ON_DEMAND_DAY_CATALOG.get(), ON_DEMAND_OFFER_RETRIES.get()))
            if len(observed) == 1:
                loop.call_soon_threadsafe(started.set)
                assert release.wait(3)
            return {}

        async def execute(function, *args):
            return await asyncio.get_running_loop().run_in_executor(None, function, *args)

        monkeypatch.setattr(client, "refresh_background_catalog", refresh)
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": data}}, async_add_executor_job=execute,
            async_create_task=asyncio.create_task,
        )
        await integration._async_request_catalog_refresh(hass, "entry", "catalog_cycle")
        scheduled = data[integration.DATA_CATALOG_REFRESH_TASK]
        manual = None
        try:
            await asyncio.wait_for(started.wait(), 2)
            manual = asyncio.create_task(
                integration._async_request_catalog_refresh(hass, "entry", "service", wait=True)
            )
            await asyncio.sleep(0)
            assert not manual.done() and not scheduled.cancelled()
            assert observed == [(False, False)]
        finally:
            release.set()
            await asyncio.wait_for(scheduled, 3)
            if manual is not None:
                await asyncio.wait_for(manual, 3)
        assert integration.DATA_CATALOG_REFRESH_TASK not in data
        await integration._async_request_catalog_refresh(hass, "entry", "catalog_cycle", wait=True)

    asyncio.run(scenario())
    assert observed == [(False, False), (True, True), (False, False)]


def test_manual_catalog_bypasses_scheduler_backoff_with_short_repeat_cooldown(tmp_path, monkeypatch, caplog):
    import logging
    from datetime import datetime, timedelta, timezone
    from custom_components.tuya_recordings.lib.commands import MANUAL_REFRESH_ID, manual_catalog_refresh

    client = TuyaRecordingsClient(
        {"device_inventory": {"camera": "Camera"}},
        cache_path=tmp_path / "catalog.json",
    )
    now = datetime.now(timezone.utc)
    client.set_camera_inventory({"camera": "Camera"})
    client._camera_index_cache = {"cameras": [{
        "devId": "camera", "clips": [],
        "catalogErrorAt": now.isoformat(),
        "catalogRetryAfter": (now + timedelta(minutes=5)).isoformat(),
        "bridgeStatus": {"error": "old-error-not-a-new-attempt"},
    }]}
    query = Mock(return_value=[])
    monkeypatch.setattr(client, "_recordings_for_day", query)
    caplog.set_level(logging.INFO, logger="custom_components.tuya_recordings")
    token = MANUAL_REFRESH_ID.set("fixture-refresh")
    try:
        with manual_catalog_refresh():
            result = client.refresh_background_catalog(1)
            client.refresh_background_catalog(1)
    finally:
        MANUAL_REFRESH_ID.reset(token)
    assert query.call_count == 1
    assert result["cameras"][0]["bridgeStatus"]["error"] == ""
    assert "request_id=fixture-refresh" in caplog.text
    assert "reason=manual_cooldown" in caplog.text
    assert "catalog query started" in caplog.text
    assert "catalog query failed" not in caplog.text
    assert "old-error-not-a-new-attempt" not in caplog.text
    assert MANUAL_REFRESH_ID.get() == "-"


def test_runtime_uses_refreshed_pv_even_with_stale_options():
    key = "device_protocol_versions"
    entry = SimpleNamespace(data={key: {"camera": "2.3"}}, options={key: {"camera": "2.2"}})
    assert integration._entry_runtime_data(entry)[key] == {"camera": "2.3"}
    entry.data[key] = {}
    assert integration._entry_runtime_data(entry)[key] == {}
    entry.data = {}
    assert key not in integration._entry_runtime_data(entry)


def test_entries_for_call_returns_all_valid_clients():
    first = {"client": TuyaRecordingsClient({})}
    second = {"client": TuyaRecordingsClient({})}
    hass = SimpleNamespace(data={DOMAIN: {"one": first, "two": second, "bad": {"client": object()}}})

    assert _entries_for_call(hass, None) == [first, second]


def test_entries_for_call_returns_requested_client_only():
    first = {"client": TuyaRecordingsClient({})}
    second = {"client": TuyaRecordingsClient({})}
    hass = SimpleNamespace(data={DOMAIN: {"one": first, "two": second}})

    assert _entries_for_call(hass, "two") == [second]
    assert _entries_for_call(hass, "missing") == []


def test_native_camera_inventory_uses_apk_metadata_without_probing_devices():
    inventory = camera_inventory_from_native_devices([
        {"devId": "doorbell", "name": "Front Door", "category": "sp"},
        {"devId": "camera", "name": "Garage Camera", "category": "unknown"},
        {"devId": "light", "name": "Kitchen Light", "category": "dj"},
    ])

    assert inventory == {"doorbell": "Front Door", "camera": "Garage Camera"}

def test_official_tuya_camera_device_ids_come_from_tuya_camera_entities():
    entity_entries = [
        SimpleNamespace(platform="tuya", entity_id="camera.porch_cam", device_id="dev-reg-1"),
        SimpleNamespace(platform="tuya", entity_id="switch.porch_cam_privacy_mode", device_id="dev-reg-1"),
        SimpleNamespace(platform="localtuya", entity_id="camera.local_fake", device_id="dev-reg-2"),
        SimpleNamespace(platform="tuya", entity_id="camera.garage_cam_2", device_id="dev-reg-3"),
    ]
    device_entries = [
        SimpleNamespace(id="dev-reg-1", name="Porch Cam", name_by_user=None, identifiers={("tuya", "tuya-porch")}),
        SimpleNamespace(id="dev-reg-2", name="Local Fake", name_by_user=None, identifiers={("tuya", "wrong")}),
        SimpleNamespace(id="dev-reg-3", name="Side Cam", name_by_user="Garage Cam", identifiers={("tuya", "tuya-garage")}),
    ]

    assert _official_tuya_camera_device_ids(entity_entries, device_entries) == {
        "tuya-porch": "Porch Cam",
        "tuya-garage": "Garage Cam",
    }


def test_setup_prefers_persisted_native_app_camera_inventory(monkeypatch, tmp_path):
    monkeypatch.setattr(integration, "async_update_panel_visibility", AsyncMock())
    monkeypatch.setattr(integration, "StorageRepairMonitor", Mock())
    binary = "/custom ffmpeg/bin/ffmpeg"
    monkeypatch.setattr(integration, "get_ffmpeg_manager", lambda hass: SimpleNamespace(binary=binary))
    monkeypatch.setattr(integration, "_async_update_camera_repair_issues", lambda *args: None)
    monkeypatch.setattr(integration, "native_app_session", lambda data: None)
    monkeypatch.setattr(integration, "_async_register_services", lambda hass: None)
    monkeypatch.setattr(integration, "_async_register_views", lambda hass: None)
    monkeypatch.setattr(integration, "async_setup_camera_devices", Mock())
    monkeypatch.setattr(integration, "_async_schedule_media_sync", lambda *args: None)
    monkeypatch.setattr(integration, "async_register_frontend", AsyncMock())
    client = Mock()
    monkeypatch.setattr(integration, "TuyaRecordingsClient", Mock(return_value=client))
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock()),
        bus=SimpleNamespace(async_listen=Mock()),
        async_add_executor_job=AsyncMock(),
        data={},
    )
    entry = SimpleNamespace(
        entry_id="entry",
        data={"device_inventory": {"tuya-porch": "Porch Cam", "tuya-garage": "Garage"}},
        options={},
        async_on_unload=Mock(),
        add_update_listener=Mock(return_value=Mock()),
    )

    assert asyncio.run(integration.async_setup_entry(hass, entry)) is True
    integration.StorageRepairMonitor.return_value.start.assert_called_once_with()
    assert integration.TuyaRecordingsClient.call_args.kwargs["ffmpeg_binary"] == binary
    integration.async_setup_camera_devices.assert_called_once_with(hass, entry, client)
    client.set_camera_inventory.assert_called_once_with(
        {"tuya-porch": "Porch Cam", "tuya-garage": "Garage"},
        source="native_app_inventory",
    )
