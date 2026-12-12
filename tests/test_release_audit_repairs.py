"""Regression checks for the complete release-readiness audit findings."""

import asyncio
from dataclasses import replace
from datetime import timedelta
import io
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import av
import pytest
from playwright.sync_api import sync_playwright
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.core import HomeAssistant

from test_automatic_media_sync import automatic_sync as automatic_sync
from test_native_packet_cache import encoded_video as encoded_video, media, native_stream_server
from test_native_relay_runtime import APP_SESSION, Playback, camera_config, wire_frame
from custom_components import tuya_recordings as integration
from custom_components.tuya_recordings import alerts, client as client_module, frontend
from custom_components.tuya_recordings.binary_sensor import PERSON_CODES, TuyaRecordingAlertBinarySensor
from custom_components.tuya_recordings.event import TuyaRecordingAlertEvent
from custom_components.tuya_recordings.lib.native_frames import NativePlaybackFrame, NativePlaybackFrameType, playback_frame_event
from custom_components.tuya_recordings.lib.native_mux import NativeMuxError, NativePlaybackBrowserStreamMuxer
from custom_components.tuya_recordings.lib.native_playback import NativePlaybackSessionRunner


def test_completed_video_only_recording_streams_real_mp4(encoded_video):
    def play(request, event_handler):
        event_handler(playback_frame_event(NativePlaybackFrame(NativePlaybackFrameType.STARTED, b'', {}), protocol=1))
        for i, packet in enumerate(encoded_video):
            event_handler(media(packet, 'h264', 100000 + i * 200))
        event_handler(playback_frame_event(NativePlaybackFrame(NativePlaybackFrameType.FINISHED, b'', {}), protocol=1))
    chunks = []
    NativePlaybackSessionRunner(play).stream_clip(100, 101, chunks.append)
    data = b''.join(chunk[13:] for chunk in chunks if chunk[0] == 1)
    with av.open(io.BytesIO(data)) as source:
        assert len(list(source.decode(video=0))) == len(encoded_video)
    server = native_stream_server(b''.join(chunks))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=['--autoplay-policy=no-user-gesture-required'])
            try:
                page = browser.new_page()
                page.goto(f'http://127.0.0.1:{server.server_port}/')
                page.evaluate('''async () => {
                    const {attachCameraPlayer} = await import('/frontend/camera-player.js');
                    window.disposePlayer = attachCameraPlayer(document.querySelector('video'),
                        {cached:false, duration:1, start:100, end:101, playback_url:'/stream', stream_transport:'native'},
                        async path => path, {autoplay:true});
                }''')
                page.wait_for_function("document.querySelector('video').getVideoPlaybackQuality().totalVideoFrames >= 3", timeout=5000)
                assert page.locator('video').evaluate('v => v.videoWidth') == 160
                assert not page.locator('[role=status]').text_content()
                page.evaluate('disposePlayer()')
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_unfinished_video_only_stream_remains_an_error(encoded_video):
    muxer = NativePlaybackBrowserStreamMuxer(lambda data: None)
    muxer.open()
    try:
        for i, packet in enumerate(encoded_video):
            muxer.handle_event(media(packet, 'h264', 100000 + i * 200))
        with pytest.raises(NativeMuxError, match='no audio'):
            muxer.finish()
    finally:
        muxer.cleanup()


@pytest.mark.parametrize('interactive', [False, True])
@pytest.mark.parametrize('dropped_audio', [False, True])
def test_completed_silent_runtime_to_browser_preserves_audio_loss_guard(encoded_video, interactive, dropped_audio):
    from custom_components.tuya_recordings.lib.native_mux import NativePlaybackInteractiveBrowserMuxer
    from custom_components.tuya_recordings.lib.native_relay_playback import NativePlaybackCompleted
    from custom_components.tuya_recordings.lib.native_relay_runtime import NativeRelayRuntimeSession, NativeRelayRuntimeError
    from custom_components.tuya_recordings.lib.native_session import NativePlaybackRequest
    import queue

    class SilentPlayback(Playback):
        transport_diagnostics = 'offline-audit-LAN'
        audio_records_received = int(dropped_audio)

        async def start(self, **kwargs):
            self.start_calls.append(kwargs)
            for i, payload in enumerate(encoded_video):
                frame = wire_frame(payload, frame_type=1)
                self.frames.put_nowait(replace(frame, field_8=0, field_12=100000 + i * 200, timestamp_scale=1000))

        async def receive_frame(self):
            if self.frames.empty():
                raise NativePlaybackCompleted
            return await super().receive_frame()

    playback = SilentPlayback()
    runtime = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION)
    request = NativePlaybackRequest(start=100, end=101)
    chunks = []
    muxer = NativePlaybackInteractiveBrowserMuxer(chunks.append) if interactive else NativePlaybackBrowserStreamMuxer(chunks.append)

    def run():
        with muxer:
            operation = (runtime._interactive_connected(playback, request, muxer.handle_event, queue.Queue())
                         if interactive else runtime._stream_connected(playback, request, muxer.handle_event))
            asyncio.run(asyncio.wait_for(operation, 2))
    if dropped_audio:
        with pytest.raises(NativeRelayRuntimeError, match='audio records|audio_records'):
            run()
    else:
        run()
        data = b''.join(chunk[13:] for chunk in chunks if chunk[0] == 1)
        with av.open(io.BytesIO(data)) as source:
            assert len(list(source.decode(video=0))) == len(encoded_video)
    assert playback.stop_count == 1


