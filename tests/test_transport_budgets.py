"""Offline transport budgets, with real loopback handshakes and UDP routing."""

import asyncio
import socket
import struct
from dataclasses import replace
from types import SimpleNamespace

import pytest

from test_native_relay_playback import APP_SESSION, ANSWER_KEY, camera_config, session
from test_native_command_signaling import Peer, token, OFFER_KEY, COMMAND_CONVERSATION
from custom_components.tuya_recordings.lib import native_relay_playback as playback
from custom_components.tuya_recordings.lib.native_playback_stream import NativeDownloadStreamParser
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.crypto import encrypt_record
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.signaling.handshake_signer import HandshakeSigner
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.direct_session import DirectSession
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport import relay_connection as tcp
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.kcp_segment import build_segment, CMD_PUSH
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.relay_framing import keepalive_frame
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.exceptions import TuyaIpcP2pConnectionError


def control(request, high, low, payload):
    return encrypt_record(ANSWER_KEY, struct.pack(
        "<IIIHHI", 0x12345678, request, 1, high, low, len(payload)
    ) + payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", [9, 0x20009])
async def test_control_prunes_stale_sequence_before_and_after_match_keeps_future_acks(request_id):
    s = session()
    s._ended = asyncio.get_running_loop().create_future()
    ack = struct.pack("<ii", 0, 1)
    # The task word must not turn an old sequence into a future request.
    for request in (0xF0000008, 0x1000A, request_id, 0xE0000008, 0x3000B):
        s._on_control_record(control(request, 7, 1, ack), ANSWER_KEY)
    await asyncio.wait_for(s._wait_for_control_response(request_id, (7, 1)), 0.2)
    assert [command.request_id for command in s._control_messages._queue] == [0x1000A, 0x3000B]
    assert s._control_messages.queued_bytes == 2 * len(ack)
    await asyncio.wait_for(s._wait_for_control_response(0x1000A, (7, 1)), 0.2)
    await asyncio.wait_for(s._wait_for_control_response(0x3000B, (7, 1)), 0.2)
    assert s._control_messages.empty() and s._control_messages.queued_bytes == 0
    assert not s._ended.done()


@pytest.mark.asyncio
async def test_unmatched_future_ack_wait_yields_and_honors_deadline(monkeypatch):
    s = session()
    loop = asyncio.get_running_loop()
    s._ended = loop.create_future()
    s._on_control_record(control(10, 7, 1, struct.pack("<ii", 0, 1)), ANSWER_KEY)
    monkeypatch.setattr(playback, "_CONTROL_RESPONSE_TIMEOUT_SECONDS", 0.02)
    heartbeat = asyncio.Event()
    handle = loop.call_later(0.005, heartbeat.set)
    try:
        with pytest.raises(playback.NativeRelayPlaybackError, match="did not acknowledge"):
            await s._wait_for_control_response(9, (7, 1))
        assert heartbeat.is_set()
        assert s._control_messages.qsize() == 1
        await asyncio.wait_for(s._wait_for_control_response(10, (7, 1)), 0.2)
        assert s._control_messages.queued_bytes == 0
    finally:
        handle.cancel()


@pytest.mark.asyncio
async def test_playback_start_wait_prunes_old_task_without_losing_future_operation_ack():
    s = session()
    s._ended = asyncio.get_running_loop().create_future()
    ack = struct.pack("<ii", 0, 1)
    for request in (0x20008, 0x20009, 10):
        s._on_control_record(control(request, 7, 0, ack), ANSWER_KEY)
    await asyncio.wait_for(s._wait_for_playback_responses(0x20009), 0.2)
    assert s._control_messages.qsize() == 1
    assert s._control_messages.queued_bytes == len(ack)
    await asyncio.wait_for(s._wait_for_control_response(10, (7, 0)), 0.2)
    assert s._control_messages.empty()


@pytest.mark.asyncio
async def test_large_download_frames_have_aggregate_byte_budget_and_release_on_read():
    s = session()
    s._ended = asyncio.get_running_loop().create_future()
    s._download_parser = NativeDownloadStreamParser(2)
    s._connected = s._playback_started = True
    s._control = object()
    payload = bytes(8 * 1024 * 1024)
    wire = encrypt_record(ANSWER_KEY, struct.pack(
        "<HH7I", 1, 0, len(payload), 0, 0, 0, 0, 0x20001, 0
    ) + payload)
    s._on_download_record(wire, ANSWER_KEY)
    s._on_download_record(wire, ANSWER_KEY)
    assert s._media_frames.qsize() == 2
    assert s._media_frames.queued_bytes == playback._MEDIA_QUEUE_BYTES
    assert len((await s.receive_frame()).payload) == len(payload)
    assert s._media_frames.queued_bytes == len(payload)
    s._on_download_record(wire, ANSWER_KEY)
    waiter = asyncio.create_task(s._receive_or_transport_failure(s._control_messages))
    await asyncio.sleep(0)
    s._on_download_record(wire, ANSWER_KEY)
    with pytest.raises(playback.NativeRelayPlaybackError, match="download queue is full"):
        await asyncio.wait_for(waiter, 0.2)
    assert s._media_frames.qsize() == 2
    assert s._media_frames.queued_bytes == playback._MEDIA_QUEUE_BYTES
    with pytest.raises(playback.NativeRelayPlaybackError):
        await s.receive_frame()
    s._reset_media_state()
    assert s._media_frames.queued_bytes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("label,limit", [("control", 64), ("media", 256)])
async def test_count_overflow_wakes_independent_reader_without_loop_exception(label, limit):
    s = session()
    s._ended = asyncio.get_running_loop().create_future()
    queue = s._control_messages if label == "control" else s._media_frames
    other = s._media_frames if label == "control" else s._control_messages
    reader = asyncio.create_task(s._receive_or_transport_failure(other))
    await asyncio.sleep(0)
    for _ in range(limit + 1):
        s._put_nowait(queue, SimpleNamespace(payload=b"x"), label)
    with pytest.raises(playback.NativeRelayPlaybackError, match=f"{label} queue is full"):
        await asyncio.wait_for(reader, 0.2)
    assert queue.qsize() == limit


@pytest.mark.asyncio
async def test_control_bytes_fail_terminal_before_count_limit():
    s = session()
    s._ended = asyncio.get_running_loop().create_future()
    s._control_messages.byte_limit = 7
    s._on_control_record(control(1, 7, 1, bytes(8)), ANSWER_KEY)
    assert s._ended.done() and s._control_messages.empty()


@pytest.mark.asyncio
async def test_control_notices_are_inline_and_future_acks_survive_other_waiters():
    s = session()
    s._ended = asyncio.get_running_loop().create_future()
    s._playback_started = True
    s._stream_id = 0x20008
    for _ in range(300):
        s._on_control_record(control(0, 10, 0, struct.pack("<I", 0x10002)), ANSWER_KEY)
        s._on_control_record(control(0x20008, 7, 0, struct.pack("<ii", 0, 3)), ANSWER_KEY)
    assert s.download_device_version == (1, 2)
    assert s._playback_complete.is_set()
    assert s._control_messages.empty() and not s._ended.done()
    ack = struct.pack("<ii", 0, 1)
    s._on_control_record(control(2, 7, 2, ack), ANSWER_KEY)
    s._on_control_record(control(1, 7, 1, ack), ANSWER_KEY)
    await asyncio.wait_for(s._wait_for_control_response(1, (7, 1)), 0.2)
    assert s._control_messages.qsize() == 1
    await asyncio.wait_for(s._wait_for_control_response(2, (7, 2)), 0.2)
    assert s._control_messages.empty() and s._control_messages.queued_bytes == 0


@pytest.mark.asyncio
async def test_selective_wait_cancel_does_not_consume_future_ack():
    s = session()
    s._ended = asyncio.get_running_loop().create_future()
    s._on_control_record(control(2, 7, 2, struct.pack("<ii", 0, 1)), ANSWER_KEY)
    waiter = asyncio.create_task(s._wait_for_control_response(1, (7, 1)))
    await asyncio.sleep(0)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    await asyncio.wait_for(s._wait_for_control_response(2, (7, 2)), 0.2)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["ready", "delayed", "cancel", "lan_failure", "fallback", "mqtt_failure"])
