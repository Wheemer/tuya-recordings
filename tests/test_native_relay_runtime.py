import asyncio
import json
import queue
import struct
import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from datetime import date

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from custom_components.tuya_recordings.lib.native_media_crypto import (
    NativeMediaSecretStore,
)
from custom_components.tuya_recordings.lib.native_playback_stream import (
    PLAYBACK_CODEC_INFO_BYTES,
    NativePlaybackStreamParser,
)
from custom_components.tuya_recordings.lib.native_relay_media import (
    NativeRelayMediaError,
)
from custom_components.tuya_recordings.lib.native_relay_runtime import (
    NativeRelayPlaybackWorker,
    NativeRecordingMediaStall,
    NativeRelayRuntimeError,
    NativeRelayRuntimePool,
    NativeRelayRuntimeSession,
    NativeRelayStreamWorker,
)
from custom_components.tuya_recordings.lib.native_session import (
    NativeCameraSessionConfig,
    NativeMediaFormat,
    NativePlaybackRequest,
)
from custom_components.tuya_recordings.lib.native_thumbnail import NativeThumbnailReady

TOKEN = {
    "cloud_cid": "cloud",
    "cid": "camera-cid",
    "username": "user",
    "expired": 1,
    "crypt_algo": 2,
    "crypt_key": "crypt",
    "sign_algo": 2,
    "sign_key": "sign",
    "ice_token": {"servers": [{"url": "stun:example.test:3478"}]},
}


@pytest.mark.parametrize("start,end,other", [
    (1794647115, 1794647134, 1794648815),
    (1794603272, 1794603289, 1794605023),
])
@pytest.mark.parametrize("scale", [1000, 1_000_000])
def test_cached_recording_rejects_other_fragment_before_clock_mapping(start, end, other, scale):
    from custom_components.tuya_recordings.lib.native_relay_playback import NativePlaybackCompleted
    import base64

    def frame(payload, kind, timestamp, codec=4):
        timestamp *= scale // 1000
        return replace(wire_frame(payload, frame_type=kind, codec=codec if kind == 3 else None),
                       field_8=timestamp >> 32, field_12=timestamp & 0xFFFFFFFF,
                       timestamp_scale=scale)

    class Download(Playback):
        transport_diagnostics = "fixture-LAN"

        async def start(self, **kwargs):
            self.start_calls.append(kwargs)
            for packet in [
                frame(b"stale-video", 1, (start - 60) * 1000),
                frame(b"stale-audio", 3, (start - 60) * 1000),
                frame(b"wanted-video", 1, start * 1000),
                frame(b"", 3, start * 1000),
                replace(frame(b"wanted-audio", 3, start * 1000), codec_info=None),
                frame(b"stale-codec", 3, (start - 60) * 1000, codec=133),
                frame(b"wanted-tail", 1, end * 1000 + 999),
                frame(b"other-video", 1, other * 1000),
                replace(frame(b"wanted-audio-tail", 3, end * 1000 + 999), codec_info=None),
                frame(b"other-audio", 3, other * 1000),
            ]:
                self.frames.put_nowait(packet)

        async def receive_frame(self):
            if self.frames.empty():
                raise NativePlaybackCompleted
            return await super().receive_frame()

    playback = Download()
    runtime = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION)
    events = []
    asyncio.run(runtime._stream_connected(playback, NativePlaybackRequest(start=start, end=end), events.append))
    payloads = [base64.b64decode(e["payload"]["payloadBase64"])
                for e in events if e["payload"]["type"] == "media-codec"]
    assert payloads == [b"wanted-video", b"wanted-audio", b"wanted-tail", b"wanted-audio-tail"]
    audio = [e["payload"]["info"]["codecId"] for e in events
             if e["payload"]["type"] == "media-codec" and e["payload"]["info"]["avChannel"] == 1]
    assert audio == [4, 4]
    assert playback.stop_count == 1


