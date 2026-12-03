"""APK-shaped control bytes through native catalog retrieval to timeline markers."""

import asyncio
from dataclasses import replace
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import struct

import pytest
from playwright.sync_api import sync_playwright

from test_native_relay_playback import camera_config, APP_SESSION
from test_panel_data import FakeClient, FakePlayableBackend
from custom_components.tuya_recordings.client import TuyaRecordingsClient
from custom_components.tuya_recordings.lib.commands import on_demand_offer_retries
from custom_components.tuya_recordings.http import _add_notification_markers, build_panel_data
from custom_components.tuya_recordings.lib.notification_history import PersonHistoryIncomplete, person_history
from custom_components.tuya_recordings.lib.native_backend import ApkNativeRecordingBackend, NativeCameraSessionProvider
from custom_components.tuya_recordings.lib.native_detections import merge_detection_rows
from custom_components.tuya_recordings.lib.native_gateway import _person_playback_event_ids, _playback_event_ids
from custom_components.tuya_recordings.lib.native_relay_playback import NativeRelayPlaybackSession
from custom_components.tuya_recordings.lib.native_relay_runtime import NativeRelayPlaybackWorker, NativeRelayRuntimeSession
from custom_components.tuya_recordings.lib.native_simple import (
    NativeSimpleCommand, NativeSimpleCommandDecoder, NativeSimpleError, decode_event_catalog_reply,
)


DAY = date(2026, 11, 18)
BASE = int(datetime(2026, 11, 18, 12, tzinfo=timezone.utc).timestamp())


def v2_payload(items, page=0, pages=1):
    body = json.dumps({"videos_cnt": len(items), "videos_arr": items}).encode()
    return struct.pack("<7I", 0, DAY.year, DAY.month, DAY.day, pages, page, len(body)) + body


def event_item(timestamp=BASE + 13, types=5):
    return {"st": BASE, "ed": BASE + 60, "vt": 0, "ev": [{"tm": timestamp, "ty": types}]}


class WirePlayback(NativeRelayPlaybackSession):
    """Keep the real command encoders/decoders; replace only the physical peer."""

    def __init__(self, config, app_session, *, failure=None):
        super().__init__(config, app_session)
        self.commands = []
        self.connects = []
        self.closes = 0
        self.failure = failure

    async def connect(self, **options):
        self.connects.append(options)
        self._connected = True
        self._control = object()
        self._ended = asyncio.get_running_loop().create_future()

    async def close(self):
        self.closes += 1
        self._connected = False
        self._control = None

    def _send_control(self, data):
        command, = NativeSimpleCommandDecoder().feed(data)
        self.commands.append(command)
        if command.low_command in (1, 2):
            if command.low_command == 2:
                payload = bytearray(96)
                struct.pack_into("<4I", payload, 80, 0, 1, 1, 1)
                payload += struct.pack("<III", 0, BASE, BASE + 60)
            else:
                payload = json.dumps({"items": [{"st": BASE, "ed": BASE + 60,
                    "aiDetectList": [{"startTime": BASE + 40, "endTime": BASE + 42, "aiCode": "person"}]}]}).encode()
            self.reply(command, payload)
        elif self.failure == "silent":
            return
        elif self.failure == "malformed":
            self.reply(command, b"bad")
        elif command.low_command == 3:
            payload = bytearray(96)
            struct.pack_into("<4I", payload, 80, 0, 1, 1, 1)
            payload += struct.pack("<HHII", 0, 5, BASE + 17, BASE + 19)
            self.reply(command, payload)
        elif command.low_command == 9:
            self.reply(command, v2_payload([event_item()], 0, 2))
            self.reply(command, v2_payload([event_item(BASE + 27, [6])], 1, 2))
        else:
            raise AssertionError(f"Unexpected command {command.high_command}/{command.low_command}")

    def reply(self, request, payload):
        self._control_messages.put_nowait(NativeSimpleCommand(request.request_id, 1, 3, request.low_command, bytes(payload)))