async def test_optional_mqtt_overlaps_lan_preserves_listener_order_and_joins(monkeypatch, outcome):
    events = []
    entered = asyncio.Event()
    lan_release = asyncio.Event()
    mqtt_release = asyncio.Event()
    lan_finished = asyncio.Event()
    class Lan:
        diagnostics = "fixture LAN"
        def __init__(self, **_): pass
        async def async_connect(self):
            events.append("lan_connect")
            await entered.wait()
            await lan_release.wait()
            lan_finished.set()
            if outcome == "lan_failure":
                raise playback.NativeLanSignalError("fixture rejected")
            if outcome == "fallback":
                raise playback.NativeLanUnavailableError("fixture unavailable")
        async def async_send_offer(self, *_): events.append("lan_offer")
        async def async_close(self): events.append("lan_close")
    class Mqtt:
        def __init__(self, **_): pass
        async def async_connect(self):
            events.append("mqtt_connect")
            entered.set()
            try:
                await mqtt_release.wait()
                if outcome == "mqtt_failure":
                    s._on_signaling_failure("fixture broker failed")
                    raise TuyaIpcP2pConnectionError("fixture broker failed")
            finally:
                events.append("mqtt_connect_joined")
            events.append("mqtt_subscribed")
        async def async_send_offer(self, *_): events.append("mqtt_offer")
        async def async_close(self): events.append("mqtt_close")
    monkeypatch.setattr(playback, "Lan302Client", Lan)
    monkeypatch.setattr(playback, "MotoClient", Mqtt)
    s = playback.NativeRelayPlaybackSession(replace(camera_config(), p2p_policy=1), APP_SESSION)
    s._answer = asyncio.get_running_loop().create_future()
    s._ended = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(s._open_signaling("sdp", [], "trace", {}, {}))
    await asyncio.wait_for(entered.wait(), 0.5)
    assert "lan_connect" in events and not task.done()
    if outcome in {"ready", "mqtt_failure"}:
        mqtt_release.set()
        await asyncio.sleep(0)
    if outcome != "cancel":
        lan_release.set()
        await asyncio.wait_for(lan_finished.wait(), 0.5)
    if outcome in {"cancel", "lan_failure"}:
        if outcome == "cancel":
            task.cancel()
        error = asyncio.CancelledError if outcome == "cancel" else playback.NativeRelayPlaybackError
        with pytest.raises(error):
            await asyncio.wait_for(task, 0.5)
        assert "lan_offer" not in events and "mqtt_offer" not in events
        assert events.index("mqtt_connect_joined") < events.index("mqtt_close")
        assert s._answer_mqtt is None
    else:
        if outcome == "delayed":
            await asyncio.sleep(0.02)
            assert not task.done() and "lan_offer" not in events
            assert "mqtt_close" not in events
        mqtt_release.set()
        await asyncio.wait_for(task, 0.5)
        offer = "mqtt_offer" if outcome == "fallback" else "lan_offer"
        assert events[-1] == offer
        if outcome != "mqtt_failure":
            assert events.index("mqtt_subscribed") < events.index(offer)
    assert events.count("mqtt_connect") == 1
    assert s._auxiliary_mqtt_task is None
    assert not s._ended.done()
    await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["smart_life", "tuya_smart"])