@pytest.mark.parametrize("stream_fragment", [0, 1])
@pytest.mark.parametrize("with_audio, dropped_audio, download_wire,native_requested,large_video,reporter_codecs", [
    (False, False, None, False, False, False), (True, False, None, False, False, False),
    (False, True, None, False, False, False),
    (True, False, (11, 0), True, False, False), (True, False, (100, 8), True, False, False),
    (True, False, (100, 16), True, False, False),
    (True, False, None, True, False, False), (False, False, None, True, False, False),
    (True, False, (11, 0), True, True, False), (True, False, (100, 8), True, True, False),
    (True, False, (100, 16), True, True, False),
    (True, False, (100, 8), True, False, True),
])
def test_media_sync_keeps_sequential_downloads_inside_selected_fragments(
    tmp_path, monkeypatch, caplog, with_audio, dropped_audio, download_wire, native_requested, large_video, stream_fragment,
    reporter_codecs,
    tcp_probe=False,
):
    import hashlib
    import subprocess
    from types import SimpleNamespace
    import av

    def picture_hash(frame):
        digest = hashlib.sha256()
        for plane in frame.planes:
            pixels = bytes(plane)
            for row in range(plane.height):
                offset = row * plane.line_size
                digest.update(pixels[offset:offset + plane.width])
        return digest.digest()

    from custom_components.tuya_recordings import client as module
    from custom_components.tuya_recordings.lib.commands import CameraCommandQueue
    from custom_components.tuya_recordings.lib.native_playback import NativePlaybackSessionRunner
    from custom_components.tuya_recordings.lib.native_relay_playback import (
        NativePlaybackCompleted,
        NativeRelayPlaybackSession,
    )
    from custom_components.tuya_recordings.lib.native_simple import NativeSimpleCommandDecoder
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.direct_session import DirectSession
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.crypto import encrypt_record
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.kcp_segment import (
        CMD_PUSH,
        build_segment,
    )

    video_format = "hevc" if reporter_codecs else "h264"
    raw = tmp_path / f"source.{video_format}"
    source_filter = (
        "nullsrc=size=1280x720:rate=5:duration=1,geq=lum='random(1)*255':cb='random(2)*255':cr='random(3)*255'"
        if large_video else "testsrc=size=160x90:rate=5:duration=1"
    )
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    source_filter, "-pix_fmt", "yuv420p",
                    "-c:v", "libx265" if reporter_codecs else "libx264", "-qp", "0" if large_video else "23",
                    "-bf", "0", "-y", str(raw)],
                   check=True, timeout=20)
    with av.open(str(raw), format=video_format) as source:
        packets = [bytes(packet) for packet in source.demux(video=0) if packet.size]
    assert len(packets) == 5
    if large_video:
        assert max(map(len, packets)) > 1024 * 1024
    with av.open(str(raw), format=video_format) as source:
        expected_pictures = [picture_hash(frame) for frame in source.decode(video=0)]

    def packet(payload, kind, timestamp):
        frame = wire_frame(payload, frame_type=kind, codec=133 if kind == 3 else None)
        if kind == 3:
            info = frame.codec_info
            frame = replace(frame, codec_info=replace(
                info, sample_rate_index=0, channels_index=0, bit_width_index=0,
                raw=struct.pack(">6H", 133, 0, 0, 0, 0, 0) + info.raw[12:],
            ))
        return replace(frame, field_8=timestamp >> 32, field_12=timestamp & 0xFFFFFFFF,
                       timestamp_scale=1000)

    class Download(Playback):
        transport_diagnostics = "fixture-LAN"
        audio_records_received = int(dropped_audio)

        async def start(self, **kwargs):
            self.start_calls.append(kwargs)
            start = kwargs["start"]
            # Include a prior download's tail and then another recording.
            self.frames.put_nowait(packet(packets[0], 1, (start - 1800) * 1000))
            for base in (start, start + 1800):
                for index, video in enumerate(packets):
                    timestamp = base * 1000 + index * 200
                    self.frames.put_nowait(packet(video, 1, timestamp))
                    audio = bytes([base & 0xFF, 0, 0xAA, 0x2A]) * 200
                    if with_audio:
                        self.frames.put_nowait(packet(audio, 3, timestamp))
                        self.frames.put_nowait(packet(audio, 3, timestamp))

        async def receive_frame(self):
            if self.frames.empty():
                raise NativePlaybackCompleted
            return await super().receive_frame()

        async def stop(self):
            await super().stop()
            while not self.frames.empty():
                self.frames.get_nowait()

    playback = Download()
    playback.download_device_version = (1, 1)
    storage = 33554432 | (2 if download_wire else 0)
    if native_requested and not download_wire:
        storage = 0
    runtime = NativeRelayRuntimeSession(
        replace(camera_config(), skill=json.dumps({"localStorage": storage})),
        app_session=APP_SESSION,
    )

    async def run_native_download(request, event_handler):
        relay = NativeRelayPlaybackSession(
            replace(camera_config(), app_uid="uid", app_sid="sid", app_ecode="ecode"),
            {**APP_SESSION, "mobile_mqtts_url": "ssl://m1.tuyaus.com:8884"},
        )
        relay._connected = True
        relay._control = object()
        relay._ended = asyncio.get_running_loop().create_future()
        transport_writes = []
        relay._session = DirectSession(transport_writes.append)
        relay.download_device_version = (1, 1) if download_wire == (11, 0) else (1, 2)
        async def query_recordings(day):
            page = await playback.query_recordings(day)
            if download_wire == (100, 16):
                return replace(page, items=tuple(
                    replace(item, start_time=request.start, end_time=request.end,
                            encrypt=1, uuid="fixture-recording") for item in page.items
                ))
            return page

        relay.query_recordings = query_recordings
        key = bytes(range(16))
        relay._receive_key = lambda: key
        secret = "0123456789abcdef"
        if download_wire == (100, 16):
            runtime.media_secrets = SimpleNamespace(secret=lambda _: secret)

        def control(req, high, low, data):
            plain = struct.pack("<IIIHHI", 0x12345678, req, 1, high, low, len(data)) + data
            relay._on_control_record(encrypt_record(key, plain), key)

        def send(command):
            [decoded] = NativeSimpleCommandDecoder().feed(command)
            assert (decoded.high_command, decoded.low_command) == download_wire
            req = decoded.request_id
            start, end = struct.unpack_from("<2I", decoded.payload, 8)
            assert (start, end) == (request.start, request.end)
            if download_wire != (100, 16):
                control(req, *download_wire, struct.pack(
                    "<11I", 0, 20 if reporter_codecs else 18, 15, 2304, 1296,
                    129 if reporter_codecs else 133, 0, 0, int(reporter_codecs),
                    0, 3 if download_wire == (11, 0) else 1,
                ))
            else:
                control(req, *download_wire, struct.pack("<3I", 0, 0, 1))
            if tcp_probe:
                from custom_components.tuya_recordings.lib.native_command_signaling import NativeCommandSignaling
                from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.kcp_segment import (
                    CMD_WINDOW_ASK, CMD_WINDOW_TELL, parse_segments,
                )
                from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.relay_framing import (
                    media_frame, unwrap_media_frame,
                )
                signaling = NativeCommandSignaling(
                    token=None, device_id="camera", uid="uid", session_id="fixture",
                    key=key, transmit_direct=lambda _: None, on_signal=lambda _: None,
                    on_transport_control=relay._on_transport_control,
                )
                probe = build_segment(3, CMD_WINDOW_ASK, 0, 0, 0, 0, 0)
                # Feed the authenticated TCP carrier while requiring every
                # response and all actual media to use the LAN session.
                signaling._input_tcp(unwrap_media_frame(key, media_frame(key, probe)[4:]))
                replies = [segment for raw in transport_writes for segment in parse_segments(raw)]
                assert any(segment.conversation == 3 and segment.command == CMD_WINDOW_TELL
                           and segment.window > 0 and not segment.data for segment in replies)
                assert signaling._transport_controls == 1 and signaling._blocked == 0
                signaling._input_tcp(build_segment(3, CMD_PUSH, 0, 128, 0, 0, 0, b"not LAN media"))
                assert signaling._blocked == 1 and relay._download_wire_records == 0
                signaling._channel.close()
            sequence_number = 0

            def frame(kind, timestamp, data, task):
                nonlocal sequence_number
                info = b""
                if download_wire == (100, 16):
                    iv = bytes(range(16, 32))
                    info = bytearray(60)
                    struct.pack_into("<6H", info, 0, 133 if kind == 3 else 1, 0, 0, 0, 1, 0)
                    info[12:29] = b"fixture-recording"
                    info[44:60] = iv
                    padding = 16 - len(data) % 16
                    encryptor = Cipher(algorithms.AES(secret.encode()), modes.CBC(iv)).encryptor()
                    data = encryptor.update(data + bytes([padding]) * padding) + encryptor.finalize()
                wire = struct.pack("<HHIQIIII", kind, bool(info), len(data), timestamp, 0, 0, task, 0) + info + data
                segments = []
                for offset in range(0, len(wire), 900):
                    # Native ikcp_parse_data decrypts each PUSH before its
                    # byte-stream reader sees the ordered frame bytes.
                    chunk = wire[offset:offset + 900]
                    iv = sequence_number.to_bytes(16, "little")
                    padding = 16 - len(chunk) % 16
                    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
                    transport_record = iv + encryptor.update(chunk + bytes([padding]) * padding) + encryptor.finalize()
                    segments.append(build_segment(
                        3, CMD_PUSH, stream_fragment, 128, 0, sequence_number, 0,
                        transport_record,
                    ))
                    sequence_number += 1
                for offset in range(0, len(segments), 2):
                    pair = segments[offset:offset + 2]
                    for segment in reversed(pair):
                        relay._session.input_segment(segment)
                    relay._session.input_segment(pair[0])

            frame(1, start * 1000, packets[0], req + 0x10000)
            for index, video in enumerate(packets):
                timestamp = start * 1000 + index * 200
                frame(1, timestamp, video, req)
                audio = bytes([start & 0xFF, 0, 0xAA, 0x2A]) * 200
                frame(3, timestamp, audio, req)
                frame(3, timestamp, audio, req)
            reply = (11, 1) if download_wire == (11, 0) else download_wire
            control(req + 0x10000, *reply, struct.pack("<3I", 0, 1, 3))
            assert not relay._playback_complete.is_set()
            control(req, *reply, struct.pack("<3I", 0, 1, 3))
            assert relay._playback_complete.is_set()

        relay._send_control = send
        try:
            await runtime._stream_connected(relay, request, event_handler)
        finally:
            await relay._session.async_close()

    def start_playback(request, event_handler):
        if download_wire:
            asyncio.run(run_native_download(request, event_handler))
        else:
            asyncio.run(runtime._stream_connected(playback, request, event_handler))

    def receive(_dev, _config, _auth, start, end, output, **kwargs):
        NativePlaybackSessionRunner(start_playback).receive_clip(
            start, end, output, native_download=native_requested,
            catalog_day=date(2026, 1, 1) if download_wire == (100, 16) else None,
        )

    monkeypatch.setattr(module, "CAMERA_COMMANDS", CameraCommandQueue())
    monkeypatch.setattr(module, "MEDIA_SYNC_INTER_ATTEMPT_DELAY", 0)
    client = module.TuyaRecordingsClient({"media_sync_enabled": True}, media_storage_path=tmp_path / "library")
    monkeypatch.setattr(client, "_backend", SimpleNamespace(clip_playback_available=True, receive_clip=receive))
    monkeypatch.setattr(client, "_clip_playback_metadata", lambda *args: {})
    monkeypatch.setattr(client, "refresh_recent_recordings", lambda: {
        "cameras": [{"devId": "camera", "clips": [{"start": start, "end": start + 1} for start in (10000, 11800)]}],
    })
    monkeypatch.setattr(client, "cleanup_cached_media", lambda *args: {})
    with caplog.at_level("DEBUG"):
        result = client.sync_recordings()
    if native_requested:
        assert f"local_storage={storage}" in caplog.text
        assert f"route={'dedicated_download' if download_wire else 'sd_playback'}" in caplog.text
    if dropped_audio:
        assert result["downloaded"] == 0 and result["failed"] == 1
        assert not client.clip_path("camera", 11800, 11801).exists()
        assert playback.stop_count == 1
        return
    assert result["downloaded"] == 2 and result["failed"] == 0
    if not download_wire:
        assert len(playback.start_calls) == playback.stop_count == 2
    for start in (10000, 11800):
        output = client.clip_path("camera", start, start + 1)
        with av.open(str(output)) as saved:
            pictures = list(saved.decode(video=0))
            assert len(pictures) == 5
            assert [picture_hash(frame) for frame in pictures] == expected_pictures
            assert (pictures[0].width, pictures[0].height) == ((1280, 720) if large_video else (160, 90))
            assert [float(frame.pts * frame.time_base) for frame in pictures] == pytest.approx(
                [0, 0.2, 0.4, 0.6, 0.8], abs=0.001,
            )
        with av.open(str(output)) as saved:
            if with_audio:
                assert sum(frame.samples for frame in saved.decode(audio=0)) > 0
        with av.open(str(output)) as saved:
            assert saved.streams.video[0].codec_context.name == video_format
            if with_audio:
                assert saved.streams.audio[0].codec_context.name == ("pcm_s16le" if reporter_codecs else "pcm_mulaw")
                assert b"".join(bytes(packet) for packet in saved.demux(audio=0) if packet.size) == (
                    bytes([start & 0xFF, 0, 0xAA, 0x2A]) * 400 * 5
                )
            else:
                assert not saved.streams.audio


@pytest.mark.parametrize("route", [(11, 0), (100, 8), (100, 16)])
def test_media_sync_download_window_probe_over_tcp_keeps_media_on_lan(tmp_path, monkeypatch, caplog, route):
    test_media_sync_keeps_sequential_downloads_inside_selected_fragments(
        tmp_path, monkeypatch, caplog, with_audio=True, dropped_audio=False,
        download_wire=route, native_requested=True, large_video=False,
        stream_fragment=1, reporter_codecs=route == (100, 8), tcp_probe=True,
    )


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("interactive", [False, True])
def test_fresh_catalog_start_and_camera_completion(empty, interactive):
    from custom_components.tuya_recordings.lib.native_relay_playback import NativePlaybackCompleted

    class CompletingPlayback(Playback):
        transport_diagnostics = "fixture-direct-LAN"

        async def start(self, **kwargs):
            assert self.queries == [date(2026, 11, 12)]
            await super().start(**kwargs)
            if empty:
                while not self.frames.empty():
                    self.frames.get_nowait()

        async def receive_frame(self):
            if self.frames.empty():
                raise NativePlaybackCompleted
            return await super().receive_frame()

    playback = CompletingPlayback()
    runtime = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION)
    request = NativePlaybackRequest(start=100, end=110, catalog_day=date(2026, 11, 12))
    events = []
    operation = (runtime._interactive_connected(playback, request, events.append, queue.Queue())
                 if interactive else runtime._stream_connected(playback, request, events.append))
    if empty:
        with pytest.raises(NativeRelayRuntimeError, match="completed SD playback before delivering"):
            asyncio.run(asyncio.wait_for(operation, 1))
        assert not any(event["payload"]["type"] == "finished" for event in events)
    else:
        asyncio.run(asyncio.wait_for(operation, 1))
        assert events[-1]["payload"]["type"] == "finished"
    assert playback.stop_count == 1


def test_fresh_catalog_rejects_missing_position_without_starting_playback():
    playback = Playback()
    runtime = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION)
    request = NativePlaybackRequest(start=200, end=210, catalog_day=date(2026, 11, 12))
    with pytest.raises(NativeRelayRuntimeError, match="fresh SD catalog does not contain"):
        asyncio.run(runtime._stream_connected(playback, request, lambda event: None))
    assert playback.start_calls == []
    assert playback.queries == [request.catalog_day]


def test_fresh_catalog_preserves_position_and_updates_bounds_and_encryption():
    from custom_components.tuya_recordings.lib.native_v4 import NativeV4CatalogPage, NativeV4Recording

    class Catalog(Playback):
        async def query_recordings(self, day):
            self.queries.append(day)
            return NativeV4CatalogPage(1, 0, "", 1, 1, 1, (
                NativeV4Recording(102, 108, encrypt=1, uuid="fresh-secret-id"),
            ))

    playback = Catalog()
    runtime = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION)
    request = NativePlaybackRequest(start=100, end=110, play_time=105, catalog_day=date(2026, 11, 12))
    prepared = asyncio.run(runtime._prepare_playback_request(playback, request, {}))
    assert (prepared.start, prepared.end, prepared.position) == (102, 108, 105)
    assert prepared.encrypted and prepared.encryption_uuid == "fresh-secret-id"
    assert json.loads(prepared.fragments_json) == {"fragments": [{"start": 102, "end": 108}]}
    assert playback.queries == [request.catalog_day]