def catalog(local_storage, *, failure=None, person_ids=(), manual=True):
    config = replace(camera_config(), skill=json.dumps({"localStorage": local_storage}), person_event_ids=person_ids)
    peers = []
    def factory(*args):
        peer = WirePlayback(*args, failure=failure)
        peers.append(peer)
        return peer
    worker = NativeRelayPlaybackWorker(config, APP_SESSION, playback_factory=factory, command_timeout=0.1)
    provider = NativeCameraSessionProvider(lambda dev: config,
        lambda cfg, cancel: NativeRelayRuntimeSession(cfg, APP_SESSION, command_worker=worker))
    backend = ApkNativeRecordingBackend(provider)
    try:
        if manual:
            with on_demand_offer_retries():
                rows = backend.recordings_for_day("camera-device", {}, {}, DAY)
        else:
            rows = backend.recordings_for_day("camera-device", {}, {}, DAY)
    finally:
        worker.close()
        assert worker.wait_closed(2)
    assert len(peers) == 1 and len(peers[0].connects) == 1
    assert peers[0].connects[0]["media"] is False
    assert not peers[0]._playback_started
    assert peers[0].closes == 1
    return rows, peers[0].commands


@pytest.mark.parametrize("local_storage,commands,times", [
    (0, [1], []),
    (33554432, [2, 3], [BASE + 17]),
    (268435456, [1, 9], [BASE + 13, BASE + 27]),
])
def test_capability_specific_full_catalog_and_normalization(local_storage, commands, times):
    rows, sent = catalog(local_storage)
    assert [command.low_command for command in sent] == commands
    assert [(row["start"], row["end"]) for row in rows] == [(BASE, BASE + 60)]
    assert [event["time"] for event in rows[0]["raw"].get("cameraEvents", [])] == times
    if not local_storage or local_storage == 268435456:
        assert rows[0]["raw"]["aiDetectList"][0]["startTime"] == BASE + 40


@pytest.mark.parametrize("failure", ["malformed", "silent"])
def test_detection_failure_preserves_recordings_inline_ai_and_prior_exact_history(tmp_path, failure):
    rows, sent = catalog(268435456, failure=failure)
    assert [command.low_command for command in sent] == [1, 9]
    assert rows[0]["raw"]["event_catalog_status"] == "failed"
    assert rows[0]["raw"]["aiDetectList"][0]["aiCode"] == "person"
    previous = {**rows[0], "raw": {"cameraEvents": [{"time": BASE + 13, "eventTypes": [5]}]}}
    client = TuyaRecordingsClient({}, media_storage_path=tmp_path)
    merged = client._reconcile_catalog("camera", rows, [previous], [DAY.isoformat()])
    assert merged[0]["raw"]["cameraEvents"][0]["time"] == BASE + 13


def test_background_catalog_keeps_inline_metadata_without_extra_camera_query():
    rows, commands = catalog(268435456, manual=False)
    assert [command.low_command for command in commands] == [1]
    assert rows[0]["raw"]["aiDetectList"][0]["aiCode"] == "person"


@pytest.mark.asyncio
async def test_panel_notification_fetch_does_not_block_or_duplicate_requests():
    from custom_components.tuya_recordings.http import TuyaRecordingsPanelDataView

    ready = asyncio.Event()
    calls = []

    class Hass:
        async_create_task = staticmethod(asyncio.create_task)

        async def async_add_executor_job(self, lookup, *args):
            calls.append(args)
            await ready.wait()
            return lookup(*args)

    view = TuyaRecordingsPanelDataView(Hass())
    camera = {"dev_id": "a", "ai_detections": [], "recording_ranges": []}
    data = {"day_start": BASE, "day_end": BASE + 60}

    def lookup(*_):
        return (BASE + 10,)

    view._populate_notification_markers(data, "account", camera, lookup, day_refresh_pending=False, allow_fetch=True)
    assert view._notification_refresh_task is None
    for _ in range(2):
        view._populate_notification_markers(data, "account", camera, lookup, day_refresh_pending=True, allow_fetch=True)
        assert data["notification_refresh_pending"]
    assert camera["ai_detections"] == []
    ready.set()
    await view._notification_refresh_task
    assert len(calls) == 1
    assert camera["ai_detections"] == []
    camera["recording_ranges"] = [{"start": BASE, "end": BASE + 30}]
    assert not view._notification_data("account", camera, lookup, BASE, BASE + 60)
    assert camera["ai_detections"][0]["start"] == BASE + 10