async def test_delayed_real_mqtt_setup_then_mqtt_only_answer_to_lan_offer(monkeypatch, profile):
    from test_native_relay_playback import StatusBroker, answer_sdp
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.signaling import moto_client
    from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.signaling.envelope import encode_payload

    events = []
    connect_started = asyncio.Event()
    connect_release = asyncio.Event()
    subscribe_started = asyncio.Event()
    subscribe_release = asyncio.Event()
    lan_connected = asyncio.Event()
    brokers = []
    class Broker(StatusBroker):
        def __init__(self, **_):
            self.inbound = asyncio.Queue()
            brokers.append(self)
        async def __aenter__(self):
            events.append("mqtt_connect")
            connect_started.set()
            await connect_release.wait()
            return self
        async def __aexit__(self, *_): events.append("mqtt_close")
        async def subscribe(self, topic, *, qos, timeout):
            assert timeout == moto_client._CONNECT_TIMEOUT_SECONDS
            events.append("device_subscribe" if isinstance(topic, str) else "account_subscribe")
            subscribe_started.set()
            await subscribe_release.wait()
            return (1,) if isinstance(topic, str) else (1, 1)
        async def publish(self, *_, **__):
            raise AssertionError("Auxiliary listener must not publish offers or wakes")
        @property
        async def messages(self):
            while True:
                yield await self.inbound.get()
    class Lan:
        def __init__(self, **_): pass
        async def async_connect(self):
            events.append("lan_connect")
            # The original serial implementation deadlocks here.
            await connect_started.wait()
            lan_connected.set()
        async def async_send_offer(self, *_):
            assert "account_subscribe" in events
            events.append("lan_offer")
            key = s._native_config.local_key.encode()
            wire = encode_payload(key, 1, b"test", {
                "header": {"type": "answer", "sessionid": s._stream_config.p2p_session.session_id},
                "msg": {"sdp": answer_sdp()},
            }, 0, 302, s._native_config.mqtt_protocol_version)
            brokers[0].inbound.put_nowait(SimpleNamespace(
                topic=f"smart/mb/in/{s._native_config.dev_id}", payload=wire,
            ))
        async def async_close(self): events.append("lan_close")
    monkeypatch.setattr(playback, "Lan302Client", Lan)
    monkeypatch.setattr(moto_client.aiomqtt, "Client", Broker)
    s = playback.NativeRelayPlaybackSession(replace(
        camera_config(), p2p_policy=1, app_profile_id=profile
    ), APP_SESSION)
    s._answer = asyncio.get_running_loop().create_future()
    s._ended = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(s._open_signaling("sdp", [], "trace", {}, {}))
    try:
        await asyncio.wait_for(lan_connected.wait(), 0.5)
        # LAN has connected while the broker is still completing connection.
        assert not task.done() and "lan_offer" not in events
        connect_release.set()
        await asyncio.wait_for(subscribe_started.wait(), 0.5)
        await asyncio.sleep(0.02)
        assert not task.done() and "mqtt_close" not in events
        subscribe_release.set()
        await asyncio.wait_for(task, 0.5)
        answer = await asyncio.wait_for(asyncio.shield(s._answer), 0.5)
        assert answer.aes_key == ANSWER_KEY and s._answer_source == "mqtt"
        assert events.count("mqtt_connect") == events.count("lan_connect") == 1
        assert events.count("lan_offer") == 1 and len(brokers) == 1
        assert events.index("mqtt_connect") < events.index("device_subscribe")
        assert events.index("account_subscribe") < events.index("lan_offer")
        assert s._answer_mqtt is not None and s._auxiliary_mqtt_task is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await s.close()


