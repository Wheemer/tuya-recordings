"""Native command signaling uses a loopback peer, never a physical camera."""

import asyncio
import json
import struct
import time
import re
import io
import queue
from fractions import Fraction
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import date

import pytest
import av

from test_native_relay_playback import APP_SESSION, ANSWER_KEY, OFFER_KEY, answer_sdp, camera_config
from custom_components.tuya_recordings.lib import native_relay_playback as playback
from custom_components.tuya_recordings.lib.native_command_signaling import (
    COMMAND_CONVERSATION,
    NativeCommandSignaling,
)
from custom_components.tuya_recordings.lib.native_relay_runtime import NativeRelayRuntimeSession, NativeRelayRuntimeError
from custom_components.tuya_recordings.lib.native_frames import NATIVE_PLAYBACK_EVENT_VERSION, playback_frame_event
from custom_components.tuya_recordings.lib.native_mux import NativePlaybackBrowserStreamMuxer
from custom_components.tuya_recordings.lib.native_session import NativePlaybackRequest
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.crypto import decrypt_record, encrypt_record
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.crypto import hmac_sha1
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.models.relay_token import RelayToken
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.signaling.handshake_signer import (
    HandshakeSigner, authorization_field,
)
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.kcp_conversation import KcpConversation
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.kcp_segment import (
    CMD_PUSH, build_segment, parse_segments,
)
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.relay_framing import (
    FRAME_HANDSHAKE, FRAME_MEDIA, assemble_handshake_frame, media_frame,
    parse_handshake_frame, unwrap_media_frame, keepalive_frame,
)


def token(port=1443):
    return RelayToken.from_json({
        "urls": [f"tcp4:127.0.0.1:{port}"], "username": "1900000000:fixture",
        "credential": "0123456789abcdef0123456789abcdef", "sessionId": "rendezvous",
    })


@pytest.fixture(scope="module")
def decodable_media():
    """Independent codec fixture, not the production encoder/packet builder."""
    encoder = av.CodecContext.create("libx264", "w")
    encoder.width = encoder.height = 16
    encoder.pix_fmt = "yuv420p"
    encoder.time_base = Fraction(1, 25)
    encoder.options = {"preset": "ultrafast", "tune": "zerolatency"}
    frame = av.VideoFrame(16, 16, "yuv420p")
    for plane in frame.planes:
        plane.update(bytes([128]) * plane.buffer_size)
    frame.pts = 0
    encoded = b"".join(bytes(packet) for packet in encoder.encode(frame) + encoder.encode(None))
    units = [unit for unit in re.split(b"\x00\x00\x00?\x01", encoded) if unit]
    assert {unit[0] & 31 for unit in units} >= {7, 8, 5}
    stap = b"\x78" + b"".join(struct.pack(">H", len(unit)) + unit for unit in units)
    annex_b = b"".join(b"\x00\x00\x00\x01" + unit for unit in units)
    return stap, annex_b, b"\x80\x00" * 80


@pytest.mark.asyncio
async def test_signaling_can_complete_when_another_endpoint_cannot_dial():
    async with Peer("answer") as peer:
        value = token(peer.port).raw.copy()
        value["urls"] = ["tcp4:127.0.0.1:0"]
        value["urlsEx"] = [f"tcp4:127.0.0.1:{peer.port}"]
        peer.key = OFFER_KEY
        c = NativeCommandSignaling(
            token=RelayToken.from_json(value), device_id="camera-device", uid="account-uid",
            session_id="session", key=OFFER_KEY, transmit_direct=lambda _: None,
            on_signal=lambda _: None,
        )
        ready = asyncio.Event()
        task = asyncio.create_task(c.start(ready.wait, tcp=True))
        try:
            async with asyncio.timeout(1):
                while not c._tcp_ready:
                    await asyncio.sleep(0.001)
            assert c._connection._endpoint_attempts == 2
            assert peer.opened == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await c.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_endpoint_race_silence_and_cancellation_close_every_socket(monkeypatch, cancel):
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport import relay_connection
    monkeypatch.setattr(relay_connection, "_HANDSHAKE_TIMEOUT_SECONDS", 0.08)
    async with Peer("stall_handshake") as first, Peer("stall_handshake") as second:
        first.key = second.key = OFFER_KEY
        value = token(first.port).raw.copy()
        value["urlsEx"] = [f"tcp4:127.0.0.1:{second.port}"]
        c = NativeCommandSignaling(
            token=RelayToken.from_json(value), device_id="camera-device", uid="account-uid",
            session_id="session", key=OFFER_KEY, transmit_direct=lambda _: None, on_signal=lambda _: None,
        )
        task = asyncio.create_task(c._connection.async_connect())
        try:
            if cancel:
                async with asyncio.timeout(1):
                    while first.opened != 1 or second.opened != 1:
                        await asyncio.sleep(0.001)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(TimeoutError):
                    await task
            assert c._connection._endpoint_attempts == 2
            assert c._connection._reader_task is None
            assert c._connection._keepalive_task is None
            assert not first.offers and not second.offers
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await c.async_close()


def message(kind="answer", sid="session", **data):
    return {
        "header": {"from": "camera", "to": "user", "sessionid": sid, "type": kind},
        "msg": data or {"sdp": answer_sdp()},
    }


def record(value):
    payload = json.dumps(value).encode()
    return struct.pack(">HH", 1, len(payload)) + payload + bytes(-len(payload) % 4)


def f6_attribute(kind, value):
    return struct.pack(">HH", kind, len(value)) + value + bytes(-len(value) % 4)


def test_f6_scans_attributes_and_uses_the_last_native_data_attribute():
    ack = build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 1)
    push = build_segment(COMMAND_CONVERSATION, CMD_PUSH, 0, 512, 0, 0, 0, b"answer")
    body = (
        f6_attribute(5, b"not a KCP attribute")
        + f6_attribute(7, ack + hmac_sha1(OFFER_KEY, ack))
        + f6_attribute(7, push + hmac_sha1(OFFER_KEY, push))
        + f6_attribute(9, b"end")
    )
    assert unwrap_media_frame(OFFER_KEY, body) == push


@pytest.mark.parametrize("tail", [b"\x00", b"\x00\x07\x00\x20short", b"\x00\x05\x00\x03abc"])
def test_f6_does_not_silently_ignore_a_truncated_trailing_attribute(tail):
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.exceptions import TuyaIpcP2pProtocolError
    frame = media_frame(OFFER_KEY, build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 1))
    with pytest.raises(TuyaIpcP2pProtocolError, match="truncated"):
        unwrap_media_frame(OFFER_KEY, frame[4:] + tail)


def test_f6_valid_first_ack_does_not_mask_invalid_last_data_tag():
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.exceptions import TuyaIpcP2pProtocolError
    ack = build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 1)
    body = f6_attribute(7, ack + hmac_sha1(OFFER_KEY, ack)) + f6_attribute(7, ack + bytes(20))
    with pytest.raises(TuyaIpcP2pProtocolError, match="tag mismatch"):
        unwrap_media_frame(OFFER_KEY, body)


def test_f6_unknown_attribute_is_not_mistaken_for_native_data():
    ack = build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 1)
    assert unwrap_media_frame(OFFER_KEY, f6_attribute(5, ack + hmac_sha1(OFFER_KEY, ack))) == b""


def test_f6_empty_last_data_attribute_does_not_fall_back_to_previous_data():
    ack = build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 1)
    body = f6_attribute(7, ack + hmac_sha1(OFFER_KEY, ack)) + f6_attribute(7, b"")
    assert unwrap_media_frame(OFFER_KEY, body) == b""


def command(on_signal, direct=lambda _: None):
    return NativeCommandSignaling(
        token=token(), device_id="camera", uid="user", session_id="session",
        key=OFFER_KEY, transmit_direct=direct, on_signal=on_signal,
    )