@pytest.mark.asyncio
@pytest.mark.parametrize("fast", [True, False])
async def test_first_paint_wait_uses_history_cache_without_cancelling_slow_lookup(monkeypatch, fast):
    from custom_components.tuya_recordings import http

    ready = asyncio.Event()
    calls = []

    class Hass:
        async_create_task = staticmethod(asyncio.create_task)

        async def async_add_executor_job(self, lookup, *args):
            calls.append(args)
            await ready.wait()
            return lookup(*args)

    monkeypatch.setattr(http, "_MARKER_FIRST_PAINT_WAIT", 0.1 if fast else 0)
    view = http.TuyaRecordingsPanelDataView(Hass())
    camera = {"dev_id": "a", "ai_detections": [], "recording_ranges": [{"start": BASE, "end": BASE + 30}]}
    data = {"day_start": BASE, "day_end": BASE + 60}
    def lookup(*_):
        return (BASE + 10,)
    view._populate_notification_markers(data, "account", camera, lookup, day_refresh_pending=False, allow_fetch=True)
    if fast:
        ready.set()
    await view._wait_for_first_markers(data, "account", camera)
    assert data["notification_refresh_pending"] is not fast
    assert bool(camera["ai_detections"]) is fast
    ready.set()
    await view._notification_refresh_task
    assert not view._notification_data("account", camera, lookup, BASE, BASE + 60)
    assert [row["start"] for row in camera["ai_detections"]] == [BASE + 10]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_visited_history_survives_restart_without_requery_or_day_eviction(monkeypatch, tmp_path):
    from custom_components.tuya_recordings import http

    path = tmp_path / "history.json"

    class DiskStore:
        def __init__(self, *_args, **kwargs):
            assert kwargs["private"] and kwargs["atomic_writes"]

        async def async_load(self):
            return json.loads(path.read_text()) if path.exists() else None

        def async_delay_save(self, snapshot, _delay):
            path.write_text(json.dumps(snapshot()))

    class Hass:
        async_create_task = staticmethod(asyncio.create_task)

        async def async_add_executor_job(self, lookup, *args):
            return lookup(*args)

    monkeypatch.setattr(http, "Store", DiskStore)
    monkeypatch.setattr(http.dt_util, "utcnow", lambda: datetime.fromtimestamp(BASE + 100 * 86400, timezone.utc))
    view = http.TuyaRecordingsPanelDataView(Hass())
    await view._load_notification_history()

    def camera(start):
        return {"dev_id": "a", "ai_detections": [], "recording_ranges": [{"start": start, "end": start + 60}]}

    for day in range(65):
        start = BASE + day * 86400
        assert view._notification_data("account", camera(start), lambda _, start, end: (start + 10,), start, start + 60)
        await view._notification_refresh_task
    restarted = http.TuyaRecordingsPanelDataView(Hass())
    await restarted._load_notification_history()
    previous_day = camera(BASE)
    assert not restarted._notification_data("account", previous_day, pytest.fail, BASE, BASE + 60)
    assert restarted._notification_refresh_task is None
    assert previous_day["ai_detections"][0]["start"] == BASE + 10