@pytest.mark.parametrize("cancel", [False, True])
def test_playback_catalog_timeout_or_cancel_does_not_send_start(cancel):
    class Catalog(Playback):
        transport_diagnostics = "fixture-LAN-catalog"

        async def query_recordings(self, day):
            await asyncio.Event().wait()

    playback = Catalog()
    cancelled = threading.Event()
    if cancel:
        cancelled.set()
    runtime = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION,
                                        signaling_timeout=0.01, cancel_event=cancelled)
    request = NativePlaybackRequest(start=100, end=110, catalog_day=date(2026, 11, 12))
    with pytest.raises(NativeRelayRuntimeError, match="cancelled" if cancel else "catalog timed out"):
        asyncio.run(runtime._stream_connected(playback, request, lambda event: None))
    assert playback.start_calls == []


@pytest.mark.parametrize("next_day", [12, 13])
@pytest.mark.parametrize("missing_position", [False, True])
def test_catalog_is_reused_for_seeks_and_new_ranges_are_queried_only_after_stop(next_day, missing_position):
    from custom_components.tuya_recordings.lib.native_v4 import NativeV4CatalogPage, NativeV4Recording

    class Timeline(Playback):
        def __init__(self):
            super().__init__()
            self.operations = []

        async def query_recordings(self, day):
            assert not self._playback_started
            self.operations.append(("query", day.day))
            start = 100 if missing_position or sum(op[0] == "query" for op in self.operations) == 1 else 200
            return NativeV4CatalogPage(1, 0, "", 1, 1, 1, (NativeV4Recording(start, start + 10),))

        async def start(self, **kwargs):
            self.operations.append(("start", kwargs["play_time"]))
            await super().start(**kwargs)

        async def seek(self, **kwargs):
            self.operations.append(("seek", kwargs["play_time"]))

        async def stop(self):
            self.operations.append(("stop", None))
            await super().stop()

    playback = Timeline()
    runtime = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION)
    request = NativePlaybackRequest(start=100, end=110, catalog_day=date(2026, 11, 12))
    commands = queue.Queue()
    commands.put(("seek", replace(request, play_time=105)))
    # Pause breaks seek coalescing, allowing both seeks to be exercised.
    commands.put(("pause", None))
    commands.put(("seek", replace(request, start=200, end=210, play_time=205, catalog_day=date(2026, 11, next_day), seek_id=7)))
    commands.put(("stop", None))
    playback.pause = lambda: asyncio.sleep(0)
    events = []
    asyncio.run(runtime._interactive_connected(playback, request, events.append, commands))
    assert playback.operations == [
        ("query", 12), ("start", 100), ("seek", 105), ("stop", None),
        ("query", next_day), ("start", 105 if missing_position else 205), ("stop", None),
    ]
    recovery = [event["payload"]["info"] for event in events if (event["payload"].get("info") or {}).get("recovered_seek")]
    assert [info["recovered_seek"] for info in recovery] == ([7] if missing_position else [])


@pytest.mark.parametrize("kind", ["clip", "timeline", "day", "month", "events", "thumbnail"])
@pytest.mark.parametrize("manual", [False, True])
def test_worker_only_enables_offer_resends_for_manual_camera_requests(kind, manual):
    from custom_components.tuya_recordings.lib.commands import on_demand_offer_retries

    calls = []

    class Playback:
        async def connect(self, **kwargs):
            calls.append(kwargs)
            raise ValueError("fixture stops after connect")

        async def close(self):
            pass

    worker = NativeRelayPlaybackWorker(
        camera_config(), APP_SESSION, playback_factory=lambda *args: Playback()
    )
    deadlines = []
    original_wait = worker._wait_for_work
    async def record_wait(operation, work, **kwargs):
        deadlines.append(kwargs.get("timeout"))
        return await original_wait(operation, work, **kwargs)
    worker._wait_for_work = record_wait
    request = NativePlaybackRequest(start=100, end=110)
    try:
        with on_demand_offer_retries() if manual else nullcontext():
            with pytest.raises(ValueError, match="fixture stops after connect"):
                if kind == "clip":
                    worker.stream(request, lambda _: None, None)
                elif kind == "timeline":
                    worker.interactive_stream(request, lambda _: None, queue.Queue(), None)
                elif kind == "thumbnail":
                    worker.thumbnail(100, 110, None)
                else:
                    worker.catalog([date(2026, 11, 3)], None, events=kind == "events", months=kind == "month")
        assert calls == [{
            "media": kind in {"clip", "timeline"},
            "allow_wake": True,
            **({"retry_offer": True} if manual and kind != "thumbnail" else {}),
        }]
        from custom_components.tuya_recordings.lib.native_relay_playback import WAKE_SLOT_TIMEOUT_SECONDS
        assert deadlines == [worker._command_timeout + 60 + WAKE_SLOT_TIMEOUT_SECONDS]
    finally:
        worker.close()
        assert worker.wait_closed(2)


def test_worker_failed_cleanup_blocks_reconnect_until_explicit_disconnect():
    from custom_components.tuya_recordings.lib.commands import CAMERA_COMMANDS, CameraWorkBusy

    calls = []

    class Playback:
        async def connect(self, **kwargs):
            calls.append("connect")

        async def query_recordings(self, day):
            raise ValueError("catalog failed")

        async def close(self):
            calls.append("close")
            if calls.count("close") == 1:
                raise RuntimeError("close failed")

    worker = NativeRelayPlaybackWorker(
        camera_config(), APP_SESSION, playback_factory=lambda *args: Playback()
    )
    try:
        with pytest.raises(ValueError, match="catalog failed"):
            worker.catalog([date(2026, 11, 3)], None)
        with pytest.raises(CameraWorkBusy, match="cleanup"):
            with CAMERA_COMMANDS.slot():
                pytest.fail("unsafe camera command was admitted")
        with pytest.raises(NativeRelayRuntimeError, match="did not close"):
            worker.catalog([date(2026, 11, 3)], None)
        assert calls.count("connect") == 1
        worker.disconnect()
        assert worker._unfinished_transport is None
        with CAMERA_COMMANDS.slot():
            pass
    finally:
        worker.close()
        worker.wait_closed(2)
        CAMERA_COMMANDS.clear_quarantine(worker)


def test_one_shot_cleanup_failure_is_not_reported_as_closed():
    from custom_components.tuya_recordings.lib.commands import CAMERA_COMMANDS, CameraWorkBusy

    class Playback:
        async def connect(self, **kwargs):
            pass

        async def download_thumbnail(self, **kwargs):
            return b"jpeg"

        async def close(self):
            raise OSError("close failed")

    runtime = NativeRelayRuntimeSession(
        camera_config(), APP_SESSION, playback_factory=lambda *args: Playback()
    )
    try:
        with pytest.raises(OSError, match="close failed"):
            asyncio.run(runtime._download_thumbnail(1, 2))
        assert runtime._unfinished_transport is not None
        with pytest.raises(NativeRelayRuntimeError, match="cleanup incomplete"):
            runtime.close()
        assert not runtime._closed
        with pytest.raises(CameraWorkBusy, match="cleanup"):
            with CAMERA_COMMANDS.slot():
                pytest.fail("unsafe camera command admitted")
    finally:
        CAMERA_COMMANDS.clear_quarantine(runtime._cleanup_owner)
APP_SESSION = {
    "sid": "sid",
    "ecode": "ecode",
    "uid": "uid",
    "partner_identity": "partner",
    "mobile_mqtts_url": "mqtt.example.test",
    "device_fingerprint": "fingerprint",
}


def test_pool_close_reports_unfinished_worker():
    from unittest.mock import Mock

    pool = NativeRelayRuntimePool(APP_SESSION)
    worker = Mock()
    worker.wait_closed.return_value = False
    pool._workers["camera"] = worker
    with pytest.raises(NativeRelayRuntimeError, match="did not stop"):
        pool.close()
    worker.close.assert_called_once()
    assert pool._workers["camera"] is worker
    worker.wait_closed.return_value = True
    pool.close()
    assert not pool._workers


def test_pool_rejects_unimplemented_transport_before_starting_worker():
    pool = NativeRelayRuntimePool(APP_SESSION)
    with pytest.raises(NativeRelayRuntimeError, match="P2P type 4"):
        pool.session(replace(camera_config(), p2p_type=8), None)
    assert not pool._workers
    pool.close()


def test_month_inventory_uses_metadata_worker_without_starting_media():
    class MonthPlayback(Playback):
        async def query_recording_days(self, month):
            return [month.replace(day=2), month.replace(day=28)]

    playback = MonthPlayback()
    worker = NativeRelayPlaybackWorker(camera_config(), APP_SESSION,
        playback_factory=lambda *args, **kwargs: playback)
    try:
        result = worker.catalog([date(2025, 1, 1)], None, months=True)
        assert result == [(date(2025, 1, 1), [{"date": "2025-01-02"}, {"date": "2025-01-28"}])]
        assert playback.connect_modes == [False]
        assert playback.start_calls == []
    finally:
        worker.close()
        assert worker.wait_closed(2)


def test_repeated_pool_lifecycle_recovers_after_failed_and_cancelled_connections():
    instances = []
    action = "catalog"
    cancellation = None
    pool = NativeRelayRuntimePool(APP_SESSION)

    class LifecyclePlayback(ReusablePlayback):
        async def connect(self, **kwargs):
            assert kwargs.get("allow_wake") is True
            assert all(item.closed for item in instances if item is not self)
            if action == "cancel":
                cancellation.set()
                await asyncio.Event().wait()
            if action == "fail":
                raise NativeRelayRuntimeError("fixture peer refused connection")
            await super().connect(**kwargs)

        async def query_recording_days(self, month):
            return [month.replace(day=2)]

    def factory(*args):
        value = LifecyclePlayback()
        instances.append(value)
        return value

    pool._playback_factory = factory
    config = camera_config()
    workers = []
    try:
        for cycle in range(3):
            config = replace(config, trace_id=f"lifecycle-{cycle}")
            for action in ("catalog", "cancel", "catalog", "fail", "month", "events", "timeline", "catalog"):
                cancellation = threading.Event()
                session = pool.session(config, cancellation)
                worker = session.command_worker
                if worker not in workers:
                    workers.append(worker)
                    assert all(not old._thread.is_alive() for old in workers[:-1])
                try:
                    if action in {"cancel", "fail"}:
                        with pytest.raises(NativeRelayRuntimeError, match="cancelled|refused"):
                            session.recordings_for_day(date(2026, 11, 12))
                    elif action == "month":
                        assert session.recording_days_for_month(date(2026, 11, 1)) == [date(2026, 11, 2)]
                    elif action == "events":
                        assert session.event_recordings_for_day(date(2026, 11, 12))
                    elif action == "timeline":
                        commands = queue.Queue()
                        commands.put(("stop", None))
                        session.start_interactive_playback_stream(
                            NativePlaybackRequest(start=100, end=110), commands, lambda event: None,
                        )
                    else:
                        assert session.recordings_for_day(date(2026, 11, 12))
                finally:
                    session.close()
                assert all(item.closed for item in instances)
                assert not getattr(worker, "_unfinished_transport", None)
    finally:
        pool.close()
    assert len(instances) == 24
    assert all(not worker._thread.is_alive() for worker in workers)