@pytest.mark.asyncio
async def test_direct_unknown_id_diagnostics_remain_bounded_without_changing_routing():
    direct = DirectSession(lambda _: None)
    try:
        for channel in range(16):
            direct.conversation(channel)
        for channel in range(1000, 6000):
            direct.input_segment(build_segment(channel, CMD_PUSH, 0, 512, 0, 0, 0, b"x"))
        assert len(direct._segment_counts) <= 64
        assert direct._malformed_datagrams == 5000
        assert direct._unclassified_segments > 4900
        received = []
        direct.control.set_message_handler(received.append)
        direct.input_segment(build_segment(0, CMD_PUSH, 0, 512, 0, 0, 0, b"ok"))
        assert received == [b"ok"]
        assert len(direct._conversations) == 16
    finally:
        await direct.async_close()


def connection(port):
    t = token(port)
    return tcp.RelayConnection(t, HandshakeSigner(
        t.credential, t.expire_timestamp, "camera-device", t.session_id, "account-uid"
    ), "camera-device", "account-uid", OFFER_KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [False, True])
async def test_real_udp_kcp_control_routing_notices_ack_and_terminal_overflow(overflow):
    loop = asyncio.get_running_loop()
    s = session()
    s._ended = loop.create_future()
    direct = DirectSession(lambda _: None)
    direct.control.set_message_handler(lambda raw: s._on_control_record(raw, ANSWER_KEY))
    delivered = asyncio.Queue()
    class Receiver(asyncio.DatagramProtocol):
        def datagram_received(self, data, _address):
            direct.input_segment(data)
            delivered.put_nowait(None)
    transport, _ = await loop.create_datagram_endpoint(Receiver, local_addr=("127.0.0.1", 0))
    sender, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol,
        remote_addr=transport.get_extra_info("sockname"))
    reader = None
    try:
        if overflow:
            s._control_messages.byte_limit = 8
            reader = asyncio.create_task(s._receive_or_transport_failure(s._media_frames))
            records = [control(1, 7, 1, bytes(8)), control(2, 7, 2, bytes(8))]
        else:
            records = [control(0, 10, 0, struct.pack("<I", 0x10002))] * 100
            records += [control(2, 7, 2, struct.pack("<ii", 0, 1)),
                        control(1, 7, 1, struct.pack("<ii", 0, 1))]
        for sequence, record in enumerate(records):
            sender.sendto(build_segment(0, CMD_PUSH, 0, 512, 0, sequence, 0, record))
            await asyncio.wait_for(delivered.get(), 0.5)
        if overflow:
            with pytest.raises(playback.NativeRelayPlaybackError, match="control queue is full"):
                await asyncio.wait_for(reader, 0.2)
            assert s._control_messages.queued_bytes == 8
        else:
            await asyncio.wait_for(s._wait_for_control_response(1, (7, 1)), 0.2)
            await asyncio.wait_for(s._wait_for_control_response(2, (7, 2)), 0.2)
            assert s.download_device_version == (1, 2)
            assert s._control_messages.empty() and not s._ended.done()
    finally:
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        sender.close()
        transport.close()
        await direct.async_close()