@pytest.mark.asyncio
async def test_command_record_alignment_fragmentation_binding_and_media_firewall():
    received, writes = [], []
    c = command(received.append)
    peer = KcpConversation(COMMAND_CONVERSATION, c._input_tcp)
    try:
        framed = record(message()) + record(message("candidate", candidate="candidate:1"))
        for part in (framed[:3], framed[3:17], framed[17:]):
            peer.send(encrypt_record(OFFER_KEY, part))
        assert len(received) == 2
        peer.send(encrypt_record(OFFER_KEY, record(message(sid="foreign"))))
        assert c._mismatches == 1
        assert len(received) == 2
        c._input_tcp(build_segment(1, CMD_PUSH, 0, 512, 0, 0, 0, b"video"))
        c._input_tcp(build_segment(0, CMD_PUSH, 0, 512, 0, 0, 0, b"recording control"))
        assert c._blocked == 2
        c._direct = writes.append
        c._direct_ready = True
        c._tcp_ready = True
        c._connection.write_segment = writes.append
        c.queue(json.dumps(message("candidate", candidate="x" * 2500)).encode())
        encrypted = [s.data for raw in writes for s in parse_segments(raw) if s.command == CMD_PUSH]
        plain = b"".join(decrypt_record(OFFER_KEY, value) for value in encrypted)
        assert len(encrypted) > 1
        assert len(plain) % 4 == 0
        assert struct.unpack_from(">H", plain)[0] == 1
        assert all(len(decrypt_record(OFFER_KEY, value)) <= 1300 for value in encrypted)
    finally:
        await peer.async_close()
        await c.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("plain", [
    b"\x00\x01\xff\xff", b"\x00\x01\x00\x00",
    b"\x00\x01\x00\x01x\x00\x00\x00",
])
async def test_bad_records_fail_bounded_without_dispatch(plain):
    received = []
    c = command(received.append)
    try:
        c._receive(encrypt_record(OFFER_KEY, plain))
        assert c._invalid == 1
        assert not c._buffer and not received
    finally:
        await c.async_close()


@pytest.mark.asyncio
async def test_large_coalesced_records_keep_the_fixed_receive_buffer():
    received = []
    c = command(received.append)
    stream = record(message("candidate", candidate="x" * 2400)) * 2
    try:
        for offset in range(0, len(stream), 1300):
            c._receive(encrypt_record(OFFER_KEY, stream[offset:offset + 1300]))
            assert len(c._buffer) <= 4092
        assert len(received) == 2
        assert c._invalid == 0
    finally:
        await c.async_close()


@pytest.mark.asyncio
async def test_bad_json_record_does_not_drop_the_next_framed_answer():
    received = []
    c = command(received.append)
    answer = message("answer", sdp="fixture")
    try:
        invalid = bytes.fromhex("0001000178000000")
        c._receive(encrypt_record(OFFER_KEY, invalid + record(answer)))
        assert c._invalid == 1
        assert received == [answer]
    finally:
        await c.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["smart_life", "tuya_smart"])
async def test_complete_sync_handshake_routes_tcp_window_probe_without_tcp_media(
    tmp_path, monkeypatch, profile, decodable_media,
):
    await test_tcp_command_answer_then_catalog_uses_only_lan(
        monkeypatch, profile, "answer", False, False, decodable_media,
        download_probe=True, output_root=tmp_path,
    )


class Peer:
    """Actual encrypted TCP framing and KCP; no production media router."""

    def __init__(self, mode="answer"):
        self.mode = mode
        self.tasks = set()
        self.offers = []
        self.opened = 0
        self.closed = asyncio.Event()
        self.errors = []
        self.batched_frames = 0
        self.handshake_gate = None
        self.answer_with_offer_key = False

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        self.server.close()
        await self.server.wait_closed()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        assert not self.errors

    async def read(self, reader):
        header = await reader.readexactly(4)
        return header[0], await reader.readexactly(int.from_bytes(header[2:4], "big"))

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        self.opened += 1
        t = token(self.port)
        key = t.credential[:16].encode()
        buffer = bytearray()
        channels = {}
        pending_ack = None
        def send(raw):
            nonlocal pending_ack
            segment = parse_segments(raw)[0]
            if self.mode == "batched_answer" and segment.conversation == COMMAND_CONVERSATION:
                if segment.command == 0x52:
                    pending_ack = raw
                    return
                if segment.command == CMD_PUSH:
                    assert pending_ack is not None
                    body = b""
                    for packet in (pending_ack, raw):
                        tagged = packet + hmac_sha1(self.key, packet)
                        body += struct.pack(">HH", 7, len(tagged)) + tagged + bytes(-len(tagged) % 4)
                    writer.write(struct.pack(">BBH", 0xF6, 0, len(body)) + body)
                    self.batched_frames += 1
                    return
            writer.write(media_frame(self.key, raw))
        self.send_segment = send
        channels[COMMAND_CONVERSATION] = KcpConversation(COMMAND_CONVERSATION, send)

        def incoming(value):
            buffer.extend(decrypt_record(self.key, value))
            while len(buffer) >= 4:
                _, length = struct.unpack_from(">HH", buffer)
                size = 4 + length + (-length % 4)
                if len(buffer) < size:
                    return
                payload = json.loads(buffer[4:4 + length])
                del buffer[:size]
                if payload["header"]["type"] != "offer":
                    continue
                self.offers.append(payload)
                if self.mode in {"silent", "candidate_resend"}:
                    continue
                if self.mode in {"nondata_answer", "batched_answer"}:
                    for body in (b"", f6_attribute(9, b"nondata"), f6_attribute(7, b"")):
                        writer.write(struct.pack(">BBH", 0xF6, 0, len(body)) + body)
                answer = message(sid=payload["header"]["sessionid"])
                if self.answer_with_offer_key:
                    answer["msg"]["sdp"] = answer["msg"]["sdp"].replace(ANSWER_KEY.hex(), self.key.hex())
                answer["header"].update({"from": "camera-device", "to": "account-uid"})
                if self.mode == "foreign":
                    answer["header"]["sessionid"] = "wrong-session"
                for channel in (0, 1, 2):
                    send(build_segment(channel, CMD_PUSH, 0, 512, 0, 0, 0, b"blocked"))
                channels[COMMAND_CONVERSATION].send(encrypt_record(self.key, record(answer)))

        channels[COMMAND_CONVERSATION].set_message_handler(incoming)
        try:
            magic, wire = await self.read(reader)
            assert magic == FRAME_HANDSHAKE
            request = parse_handshake_frame(key, wire)
            if self.handshake_gate is not None:
                await self.handshake_gate.wait()
            if self.mode == "stall_handshake":
                await reader.read()
                return
            offset = 8
            rendezvous = None
            while offset + 4 <= len(wire):
                kind, length = struct.unpack_from(">HH", wire, offset)
                if kind == 0:
                    break
                if kind == 3:
                    rendezvous = wire[offset + 4:offset + 4 + length].decode()
                offset += 4 + length
            assert rendezvous
            signer = HandshakeSigner(t.credential, t.expire_timestamp, "camera-device", rendezvous, "account-uid")
            random = authorization_field(request["authorization"], "random")
            writer.write(assemble_handshake_frame(
                1, key, bytes(16), t.session_id.encode(), t.username.encode(),
                json.dumps({"authorization": f"signature={signer.device_signature(random)},random=peer"}).encode(),
            ))
            _, wire = await self.read(reader)
            ack = parse_handshake_frame(key, wire)
            assert authorization_field(ack["authorization"], "signature") == signer.ack_signature(signer.device_signature(random), "peer")
            writer.write(assemble_handshake_frame(
                3, key, bytes(16), t.session_id.encode(), t.username.encode(),
                (b'{"method":"complete","statuscode":403}' if self.mode == "rejected"
                 else b'{"method":"complete","statuscode":200}'),
            ))
            if self.mode in {"rejected", "eof_ready"}:
                return
            if self.mode == "heartbeat":
                for _ in range(5):
                    await asyncio.sleep(0.06)
                    writer.write(keepalive_frame())
            while True:
                magic, body = await self.read(reader)
                if magic == FRAME_MEDIA:
                    for segment in parse_segments(unwrap_media_frame(self.key, body)):
                        assert segment.conversation == COMMAND_CONVERSATION
                        if self.mode == "batched_answer" and segment.command == CMD_PUSH:
                            pending_ack = build_segment(COMMAND_CONVERSATION, 0x52, 0, 512,
                                segment.timestamp, segment.sequence, segment.sequence + 1)
                        channels[COMMAND_CONVERSATION].input(segment)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        except Exception as error:
            self.errors.append(error)
        finally:
            for channel in channels.values():
                await channel.async_close()
            writer.close()
            await writer.wait_closed()
            self.closed.set()
            self.tasks.discard(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["smart_life", "tuya_smart"])
@pytest.mark.parametrize("mode,media,automatic", [
    (mode, media, False) for mode in ("answer", "batched_answer", "nondata_answer", "candidate_resend", "silent", "foreign", "stall_handshake", "eof_ready", "rejected")
    for media in (False, True)
    ] + [(mode, media, False) for mode, media in [("background", False), ("udp_answer", True), ("sd_silence", False), ("offline_report_http", False), ("qos1_wake", False), ("no_answer_udp", False), ("no_answer_udp", True), ("no_answer_udp_silent_control", False)]]
    + [(mode, False, True) for mode in ("no_answer_udp", "sd_silence", "no_answer_udp_silent_control", "offline_report_http")]
    + [(mode, False, automatic) for mode in ("cooldown_ready", "cooldown_sd_silence", "cooldown_lan_after_wake") for automatic in (False, True)]
    + [("play_mode", True, False), ("checked_peer_udp", True, False), ("endpoint_race", True, False), ("late_tcp_answer", True, False), ("lan_connect_fallback", True, False), ("lossy_seek", True, False)]
    + [(mode, True, False) for mode in ("account_sd_report", "account_sd_silence", "account_wrong_device", "wake_resend", "paged_day", "legacy_lan_connect_fallback")])
