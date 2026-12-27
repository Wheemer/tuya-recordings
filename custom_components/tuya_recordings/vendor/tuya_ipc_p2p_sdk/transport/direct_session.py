"""A multi-conversation KCP session carried only over nominated ICE."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ..const import LOGGER
from ..exceptions import TuyaIpcP2pSessionError
from .kcp_conversation import KcpConversation
from .kcp_segment import CMD_ACK, CMD_WINDOW_ASK, CMD_WINDOW_TELL, KcpSegment, parse_segments

if TYPE_CHECKING:
    from collections.abc import Callable

CONTROL_CONVERSATION = 0
VIDEO_CONVERSATION = 1
_MAX_CONVERSATION_ID = (1 << 32) - 1
_MAX_CONVERSATIONS = 16
_MAX_DIAGNOSTIC_KEYS = 64


class DirectSession:
    """Route Tuya KCP conversations over one authenticated LAN datagram path."""

    def __init__(self, transmit: Callable[[bytes], None], *, on_failure: Callable[[str], None] | None = None) -> None:
        self._transmit = transmit
        self._on_failure = on_failure
        self._conversations: dict[int, KcpConversation] = {}
        self._segment_counts: dict[tuple[int, int], int] = {}
        self._unclassified_segments = 0
        self._malformed_datagrams = 0
        self._closed = False
        self._transport_controls = 0
        self._signaling_handler = None
        self._video_ready: asyncio.Future[KcpConversation] = (
            asyncio.get_event_loop().create_future()
        )
        self.control = self._conversation(CONTROL_CONVERSATION)

    def _conversation(self, conversation_id: int) -> KcpConversation:
        existing = self._conversations.get(conversation_id)
        if existing is not None:
            return existing
        if len(self._conversations) >= _MAX_CONVERSATIONS:
            raise TuyaIpcP2pSessionError("Camera exceeded the conversation limit")
        # Native ikcp_create uses dead_link=20 and an initial 200ms RTO.
        # Keep this direct policy separate from bounded TCP bootstrap backoff.
        created = KcpConversation(conversation_id, self._transmit,
                                  max_transmits=20, retransmit_interval=0.2,
                                  on_failure=self._on_failure)
        self._conversations[conversation_id] = created
        return created

    def conversation(self, conversation_id: int) -> KcpConversation:
        """Return a routed KCP conversation for a camera-defined channel ID."""
        if self._closed or not 0 <= conversation_id <= _MAX_CONVERSATION_ID:
            raise TuyaIpcP2pSessionError("Failed to open conversation: invalid channel")
        return self._conversation(conversation_id)

    def set_signaling_handler(self, handler: Callable[[KcpSegment], None] | None) -> None:
        """Route the native bootstrap channel separately from LAN media."""
        self._signaling_handler = handler

    def input_transport_control(self, segment: KcpSegment) -> bool:
        """Share authenticated KCP flow control, never TCP media or new channels."""
        channel = self._conversations.get(segment.conversation)
        if (self._closed or channel is None or not channel.has_receive_handler or segment.data
                or segment.command not in {CMD_ACK, CMD_WINDOW_ASK, CMD_WINDOW_TELL}):
            return False
        channel.input(segment)
        self._transport_controls += 1
        return True

    def input_segment(self, raw: bytes) -> None:
        """Route one authenticated KCP datagram received directly from the camera."""
        if self._closed:
            return
        segments = parse_segments(raw)
        if not segments:
            self._malformed_datagrams += 1
            return
        for segment in segments:
            key = (segment.conversation, segment.command)
            if key in self._segment_counts or len(self._segment_counts) < _MAX_DIAGNOSTIC_KEYS:
                self._segment_counts[key] = self._segment_counts.get(key, 0) + 1
            else:
                self._unclassified_segments += 1
            if segment.conversation == 0x010000F3 and self._signaling_handler is not None:
                self._signaling_handler(segment)
                continue
            if segment.conversation not in self._conversations and len(self._conversations) >= _MAX_CONVERSATIONS:
                self._malformed_datagrams += 1
                continue
            known = segment.conversation in self._conversations
            conversation = self._conversation(segment.conversation)
            if not known and segment.conversation == VIDEO_CONVERSATION:
                if not self._video_ready.done():
                    self._video_ready.set_result(conversation)
                LOGGER.debug("The camera opened the direct video conversation")
            conversation.input(segment)

    async def async_wait_for_video(self, timeout_seconds: float) -> KcpConversation:
        """Wait until the camera opens the direct video conversation."""
        try:
            async with asyncio.timeout(timeout_seconds):
                return await asyncio.shield(self._video_ready)
        except TimeoutError as exception:
            raise TuyaIpcP2pSessionError(
                "Failed to start direct video: camera opened no video conversation"
            ) from exception

    @property
    def diagnostics(self) -> str:
        """Return non-secret direct-transport counters."""
        routed = ",".join(
            f"{conversation}:0x{command:02x}={count}"
            for (conversation, command), count in sorted(self._segment_counts.items())
        ) or "none"
        return (f"routed={routed}, malformed_datagrams={self._malformed_datagrams}, "
                f"unclassified_segments={self._unclassified_segments}, "
                f"shared_transport_controls={self._transport_controls}")

    async def async_close(self) -> None:
        """Close every conversation without touching any cloud relay."""
        if self._closed and not self._conversations:
            return
        self._closed = True
        self._signaling_handler = None
        errors = []
        for channel, conversation in list(self._conversations.items()):
            try:
                await conversation.async_close()
            except Exception as error:
                errors.append(error)
            else:
                del self._conversations[channel]
        if not self._video_ready.done():
            self._video_ready.cancel()
        if errors:
            raise TuyaIpcP2pSessionError("Direct conversation cleanup incomplete") from errors[0]