@pytest.mark.asyncio
async def test_home_assistant_store_round_trip_scopes_history_invalidation(tmp_path):
    from homeassistant.core import HomeAssistant
    from custom_components.tuya_recordings import http

    hass = HomeAssistant(str(tmp_path))
    first = http.TuyaRecordingsPanelDataView(hass)
    await first._load_notification_history()
    for account in ("keep", "remove"):
        key = (account, "camera", BASE, BASE + 60)
        first._notification_disk[key] = (None, (BASE + 10,))
        first._notification_offsets[key] = 500
    await first._notification_store.async_save(first._save_notification_history())
    restarted = http.TuyaRecordingsPanelDataView(hass)
    await restarted._load_notification_history()
    assert len(restarted._notification_markers) == 2
    assert restarted._notification_offsets[("keep", "camera", BASE, BASE + 60)] == 500
    await restarted.async_clear_notification_history("remove")
    reloaded = http.TuyaRecordingsPanelDataView(hass)
    await reloaded._load_notification_history()
    assert set(reloaded._notification_markers) == {("keep", "camera", BASE, BASE + 60)}


@pytest.mark.asyncio
async def test_notification_markers_survive_navigation_and_failed_revalidation():
    from custom_components.tuya_recordings.http import TuyaRecordingsPanelDataView

    class Hass:
        async_create_task = staticmethod(asyncio.create_task)

        async def async_add_executor_job(self, lookup, *args):
            return lookup(*args)

    def unavailable(*_):
        raise ValueError("History request failed")

    view = TuyaRecordingsPanelDataView(Hass())
    key = ("account", "a", BASE, BASE + 60)
    view._notification_markers[key] = (0, (BASE + 10,))
    def camera(device):
        return {"dev_id": device, "ai_detections": [], "recording_ranges": [{"start": BASE, "end": BASE + 30}]}

    during_playback = camera("a")
    assert not view._notification_data("account", during_playback, unavailable, BASE, BASE + 60, allow_fetch=False)
    assert [row["start"] for row in during_playback["ai_detections"]] == [BASE + 10]
    assert view._notification_refresh_task is None

    other = camera("b")
    assert view._notification_data("account", other, unavailable, BASE, BASE + 60)
    assert view._notification_data("account", other, unavailable, BASE, BASE + 60, allow_fetch=False)
    assert not view._notification_data("account", camera("a"), unavailable, BASE, BASE + 60, allow_fetch=False)
    assert other["ai_detections"] == []
    returned = camera("a")
    assert view._notification_data("account", returned, unavailable, BASE, BASE + 60)
    assert returned["ai_detections"][0]["start"] == BASE + 10
    await view._notification_refresh_task
    assert view._notification_data("account", returned, unavailable, BASE, BASE + 60)
    await view._notification_refresh_task
    returned = camera("a")
    assert not view._notification_data("account", returned, lambda *_: (), BASE, BASE + 60)
    assert [row["start"] for row in returned["ai_detections"]] == [BASE + 10]
    other_account = camera("a")
    assert view._notification_data("other-account", other_account, unavailable, BASE, BASE + 60)
    assert other_account["ai_detections"] == []
    await view._notification_refresh_task


def test_full_notification_pages_report_partial_history_without_losing_positive_matches():
    offsets = []

    def reply(_method, _version, params, _options):
        offsets.append(json.loads(params["json"])["offset"])
        return {"datas": [{"msgSrcId": "a", "msgCode": "ipc_human", "time": BASE + 10}] * 100}

    with pytest.raises(PersonHistoryIncomplete) as exc:
        person_history(reply)("a", BASE, BASE + 60)
    assert offsets == [0, 100, 200, 300, 400]
    assert exc.value.timestamps == (BASE + 10,)
    assert exc.value.next_offset == 500


def test_person_history_continues_at_the_saved_offset():
    offsets = []

    def reply(_method, _version, params, _options):
        offsets.append(json.loads(params["json"])["offset"])
        return {"datas": [{"msgSrcId": "a", "msgCode": "ipc_human", "time": BASE + 20}]}

    assert person_history(reply)("a", BASE, BASE + 60, 500) == (BASE + 20,)
    assert offsets == [500]