async def test_tcp_command_answer_then_catalog_uses_only_lan(monkeypatch, profile, mode, media, automatic, decodable_media, shared_commands=None, lan_key_reconnect=False, download_probe=False, output_root=None):
    paged_day = mode == "paged_day"
    if paged_day:
        mode = "answer"
    wake_resend = mode == "wake_resend"
    if wake_resend:
        mode = "answer"
    lossy_seek = mode == "lossy_seek"
    if lossy_seek:
        mode = "answer"
    account_sd_report = mode.startswith("account_")
    account_wrong_device = mode == "account_wrong_device"
    account_silence = mode == "account_sd_silence" or account_wrong_device
    legacy_fallback = mode == "legacy_lan_connect_fallback"
    lan_connect_fallback = mode == "lan_connect_fallback" or account_sd_report or legacy_fallback
    if lan_connect_fallback:
        mode = "sd_silence" if account_silence else "answer"
    late_tcp_answer = mode == "late_tcp_answer"
    if late_tcp_answer:
        mode = "no_answer_udp"
    endpoint_race = mode == "endpoint_race"
    if endpoint_race:
        mode = "answer"
    alternate_peer = mode == "checked_peer_udp"
    play_mode = mode == "play_mode" or alternate_peer
    if alternate_peer:
        mode = "no_answer_udp"
    elif play_mode:
        mode = "answer"
    fragments = '{"fragments":[{"start":100,"end":110}]}' if play_mode else ""
    play_options = {"play_mode_supported": play_mode, "fragments_json": fragments}
    lan_after_wake = mode == "cooldown_lan_after_wake"
    cooldown = mode.startswith("cooldown_")
    if cooldown:
        mode = "no_answer_udp" if mode == "cooldown_ready" or lan_after_wake else "sd_silence"
    connect_options = {"allow_wake": True, "retry_offer": True}
    if automatic:
        from custom_components.tuya_recordings.lib.native_relay_runtime import NativeRelayPlaybackWorker
        from custom_components.tuya_recordings.lib.commands import ON_DEMAND_DAY_CATALOG, ON_DEMAND_OFFER_RETRIES
        assert not ON_DEMAND_DAY_CATALOG.get() and not ON_DEMAND_OFFER_RETRIES.get()
        # Capture the real scheduled queue entry, then exercise its policy
        # through the wire fixture on this test's event loop.
        worker = object.__new__(NativeRelayPlaybackWorker)
        submitted = []
        def submit(work):
            submitted.append(work)
            work.results = []
            work.done.set()
        worker._submit = submit
        assert worker.catalog([date(2026, 11, 8)], None) == []
        work = submitted[0]
        assert work.allow_wake and not work.retry_offer
        connect_options = {"allow_wake": work.allow_wake, "retry_offer": work.retry_offer}
    async with Peer("silent" if mode.startswith("no_answer_udp") else "batched_answer" if mode == "udp_answer" else "answer" if mode in {"offline_report_http", "qos1_wake"} else mode) as peer, AsyncExitStack() as endpoints:
        if late_tcp_answer:
            peer.mode = "answer"
            peer.handshake_gate = asyncio.Event()
            peer.answer_with_offer_key = True
        config = camera_config()
        source = json.loads(config.config_json)
        source["p2pConfig"]["tcpRelay"] = token(peer.port).raw
        if endpoint_race:
            silent = await endpoints.enter_async_context(Peer("stall_handshake"))
            source["p2pConfig"]["tcpRelay"]["urls"] = [f"tcp4:127.0.0.1:{silent.port}"]
            source["p2pConfig"]["tcpRelay"]["urlsEx"] = [f"tcp4:127.0.0.1:{peer.port}"]
        config = replace(config, token=json.dumps(source["p2pConfig"]), config_json=json.dumps(source), app_profile_id=profile)
        if play_mode:
            config = replace(config, skill='{"localStorage":128}')
        if paged_day:
            config = replace(config, skill='{"localStorage":33554432}')
        if download_probe:
            config = replace(config, skill='{"localStorage":16843267}')
        config = replace(config, sd_low_power_wake=True, wake_direct=True,
                         sd_status_mqtt_dp="110", sd_status_mqtt_capable=True,
                         sd_status_lan_dp="")
        if lan_connect_fallback:
            # The LAN error callback uses sendCommand, not the stale initial
            # HTTP route. Preserve the subscribed report listener throughout.
            config = replace(config, sd_status_lan_dp="110", sd_status_mqtt_dp="",
                             sd_status_http_dp="110", sd_status_lan_error_route="mqtt")
            if legacy_fallback:
                config = replace(config, mqtt_protocol_version="2.2", sd_status_http_dp="",
                                 sd_status_mqtt_capable=False, sd_status_mqtt_device_id=True)
            class FailedLan:
                diagnostics = "fixture socket unavailable"
                def __init__(self, **kwargs): pass
                async def async_connect(self):
                    raise playback.NativeLanUnavailableError("fixture socket unavailable")
                async def async_close(self): pass
            monkeypatch.setattr(playback, "Lan302Client", FailedLan)
        from custom_components.tuya_recordings.lib.commands import CameraCommandQueue
        commands = shared_commands or CameraCommandQueue()
        monkeypatch.setattr(playback, "CAMERA_COMMANDS", commands)
        if cooldown:
            assert commands.reserve_wake(config.dev_id)
            until = time.monotonic() + 0.05
            commands._wake_after[config.dev_id] = until
            config = replace(config, sd_status_lan_dp="110", sd_status_lan_error_route="mqtt")
            class UnavailableLan:
                diagnostics = "fixture unavailable before query"
                def __init__(self, **kwargs): pass
                def configure_offer_metadata(self, **kwargs): pass
                async def async_send_offer(self, *args): pass
                async def async_connect(self):
                    if not lan_after_wake or "wake" not in events:
                        raise playback.NativeLanUnavailableError("fixture sleeping LAN")
                async def async_query_direct_dp(self, dp):
                    assert lan_after_wake and dp == "110"
                    events.append("SD status")
                    if lan_connect_fallback:
                        self._consume(encode_payload(config.local_key.encode(), 1, b"test",
                            {"devId": config.dev_id, "dps": {"248": 1}}, 0, 4, "2.3"))
                        assert self._dp_query is not None and not self._dp_query[1].done()
                    if account_wrong_device:
                        self._consume_message(self._account_topics[0], json.dumps({
                            "protocol": 4, "data": {"gwId": "other-camera", "dps": '{"110":"1"}'},
                        }).encode())
                        assert not self._dp_query[1].done()
                    return 1
                async def async_listen(self): pass
                async def async_close(self): pass
            monkeypatch.setattr(playback, "Lan302Client", UnavailableLan)
        loop = asyncio.get_running_loop()

        def gateway(api, version, body, extra):
            assert mode == "offline_report_http"
            assert (api, version, body, extra) == (
                "thing.m.device.dp.publish", "1.0",
                {"devId": config.dev_id, "gwId": config.dev_id, "dps": '{"110":null}'}, {},
            )
            events.append("SD status")
            assert session._moto._dp_query is not None
            loop.call_soon_threadsafe(session._moto._consume, encode_payload(config.local_key.encode(),
                1, b"test", {"devId": config.dev_id, "dps": {"110": 1}}, 0, 4, "2.3"))
            return True

        if lan_key_reconnect:
            config = replace(config, sd_status_lan_dp="110", sd_status_lan_error_route="mqtt")
        session = playback.NativeRelayPlaybackSession(config, APP_SESSION, call_api=gateway)
        peer.key = session._local.aes_key
        if endpoint_race:
            silent.key = peer.key
        receive_key = peer.key if mode.startswith("no_answer_udp") else ANSWER_KEY
        events = []
        if lan_key_reconnect:
            import hashlib
            import hmac
            from types import SimpleNamespace
            from custom_components.tuya_recordings.lib import native_lan_signaling as lan
            from importlib import import_module
            tiny = lan.tinytuya
            xenon = import_module("tinytuya.core.XenonDevice")
            real_socket = xenon.socket
            writes = []
            opened = []
            closed = []

            class Socket:
                def setsockopt(self, *args): pass
                def settimeout(self, value): pass
                def connect(self, address): opened.append(address)
                def close(self): closed.append(1)
                def sendall(self, raw): writes.append(tiny.parse_header(raw).cmd)

            monkeypatch.setattr(xenon, "socket", SimpleNamespace(
                **{name: getattr(real_socket, name) for name in (
                    "AF_INET", "AF_INET6", "SOCK_STREAM", "IPPROTO_TCP", "TCP_NODELAY", "timeout"
                )}, socket=lambda *a: Socket(),
            ))
            monkeypatch.setattr(tiny, "find_device", lambda **k: {"ip": "192.0.2.9", "version": "3.5"})
            monkeypatch.setattr(lan, "find_lan_device", lambda dev: tiny.find_device(dev_id=dev))
            class InterleavedLan(lan.Lan302Client):
                def _open_device(self):
                    device = super()._open_device()
                    replies = 0
                    def receive():
                        nonlocal replies
                        replies += 1
                        if replies == 2:
                            payload = b"remote-nonce-123" + hmac.new(
                                device.real_local_key, device.local_nonce, hashlib.sha256
                            ).digest()
                            return tiny.TuyaMessage(2, 4, 0, payload, 0, True, 0, None)
                        if replies == 3:
                            assert writes == [3, 5, 7]
                            events.append("SD status")
                            return tiny.TuyaMessage(3, 7, 0, b'{"dps":{"110":1}}', 0, True, 0, None)
                        return tiny.TuyaMessage(1, 8, 0, b'{"dps":{"248":1}}', 0, True, 0, None)
                    device._receive = receive
                    return device
            monkeypatch.setattr(playback, "Lan302Client", InterleavedLan)
        udp_transport = None
        udp_alternate = None
        alternate_checked = asyncio.Event()
        udp_remote = None
        nomination_task = None
        def deliver(raw):
            if udp_transport is None:
                session._on_direct_segment(raw)
            else:
                from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.crypto import hmac_sha1
                sender = udp_alternate if alternate_peer and int.from_bytes(raw[:4], "little") in (1, 2) else udp_transport
                sender.sendto(raw + hmac_sha1(receive_key, raw), udp_remote)
        lan_peer = KcpConversation(0, deliver)
        lan_media = {n: KcpConversation(n, deliver) for n in (1, 2)}
        lan_download = KcpConversation(3, deliver) if download_probe else None
        download_request = None
        download_window_replies = []
        media_sequence = 0
        playback_requests = []
        bootstrap_commands = []
        suppress_sd_media = False
        complete_sd_media = False

        def control(value):
            nonlocal media_sequence, download_request
            plain = decrypt_record(peer.key, value)
            if len(plain) < 20:
                return
            magic, request, _, high, low, length = struct.unpack_from("<IIIHHI", plain)
            if magic == 0x12345678:
                bootstrap_commands.append((high, low))
            if download_probe and (high, low) == (100, 8):
                download_request = request
                payload = struct.pack("<11I", 0, 18, 25, 16, 16, 133, 0, 0, 0, 0, 1)
                reply = struct.pack("<IIIHHI", magic, request, 1, high, low, len(payload)) + payload
                lan_peer.send(encrypt_record(receive_key, reply))
                # The camera does not transmit its reliable download until
                # its window query, carried on TCP, gets a direct reply.
                peer.send_segment(build_segment(3, 0x53, 0, 0, 0, 0, 0))
                return
            if magic == 0x12345678 and high in (6, 7):
                if high == 7:
                    playback_requests.append((request, low))
                if high == 7 and low == 21:
                    # Literal CameraSDK native overload layout, transcribed
                    # from 0031e0f8..0031e334, not the Python encoder.
                    position = struct.unpack_from("<i", plain, 32)[0]
                    assert plain == struct.pack("<IIIHHI7i", 0x12345678, request, 0, 7, 21, 28,
                                                0, 21, 0, position, 1, 100, 110)
                if not suppress_sd_media and (high, low) in {(7, 0), (7, 21), (7, 4)}:
                    if low in (0, 21):
                        media_sequence += 1
                    # Native readers must already exist: video can precede
                    # StartPlayBack's callback, and audio-open has no callback.
                    samples = ((1, 96, decodable_media[0]),) if low in (0, 21) else ((2, 0, decodable_media[2]),)
                    for channel, pt, payload in samples:
                        head = struct.pack("<I5I", request, 0, 0, 0, 0, 0)
                        rtp = struct.pack(">BBHII", 0x80, 0x80 | pt, media_sequence, 8000 * media_sequence, 1) + payload
                        lan_media[channel].send(encrypt_record(receive_key, head + struct.pack("<I", len(rtp)) + rtp))
                # Audio open/close has no SDK completion callback.
                if low not in (4, 5):
                    reply = struct.pack("<IIIHHIii", magic, request, 1, high, low, 8, 0, 1)
                    lan_peer.send(encrypt_record(receive_key, reply))
                    if complete_sd_media and high == 7 and low in (0, 21):
                        # Barry's wire sequence: accepted, zero-duration
                        # fragment end, completed task, and no media packets.
                        fragment_end = struct.pack("<IIIHHI5i", magic, request, 1, 7, 6, 20, 0, 6, 100, 100, 0)
                        completed = struct.pack("<IIIHHI2i", magic, request, 1, 7, low, 8, 0, 3)
                        lan_peer.send(encrypt_record(receive_key, fragment_end))
                        lan_peer.send(encrypt_record(receive_key, completed))
                return
            if magic == 0x12345678 and (high, low) == (3, 2 if paged_day else 1) and length == len(plain) - 20:
                events.append("LAN catalog")
                if late_tcp_answer:
                    peer.handshake_gate.set()
                if mode == "no_answer_udp_silent_control":
                    return
                if download_probe:
                    version = struct.pack("<I", 0x10002)
                    notice = struct.pack("<IIIHHI", magic, 0, 1, 10, 0, len(version)) + version
                    lan_peer.send(encrypt_record(receive_key, notice))
                payload = struct.pack("<9I", 0, 2026, 11, 8, 1, 0, 100, 110, 0)
                if paged_day:
                    assert plain[20:] == struct.pack("<64x5I", 0, 2026, 11, 8, 0)
                    payload = struct.pack("<80x4I3I", 0, 1, 50, 1, 0, 100, 110)
                reply = struct.pack("<IIIHHI", 0x12345678, request, 1, 3, low, len(payload)) + payload
                lan_peer.send(encrypt_record(receive_key, reply))
        lan_peer.set_message_handler(control)

        class Ice:
            diagnostics = "fixture direct"
            def __init__(self, *a, **k): self.candidate_callback = a[1]
            async def async_gather(self):
                if mode == "candidate_resend":
                    self.candidate_callback("candidate:1 1 udp 2130706431 192.0.2.9 12345 typ host")
            def set_receive_key(self, value): events.append("LAN key")
            def set_remote_credentials(self, *a): pass
            def add_remote_candidate(self, value): pass
            async def async_wait_for_nomination(self, timeout):
                if not session._answer.done():
                    await asyncio.shield(session._answer)
            def send_segment(self, raw):
                for segment in parse_segments(raw):
                    if segment.conversation == 0:
                        lan_peer.input(segment)
                    elif segment.conversation in lan_media:
                        lan_media[segment.conversation].input(segment)
                    elif download_probe and segment.conversation == 3:
                        lan_download.input(segment)
                        if segment.command == 0x54:
                            assert download_request is not None and segment.window > 0
                            download_window_replies.append(segment)
                            for kind, payload in ((1, decodable_media[1]), (3, decodable_media[2])):
                                frame = struct.pack("<HHIQIIII", kind, 0, len(payload), 100000, 0, 0,
                                                    download_request, 0) + payload
                                lan_download.send(encrypt_record(receive_key, frame))
                            completed = struct.pack("<IIIHHI3I", 0x12345678, download_request,
                                                    1, 100, 8, 12, 0, 1, 3)
                            lan_peer.send(encrypt_record(receive_key, completed))
            def close(self): pass

        from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.signaling.moto_client import MotoClient
        from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.signaling.envelope import decode_payload, encode_payload
        from types import SimpleNamespace
        from zlib import crc32

        class Mqtt(MotoClient):
            async def async_connect(self):
                self.candidates = []
                self.awake = False
                self.sd_queries = 0
                self._subscription = "granted_qos_1"
                self._broker_status = "connected"
                self._client = SimpleNamespace(publish=self.publish)

            async def publish(self, topic, payload, *, qos, **kwargs):
                if topic == f"m/w/{config.dev_id}":
                    if cooldown:
                        assert time.monotonic() >= until
                    assert payload == crc32(config.local_key.encode()).to_bytes(4, "big")
                    assert kwargs["retain"] is False
                    self.awake = qos == 1
                    if mode != "qos1_wake":
                        assert qos == 1
                    events.append("wake")
                    if mode == "answer" and media:
                        self._consume(encode_payload(config.local_key.encode(), 1, b"test",
                            {"devId": config.dev_id, "online": True, "lowPowerConnect": True,
                             "lastConnectChangeTime": 100}, 0, 1, "2.3"))
                    if mode == "offline_report_http":
                        self._consume(encode_payload(config.local_key.encode(), 1, b"test",
                            {"devId": config.dev_id, "online": False}, 0, 1, "2.3"))
                    return
                assert topic == f"smart/mb/out/{config.dev_id}"
                protocol, body = decode_payload(config.local_key.encode(), payload)
                if protocol == 5:
                    self.sd_queries += 1
                    if wake_resend and self.sd_queries == 1:
                        self._consume(encode_payload(config.local_key.encode(), 1, b"test",
                            {"devId": config.dev_id, "dps": {"248": 1}}, 0, 4, "2.3"))
                        self._consume(encode_payload(config.local_key.encode(), 1, b"test",
                            {"devId": config.dev_id, "online": True, "lowPowerConnect": False,
                             "lastConnectChangeTime": 101}, 0, 1, "2.3"))
                        return
                    if wake_resend:
                        assert self.sd_queries == 2
                    if lan_connect_fallback and not legacy_fallback:
                        # Independently inspect the APK PV2.3 GCM envelope,
                        # rather than accepting our own decoder's roundtrip.
                        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                        assert payload[:3] == b"2.3" and payload[11] == 0
                        decoded = json.loads(AESGCM(config.local_key.encode()).decrypt(
                            payload[12:24], payload[24:], payload[:12]))
                        assert decoded["protocol"] == 5
                        assert decoded["data"] == {"dps": {"110": None}}
                    assert not lan_after_wake, "Wake must reselect the available LAN route"
                    expected_query = {"dps": {"110": None}}
                    if legacy_fallback:
                        expected_query["devId"] = config.dev_id
                    assert qos == 1 and body == expected_query
                    assert events == ["wake"]
                    events.append("SD status")
                    if mode == "answer" and media:
                        self._consume(encode_payload(config.local_key.encode(), 1, b"test",
                            {"devId": config.dev_id, "online": True, "lowPowerConnect": False,
                             "lastConnectChangeTime": 101}, 0, 1, "2.3"))
                    if mode != "sd_silence" and (mode != "qos1_wake" or self.awake):
                        if account_sd_report:
                            assert self._account_topics == ("smart/mb/account-uid", "p1000018/mb/account-uid")
                            self._consume_message(self._account_topics[0], json.dumps({
                                "protocol": 4, "data": {"gwId": config.dev_id, "dps": '{"110":"1"}'},
                            }).encode())
                        else:
                            self._consume(encode_payload(config.local_key.encode(), 1, b"test",
                                {"devId": config.dev_id, "dps": {"110": 1.0 if profile == "smart_life" else "1.0"}}, 0, 4, "2.3"))
                    return
                assert protocol == 302 and qos == 0
                # Native JSON is passed unchanged to publishDevice by rsv.
                assert "path" not in body["header"]
                if body["header"]["type"] == "offer":
                    events.append("offer")

            async def async_send_candidate(self, candidate):
                nonlocal udp_remote, nomination_task
                await super().async_send_candidate(candidate)
                if mode == "candidate_resend":
                    self.candidates.append(candidate)
                    if len(self.candidates) == 2:
                        # The fixture's TCP peer runs concurrently with the MQTT resend.
                        async with asyncio.timeout(1):
                            while not peer.offers or session._command._channel.pending_count:
                                await asyncio.sleep(0.001)
                        assert session._command._last_ack.startswith("TCP:")
                        assert self.candidates[0] == candidate
                        self._consume(encode_payload(config.local_key.encode(), 1, b"test",
                            {"header": {"type": "answer", "sessionid": self._session_id},
                             "msg": {"sdp": answer_sdp()}}, 0, 302, "2.3"))
                if udp_transport is not None:
                    from test_ice_authentication import request
                    fields = candidate.split()
                    udp_remote = (fields[4], int(fields[5]))
                    async def nominate():
                        if late_tcp_answer:
                            pass  # Nominate before TCP completes, like Barry's log.
                        elif mode.startswith("no_answer_udp"):
                            async with asyncio.timeout(1):
                                while not peer.offers or session._command._channel.pending_count:
                                    await asyncio.sleep(0.001)
                            assert session._command._last_ack.startswith("TCP:")
                        else:
                            async with asyncio.timeout(1):
                                while not session._answer.done():
                                    await asyncio.sleep(0.001)
                        if udp_alternate is not None:
                            udp_alternate.sendto(request(nominate=False, password=session._local.ice_password,
                                username=f"{session._local.ice_ufrag}:camera".encode()), udp_remote)
                            await asyncio.wait_for(alternate_checked.wait(), 1)
                        udp_transport.sendto(request(password=session._local.ice_password,
                            username=f"{session._local.ice_ufrag}:camera".encode()), udp_remote)
                    nomination_task = asyncio.create_task(nominate())
            async def async_close(self):
                self._client = None
        monkeypatch.setattr(playback, "IceResponder", Ice)
        if mode in {"udp_answer", "no_answer_udp", "no_answer_udp_silent_control"}:
            from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport import ice_responder
            from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.crypto import hmac_sha1
            class CameraUdp(asyncio.DatagramProtocol):
                def __init__(self, alternate=False): self.alternate = alternate
                def datagram_received(self, data, address):
                    if data[:2] == b"\x01\x01":
                        if self.alternate:
                            alternate_checked.set()
                        return
                    assert address == udp_remote
                    assert data[-20:] == hmac_sha1(peer.key, data[:-20])
                    for segment in parse_segments(data[:-20]):
                        if segment.conversation == 0:
                            lan_peer.input(segment)
                        elif segment.conversation in lan_media:
                            lan_media[segment.conversation].input(segment)
            udp_transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                CameraUdp, local_addr=("127.0.0.1", 0))
            if alternate_peer:
                udp_alternate, _ = await loop.create_datagram_endpoint(
                    lambda: CameraUdp(True), local_addr=("127.0.0.1", 0))
            monkeypatch.setattr(ice_responder, "local_address", lambda: "127.0.0.1")
            monkeypatch.setattr(playback, "IceResponder", ice_responder.IceResponder)
        monkeypatch.setattr(playback, "MotoClient", Mqtt)
        monkeypatch.setattr(playback, "_ANSWER_TIMEOUT_SECONDS", 0.3)
        monkeypatch.setattr(playback, "_DISCONNECT_GRACE_SECONDS", 0)
        if mode in {"sd_silence", "qos1_wake"}:
            monkeypatch.setattr(playback, "_SD_STATUS_TIMEOUT_SECONDS", 0.08)
        if mode == "candidate_resend":
            monkeypatch.setattr(playback, "_OFFER_RETRY_OFFSETS", (0.08, 0.12, 0.16, 0.2))
        try:
            if mode in {"answer", "batched_answer", "nondata_answer", "udp_answer", "candidate_resend", "offline_report_http", "qos1_wake", "no_answer_udp"}:
                await session.connect(media=media, **connect_options)
                if mode == "no_answer_udp":
                    assert not session._answer.done()
                    assert session._answer_source == "none"
                    assert "control_bootstrap=authenticated_lan" in session.transport_diagnostics
                    session._on_signaling_failure("fixture broker loss")
                    assert not session._ended.done()
                    assert not session._mqtt_answers_alive
                elif mode == "candidate_resend":
                    assert session._answer_source == "mqtt" and session._offer_retries == 1
                else:
                    assert session._answer_source == "command"
                    assert session._command._blocked == 3
                    assert "source=TCP, tcp_attempts=1" in session._command.diagnostics
                assert not peer.closed.is_set(), "Signaling must remain alive during the direct session"
                page = await session.query_recordings(date(2026, 11, 8))
                if late_tcp_answer:
                    await asyncio.wait_for(asyncio.shield(session._answer), 1)
                    assert session._answer_source == "command"
                    assert peer.offers and session._command._tcp_ready
                assert len(page.items) == 1
                assert events == (["wake", "SD status", "offer", "offer", "LAN key", "LAN catalog"] if mode == "candidate_resend"
                                  else ["wake", "SD status", "offer", "LAN catalog"] if mode in {"udp_answer", "no_answer_udp"}
                                  else ["wake", "SD status", "offer", "LAN key", "LAN catalog"])
                if mode in {"udp_answer", "no_answer_udp"}:
                    assert session._ice._nominated.is_set()
                assert session._sd_status_query == "report_received"
                if mode == "offline_report_http":
                    assert session._sd_status_send_route == "http"
                    assert session._sd_status_route_basis == "mqtt_online_report"
                    assert session._sd_status_dispatch == "sent"
                    assert "sd_status_inventory_route=mqtt" in session.transport_diagnostics
                    assert "sd_status_online_report=False" in session.transport_diagnostics
                assert peer.opened == len(peer.offers) == 1
                if mode in {"batched_answer", "udp_answer"}:
                    assert peer.batched_frames == 1
                    assert session._command._connection._multi_attribute_frames == 1
                    assert "last_data_attributes=2" in session._command.diagnostics
                if mode in {"nondata_answer", "batched_answer", "udp_answer"}:
                    assert session._command._connection._empty_data_frames == 3
                    assert session._command._connection._decode_failures == 0
                assert session._command._tcp_ready
                # This batched peer holds a candidate ACK until another PUSH.
                # Retaining that bounded message is not a session failure.
                if mode == "udp_answer":
                    assert session._command._channel.pending_count <= 1
                else:
                    assert session._command._channel.pending_count == 0
                if download_probe:
                    from types import SimpleNamespace
                    from custom_components.tuya_recordings import client as client_module
                    from custom_components.tuya_recordings.lib.native_playback import NativePlaybackSessionRunner
                    runtime = NativeRelayRuntimeSession(config, app_session=APP_SESSION, first_frame_timeout=1)
                    loop = asyncio.get_running_loop()
                    def start(request, event_handler):
                        future = asyncio.run_coroutine_threadsafe(
                            runtime._stream_connected(session, request, event_handler), loop)
                        future.result(timeout=5)
                    def receive(dev, setup, auth, start_time, end_time, output, **kwargs):
                        return NativePlaybackSessionRunner(start).receive_clip(
                            start_time, end_time, output, native_download=True,
                            catalog_day=date(2026, 11, 8))
                    client = client_module.TuyaRecordingsClient(
                        {"media_sync_enabled": True}, media_storage_path=output_root,
                        recordings_backend=SimpleNamespace(clip_playback_available=True, receive_clip=receive))
                    monkeypatch.setattr(client, "_clip_playback_metadata", lambda *args: {})
                    monkeypatch.setattr(client, "refresh_recent_recordings", lambda: {
                        "cameras": [{"devId": config.dev_id, "clips": [{"start": 100, "end": 110}]}]})
                    result = await asyncio.wait_for(asyncio.to_thread(client.sync_recordings), 10)
                    assert result["downloaded"] == 1 and result["failed"] == 0
                    output = client.clip_path(config.dev_id, 100, 110)
                    with av.open(str(output)) as container:
                        pictures = list(container.decode(video=0))
                        assert len(pictures) == 1 and (pictures[0].width, pictures[0].height) == (16, 16)
                    with av.open(str(output)) as container:
                        assert sum(frame.samples for frame in container.decode(audio=0)) > 0
                    assert download_window_replies and session._command._transport_controls == 1
                    assert session._command._blocked_media_pushes == 3
                    assert session._download_wire_records == 2
                    assert peer.opened == 1 and not session._playback_started
                if media:
                    if mode == "answer" and not lan_key_reconnect:
                        assert session._moto.low_power_wake_confirmed
                        assert session._moto.low_power_connect is False
                    assert not any(high in (6, 9) for high, _ in bootstrap_commands), "SD connection must not start or stop a preview"
                    assert session._video.receive_sequence == session._audio.receive_sequence == 0
                    await session.start(start=100, end=110, **play_options)
                    async with asyncio.timeout(1):
                        video = await session.receive_frame()
                        audio = await session.receive_frame()
                    assert video.payload == decodable_media[1]
                    assert audio.payload == decodable_media[2]
                    decoded_video = av.CodecContext.create("h264", "r").decode(av.Packet(video.payload))
                    assert len(decoded_video) == 1
                    assert (decoded_video[0].width, decoded_video[0].height) == (16, 16)
                    assert audio.codec_info.codec == 133
                    decoder = av.CodecContext.create("pcm_mulaw", "r")
                    decoder.sample_rate = 8000
                    decoder.layout = "mono"
                    decoded_audio = decoder.decode(av.Packet(audio.payload))
                    assert sum(frame.samples for frame in decoded_audio) == 160
                    assert any(bytes(decoded_audio[0].planes[0]))
                    # Exercise the production conversion and browser packaging,
                    # not just the transport's receive queue.
                    chunks = []
                    with NativePlaybackBrowserStreamMuxer(chunks.append) as muxer:
                        for frame in (video, audio):
                            converted = NativeRelayRuntimeSession._convert_frame(frame, {}, "")
                            muxer.handle_event(playback_frame_event(converted, protocol=NATIVE_PLAYBACK_EVENT_VERSION))
                    packed = b"".join(chunks)
                    records = []
                    offset = 0
                    while offset < len(packed):
                        kind, timestamp, size = struct.unpack_from(">BQI", packed, offset)
                        offset += 13
                        records.append((kind, timestamp, packed[offset:offset + size]))
                        offset += size
                    assert offset == len(packed)
                    assert b"".join(data for kind, _, data in records if kind == 4) == audio.payload
                    mp4 = b"".join(data for kind, _, data in records if kind == 1)
                    with av.open(io.BytesIO(mp4), format="mp4") as source:
                        assert len(list(source.decode(video=0))) == 1
                    await session.pause()
                    await session.resume()
                    if lossy_seek:
                        from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.kcp_segment import parse_segment
                        transmit = session._control._transmit
                        lost_sequence = session._control._next_send_sequence
                        lost = 0
                        def lose_start(raw):
                            nonlocal lost
                            segment = parse_segment(raw)
                            if segment.command == 0x51 and segment.sequence == lost_sequence and lost < 8:
                                lost += 1
                                return
                            transmit(raw)
                        session._control._transmit = lose_start
                    try:
                        await session.seek(start=100, end=110, play_time=105, **play_options)
                    except Exception as error:
                        if lossy_seek:
                            error.add_note(f"lost={lost}, closed={session._control.closed}, pending={[(p.sequence, p.transmits) for p in session._control._pending]}, loop={session._control._retransmit_task}")
                        raise
                    async with asyncio.timeout(1):
                        assert (await session.receive_frame()).payload == video.payload
                        assert (await session.receive_frame()).payload == audio.payload
                    await session.stop()
                    # Catalog consumes 8; no preview commands consume IDs.
                    # Only seek changes the task's high word.
                    assert playback_requests == [
                        (0x00020009, 21 if play_mode else 0), (0x00020009, 4), (10, 1),
                        (0x0002000b, 2), (0x0003000c, 21 if play_mode else 0), (0x0003000c, 4),
                        (13, 3), (14, 5),
                    ]
                    if lossy_seek:
                        assert lost == 8 and not session._control.closed
                        for position in (101, 107, 102, 108):
                            await session.start(start=100, end=110, play_time=position, **play_options)
                            async with asyncio.timeout(1):
                                assert (await session.receive_frame()).payload == video.payload
                                assert (await session.receive_frame()).payload == audio.payload
                            await session.pause()
                            await session.resume()
                            await session.seek(start=100, end=110, play_time=position + 1, **play_options)
                            async with asyncio.timeout(1):
                                assert (await session.receive_frame()).payload == video.payload
                                assert (await session.receive_frame()).payload == audio.payload
                            await session.stop()
                        assert peer.opened == 1 and not session._control.closed
                    # Run the real interactive orchestration on the same LAN
                    # object, including its threaded event sink and stop path.
                    commands = queue.Queue()
                    interactive_events = []
                    interactive_chunks = []
                    with NativePlaybackBrowserStreamMuxer(interactive_chunks.append) as muxer:
                        def emit(event):
                            interactive_events.append(event)
                            accepted = muxer.handle_event(event)
                            if sum(e["payload"]["type"] == "media-codec" for e in interactive_events) == 2:
                                commands.put(("stop", None))
                            return accepted
                        runtime = NativeRelayRuntimeSession(config, app_session=APP_SESSION)
                        async with asyncio.timeout(2):
                            await runtime._interactive_connected(
                                session, NativePlaybackRequest(start=100, end=110, fragments_json=fragments,
                                                               catalog_day=date(2026, 11, 8)), emit, commands,
                            )
                    assert [event["payload"]["type"] for event in interactive_events] == [
                        "started", "media-codec", "media-codec", "finished",
                    ]
                    assert b"".join(interactive_chunks).startswith(b"TRS3")
                    assert not session._playback_started
                    # A valid start callback without SD media must time out,
                    # stop once, and never open another preview/connection.
                    suppress_sd_media = True
                    silent_events = []
                    runtime = NativeRelayRuntimeSession(
                        config, app_session=APP_SESSION, first_frame_timeout=0.02,
                    )
                    with pytest.raises(NativeRelayRuntimeError, match="no media.*video_frames=0, audio_frames=0"):
                        await runtime._interactive_connected(
                            session, NativePlaybackRequest(start=100, end=110, fragments_json=fragments),
                            silent_events.append, queue.Queue(),
                        )
                    assert [event["payload"]["type"] for event in silent_events] == ["started"]
                    assert not session._playback_started
                    assert [low for _, low in playback_requests[-4:]] == [21 if play_mode else 0, 4, 3, 5]
                    assert peer.opened == 1
                    assert not any(high in (6, 9) for high, _ in bootstrap_commands)
                    complete_sd_media = True
                    completed_events = []
                    runtime = NativeRelayRuntimeSession(config, app_session=APP_SESSION, first_frame_timeout=30)
                    with pytest.raises(NativeRelayRuntimeError, match="completed SD playback before delivering usable media.*video=False"):
                        async with asyncio.timeout(1):
                            await runtime._interactive_connected(
                                session, NativePlaybackRequest(start=100, end=110, fragments_json=fragments,
                                                               catalog_day=date(2026, 11, 8)),
                                completed_events.append, queue.Queue(),
                            )
                    assert [event["payload"]["type"] for event in completed_events] == ["started"]
                    assert session._fragment_end == "other_range"
                    assert not session._playback_started and peer.opened == 1
                    suppress_sd_media = complete_sd_media = False
                    await session.start(start=100, end=110, **play_options)
                    async with asyncio.timeout(1):
                        assert (await session.receive_frame()).payload == video.payload
                        assert (await session.receive_frame()).payload == audio.payload
                    await session.stop()
                if mode == "no_answer_udp" and not late_tcp_answer:
                    # A late conflicting key must not silently switch the live
                    # authenticated stream or leak either key into diagnostics.
                    session._on_answer(answer_sdp(), source="mqtt")
                    assert session._ended.done()
                    assert "conflicts" in str(session._ended.result())
            elif mode == "no_answer_udp_silent_control":
                await session.connect(media=False, **connect_options)
                assert not peer.closed.is_set()
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(session.query_recordings(date(2026, 11, 8)), 0.08)
                assert not session._answer.done()
                assert session._control_records == 0
                assert events == ["wake", "SD status", "offer", "LAN catalog"]
                assert session._offer_retries == 0
            elif mode == "sd_silence":
                with pytest.raises(playback.NativeRelayPlaybackError, match="did not report SD status") as error:
                    await session.connect(media=media, **connect_options)
                assert events == ["wake", "SD status"]
                assert peer.opened == 0 and not peer.offers
                assert "sd_status_send_route=mqtt" in str(error.value)
                assert f"sd_status_route_basis={'lan_connect_error' if cooldown or lan_connect_fallback else 'inventory'}" in str(error.value)
                assert "sd_status_dispatch=sent" in str(error.value)
                assert f"sd_status_inventory_route={'http' if lan_connect_fallback else 'mqtt'}" in str(error.value)
                assert "sd_status_online_report=None" in str(error.value)
                assert "offer=not_sent" in str(error.value)
            else:
                with pytest.raises(playback.NativeRelayPlaybackError, match="Timed out"):
                    await session.connect(media=media, retry_offer=mode != "background")
                assert events == (["offer"] if mode == "background" else ["wake", "SD status", "offer"])
                assert peer.opened == (0 if mode == "background" else 1)
        finally:
            if nomination_task is not None:
                nomination_task.cancel()
                await asyncio.gather(nomination_task, return_exceptions=True)
            if alternate_peer:
                assert session._ice._alternate_peer_segments > 0
            await session.close()
            await lan_peer.async_close()
            for channel in lan_media.values():
                await channel.async_close()
            if lan_download is not None:
                await lan_download.async_close()
            if udp_transport is not None:
                udp_transport.close()
            if udp_alternate is not None:
                udp_alternate.close()
        assert session._command is None and session._command_task is None
        if lan_key_reconnect:
            assert len(opened) == len(closed) == 1
            assert writes == [3, 5, 7, 32]


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["smart_life", "tuya_smart"])
async def test_sd_timeout_cleanup_then_fresh_wake_playback_and_repeated_seek(monkeypatch, profile, decodable_media):
    from custom_components.tuya_recordings.lib.commands import CameraCommandQueue
    commands = CameraCommandQueue()
    dev = camera_config().dev_id
    with monkeypatch.context() as patch:
        await test_tcp_command_answer_then_catalog_uses_only_lan(
            patch, profile, "account_sd_silence", True, False, decodable_media,
            shared_commands=commands,
        )
    assert commands.wake_report_on_cooldown(dev)
    # Advance the fixture's shared reservation, not the production timeout.
    commands._wake_after[dev] = time.monotonic() - 1
    assert not commands.wake_report_on_cooldown(dev)
    with monkeypatch.context() as patch:
        await test_tcp_command_answer_then_catalog_uses_only_lan(
            patch, profile, "lossy_seek", True, False, decodable_media,
            shared_commands=commands,
        )
    assert dev not in commands._wake_report_missing


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["smart_life", "tuya_smart"])
async def test_lan_interleaved_key_exchange_playback_seek_and_reconnect(monkeypatch, profile, decodable_media):
    from custom_components.tuya_recordings.lib.commands import CameraCommandQueue
    commands = CameraCommandQueue()
    dev = camera_config().dev_id
    for _ in range(2):
        commands._wake_after[dev] = time.monotonic() - 1
        with monkeypatch.context() as patch:
            await test_tcp_command_answer_then_catalog_uses_only_lan(
                patch, profile, "lossy_seek", True, False, decodable_media,
                shared_commands=commands, lan_key_reconnect=True,
            )