@pytest.mark.parametrize("worker_type", [NativeRelayStreamWorker, NativeRelayPlaybackWorker])
def test_stream_connection_cancellation_closes_the_transport(worker_type):
    cancelled = threading.Event()
    class Connecting(ReusablePlayback):
        async def connect(self, **kwargs):
            assert kwargs.get("allow_wake") is True
            cancelled.set()
            await asyncio.Event().wait()
    transport = Connecting()
    worker = worker_type(camera_config(), APP_SESSION, playback_factory=lambda *args: transport)
    try:
        with pytest.raises(NativeRelayRuntimeError, match="cancelled"):
            worker.stream(NativePlaybackRequest(start=100, end=110), lambda event: None, cancelled)
        assert transport.closed
    finally:
        worker.close()
        assert worker.wait_closed(2)


@pytest.mark.parametrize("event_catalog", [False, True])
def test_one_shot_catalog_cancels_connection_and_releases_transport(event_catalog):
    cancellation = threading.Event()
    class Connecting(ReusablePlayback):
        async def connect(self, **kwargs):
            assert kwargs.get("allow_wake") is True
            cancellation.set()
            await asyncio.Event().wait()
    transport = Connecting()
    session = NativeRelayRuntimeSession(
        camera_config(), app_session=APP_SESSION, cancel_event=cancellation,
        playback_factory=lambda *args: transport,
    )
    query = session.event_recordings_for_day if event_catalog else session.recordings_for_day
    with pytest.raises(NativeRelayRuntimeError, match="cancelled"):
        query(date(2026, 11, 12))
    assert transport.closed
    session.close()


def camera_config():
    return NativeCameraSessionConfig(
        dev_id="camera-device",
        local_key="0123456789abcdef",
        camera_password="password",
        token=json.dumps(TOKEN),
        skill=json.dumps({"localStorage": 33554432}),
        p2p_type=4,
        trace_id="trace",
        p2p_id="camera-device",
        local_id="user-id",
        config_json='{"pv":"2.3"}',
    )


def wire_frame(payload, *, frame_type, codec=None):
    info = b""
    flag = 0
    if codec is not None:
        flag = 1
        info = struct.pack(">6H", codec, 8, 1, 1, 0, 0) + bytes(
            PLAYBACK_CODEC_INFO_BYTES - 12
        )
    wire = struct.pack(">HH7I", frame_type, flag, len(payload), 0, 100000, 3, 4, 5, 6)
    return NativePlaybackStreamParser().feed(wire + info + payload)[0]


def encrypted_wire_frame(payload, *, frame_type, codec, uuid, secret, iv):
    padding = 16 - len(payload) % 16
    padded = payload + bytes([padding]) * padding
    encryptor = Cipher(
        algorithms.AES(secret.encode()[:16]), modes.CBC(iv)
    ).encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()
    info = bytearray(PLAYBACK_CODEC_INFO_BYTES)
    struct.pack_into(">6H", info, 0, codec, 8, 1, 1, 1, 0)
    info[12 : 12 + len(uuid)] = uuid.encode()
    info[44:60] = iv
    wire = struct.pack(">HH7I", frame_type, 1, len(encrypted), 0, 100000, 3, 4, 5, 6)
    return NativePlaybackStreamParser().feed(wire + bytes(info) + encrypted)[0]


class Playback:
    local_cid = "local-cid"

    def __init__(self):
        self.frames = asyncio.Queue()
        self.started = None
        self.start_calls = []
        self.stop_count = 0
        self._playback_started = False
        self.closed = False
        self.queries = []
        self.event_queries = []
        self.thumbnails = []
        self.connect_modes = []

    async def connect(self, *, media=True, allow_wake=False, retry_offer=False):
        self.connected = True
        self.connect_modes.append(media)

    async def start(self, **kwargs):
        self.started = kwargs
        self.start_calls.append(kwargs)
        self._playback_started = True
        self.frames.put_nowait(
            wire_frame(
                b"\x00\x00\x00\x01\x67s"
                b"\x00\x00\x00\x01\x68p"
                b"\x00\x00\x00\x01\x65v",
                frame_type=1,
            )
        )
        self.frames.put_nowait(wire_frame(b"aac", frame_type=3, codec=4))
        timestamp = kwargs["play_time"] * 1000
        for _ in range(self.frames.qsize()):
            packet = self.frames.get_nowait()
            self.frames.put_nowait(replace(packet, field_8=timestamp >> 32, field_12=timestamp & 0xFFFFFFFF))

    async def stop(self):
        self._playback_started = False
        self.stop_count += 1

    async def query_recordings(self, day):
        from custom_components.tuya_recordings.lib.native_v4 import (
            NativeV4CatalogPage,
            NativeV4Recording,
        )

        self.query = day
        self.queries.append(day)
        return NativeV4CatalogPage(
            response_id=2,
            status=0,
            error_message="",
            total_pages=1,
            total_files=1,
            page=1,
            items=(NativeV4Recording(100, 110, event_type=2),),
        )

    async def query_event_recordings(self, day):
        self.event_queries.append(day)
        from custom_components.tuya_recordings.lib.native_v4 import NativeV4CatalogPage, NativeV4Recording
        return NativeV4CatalogPage(2, 0, "", 1, 1, 1, (NativeV4Recording(100, 110, event_type=2),))

    async def download_thumbnail(self, *, start, end):
        self.thumbnails.append((start, end))
        return b"\xff\xd8image\xff\xd9"

    async def receive_frame(self):
        return await self.frames.get()

    async def close(self):
        self.closed = True


class ReusablePlayback(Playback):
    instances = []

    def __init__(self):
        super().__init__()
        self._playback_started = False
        self.connect_count = 0
        self.start_count = 0
        type(self).instances.append(self)

    async def connect(self, *, media=True, allow_wake=False):
        self.connect_count += 1
        self.connect_modes.append(media)

    async def start(self, **kwargs):
        self._playback_started = True
        self.start_count += 1
        await super().start(**kwargs)

    async def stop(self):
        await super().stop()


class FailedConnectPlayback(ReusablePlayback):
    async def connect(self, *, media=True, allow_wake=False):
        self.connect_count += 1
        self.connect_modes.append(media)
        raise RuntimeError("no answer")


class DirectThumbnailPlayback(ReusablePlayback):
    async def download_thumbnail(self, *, start, end):
        self.thumbnails.append((start, end))
        return b"\xff\xd8image\xff\xd9"


class DelayedThumbnailErrorPlayback(ReusablePlayback):
    async def download_thumbnail(self, *, start, end):
        self.thumbnails.append((start, end))
        await asyncio.sleep(0.02)
        raise RuntimeError("thumbnail transport diagnostics")


class ReusesAudioCodecPlayback(Playback):
    async def start(self, **kwargs):
        self.started = kwargs
        self.frames.put_nowait(wire_frame(b"\x00\x00\x00\x01\x65v", frame_type=1))
        self.frames.put_nowait(wire_frame(b"aac-one", frame_type=3, codec=4))
        self.frames.put_nowait(wire_frame(b"aac-two", frame_type=3))


class HangingCatalogPlayback(Playback):
    transport_diagnostics = "frames=0xf4:2,0xf5:3, segments=0, decode_failures=0"

    async def query_recordings(self, day):
        await asyncio.Event().wait()


class HangingMediaPlayback(Playback):
    transport_diagnostics = (
        "transport=direct-ice, relay=disabled, session=(routed=0:0x81=4), "
        "control=(records=2,json_types=playback.record.view.control.resp=1)"
    )

    async def start(self, **kwargs):
        self.started = kwargs


class BlockingConnectPlayback(Playback):
    def __init__(self):
        super().__init__()
        self.connect_started = threading.Event()

    async def connect(self, *, media=True, allow_wake=False):
        self.connect_started.set()
        self.connect_modes.append(media)
        await asyncio.Event().wait()


class CancelDuringConnectPlayback(Playback):
    def __init__(self, cancel):
        super().__init__()
        self.cancel = cancel

    async def connect(self, *, media=True, allow_wake=False):
        self.connect_modes.append(media)
        self.cancel.set()
        await asyncio.sleep(0.2)


class EncryptedPlayback(Playback):
    uuid = "clip-uuid"
    secret = "0123456789abcdef-extra"

    async def start(self, **kwargs):
        self.started = kwargs
        self.frames.put_nowait(
            encrypted_wire_frame(
                b"\x00\x00\x00\x01\x65video",
                frame_type=1,
                codec=1,
                uuid=self.uuid,
                secret=self.secret,
                iv=bytes(range(16)),
            )
        )
        self.frames.put_nowait(
            encrypted_wire_frame(
                b"aac",
                frame_type=3,
                codec=4,
                uuid=self.uuid,
                secret=self.secret,
                iv=bytes(range(16, 32)),
            )
        )


class EncryptedCatalogPlayback(Playback):
    async def query_recordings(self, day):
        from custom_components.tuya_recordings.lib.native_v4 import (
            NativeV4CatalogPage,
            NativeV4Recording,
        )

        self.queries.append(day)
        return NativeV4CatalogPage(
            response_id=2,
            status=0,
            error_message="",
            total_pages=1,
            total_files=1,
            page=1,
            items=(
                NativeV4Recording(
                    100,
                    110,
                    encrypt=1,
                    uuid="clip-uuid",
                    encrypt_md5="digest",
                ),
            ),
        )