def test_compact_and_expanded_event_aliases_keep_exact_time_and_ids():
    for item in [event_item(), {"startTime": BASE, "endTime": BASE + 60,
        "events": [{"time": BASE + 13, "eventTypeArr": [5]}]}]:
        page = decode_event_catalog_reply(NativeSimpleCommand(8, 1, 3, 9, v2_payload([item])), request_id=8, v2=True)
        assert page.items[0].camera_events[0].timestamp == BASE + 13
        assert page.items[0].camera_events[0].event_types == (5,)
    assert decode_event_catalog_reply(NativeSimpleCommand(8, 1, 3, 3, bytes(96)), request_id=8).items == ()


def test_successful_empty_history_clears_previous_markers(tmp_path):
    client = TuyaRecordingsClient({}, media_storage_path=tmp_path)
    row = {"start": BASE, "end": BASE + 60,
           "raw": {"event_catalog_status": "received", "cameraEvents": []}}
    previous = {**row, "raw": {"cameraEvents": [{"time": BASE + 13, "eventTypes": [5]}]}}
    merged = client._reconcile_catalog("camera", [row], [previous], [DAY.isoformat()])
    assert merged[0]["raw"]["cameraEvents"] == []


@pytest.mark.asyncio
async def test_empty_day_does_not_query_event_history():
    from custom_components.tuya_recordings.lib.native_relay_runtime import _catalog_detection_rows
    from custom_components.tuya_recordings.lib.native_v4 import NativeV4CatalogPage

    config = replace(camera_config(), skill=json.dumps({"localStorage": 268435456}))
    async def unexpected_wait(operation):
        raise AssertionError("Empty day must not query event history")
    rows, failed = await _catalog_detection_rows(object(), NativeV4CatalogPage(0, 0, "", 1, 0, 1, ()),
                                                DAY, config, unexpected_wait, lambda: False)
    assert rows == [] and not failed


def test_out_of_range_event_is_filtered_without_discarding_valid_event_history():
    payload = v2_payload([{"st": BASE, "ed": BASE + 60, "ev": [
        {"tm": BASE + 13, "ty": [5]}, {"tm": BASE + 99, "ty": [6]}]}])
    page = decode_event_catalog_reply(NativeSimpleCommand(8, 1, 3, 9, payload), request_id=8, v2=True)
    merged = merge_detection_rows([{"start_time": BASE, "end_time": BASE + 60}], [page.items[0].as_recording()])
    assert merged[0]["cameraEvents"] == [{"time": BASE + 13, "eventTypes": [5]}]


@pytest.mark.parametrize("bad", [True, "1795000000", None])
def test_event_timestamps_are_not_guessed_or_coerced(bad):
    with pytest.raises((NativeSimpleError, ValueError)):
        decode_event_catalog_reply(NativeSimpleCommand(8, 1, 3, 9, v2_payload([event_item(bad)])), request_id=8, v2=True)


@pytest.mark.parametrize("corrupt", ["length", "page", "day"])
def test_native_event_header_corruption_does_not_create_markers(corrupt):
    data = bytearray(v2_payload([event_item()]))
    offset, value = {"length": (24, 99999), "page": (20, 2), "day": (12, 17)}[corrupt]
    struct.pack_into("<I", data, offset, value)
    with pytest.raises(NativeSimpleError):
        decode_event_catalog_reply(NativeSimpleCommand(8, 1, 3, 9, bytes(data)), request_id=8, v2=True, day=DAY)