@pytest.mark.asyncio
async def test_native_command_receives_over_lan_without_sending_push_over_ice():
    received = []
    peer = None
    c = command(
        received.append,
        lambda raw: [peer.input(segment) for segment in parse_segments(raw)],
    )
    peer = KcpConversation(
        COMMAND_CONVERSATION,
        lambda raw: [c.input_direct(segment) for segment in parse_segments(raw)],
    )
    def respond(value):
        plain = decrypt_record(OFFER_KEY, value)
        _, length = struct.unpack_from(">HH", plain)
        assert json.loads(plain[4:4 + length])["header"]["path"] == "relay"
        peer.send(encrypt_record(OFFER_KEY, record(message())))
    peer.set_message_handler(respond)
    async def ready():
        return None
    try:
        offer = message("offer")
        offer["header"]["path"] = "relay"
        await c.start(ready, tcp=False)
        c.queue(json.dumps(offer).encode())
        assert not received
        peer.send(encrypt_record(OFFER_KEY, record(message())))
        assert len(received) == 1
        assert "source=LAN, tcp_attempts=0" in c.diagnostics
        assert c._connection._writer is None
        with pytest.raises(RuntimeError, match="cannot be restarted"):
            await c.start(ready, tcp=False)
        await c.finish_bootstrap()
        assert c._channel._retransmit_task is None
    finally:
        await c.async_close()
        await peer.async_close()