class NonReadingPeer(Peer):
    async def __aexit__(self, *args):
        # This peer deliberately cannot observe EOF while its read is gated.
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await super().__aexit__(*args)

    async def read(self, reader):
        self.reads = getattr(self, "reads", 0) + 1
        if self.reads > 2:
            await asyncio.Event().wait()
        return await super().read(reader)


@pytest.mark.asyncio
async def test_loopback_complete_handshake_then_nonreading_tcp_exhausts_budget():
    async with NonReadingPeer("silent") as peer:
        peer.key = OFFER_KEY
        c = connection(peer.port)
        closed = []
        c.set_close_handler(closed.append)
        try:
            await c.async_connect()
            assert c._phase == "ready" and peer.opened == 1
            c._writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            frame = build_segment(COMMAND_CONVERSATION, CMD_PUSH, 0, 512, 0, 0, 0, bytes(32000))
            with pytest.raises(TuyaIpcP2pConnectionError, match="write_buffer_exhausted"):
                for _ in range(100):
                    c.write_segment(frame)
            assert c._writer.transport.get_write_buffer_size() <= tcp._WRITE_BUFFER_BYTES
            assert len(closed) == 1 and isinstance(closed[0], TuyaIpcP2pConnectionError)
        finally:
            await c.async_close()
        assert c._drain_task is None and c._reader_task is None
        assert len(closed) == 1


@pytest.mark.asyncio
async def test_loopback_handshake_then_stalled_writer_drain_fails_and_joins(monkeypatch):
    async with Peer("silent") as peer:
        peer.key = OFFER_KEY
        c = connection(peer.port)
        closed = asyncio.Event()
        failures = []
        c.set_close_handler(lambda error: (failures.append(error), closed.set()))
        try:
            await c.async_connect()
            assert peer.opened == 1
            async def stalled():
                await asyncio.Event().wait()
            monkeypatch.setattr(c._writer, "drain", stalled)
            monkeypatch.setattr(tcp, "_WRITE_DRAIN_TIMEOUT_SECONDS", 0.02)
            c._write_frame(keepalive_frame())
            await asyncio.wait_for(closed.wait(), 0.5)
            assert "write_drain_failed" in str(failures[0])
            with pytest.raises(TuyaIpcP2pConnectionError):
                c._write_frame(keepalive_frame())
        finally:
            await c.async_close()
        assert len(failures) == 1 and c._drain_task is None