def test_join_uses_exact_event_time_not_fragment_start_and_handles_crossing_ranges():
    rows = [{"start_time": BASE, "end_time": BASE + 20}, {"start_time": BASE + 20, "end_time": BASE + 60}]
    result = merge_detection_rows(rows, [{"start_time": BASE, "end_time": BASE + 60,
        "cameraEvents": [{"time": BASE + 27, "eventTypes": [5]}, {"time": BASE + 99, "eventTypes": [6]}]}])
    assert result[0]["cameraEvents"] == []
    assert result[1]["cameraEvents"] == [{"time": BASE + 27, "eventTypes": [5]}]
    assert "cameraEvents" not in rows[0]
    crossing = merge_detection_rows(rows, [{"start_time": BASE + 17, "end_time": BASE + 23, "event_type": 5}])
    assert crossing[0]["cameraEvents"][0]["endTime"] == BASE + 20
    assert crossing[1]["cameraEvents"][0]["time"] == BASE + 20


@pytest.mark.parametrize("width", [390, 1280])
def test_full_mixed_camera_timeline_browser_uses_decoded_times(tmp_path, width):
    cameras = []
    for name, capability in [("inline", 0), ("native-v1", 33554432), ("native-v2", 268435456)]:
        ids = _playback_event_ids({"dps": {"recoding_event_list": "5,6"}})
        assert ids == "5,6"
        person_ids = tuple(_person_playback_event_ids([
            {"eventId": 5, "value": "person_detection"}, {"eventId": 6, "value": "motion"},
        ])) if name == "native-v2" else ()
        rows, _ = catalog(capability, person_ids=person_ids)
        cameras.append({"devId": name, "name": name, "online": True, "clips": rows})
    client = FakeClient(tmp_path)
    client.media_sync_enabled = False
    client._recordings_backend = FakePlayableBackend()
    data = build_panel_data(client, {"cameras": cameras})
    data.update(on_demand=True, selected_date=DAY.isoformat(), day_start=BASE-43200, day_end=BASE+43200, time_zone="UTC")
    def notification_reply(api, version, payload, extra):
        assert (api, version, extra) == ("thing.m.msg.list.by.json", "2.0", {})
        query = json.loads(payload["json"])
        assert query["markAsRead"] is False and query["msgCodes"] == ["ipc_human"]
        return {"datas": json.dumps([
            {"msgSrcId": "native-v1", "msgCode": "ipc_human", "time": BASE + 22},
            {"msgSrcId": "native-v1", "msgCode": "ipc_human", "time": BASE + 70},
            {"msgSrcId": "native-v2", "msgCode": "ipc_human", "time": BASE + 23},
            {"msgSrcId": "native-v1", "msgCode": "ipc_motion", "time": BASE + 24},
        ])}
    _add_notification_markers(data["cameras"][1], person_history(notification_reply), BASE - 43200, BASE + 43200)
    assert [d["start"] for d in data["cameras"][2]["ai_detections"]] == [BASE + 40, BASE + 13, BASE + 27]
    assert "end" not in data["cameras"][2]["ai_detections"][1]
    assert [d["ai_code"] for d in data["cameras"][2]["ai_detections"]] == ["person", "person", "camera_event_6"]
    assert data["cameras"][1]["ai_detections"][0]["ai_code"] == "camera_event_5"
    frontend = Path(__file__).resolve().parents[1] / "custom_components/tuya_recordings/frontend"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": width, "height": 900})
            def serve(route):
                path = route.request.url.split("example.test", 1)[-1].split("?", 1)[0]
                if path == "/":
                    route.fulfill(body="<html><body></body></html>", content_type="text/html")
                else:
                    source = (frontend / path.removeprefix('/tuya_recordings_static/')).resolve()
                    assert source.is_relative_to(frontend) and source.is_file()
                    route.fulfill(body=source.read_bytes(), content_type="text/css" if source.suffix == '.css' else "application/javascript")
            page.route('**/*', serve)
            page.goto('http://example.test/')
            page.evaluate("""async data => {
              document.documentElement.style.cssText='--primary-text-color:#212121;--secondary-text-color:#666;--divider-color:#ddd;--card-background-color:#fff;--secondary-background-color:#f2f2f2;font-family:Arial,sans-serif';
              customElements.define('ha-icon', class extends HTMLElement {
                connectedCallback() {
                  this.textContent = ({'mdi:minus':'−','mdi:plus':'+','mdi:chevron-left':'‹','mdi:chevron-right':'›'})[this.getAttribute('icon')] || '';
                  this.style.fontSize = '22px';
                }
              });
              await import('/tuya_recordings_static/panel.js');
              window.panel=document.createElement('tuya-recordings-panel'); document.body.append(panel);
              panel._hass={states:{},locale:{language:'en',time_format:'12'},callApi:async method => {
                if(method!=='GET') throw new Error('Unexpected camera operation'); return structuredClone(data);
              }}; await panel.loadData();
            }""", data)
            for name, times in [("inline", [BASE+40]), ("native-v1", [BASE+17, BASE+22]), ("native-v2", [BASE+13, BASE+27, BASE+40])]:
                page.locator('tuya-recordings-panel #camera').select_option(name)
                page.wait_for_function("() => !panel.loading")
                markers = page.locator('tuya-recordings-panel .person-detection-marker')
                assert markers.count() == len(times)
                for segment in page.locator('tuya-recordings-panel .recording-segment').all():
                    declared, actual, expected = segment.evaluate("""segment => [
                      parseFloat(segment.style.width),
                      segment.getBoundingClientRect().width / segment.parentElement.getBoundingClientRect().width * 100,
                      (Number(segment.dataset.end) - Number(segment.dataset.start)) * 100 / 86400,
                    ]""")
                    assert declared == pytest.approx(expected)
                    assert actual == pytest.approx(expected, abs=0.001)
                    mark_width, radius = segment.evaluate("""segment => {
                      const mark = getComputedStyle(segment, '::before');
                      return [parseFloat(mark.width), parseFloat(mark.borderTopLeftRadius)];
                    }""")
                    assert mark_width >= 6
                    assert radius == 2
                assert page.locator('tuya-recordings-panel .timeline-legend i').evaluate(
                    "swatch => getComputedStyle(swatch).borderTopLeftRadius"
                ) == "2px"
                assert page.locator('tuya-recordings-panel .timeline-legend b').first.evaluate(
                    "swatch => getComputedStyle(swatch).borderTopLeftRadius"
                ) == "2px"
                legend = page.locator('tuya-recordings-panel .timeline-legend').inner_text()
                assert "Person detection" in legend
                assert ("Camera event" in legend) == (name != "inline")
                assert "AI detection" not in legend
                for index, timestamp in enumerate(times):
                    left = markers.nth(index).evaluate("marker => parseFloat(marker.style.left)")
                    assert left == pytest.approx((timestamp-(BASE-43200))*100/86400)
                    assert markers.nth(index).evaluate("""marker => {
                        const tick = marker.getBoundingClientRect();
                        const lane = marker.parentElement.getBoundingClientRect();
                        const recordings = marker.parentElement.previousElementSibling.getBoundingClientRect();
                        return tick.height === 12 && tick.width === 5 && tick.top >= lane.top && tick.bottom < recordings.top;
                    }""")
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            player = page.locator('tuya-recordings-panel .timeline-player').bounding_box()
            ruler = page.locator('tuya-recordings-panel .time-ruler-wrap').bounding_box()
            assert player["width"] == pytest.approx(ruler["width"])
            assert player["x"] == pytest.approx(ruler["x"])
            view = page.locator('tuya-recordings-panel .timeline-view').bounding_box()
            shell = page.locator('tuya-recordings-panel .timeline-shell').bounding_box()
            assert player["y"] - view["y"] > 0
            assert player["y"] - view["y"] == pytest.approx(view["y"] + view["height"] - shell["y"] - shell["height"])
            assert player["width"] / player["height"] == pytest.approx(16 / 9, rel=0.001)
            page.evaluate("epoch => panel.timeline.setTime(epoch)", BASE + 20)
            artifacts = Path(os.environ.get('TUYA_AI_ARTIFACTS', str(tmp_path / 'screenshots')))
            artifacts.mkdir(parents=True, exist_ok=True)
            page.locator('tuya-recordings-panel .timeline-shell').screenshot(path=str(artifacts / f'quiet-{width}.png'))
            page.evaluate("""async base => {
                const original = panel._hass.callApi;
                panel._hass.callApi = async (...args) => {
                    const data = await original(...args);
                    const camera = data.cameras.find(item => item.dev_id === "native-v2");
                    camera.ai_detections = Array.from({length: 30}, (_, i) => ({start: base + i * 2, ai_code: "person"}));
                    return data;
                };
                await panel.loadData();
                window.personSeeks = [];
                panel.openTimelineRange = async (_, time) => personSeeks.push(time);
                panel.timeline.setTime(base - 60);
            }""", BASE)
            dots = page.locator('tuya-recordings-panel .detection-lane .person-detection-marker')
            assert dots.count() == 30
            assert dots.all_text_contents() == [""] * 30
            first, second = dots.nth(0).bounding_box(), dots.nth(1).bounding_box()
            assert first["width"] == 5 and first["height"] == 12
            assert 0 <= second["x"] - first["x"] < first["width"]
            person_controls = page.get_by_role("group", name="Person detection", exact=True)
            zoom_controls = page.get_by_role("group", name="Timeline zoom", exact=True)
            ruler = page.get_by_role("slider", name="Recording timeline").bounding_box()
            assert person_controls.bounding_box()["y"] >= ruler["y"] + ruler["height"]
            assert zoom_controls.bounding_box()["y"] >= ruler["y"] + ruler["height"]
            if width > 900:
                legend = page.locator('tuya-recordings-panel .timeline-legend').bounding_box()
                clock = page.locator('tuya-recordings-panel #timeline-clock').bounding_box()
                assert abs((legend["y"] + legend["height"] / 2) - (clock["y"] + clock["height"] / 2)) < 1
            assert person_controls.get_by_role("button").count() == 2
            assert zoom_controls.get_by_role("button").count() == 2
            button_size = 44 if width <= 900 else 36
            for controls in (person_controls, zoom_controls):
                for button in controls.get_by_role("button").all():
                    size = button.bounding_box()
                    assert size["width"] == size["height"] == button_size
                    border = button.evaluate("button => getComputedStyle(button).borderTopColor")
                    assert border == ("rgb(221, 221, 221)" if width <= 900 else "rgba(0, 0, 0, 0)")
            assert person_controls.bounding_box()["x"] + person_controls.bounding_box()["width"] <= zoom_controls.bounding_box()["x"]
            for _ in range(6):
                page.locator('tuya-recordings-panel #timeline-zoom-in').click()
            assert dots.count() == 30
            assert dots.nth(29).bounding_box()["x"] - dots.nth(0).bounding_box()["x"] > first["width"]
            for _ in range(6):
                page.locator('tuya-recordings-panel #timeline-zoom-out').click()
            for control in ("next-person", "next-person", "previous-person"):
                page.locator(f'tuya-recordings-panel #{control}').click()
            assert page.evaluate("personSeeks") == [BASE, BASE + 2, BASE]
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.locator('tuya-recordings-panel .timeline-shell').screenshot(path=str(artifacts / f'busy-{width}.png'))
            page.evaluate("""async () => {
                const original = panel._hass.callApi;
                panel._hass.callApi = async (...args) => {
                    const data = await original(...args);
                    data.cameras.forEach(item => item.ai_detections = []);
                    return data;
                };
                await panel.loadData();
            }""")
            assert page.locator('tuya-recordings-panel .recording-segment').count() > 0
            assert page.locator('tuya-recordings-panel #next-person').count() == 0
            assert person_controls.count() == 0
            assert zoom_controls.is_visible()
            assert page.locator('tuya-recordings-panel .person-detection-marker').count() == 0
        finally:
            browser.close()