@pytest.mark.asyncio
async def test_ack_only_is_not_a_signaling_answer_and_reports_pending_segments():
    received = []
    c = command(received.append)
    try:
        c._input_source = "TCP"
        segment = parse_segments(build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 0))[0]
        c._input(segment)
        assert received == []
        assert "signals=0" in c.diagnostics
        assert "last_ack=TCP:sn=0:una=0" in c.diagnostics
        assert "pending_segments=0" in c.diagnostics
    finally:
        await c.async_close()


@pytest.mark.asyncio
async def test_cancelled_native_command_handshake_joins_every_task():
    async with Peer("stall_handshake") as peer:
        c = NativeCommandSignaling(
            token=token(peer.port), device_id="camera-device", uid="account-uid",
            session_id="session", key=OFFER_KEY, transmit_direct=lambda _: None,
            on_signal=lambda _: pytest.fail("No answer expected during cancellation"),
        )
        peer.key = OFFER_KEY
        ready = asyncio.Event()
        task = asyncio.create_task(c.start(ready.wait, tcp=True))
        try:
            async with asyncio.timeout(1):
                while not peer.opened:
                    await asyncio.sleep(0.001)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            await c.async_close()
        await asyncio.wait_for(peer.closed.wait(), 1)
        assert not c._tasks
        assert c._connection._writer is None
        assert c._connection._reader_task is None
        assert c._connection._keepalive_task is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["silent", "heartbeat"])