def test_successful_downloads_keep_inter_transfer_delay(automatic_sync, monkeypatch):
    env = automatic_sync
    env.index['cameras'][0]['clips'] = [{'start': start, 'end': start + 5} for start in (100, 200)]
    monkeypatch.setattr(client_module, 'MEDIA_SYNC_INTER_ATTEMPT_DELAY', 0.5)
    sleep = Mock()
    monkeypatch.setattr(client_module.time, 'sleep', sleep)
    result = env.client.sync_recordings(refresh_catalog=False)
    assert result['downloaded'] == 2
    sleep.assert_called_once_with(0.5)


def test_cached_thumbnail_error_does_not_abort_other_downloads(automatic_sync, monkeypatch):
    env = automatic_sync
    env.index['cameras'][0]['clips'] = [{'start': start, 'end': start + 5} for start in (100, 200)]
    cached = env.client.clip_path('camera', 200, 205)
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(b'ftypmoov' + bytes(2048))
    monkeypatch.setattr(env.client, 'ensure_thumbnail', Mock(side_effect=RuntimeError('JPEG decode failed')))
    result = env.client.sync_recordings(refresh_catalog=False)
    assert result['downloaded'] == 1
    assert result['failed'] == 0


def test_catalog_persistence_failure_is_logged_and_recovers(tmp_path, monkeypatch, caplog):
    client = client_module.TuyaRecordingsClient({}, cache_path=tmp_path / 'catalog.json')
    writer = client_module.write_catalog
    monkeypatch.setattr(client_module, 'write_catalog', Mock(side_effect=OSError('disk full')))
    index = {'cameras': [{'devId': 'camera', 'clips': []}]}
    with caplog.at_level('WARNING'):
        client._store_cache(index, timedelta(days=1))
    assert 'Could not persist' in caplog.text
    assert client.cached_camera_index()['cameras'] == index['cameras']
    monkeypatch.setattr(client_module, 'write_catalog', writer)
    client._store_cache(index, timedelta(days=1))
    restored = client_module.TuyaRecordingsClient({}, cache_path=tmp_path / 'catalog.json')
    restored.load_cache()
    assert restored.cached_camera_index()['cameras'] == index['cameras']


@pytest.mark.asyncio
async def test_thumbnail_cooldown_does_not_drop_manual_media_request(automatic_sync, monkeypatch):
    env = automatic_sync
    env.data[integration.DATA_THUMBNAIL_SYNC_RETRY_AFTER] = env.clock[0] + 300
    sync = Mock(return_value={'enabled': True})
    thumbnails = Mock(side_effect=AssertionError('Thumbnail cooldown must be retained'))
    monkeypatch.setattr(env.client, 'sync_recordings', sync)
    monkeypatch.setattr(env.client, 'sync_thumbnails', thumbnails)
    await integration._async_request_camera_work(
        env.hass, 'entry', 'service', media=True, thumbnails=True, refresh_catalog=True, wait=True,
    )
    sync.assert_called_once()
    assert env.data[integration.DATA_THUMBNAIL_SYNC_RETRY_AFTER] == 300


def test_discovery_rebinds_source_without_duplicate_entities(monkeypatch):
    source = ['event.old_doorbell_message']
    callbacks = {}
    def listen(event, callback):
        callbacks[event] = callback
        return lambda: None
    hass = SimpleNamespace(bus=SimpleNamespace(async_listen=listen), states=SimpleNamespace(get=lambda _: None))
    entry = SimpleNamespace(data={'device_inventory': {'camera': 'Camera'}}, async_on_unload=lambda _: None)
    monkeypatch.setattr(alerts, 'tuya_camera_event_entities', lambda _: source)
    monkeypatch.setattr(alerts, 'tuya_notification_source', lambda *args: 'camera')
    entity = SimpleNamespace(async_rebind_notification_source=Mock())
    added = Mock(return_value=[entity])
    alerts.watch_camera_notification_sources(hass, entry, added)
    source[0] = 'event.new_doorbell_message'
    callbacks['entity_registry_updated']()
    callbacks['entity_registry_updated']()
    added.assert_called_once()
    entity.async_rebind_notification_source.assert_called_once_with(source[0])