def test_streams_each_clip_as_one_continuous_camera_request():
    playback = Playback()
    events = []
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        end_idle_timeout=0.01,
        playback_factory=lambda *args, **kwargs: playback,
        clock=lambda: 1000.0,
    )

    session.start_playback_stream(
        NativePlaybackRequest(
            start=100,
            end=110,
            media_format=NativeMediaFormat.RAW_PACKETS,
        ),
        events.append,
    )

    assert [event["payload"]["type"] for event in events] == [
        "started",
        "media-codec",
        "media-codec",
        "finished",
    ]
    assert playback.start_calls == [
        {
            "start": 100,
            "end": 110,
            "play_time": 100,
            "encrypted": False,
            "fragments_json": "",
            "play_mode_supported": False,
        },
    ]
    assert playback.stop_count == 1
    assert playback.queries == []
    assert playback.closed is True


def test_worker_switches_clips_on_one_connected_transport():
    ReusablePlayback.instances.clear()
    worker = NativeRelayStreamWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: ReusablePlayback(),
        end_idle_timeout=0.01,
    )
    events = []

    for start in (100, 120):
        worker.stream(
            NativePlaybackRequest(
                start=start,
                end=start + 10,
                media_format=NativeMediaFormat.RAW_PACKETS,
            ),
            events.append,
            None,
        )

    assert len(ReusablePlayback.instances) == 1
    playback = ReusablePlayback.instances[0]
    assert playback.connect_count == 1
    assert playback.connect_modes == [True]
    assert playback.start_count == 2
    assert playback.stop_count == 2
    assert [
        event["payload"]["type"]
        for event in events
        if event["payload"]["type"] in {"started", "finished"}
    ] == ["started", "finished", "started", "finished"]
    worker.close()
    worker._thread.join(2)
    assert not worker._thread.is_alive()
    assert playback.closed is True


def test_stream_worker_close_interrupts_active_camera_frame_wait():
    """Retiring a one-shot worker must not leave a camera stream behind."""

    class BlockingStreamPlayback(Playback):
        def __init__(self):
            super().__init__()
            self.playback_started = threading.Event()

        async def start(self, **kwargs):
            self.started = kwargs
            self.start_calls.append(kwargs)
            self._playback_started = True
            self.playback_started.set()

    playback = BlockingStreamPlayback()
    worker = NativeRelayStreamWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: playback,
        end_idle_timeout=0.01,
    )
    failures = []

    def play() -> None:
        try:
            worker.stream(
                NativePlaybackRequest(
                    start=100,
                    end=110,
                    media_format=NativeMediaFormat.RAW_PACKETS,
                ),
                lambda event: None,
                None,
            )
        except Exception as err:  # noqa: BLE001 - cross-thread assertion
            failures.append(err)

    active = threading.Thread(target=play)
    active.start()
    assert playback.playback_started.wait(1)
    worker.close()
    active.join(2)

    assert not active.is_alive()
    assert worker.wait_closed(2)
    assert len(failures) == 1
    assert isinstance(failures[0], NativeRelayRuntimeError)
    assert "cancelled" in str(failures[0])
    assert playback.stop_count == 1
    assert playback.closed is True


def test_worker_treats_completed_thumbnail_as_graceful_playback_stop():
    class ThumbnailPlayback(ReusablePlayback):
        async def start(self, **kwargs):
            self.frames = asyncio.Queue()
            await super().start(**kwargs)

    ThumbnailPlayback.instances.clear()
    worker = NativeRelayStreamWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: ThumbnailPlayback(),
        end_idle_timeout=0.01,
    )

    def stop_after_video(event):
        info = event["payload"].get("info") or {}
        if event["payload"]["type"] == "media-codec" and info.get("avChannel") == 0:
            raise NativeThumbnailReady

    request = NativePlaybackRequest(
        start=100,
        end=110,
        media_format=NativeMediaFormat.RAW_PACKETS,
    )
    worker.stream(request, stop_after_video, None)
    worker.stream(replace(request, start=120, end=130), lambda event: None, None)

    assert len(ThumbnailPlayback.instances) == 1
    playback = ThumbnailPlayback.instances[0]
    assert playback.connect_count == 1
    assert playback.start_count == 2
    assert playback.stop_count == 2
    worker.close()
    assert worker.wait_closed(2)


def test_worker_downloads_thumbnails_sequentially_on_one_transport():
    ReusablePlayback.instances.clear()

    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: DirectThumbnailPlayback(),
        end_idle_timeout=0.01,
    )

    first = worker.thumbnail(100, 110, None)
    second = worker.thumbnail(120, 130, None)

    assert first == b"\xff\xd8image\xff\xd9"
    assert second == b"\xff\xd8image\xff\xd9"
    assert len(DirectThumbnailPlayback.instances) == 1
    playback = DirectThumbnailPlayback.instances[0]
    assert playback.connect_count == 1
    assert playback.connect_modes == [False]
    assert playback.start_count == 0
    assert playback.stop_count == 0
    assert playback.thumbnails == [(100, 110), (120, 130)]
    worker.close()
    worker._thread.join(2)
    assert not worker._thread.is_alive()
    assert playback.closed is True
    with pytest.raises(NativeRelayRuntimeError, match="worker is closed"):
        worker.thumbnail(140, 150, None)


def test_worker_preserves_thumbnail_transport_error_at_inner_deadline():
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: DelayedThumbnailErrorPlayback(),
        command_timeout=0.01,
    )

    with pytest.raises(RuntimeError, match="thumbnail transport diagnostics"):
        worker.thumbnail(100, 110, None)

    worker.close()
    assert worker.wait_closed(2)


def test_worker_reuses_catalog_session_for_companion_thumbnail():
    ReusablePlayback.instances.clear()
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: DirectThumbnailPlayback(),
        end_idle_timeout=0.01,
    )
    day = date(2026, 9, 17)

    catalog = worker.catalog([day], None)
    image = worker.thumbnail(100, 110, None)

    assert catalog[0][0] == day
    assert catalog[0][1][0]["start_time"] == 100
    assert image == b"\xff\xd8image\xff\xd9"
    assert len(DirectThumbnailPlayback.instances) == 1
    playback = DirectThumbnailPlayback.instances[0]
    assert playback.connect_count == 1
    assert playback.connect_modes == [False]
    assert playback.queries == [day]
    assert playback.thumbnails == [(100, 110)]
    worker.close()
    worker._thread.join(2)
    assert not worker._thread.is_alive()


def test_runtime_downloads_thumbnail_without_media_playback():
    playback = Playback()
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_factory=lambda *args, **kwargs: playback,
    )

    image = session.download_thumbnail(100, 110)

    assert image == b"\xff\xd8image\xff\xd9"
    assert playback.thumbnails == [(100, 110)]
    assert playback.started is None
    assert playback.connect_modes == [True]
    assert playback.closed is True


def test_low_level_runtime_leaves_thumbnail_capability_policy_to_backend():
    playback = Playback()
    session = NativeRelayRuntimeSession(
        replace(camera_config(), skill=json.dumps({"localStorage": 0})),
        app_session=APP_SESSION,
        playback_factory=lambda *args, **kwargs: playback,
    )

    image = session.download_thumbnail(100, 110)

    assert image == b"\xff\xd8image\xff\xd9"
    assert playback.thumbnails == [(100, 110)]


def test_worker_rejects_cancelled_thumbnail_before_opening_transport():
    cancel = threading.Event()
    cancel.set()
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("cancelled work opened a camera transport")
        ),
    )

    with pytest.raises(NativeRelayRuntimeError, match="cancelled"):
        worker.thumbnail(100, 110, cancel)

    worker.close()
    worker._thread.join(2)
    assert not worker._thread.is_alive()


def test_worker_close_cancels_active_connect_and_drains_queued_work():
    playback = BlockingConnectPlayback()
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: playback,
    )
    failures = []

    def download(start):
        try:
            worker.thumbnail(start, start + 10, None)
        except Exception as err:  # noqa: BLE001 - thread transports the failure
            failures.append(err)

    active = threading.Thread(target=download, args=(100,))
    queued = threading.Thread(target=download, args=(120,))
    active.start()
    assert playback.connect_started.wait(1)
    queued.start()
    time.sleep(0.05)

    worker.close()
    active.join(2)
    queued.join(2)
    worker._thread.join(2)

    assert not active.is_alive()
    assert not queued.is_alive()
    assert not worker._thread.is_alive()
    assert len(failures) == 2
    assert all(isinstance(error, NativeRelayRuntimeError) for error in failures)
    assert playback.thumbnails == []
    assert playback.closed is True


def test_worker_closes_cancelled_catalog_before_next_playback():
    cancel = threading.Event()
    playbacks = []
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: (
            playbacks.append(CancelDuringConnectPlayback(cancel)) or playbacks[-1]
        ),
    )

    with pytest.raises(NativeRelayRuntimeError, match="cancelled"):
        worker.catalog([date(2026, 9, 16)], cancel)

    commands: queue.Queue[tuple[str, NativePlaybackRequest | None]] = queue.Queue()
    commands.put(("stop", None))
    worker.interactive_stream(
        NativePlaybackRequest(start=100, end=110),
        lambda event: None,
        commands,
        None,
    )

    assert len(playbacks) == 2
    assert playbacks[0].connect_modes == [False]
    worker.close()


def test_worker_cancels_interactive_connect_promptly():
    cancel = threading.Event()
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: CancelDuringConnectPlayback(cancel),
    )

    with pytest.raises(NativeRelayRuntimeError, match="cancelled"):
        worker.interactive_stream(
            NativePlaybackRequest(start=100, end=110),
            lambda event: None,
            queue.Queue(),
            cancel,
        )

    worker.close()


def test_idle_worker_queue_does_not_block_transport_loop():
    from custom_components.tuya_recordings.lib.native_relay_runtime import _WorkerQueue

    async def run():
        work = _WorkerQueue()
        ticks = []
        async def heartbeat():
            await asyncio.sleep(0.01)
            ticks.append(True)
            work.put("wake")
        task = asyncio.create_task(heartbeat())
        assert await asyncio.wait_for(work.get_async(), 0.5) == "wake"
        await task
        assert ticks == [True]
    asyncio.run(run())