async def test_native_tcp_heartbeat_deadline_is_refreshed_and_never_reconnects(monkeypatch, mode):
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport import relay_connection
    monkeypatch.setattr(relay_connection, "_KEEPALIVE_TIMEOUT_SECONDS", 0.25, raising=False)
    async with Peer(mode) as peer:
        peer.key = OFFER_KEY
        c = NativeCommandSignaling(
            token=token(peer.port), device_id="camera-device", uid="account-uid",
            session_id="session", key=OFFER_KEY, transmit_direct=lambda _: None,
            on_signal=lambda _: pytest.fail("Heartbeat is not a signaling answer"),
        )
        ready = asyncio.Event()
        task = asyncio.create_task(c.start(ready.wait, tcp=True))
        try:
            async with asyncio.timeout(1):
                while not c._tcp_ready:
                    await asyncio.sleep(0.001)
            if mode == "heartbeat":
                await asyncio.sleep(0.35)
                assert c._tcp_ready
                assert c._connection._received_frames[0xF5] == 5
            async with asyncio.timeout(1):
                while c._connection._failure != "heartbeat_timeout":
                    await asyncio.sleep(0.001)
            assert not c._tcp_ready
            assert c._connection._phase == "timed_out"
            assert c._tcp_attempts == peer.opened == 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await c.async_close()


