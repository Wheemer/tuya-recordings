"""Shared native flow control must not turn TCP signaling into a media route."""

import pytest

from custom_components.tuya_recordings.lib.native_command_signaling import NativeCommandSignaling
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.direct_session import DirectSession
from custom_components.tuya_recordings.vendor.tuya_ipc_p2p_sdk.transport.kcp_segment import (
    CMD_ACK, CMD_PUSH, CMD_WINDOW_ASK, CMD_WINDOW_TELL, build_segment, parse_segments,
)


def signaling(session, callback=True):
    return NativeCommandSignaling(
        token=None, device_id="camera", uid="user", session_id="session",
        key=bytes(16), transmit_direct=lambda _: None, on_signal=lambda _: None,
        on_transport_control=session.input_transport_control if callback else None,
    )


@pytest.mark.asyncio
async def test_old_firewall_blocks_download_window_probe_and_new_route_answers_on_lan():
    writes = []
    session = DirectSession(writes.append)
    channel = session.conversation(3)
    channel.set_stream_handler(lambda _: None)
    old, fixed = signaling(session, False), signaling(session)
    probe = build_segment(3, CMD_WINDOW_ASK, 0, 0, 123, 0, 0)
    try:
        old._input_tcp(probe)
        assert old._blocked == 1 and not writes
        fixed._input_tcp(probe)
        [reply] = parse_segments(writes.pop())
        assert reply.conversation == 3 and reply.command == CMD_WINDOW_TELL
        assert reply.window > 0 and not reply.data
        assert fixed._transport_controls == 1 and fixed._blocked == 0
        assert "shared_transport_controls=1" in session.diagnostics
    finally:
        await old.async_close()
        await fixed.async_close()
        await session.async_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [CMD_ACK, CMD_WINDOW_ASK, CMD_WINDOW_TELL])
async def test_payload_free_transport_controls_require_an_existing_open_channel(kind):
    session = DirectSession(lambda _: None)
    command = signaling(session)
    try:
        command._input_tcp(build_segment(3, kind, 0, 512, 0, 0, 0))
        assert command._blocked == 1 and 3 not in session._conversations
        channel = session.conversation(3)
        channel.set_stream_handler(lambda _: None)
        command._input_tcp(build_segment(3, kind, 0, 512, 0, 0, 0))
        assert command._transport_controls == 1
        command._input_tcp(build_segment(3, kind, 0, 512, 0, 0, 0, b"payload"))
        assert command._blocked == 2
        channel.close()
        command._input_tcp(build_segment(3, kind, 0, 512, 0, 0, 0))
        assert command._blocked == 3 and command._transport_controls == 1
        await session.async_close()
        command._input_tcp(build_segment(3, kind, 0, 512, 0, 0, 0))
        assert not session._conversations and command._blocked == 4
    finally:
        await command.async_close()
        await session.async_close()


@pytest.mark.asyncio
async def test_tcp_pushes_never_reach_any_direct_media_receiver_and_details_are_bounded():
    received = []
    session = DirectSession(lambda _: None)
    command = signaling(session)
    try:
        for number in range(4):
            session.conversation(number).set_stream_handler(received.append)
        for number in range(100):
            command._input_tcp(build_segment(number, CMD_PUSH, 0, 512, 0, 0, 0, b"private footage"))
        assert not received and command._blocked == 100
        assert len(command._blocked_details) == 8
        assert "private footage" not in command.diagnostics
        assert "command=0x51" in command.diagnostics
        assert len(session._conversations) == 4
    finally:
        await command.async_close()
        await session.async_close()


@pytest.mark.asyncio
async def test_shared_ack_retires_only_its_registered_channel():
    session = DirectSession(lambda _: None)
    command = signaling(session)
    first, second = session.conversation(3), session.conversation(2)
    try:
        first.set_stream_handler(lambda _: None)
        second.set_stream_handler(lambda _: None)
        first.send(b"one")
        second.send(b"two")
        command._input_tcp(build_segment(3, CMD_ACK, 0, 512, 0, 0, 1))
        assert first.pending_count == 0 and second.pending_count == 1
        await command.async_close()
        command._input_tcp(build_segment(2, CMD_ACK, 0, 512, 0, 0, 1))
        assert second.pending_count == 1
    finally:
        await command.async_close()
        await session.async_close()


@pytest.mark.asyncio
async def test_finished_download_cannot_be_reactivated_by_a_late_tcp_probe():
    writes = []
    session = DirectSession(writes.append)
    command = signaling(session)
    try:
        channel = session.conversation(3)
        channel.set_stream_handler(lambda _: None)
        channel.set_message_handler(None)
        command._input_tcp(build_segment(3, CMD_WINDOW_ASK, 0, 0, 0, 0, 0))
        assert not writes and command._blocked_transport_controls == 1
        assert command._transport_controls == 0
        assert "command=0x53" in command.diagnostics
    finally:
        await command.async_close()
        await session.async_close()