@pytest.mark.asyncio
async def test_existing_sensor_and_event_follow_renamed_source(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(entry_id='entry', data={}, options={})
    args = dict(hass=hass, entry=entry, event_entity_id='event.old_doorbell_message', camera_name='Camera', tuya_device_id='camera')
    sensor = TuyaRecordingAlertBinarySensor(**args, key='person', label='Person detected', codes=PERSON_CODES,
                                          device_class=BinarySensorDeviceClass.OCCUPANCY)
    event = TuyaRecordingAlertEvent(**args)
    event._trigger_event = Mock()
    unsubs = []
    try:
        for entity in (sensor, event):
            entity.async_on_remove = unsubs.append
            entity.async_write_ha_state = Mock()
            identity, name = entity.unique_id, entity.name
            await entity.async_added_to_hass()
            entity.async_rebind_notification_source('event.new_doorbell_message')
            assert (entity.unique_id, entity.name) == (identity, name)
        hass.states.async_set('event.old_doorbell_message', '2026-12-10T10:00:00Z', {'event_type': 'ipc_human'})
        await hass.async_block_till_done()
        assert not sensor.is_on
        event._trigger_event.assert_not_called()
        hass.states.async_set('event.new_doorbell_message', '2026-12-10T10:01:00Z', {'event_type': 'ipc_human'})
        await hass.async_block_till_done()
        assert sensor.is_on
        event._trigger_event.assert_called_once()
    finally:
        for unsub in reversed(unsubs):
            unsub()
        await hass.async_stop()


def test_registry_identity_and_name_survive_source_rename(monkeypatch):
    existing = SimpleNamespace(platform='tuya_recordings', config_entry_id='entry',
        unique_id='entry_event_old_doorbell_message_person_alert', device_id='device', original_name='Camera Person detected')
    registry = SimpleNamespace(entities={'sensor': existing}, async_get=lambda _: existing,
        async_get_entity_id=lambda *args: 'binary_sensor.original_person')
    device = SimpleNamespace(identifiers={('tuya_recordings', 'entry_camera_camera')})
    monkeypatch.setattr(alerts.er, 'async_get', lambda _: registry)
    monkeypatch.setattr(alerts.dr, 'async_get', lambda _: SimpleNamespace(async_get=lambda _: device))
    hass, entry = SimpleNamespace(), SimpleNamespace(entry_id='entry')
    identity = alerts.notification_unique_id(hass, entry, 'camera', 'event.new_doorbell_message', '_person_alert')
    assert identity == existing.unique_id
    assert alerts.notification_entity_name(hass, 'binary_sensor', identity, 'Renamed Person detected') == existing.original_name


@pytest.mark.asyncio
async def test_frontend_reload_registers_only_new_revision_aliases(monkeypatch):
    register, panel = AsyncMock(), AsyncMock()
    hass = SimpleNamespace(data={}, http=SimpleNamespace(async_register_static_paths=register))
    revision = ['first']
    monkeypatch.setattr(frontend, '_asset_revision', lambda _: revision[0])
    monkeypatch.setattr(frontend.panel_custom, 'async_register_panel', panel)
    await frontend.async_register_frontend(hass)
    hass.data[frontend.DOMAIN].pop('_panel_registered')
    revision[0] = 'second'
    await frontend.async_register_frontend(hass)
    assert register.await_count == 2
    assert len(register.await_args.args[0]) == 3
    assert all('second' in path.url_path for path in register.await_args.args[0])
    assert panel.await_args.kwargs['module_url'].endswith('/panel-second.js')
    hass.data[frontend.DOMAIN].pop('_panel_registered')
    await frontend.async_register_frontend(hass)
    assert register.await_count == 2


def test_marker_refresh_failures_and_timeouts_keep_retry():
    subprocess.run(['node', str(Path(__file__).with_name('marker_retry.node.mjs'))], check=True, timeout=10)


@pytest.mark.asyncio
async def test_concurrent_account_setup_registers_frontend_once(monkeypatch):
    register, panel = AsyncMock(), AsyncMock()
    hass = SimpleNamespace(data={}, http=SimpleNamespace(async_register_static_paths=register))
    monkeypatch.setattr(frontend.panel_custom, 'async_register_panel', panel)
    await asyncio.gather(frontend.async_register_frontend(hass), frontend.async_register_frontend(hass))
    register.assert_awaited_once()
    panel.assert_awaited_once()