@pytest.mark.asyncio
async def test_command_retransmits_back_off_within_the_owner_deadline(monkeypatch):
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport import kcp_conversation
    now = 0
    sent = []
    monkeypatch.setattr(kcp_conversation, "_now_milliseconds", lambda: now)
    channel = KcpConversation(COMMAND_CONVERSATION, lambda _: sent.append(now), backoff=True)
    try:
        channel.send(b"fixture")
        for now in range(100, 20001, 100):
            channel._retransmit_once()
        assert sent == [0, 300, 900, 2100, 4500, 9300, 18900]
        assert not channel.closed
        channel.discard_pending()
        assert channel._retransmit_task is None
    finally:
        await channel.async_close()


@pytest.mark.parametrize("alter", ["missing", "tampered"])
def test_native_tcp_handshake_rejects_missing_or_invalid_mac(alter):
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.exceptions import TuyaIpcP2pProtocolError
    key = b"0123456789abcdef"
    frame = assemble_handshake_frame(1, key, bytes(16), b"sid", b"user", b'{"statuscode":200}')[4:]
    if alter == "missing":
        frame = frame[:-36]
    else:
        frame = frame[:-1] + bytes([frame[-1] ^ 1])
    with pytest.raises(TuyaIpcP2pProtocolError, match="MAC"):
        parse_handshake_frame(key, frame)