def test_session_close_disconnects_once_before_releasing_ownership():
    calls = []
    class Worker:
        def disconnect(self):
            calls.append("disconnect")
    worker = Worker()
    session = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION,
        command_worker=worker, playback_worker=worker)
    session.close()
    session.close()
    assert calls == ["disconnect"]


def test_pool_close_cancels_all_workers_before_waiting_for_threads():
    playbacks = {}

    def worker_for(dev_id):
        playback = BlockingConnectPlayback()
        playbacks[dev_id] = playback
        return NativeRelayPlaybackWorker(
            replace(camera_config(), dev_id=dev_id),
            APP_SESSION,
            playback_factory=lambda *args, **kwargs: playback,
        )

    pool = NativeRelayRuntimePool(APP_SESSION)
    first = worker_for("camera-one")
    second = worker_for("camera-two")
    pool._workers = {"camera-one": first, "camera-two": second}
    failures = []

    def download(worker):
        try:
            worker.thumbnail(100, 110, None)
        except Exception as err:  # noqa: BLE001 - thread transports the failure
            failures.append(err)

    callers = [threading.Thread(target=download, args=(worker,)) for worker in (first, second)]
    for caller in callers:
        caller.start()
    assert all(playback.connect_started.wait(1) for playback in playbacks.values())

    pool.close()
    for caller in callers:
        caller.join(2)

    assert all(not caller.is_alive() for caller in callers)
    assert not first._thread.is_alive()
    assert not second._thread.is_alive()
    assert len(failures) == 2
    assert all(isinstance(error, NativeRelayRuntimeError) for error in failures)
    assert all(playback.closed for playback in playbacks.values())


def test_pool_rotates_worker_when_apk_trace_id_changes():
    pool = NativeRelayRuntimePool(APP_SESSION)
    first_session = pool.session(camera_config(), None)
    first_worker = first_session.playback_worker
    assert first_worker is not None

    refreshed = replace(camera_config(), trace_id="refreshed-trace")
    second_session = pool.session(refreshed, None)
    second_worker = second_session.playback_worker

    assert second_worker is not first_worker
    assert first_worker is not None
    assert not first_worker._thread.is_alive()
    pool.close()


def test_pool_uses_one_sequential_transport_worker_per_camera():
    pool = NativeRelayRuntimePool(APP_SESSION)
    session = pool.session(camera_config(), None)

    assert isinstance(session.playback_worker, NativeRelayPlaybackWorker)
    assert isinstance(session.command_worker, NativeRelayPlaybackWorker)
    assert session.playback_worker is session.command_worker
    pool.close()


def test_session_does_not_disconnect_shared_worker_before_playback():
    calls = []

    class SharedWorker:
        def disconnect(self):
            calls.append(("disconnect",))

        def stream(self, request, event_handler, cancel_event):
            calls.append(("stream", request.start, cancel_event))

    worker = SharedWorker()
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_worker=worker,
        command_worker=worker,
    )

    session.start_playback_stream(
        NativePlaybackRequest(
            start=100,
            end=110,
            media_format=NativeMediaFormat.RAW_PACKETS,
        ),
        lambda event: None,
    )

    assert calls == [("stream", 100, None)]


def test_session_disconnects_metadata_transport_before_playback():
    calls = []

    class StreamWorker:
        def stream(self, request, event_handler, cancel_event):
            calls.append(("stream", request.start, cancel_event))

    class CommandWorker:
        def disconnect(self):
            calls.append(("disconnect-command",))

    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_worker=StreamWorker(),
        command_worker=CommandWorker(),
    )
    session.start_playback_stream(
        NativePlaybackRequest(
            start=100,
            end=110,
            media_format=NativeMediaFormat.RAW_PACKETS,
        ),
        lambda event: None,
    )

    assert calls == [("disconnect-command",), ("stream", 100, None)]


def test_session_disconnects_playback_transport_before_thumbnail():
    calls = []

    class StreamWorker:
        def disconnect(self):
            calls.append(("disconnect-stream",))

    class CommandWorker:
        def thumbnail(self, start, end, cancel_event):
            calls.append(("thumbnail", start, end, cancel_event))
            return b"\xff\xd8image\xff\xd9"

    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_worker=StreamWorker(),
        command_worker=CommandWorker(),
    )

    assert session.download_thumbnail(100, 110) == b"\xff\xd8image\xff\xd9"
    assert calls == [("disconnect-stream",), ("thumbnail", 100, 110, None)]


def test_pool_rotates_worker_when_camera_credentials_change():
    pool = NativeRelayRuntimePool(APP_SESSION)
    first_worker = pool.session(camera_config(), None).playback_worker
    assert first_worker is not None

    refreshed = replace(camera_config(), token=json.dumps({**TOKEN, "expired": 2}))
    second_worker = pool.session(refreshed, None).playback_worker

    assert second_worker is not None
    assert second_worker is not first_worker
    assert not first_worker._thread.is_alive()
    pool.close()


def test_pool_reuses_worker_while_camera_connection_config_is_current():
    pool = NativeRelayRuntimePool(APP_SESSION)
    config = camera_config()

    first_worker = pool.session(config, None).playback_worker
    second_worker = pool.session(config, None).playback_worker

    assert first_worker is second_worker
    pool.close()


def test_worker_discards_transport_after_active_clip_is_cancelled():
    ReusablePlayback.instances.clear()
    worker = NativeRelayStreamWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: ReusablePlayback(),
        end_idle_timeout=0.2,
    )
    cancel = threading.Event()
    received_media = threading.Event()
    failure = []
    media_count = 0

    def first_event(event):
        nonlocal media_count
        if event["payload"]["type"] == "media-codec":
            media_count += 1
            if media_count == 2:
                received_media.set()

    def first_stream():
        try:
            worker.stream(
                NativePlaybackRequest(
                    start=100,
                    end=110,
                    media_format=NativeMediaFormat.RAW_PACKETS,
                ),
                first_event,
                cancel,
            )
        except BaseException as err:  # noqa: BLE001 - assert worker handoff
            failure.append(err)

    thread = threading.Thread(target=first_stream)
    thread.start()
    assert received_media.wait(2)
    cancel.set()
    thread.join(2)
    assert not thread.is_alive()
    assert failure and "cancelled" in str(failure[0])

    worker.stream(
        NativePlaybackRequest(
            start=120,
            end=130,
            media_format=NativeMediaFormat.RAW_PACKETS,
        ),
        lambda event: None,
        None,
    )

    assert len(ReusablePlayback.instances) == 2
    first_playback, second_playback = ReusablePlayback.instances
    assert first_playback.connect_count == 1
    assert first_playback.start_count == 1
    assert first_playback.stop_count == 1
    assert first_playback.closed is True
    assert second_playback.connect_count == 1
    assert second_playback.start_count == 1
    assert second_playback.stop_count == 1
    worker.close()
    worker._thread.join(2)
    assert not worker._thread.is_alive()


def test_worker_discards_failed_connection_before_next_request():
    ReusablePlayback.instances.clear()
    created = []

    def factory(*args, **kwargs):
        playback = (
            FailedConnectPlayback() if not created else ReusablePlayback()
        )
        created.append(playback)
        return playback

    worker = NativeRelayStreamWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=factory,
        end_idle_timeout=0.01,
    )
    request = NativePlaybackRequest(
        start=100,
        end=110,
        media_format=NativeMediaFormat.RAW_PACKETS,
    )

    with pytest.raises(RuntimeError, match="no answer"):
        worker.stream(request, lambda event: None, None)
    worker.stream(request, lambda event: None, None)

    assert len(created) == 2
    assert created[0].closed is True
    assert created[1].connect_count == 1
    assert created[1].start_count == 1
    worker.close()
    worker._thread.join(2)
    assert not worker._thread.is_alive()


def test_runs_one_bounded_catalog_transaction():
    from custom_components.tuya_recordings.lib.commands import on_demand_offer_retries

    playback = Playback()
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_factory=lambda *args, **kwargs: playback,
        clock=lambda: 1000.0,
    )

    with on_demand_offer_retries():
        recordings = session.recordings_for_day(date(2026, 9, 17))

    assert recordings == [
        {
            "start_time": 100,
            "end_time": 110,
            "event_type": 2,
            "video_type": 0,
            "encrypt": 0,
            "uuid": "",
            "encrypt_md5": "",
            "cameraEvents": [{"time": 100, "eventTypes": [2], "endTime": 110}],
            "event_catalog_status": "received",
        }
    ]
    assert playback.query == date(2026, 9, 17)
    assert playback.event_queries == [date(2026, 9, 17)]
    assert playback.closed is True


def test_runtime_leaves_stream_id_allocation_to_thing_camera_simple_session():
    captured = {}
    playback = Playback()

    def playback_factory(*args, **kwargs):
        captured.update(kwargs)
        return playback

    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_factory=playback_factory,
    )

    session.recordings_for_day(date(2026, 9, 17))

    assert captured == {}


def test_catalog_timeout_reports_relay_diagnostics():
    playback = HangingCatalogPlayback()
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        signaling_timeout=0.01,
        playback_factory=lambda *args, **kwargs: playback,
    )

    with pytest.raises(
        NativeRelayRuntimeError,
        match=r"frames=0xf4:2,0xf5:3, segments=0, decode_failures=0",
    ):
        session.recordings_for_day(date(2026, 9, 17))
    assert playback.closed is True


@pytest.mark.parametrize("video", [False, True])
def test_playback_timeout_reports_media_state_and_transport_diagnostics(video):
    playback = HangingMediaPlayback()
    if video:
        playback.frames.put_nowait(wire_frame(b"\x00\x00\x00\x01\x65v", frame_type=1))
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        first_frame_timeout=0.01,
        playback_factory=lambda *args, **kwargs: playback,
    )

    with pytest.raises(
        NativeRecordingMediaStall if video else NativeRelayRuntimeError,
        match=(
            rf"video={video}, audio=False; transport=direct-ice, "
            r"relay=disabled, session=\(routed=0:0x81=4\)"
        ),
    ) as caught:
        session.start_playback_stream(
            NativePlaybackRequest(
                start=100,
                end=110,
                media_format=NativeMediaFormat.RAW_PACKETS,
            ),
            lambda event: None,
        )
    assert playback.closed is True
    assert isinstance(caught.value, NativeRecordingMediaStall) is video