@pytest.mark.asyncio
async def test_command_cleanup_failure_still_closes_other_transports():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    s = playback.NativeRelayPlaybackSession(camera_config(), APP_SESSION)
    command_close = AsyncMock(side_effect=RuntimeError("fixture cleanup failure"))
    direct_close, mqtt_close, ice_close = AsyncMock(), AsyncMock(), Mock()
    s._command = SimpleNamespace(async_close=command_close)
    s._session = SimpleNamespace(async_close=direct_close)
    s._moto = SimpleNamespace(async_close=mqtt_close, async_send_disconnect=AsyncMock())
    s._ice = SimpleNamespace(close=ice_close)
    with pytest.raises(playback.NativeRelayPlaybackError, match="native command cleanup failed"):
        await s.close()
    direct_close.assert_awaited_once()
    mqtt_close.assert_awaited_once()
    ice_close.assert_called_once()
    assert s._session is None and s._moto is None and s._ice is None
    # Failed ownership remains visible so the runtime cannot start a replacement.
    assert s._command is not None
    s._command = None


@pytest.mark.asyncio
async def test_command_answer_remains_available_after_other_channels_fail():
    from types import SimpleNamespace
    s = playback.NativeRelayPlaybackSession(camera_config(), APP_SESSION)
    s._answer = asyncio.get_running_loop().create_future()
    s._ended = asyncio.get_running_loop().create_future()
    s._command = SimpleNamespace(accepting_signals=True)
    s._on_signaling_failure("fixture MQTT EOF", transport="MQTT")
    s._on_signaling_failure("fixture LAN EOF", transport="LAN")
    assert not s._answer.done()
    s._on_command_signal(message(sid=s.local_cid))
    assert s._answer_source == "command"
    s._command = None
    await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,reason", [("rejected", "handshake_rejected"), ("eof_ready", "peer_eof")])
async def test_tcp_closure_reason_is_preserved_without_reconnect(mode, reason):
    async with Peer(mode) as peer:
        c = NativeCommandSignaling(
            token=token(peer.port), device_id="camera-device", uid="account-uid",
            session_id="session", key=OFFER_KEY, transmit_direct=lambda _: None,
            on_signal=lambda _: pytest.fail("Rejected connection must not yield an answer"),
        )
        peer.key = OFFER_KEY
        ready = asyncio.Event()
        task = asyncio.create_task(c.start(ready.wait, tcp=True))
        try:
            async with asyncio.timeout(1):
                while reason not in c._connection.diagnostics or c._tcp_ready:
                    await asyncio.sleep(0.001)
            assert c._state != "tcp_signaling_ready"
            assert "signals=0" in c.diagnostics
            assert peer.opened == 1
            if mode == "rejected":
                assert "handshake_status=403" in c.diagnostics
            else:
                assert "read_stage=header, read_expected=4, read_partial=0" in c.diagnostics
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await c.async_close()


@pytest.mark.asyncio
async def test_handshake_return_cannot_resurrect_closed_tcp():
    c = command(lambda _: None)

    class ClosedAtHandshake:
        async def async_connect(self):
            c._on_tcp_closed(ConnectionError("peer closed after handshake"))

        async def async_close(self):
            pass

    c._connection = ClosedAtHandshake()
    try:
        await c.start(lambda: asyncio.sleep(0), tcp=True)
        assert c._tcp_closed and not c._tcp_ready
        assert c._state != "tcp_signaling_ready"
        assert c._tcp_attempts == 1
    finally:
        await c.async_close()


@pytest.mark.asyncio
async def test_apk_command_push_routing_and_tcp_sequence_wrap():
    c = command(lambda _: None)
    tcp, lan = [], []
    c._connection.write_segment = tcp.append
    c._direct = lan.append
    c._tcp_ready = c._direct_ready = True
    try:
        for sequence in (0xFFFFFFFF, 0xFFFFFFFF, 0, 0, 1):
            c._write(build_segment(COMMAND_CONVERSATION, CMD_PUSH, 0, 512, 0, sequence, 0, b"x"))
        assert [s.sequence for raw in tcp for s in parse_segments(raw)] == [0xFFFFFFFF, 0, 1]
        assert lan == []
        ack = build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 0)
        c._write(ack)
        assert tcp[-1] == lan[-1] == ack
        assert "tcp_duplicate_pushes_suppressed=2" in c.diagnostics
    finally:
        await c.async_close()


@pytest.mark.asyncio
async def test_direct_command_segment_remains_visible_in_routing_diagnostics():
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.direct_session import DirectSession
    session = DirectSession(lambda _: None)
    c = command(lambda _: None)
    session.set_signaling_handler(c.input_direct)
    try:
        session.input_segment(build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 0))
        assert f"{COMMAND_CONVERSATION}:0x52=1" in session.diagnostics
        assert "packets=LAN:0x52=1" in c.diagnostics
        assert "signals=0" in c.diagnostics
    finally:
        await session.async_close()
        await c.async_close()


def test_wake_confirmation_does_not_regress_after_offer_resends():
    session = playback.NativeRelayPlaybackSession(camera_config(), APP_SESSION)
    session._wake_status = "sent_unconfirmed"
    session._sd_status_query = "report_received"
    assert "wake_status=confirmed" in session.transport_diagnostics


@pytest.mark.asyncio
async def test_command_listener_is_attached_before_ice_gather_receives_a_packet(monkeypatch):
    from unittest.mock import AsyncMock
    s = playback.NativeRelayPlaybackSession(camera_config(), APP_SESSION)
    observed = []

    class Ice:
        diagnostics = "fixture early LAN command"
        def __init__(self, *a, **kw):
            self.deliver = kw["on_segment"]
        async def async_gather(self):
            assert s._session is not None and s._command is not None
            self.deliver(build_segment(COMMAND_CONVERSATION, 0x52, 0, 512, 0, 0, 0))
            observed.append(s._session.diagnostics)
            s._on_answer(answer_sdp(), source="fixture")
        def set_receive_key(self, key): pass
        def set_remote_credentials(self, *args): pass
        def add_remote_candidate(self, value): pass
        async def async_wait_for_nomination(self, timeout): pass
        def send_segment(self, value): pass
        def close(self): pass

    class Mqtt:
        def __init__(self, **kw): pass
        async_connect = AsyncMock()
        async_send_offer = AsyncMock()
        async_send_candidate = AsyncMock()
        async_send_disconnect = AsyncMock()
        async_close = AsyncMock()

    monkeypatch.setattr(playback, "IceResponder", Ice)
    monkeypatch.setattr(playback, "MotoClient", Mqtt)
    monkeypatch.setattr(NativeCommandSignaling, "start", AsyncMock())
    monkeypatch.setattr(playback, "_DISCONNECT_GRACE_SECONDS", 0)
    try:
        await s.connect(media=False)
        assert s._connected
        assert f"{COMMAND_CONVERSATION}:0x52=1" in observed[0]
    finally:
        await s.close()