def test_browser_handoff_cancels_camera_handshake_promptly():
    playback = BlockingConnectPlayback()
    cancel = threading.Event()
    failures = []
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        cancel_event=cancel,
        playback_factory=lambda *args, **kwargs: playback,
    )

    def run():
        try:
            session.start_playback_stream(
                NativePlaybackRequest(
                    start=100,
                    end=110,
                    media_format=NativeMediaFormat.RAW_PACKETS,
                ),
                lambda event: None,
            )
        except Exception as err:  # noqa: BLE001 - thread transports the failure
            failures.append(err)

    worker = threading.Thread(target=run)
    worker.start()
    assert playback.connect_started.wait(1)
    cancel.set()
    worker.join(2)

    assert not worker.is_alive()
    assert len(failures) == 1
    assert isinstance(failures[0], NativeRelayRuntimeError)
    assert "cancelled" in str(failures[0])
    assert playback.closed is True


def test_catalog_batch_reuses_one_native_connection_newest_first():
    playbacks = []

    def playback_factory(*args, **kwargs):
        playback = Playback()
        playbacks.append(playback)
        return playback

    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_factory=playback_factory,
        clock=lambda: 1000.0,
    )
    days = [date(2026, 9, 17), date(2026, 9, 16)]

    recordings = session.recordings_for_days(days)

    assert len(playbacks) == 1
    assert [day for day, _ in recordings] == days
    assert playbacks[0].queries == days
    assert playbacks[0].closed is True


def test_reuses_audio_codec_info_for_following_native_packets():
    playback = ReusesAudioCodecPlayback()
    events = []
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        end_idle_timeout=0.01,
        playback_factory=lambda *args, **kwargs: playback,
        clock=lambda: 1000.0,
    )

    session.start_playback_stream(
        NativePlaybackRequest(
            start=100,
            end=106,
            media_format=NativeMediaFormat.RAW_PACKETS,
        ),
        events.append,
    )

    media = [event for event in events if event["payload"]["type"] == "media-codec"]
    assert len(media) == 3
    assert media[-1]["payload"]["info"]["codecId"] == 4


def test_encrypted_playback_fetches_one_secret_and_emits_clear_audio_video():
    calls = []

    def call_api(api, version, body, extra_params):
        calls.append((api, version, body, extra_params))
        return [{"uuid": "clip-uuid", "secretKey": EncryptedPlayback.secret}]

    playback = EncryptedPlayback()
    events = []
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        end_idle_timeout=0.01,
        playback_factory=lambda *args, **kwargs: playback,
        media_secrets=NativeMediaSecretStore(call_api),
    )

    session.start_playback_stream(
        NativePlaybackRequest(
            start=100,
            end=106,
            encrypted=True,
            encryption_uuid="clip-uuid",
            media_format=NativeMediaFormat.RAW_PACKETS,
        ),
        events.append,
    )

    media = [event for event in events if event["payload"]["type"] == "media-codec"]
    assert len(media) == 2
    assert calls[0][2] == {"uuids": '["clip-uuid"]'}
    assert playback.closed is True


def test_catalog_prefetches_encrypted_recording_secrets_as_one_batch():
    calls = []

    def call_api(api, version, body, extra_params):
        calls.append((api, version, body, extra_params))
        return [{"uuid": "clip-uuid", "secretKey": EncryptedPlayback.secret}]

    store = NativeMediaSecretStore(call_api)
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_factory=lambda *args, **kwargs: EncryptedCatalogPlayback(),
        media_secrets=store,
    )

    recordings = session.recordings_for_day(date(2026, 9, 17))

    assert recordings[0]["uuid"] == "clip-uuid"
    assert calls[0][2] == {"uuids": '["clip-uuid"]'}
    assert store.cached("clip-uuid") == EncryptedPlayback.secret


def test_rejects_encrypted_clip_without_secret_source_before_opening_transport():
    opened = []
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_factory=lambda *args, **kwargs: opened.append(True),
    )

    with pytest.raises(NativeRelayRuntimeError, match="no recording secret source"):
        session.start_playback_stream(
            NativePlaybackRequest(
                start=100,
                end=110,
                encrypted=True,
                media_format=NativeMediaFormat.RAW_PACKETS,
            ),
            lambda event: None,
        )
    assert opened == []


def test_interactive_timeline_seeks_pauses_and_resumes_one_camera_object():
    commands = queue.Queue()
    events = []

    class InteractivePlayback(Playback):
        def __init__(self):
            super().__init__()
            self.seek_calls = []
            self.pause_count = 0
            self.resume_count = 0
            self.receive_count = 0

        async def seek(self, **kwargs):
            self.seek_calls.append(kwargs)
            self.frames.put_nowait(
                wire_frame(b"\x00\x00\x00\x01\x65seek", frame_type=1)
            )
            self.frames.put_nowait(wire_frame(b"aac-seek", frame_type=3, codec=4))

        async def pause(self):
            self.pause_count += 1

        async def resume(self):
            self.resume_count += 1

        async def receive_frame(self):
            frame = await super().receive_frame()
            self.receive_count += 1
            if self.receive_count == 2:
                commands.put(
                    (
                        "seek",
                        NativePlaybackRequest(
                            start=200,
                            end=210,
                            play_time=205,
                            fragments_json='{"fragments":[{"start":200,"end":210}]}',
                            media_format=NativeMediaFormat.RAW_PACKETS,
                        ),
                    )
                )
            elif self.receive_count == 4:
                commands.put(("pause", None))
                commands.put(("resume", None))
                commands.put(("stop", None))
            return frame

    playback = InteractivePlayback()
    session = NativeRelayRuntimeSession(
        replace(
            camera_config(),
            skill=json.dumps({"localStorage": 33554432 | 128}),
        ),
        app_session=APP_SESSION,
        end_idle_timeout=0.01,
    )
    initial = NativePlaybackRequest(
        start=100,
        end=110,
        fragments_json='{"fragments":[{"start":100,"end":110}]}',
        media_format=NativeMediaFormat.RAW_PACKETS,
    )

    asyncio.run(
        session._interactive_connected(
            playback,
            initial,
            events.append,
            commands,
        )
    )

    assert playback.start_calls == [
        {
            "start": 100,
            "end": 110,
            "play_time": 100,
            "encrypted": False,
            "fragments_json": '{"fragments":[{"start":100,"end":110}]}',
            "play_mode_supported": True,
        }
    ]
    assert playback.seek_calls == [
        {
            "start": 200,
            "end": 210,
            "play_time": 205,
            "encrypted": False,
            "fragments_json": '{"fragments":[{"start":200,"end":210}]}',
            "play_mode_supported": True,
        }
    ]
    assert playback.pause_count == 1
    assert playback.resume_count == 1
    assert playback.stop_count == 1
    assert [
        event["payload"]["info"].get("generation")
        for event in events
        if event["payload"]["type"] == "started"
    ] == [1, 2]
    assert [
        event["payload"]["info"].get("position")
        for event in events
        if event["payload"]["type"] == "started"
    ] == [100, 205]


@pytest.mark.parametrize("encrypted", [False, True])
def test_interactive_timeline_skips_empty_media_but_emits_valid_packets(
    encrypted, caplog
):
    commands = queue.Queue()
    events = []
    uuid = "clip-uuid"
    secret = "0123456789abcdef-extra"

    def media_frame(payload, *, frame_type, codec, iv):
        if encrypted:
            return encrypted_wire_frame(
                payload,
                frame_type=frame_type,
                codec=codec,
                uuid=uuid,
                secret=secret,
                iv=iv,
            )
        return wire_frame(payload, frame_type=frame_type, codec=codec)

    class EmptyThenMediaPlayback(Playback):
        def __init__(self):
            super().__init__()
            self.received = 0

        async def start(self, **kwargs):
            self.started = kwargs
            self._playback_started = True
            self.frames.put_nowait(
                media_frame(b"", frame_type=1, codec=1, iv=bytes(range(16)))
            )
            self.frames.put_nowait(
                media_frame(
                    b"\x00\x00\x00\x01\x65video",
                    frame_type=1,
                    codec=1,
                    iv=bytes(range(16, 32)),
                )
            )
            self.frames.put_nowait(
                media_frame(
                    b"aac", frame_type=3, codec=4, iv=bytes(range(32, 48))
                )
            )

        async def receive_frame(self):
            frame = await super().receive_frame()
            self.received += 1
            if self.received == 3:
                commands.put(("stop", None))
            return frame

    playback = EmptyThenMediaPlayback()
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        media_secrets=(
            NativeMediaSecretStore(
                lambda *args: [{"uuid": uuid, "secretKey": secret}]
            )
            if encrypted
            else None
        ),
    )
    request = NativePlaybackRequest(
        start=100,
        end=110,
        encrypted=encrypted,
        encryption_uuid=uuid if encrypted else "",
        media_format=NativeMediaFormat.RAW_PACKETS,
    )

    with caplog.at_level(
        "DEBUG", logger="custom_components.tuya_recordings.lib.native_relay_runtime"
    ):
        asyncio.run(session._interactive_connected(playback, request, events.append, commands))

    media = [event for event in events if event["payload"]["type"] == "media-codec"]
    assert len(media) == 2
    assert [event["payload"]["info"]["avChannel"] for event in media] == [0, 1]
    assert playback.stop_count == 1
    assert f"origin={'decrypted' if encrypted else 'wire'}" in caplog.text


def test_interactive_timeline_bounds_consecutive_empty_frames(monkeypatch):
    from custom_components.tuya_recordings.lib import native_relay_runtime

    monkeypatch.setattr(
        native_relay_runtime, "_MAX_CONSECUTIVE_EMPTY_MEDIA_FRAMES", 2
    )

    class EmptyPlayback(Playback):
        async def start(self, **kwargs):
            self._playback_started = True
            for _ in range(3):
                self.frames.put_nowait(wire_frame(b"", frame_type=1))

    playback = EmptyPlayback()
    session = NativeRelayRuntimeSession(camera_config(), app_session=APP_SESSION)
    with pytest.raises(NativeRelayRuntimeError, match="consecutive empty"):
        asyncio.run(
            session._interactive_connected(
                playback,
                NativePlaybackRequest(start=100, end=110),
                lambda event: None,
                queue.Queue(),
            )
        )
    assert playback.stop_count == 1


def test_empty_video_does_not_satisfy_first_frame_deadline():
    class EmptyPlayback(Playback):
        async def start(self, **kwargs):
            self._playback_started = True
            self.frames.put_nowait(wire_frame(b"", frame_type=1))

    playback = EmptyPlayback()
    playback.transport_diagnostics = "playback_media=(task=2, drops={'stale_task_ch1': 3})"
    session = NativeRelayRuntimeSession(
        camera_config(), app_session=APP_SESSION, first_frame_timeout=0.01
    )
    with pytest.raises(NativeRelayRuntimeError, match="no media.*stale_task_ch1"):
        asyncio.run(
            session._interactive_connected(
                playback,
                NativePlaybackRequest(start=100, end=110),
                lambda event: None,
                queue.Queue(),
            )
        )
    assert playback.stop_count == 1


def test_empty_frame_does_not_hide_decryption_or_unexpected_frame_errors():
    uuid = "clip-uuid"
    secret = "0123456789abcdef-extra"
    encrypted = encrypted_wire_frame(
        b"",
        frame_type=1,
        codec=1,
        uuid=uuid,
        secret=secret,
        iv=bytes(range(16)),
    )
    malformed = replace(encrypted, payload=b"bad", payload_length=3)

    with pytest.raises(NativeRelayRuntimeError, match="decryption failed"):
        NativeRelayRuntimeSession._convert_frame(malformed, {uuid: secret}, uuid)
    with pytest.raises(NativeRelayMediaError, match="packet is empty"):
        NativeRelayRuntimeSession._convert_frame(
            wire_frame(b"", frame_type=9), {}, ""
        )


def test_clip_stream_skips_empty_frame_before_valid_audio_and_video():
    class EmptyThenMediaPlayback(Playback):
        async def start(self, **kwargs):
            self._playback_started = True
            self.frames.put_nowait(wire_frame(b"", frame_type=1))
            self.frames.put_nowait(
                wire_frame(b"\x00\x00\x00\x01\x65video", frame_type=1)
            )
            self.frames.put_nowait(wire_frame(b"aac", frame_type=3, codec=4))

    playback = EmptyThenMediaPlayback()
    events = []
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        playback_factory=lambda *args, **kwargs: playback,
        end_idle_timeout=0.01,
    )

    session.start_playback_stream(
        NativePlaybackRequest(
            start=100,
            end=106,
            media_format=NativeMediaFormat.RAW_PACKETS,
        ),
        events.append,
    )

    media = [event for event in events if event["payload"]["type"] == "media-codec"]
    assert len(media) == 2
    assert playback.stop_count == 1


def test_interactive_timeline_cancellation_interrupts_a_blocked_frame_wait():
    """Closing the browser must release an interactive camera session promptly."""

    async def run() -> Playback:
        cancel = threading.Event()
        playback = Playback()
        session = NativeRelayRuntimeSession(
            replace(camera_config(), skill=json.dumps({"localStorage": 33554432 | 128})),
            app_session=APP_SESSION,
            cancel_event=cancel,
            end_idle_timeout=0.01,
        )
        request = NativePlaybackRequest(
            start=100,
            end=110,
            fragments_json='{"fragments":[{"start":100,"end":110}]}',
            media_format=NativeMediaFormat.RAW_PACKETS,
        )
        task = asyncio.create_task(
            session._interactive_connected(playback, request, lambda event: None, queue.Queue())
        )
        await asyncio.sleep(0.05)
        cancel.set()
        await asyncio.wait_for(task, timeout=1)
        return playback

    playback = asyncio.run(run())

    assert playback.stop_count == 1


def test_interactive_timeline_collapses_rapid_seeks_to_the_latest_position():
    """Rapid timeline clicks must not make the camera replay every stop."""
    commands = queue.Queue()
    events = []

    class InteractivePlayback(Playback):
        def __init__(self):
            super().__init__()
            self.seek_calls = []

        async def seek(self, **kwargs):
            self.seek_calls.append(kwargs)

    playback = InteractivePlayback()
    session = NativeRelayRuntimeSession(
        replace(camera_config(), skill=json.dumps({"localStorage": 33554432 | 128})),
        app_session=APP_SESSION,
        end_idle_timeout=0.01,
    )
    initial = NativePlaybackRequest(
        start=100,
        end=110,
        fragments_json='{"fragments":[{"start":100,"end":110}]}',
        media_format=NativeMediaFormat.RAW_PACKETS,
    )
    for position in (201, 305, 407):
        commands.put((
            "seek",
            NativePlaybackRequest(
                start=400,
                end=410,
                play_time=position,
                fragments_json='{"fragments":[{"start":400,"end":410}]}',
                media_format=NativeMediaFormat.RAW_PACKETS,
            ),
        ))
    commands.put(("stop", None))

    asyncio.run(session._interactive_connected(playback, initial, events.append, commands))

    assert [call["play_time"] for call in playback.seek_calls] == [407]
    assert playback.stop_count == 1


def test_dedicated_native_download_falls_back_to_sd_playback(caplog):
    class DedicatedThenPlayback(Playback):
        download_device_version = (1, 2)

        async def start_download(self, **kwargs):
            raise NativeRecordingMediaStall("dedicated download stalled")

    playback = DedicatedThenPlayback()
    runtime = NativeRelayRuntimeSession(
        replace(
            camera_config(),
            skill=json.dumps({"localStorage": 33554432 | 2}),
        ),
        app_session=APP_SESSION,
    )
    request = NativePlaybackRequest(
        start=100,
        end=110,
        media_format=NativeMediaFormat.RAW_PACKETS,
        native_download=True,
    )
    events = []
    with caplog.at_level("WARNING"):
        asyncio.run(runtime._stream_connected(playback, request, events.append))
    assert playback.start_calls
    assert "retrying via SD playback" in caplog.text
    assert events[-1]["payload"]["type"] == "finished"


def test_playback_is_not_announced_when_camera_rejects_start():
    events = []

    class RejectedPlayback(Playback):
        async def start(self, **kwargs):
            raise NativeRelayRuntimeError("camera rejected playback")

    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        end_idle_timeout=0.01,
    )

    with pytest.raises(NativeRelayRuntimeError, match="camera rejected playback"):
        asyncio.run(
            session._stream_connected(
                RejectedPlayback(),
                NativePlaybackRequest(
                    start=100,
                    end=110,
                    media_format=NativeMediaFormat.RAW_PACKETS,
                ),
                events.append,
            )
        )

    assert events == []


def test_worker_close_interrupts_active_interactive_frame_wait():
    """Worker shutdown must cancel a viewer that is waiting on camera media."""

    class BlockingInteractivePlayback(Playback):
        def __init__(self):
            super().__init__()
            self.playback_started = threading.Event()

        async def start(self, **kwargs):
            self.started = kwargs
            self.start_calls.append(kwargs)
            self._playback_started = True
            self.playback_started.set()

    playback = BlockingInteractivePlayback()
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: playback,
        end_idle_timeout=0.01,
    )
    request = NativePlaybackRequest(
        start=100,
        end=110,
        fragments_json='{"fragments":[{"start":100,"end":110}]}',
        media_format=NativeMediaFormat.RAW_PACKETS,
    )
    failures = []

    def play() -> None:
        try:
            worker.interactive_stream(request, lambda event: None, queue.Queue(), None)
        except Exception as err:  # noqa: BLE001 - cross-thread assertion
            failures.append(err)

    active = threading.Thread(target=play)
    active.start()
    assert playback.playback_started.wait(1)
    worker.close()
    active.join(2)

    assert not active.is_alive()
    assert worker.wait_closed(2)
    # Interactive cancellation is a normal viewer shutdown, not a playback error.
    assert failures == []
    assert playback.stop_count == 1
    assert playback.closed is True


def test_interactive_worker_closes_transport_when_viewer_leaves():
    ReusablePlayback.instances.clear()
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: ReusablePlayback(),
        end_idle_timeout=0.01,
    )
    commands = queue.Queue()
    commands.put(("stop", None))
    request = NativePlaybackRequest(
        start=100,
        end=110,
        media_format=NativeMediaFormat.RAW_PACKETS,
    )

    worker.interactive_stream(request, lambda event: None, commands, None)
    worker.close()
    worker.wait_closed()

    assert len(ReusablePlayback.instances) == 1
    assert ReusablePlayback.instances[0].stop_count == 1
    assert ReusablePlayback.instances[0].closed is True


def test_interactive_worker_discards_transport_when_stop_never_answers(monkeypatch):
    from custom_components.tuya_recordings.lib import native_relay_runtime

    class HangingStopPlayback(ReusablePlayback):
        async def stop(self):
            await asyncio.Event().wait()

        async def abort(self):
            self._playback_started = False
            self.closed = True

    playbacks = [HangingStopPlayback(), ReusablePlayback()]
    monkeypatch.setattr(
        native_relay_runtime,
        "_PLAYBACK_STOP_TIMEOUT_SECONDS",
        0.01,
    )
    worker = NativeRelayPlaybackWorker(
        camera_config(),
        APP_SESSION,
        playback_factory=lambda *args, **kwargs: playbacks.pop(0),
        end_idle_timeout=0.01,
    )
    commands = queue.Queue()
    commands.put(("stop", None))
    request = NativePlaybackRequest(
        start=100,
        end=110,
        media_format=NativeMediaFormat.RAW_PACKETS,
    )

    worker.interactive_stream(request, lambda event: None, commands, None)
    result = worker.catalog([date(2026, 9, 17)], None)
    worker.close()
    worker.wait_closed()

    assert result[0][1][0]["start_time"] == 100
    assert playbacks == []


def test_interactive_timeline_releases_audio_only_session():
    class AudioOnlyPlayback(Playback):
        async def start(self, **kwargs):
            self.started = kwargs
            self.start_calls.append(kwargs)
            self._playback_started = True
            self.frames.put_nowait(wire_frame(b"aac", frame_type=3, codec=4))

    playback = AudioOnlyPlayback()
    session = NativeRelayRuntimeSession(
        camera_config(),
        app_session=APP_SESSION,
        first_frame_timeout=0.01,
    )

    with pytest.raises(NativeRelayRuntimeError, match="audio but no video"):
        asyncio.run(
            session._interactive_connected(
                playback,
                NativePlaybackRequest(
                    start=100,
                    end=110,
                    media_format=NativeMediaFormat.RAW_PACKETS,
                ),
                lambda event: None,
                queue.Queue(),
            )
        )

    assert playback.stop_count == 1
