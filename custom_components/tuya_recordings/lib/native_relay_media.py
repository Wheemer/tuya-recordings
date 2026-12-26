"""Convert native playback stream packets into the integration frame contract."""

from __future__ import annotations

from .native_frames import (
    NativeMediaCodecFrameInfo,
    NativePlaybackFrame,
    NativePlaybackFrameType,
)
from .native_playback_stream import NativePlaybackStreamFrame

NATIVE_CODEC_H264 = 1
NATIVE_CODEC_AAC = 4
NATIVE_CODEC_PCM = 129
NATIVE_CODEC_G711U = 133
NATIVE_CODEC_G711A = 132
NATIVE_CODEC_PCM_S16LE = 0xFFFE
FFMPEG_CODEC_H264 = 27
FFMPEG_CODEC_HEVC = 173
FFMPEG_CODEC_AAC = 86018
FFMPEG_CODEC_OPUS = 86076


class NativeRelayMediaError(ValueError):
    """A native packet cannot be remuxed without transcoding."""


def playback_stream_frame(frame: NativePlaybackStreamFrame) -> NativePlaybackFrame:
    """Return one raw media event while preserving encoded packet bytes."""
    if not isinstance(frame, NativePlaybackStreamFrame):
        raise NativeRelayMediaError("Native playback frame is invalid")
    if not frame.payload:
        raise NativeRelayMediaError("Native playback packet is empty")

    if frame.is_audio:
        codec_info = frame.codec_info
        if codec_info is None:
            raise NativeRelayMediaError("Native audio packet has no codec information")
        codec_id = codec_info.codec
        if codec_id == NATIVE_CODEC_PCM:
            if codec_info.bit_width != 16:
                raise NativeRelayMediaError("Native PCM audio requires 16-bit samples")
            codec_id = NATIVE_CODEC_PCM_S16LE
        if codec_id not in {
            NATIVE_CODEC_AAC,
            NATIVE_CODEC_G711U,
            NATIVE_CODEC_G711A,
            FFMPEG_CODEC_AAC,
            FFMPEG_CODEC_OPUS,
            NATIVE_CODEC_PCM_S16LE,
        } and not _is_adts(frame.payload):
            raise NativeRelayMediaError(
                f"Native audio codec {codec_id} requires transcoding"
            )
        sample_rate = 48000 if codec_id == FFMPEG_CODEC_OPUS else codec_info.sample_rate
        channels = codec_info.channels
        if channels <= 0:
            raise NativeRelayMediaError("Native AAC channel count is unavailable")
        info = NativeMediaCodecFrameInfo(
            av_channel=1,
            frame_no=frame.field_28,
            codec_id=codec_id,
            is_key_frame=False,
            timestamp=_timestamp(frame),
            frame_info=codec_info.raw,
            sample_rate=sample_rate,
            channels=channels,
        )
    else:
        codec_id = frame.codec_info.codec if frame.codec_info is not None else frame.frame_type
        hevc = frame.video_codec == "hevc" or codec_id == FFMPEG_CODEC_HEVC
        if not hevc and codec_id not in {NATIVE_CODEC_H264, FFMPEG_CODEC_H264} and not _is_annex_b(frame.payload):
            raise NativeRelayMediaError(
                f"Native video codec {codec_id} is not H.264"
            )
        info = NativeMediaCodecFrameInfo(
            av_channel=0,
            frame_no=frame.field_28,
            codec_id=FFMPEG_CODEC_HEVC if hevc else NATIVE_CODEC_H264,
            is_key_frame=_has_random_access(frame.payload, hevc=hevc),
            timestamp=_timestamp(frame),
            frame_info=frame.codec_info.raw if frame.codec_info is not None else b"",
        )
    metadata = info.to_jsonable()
    if frame.timestamp_scale:
        metadata["timestampScale"] = frame.timestamp_scale
    return NativePlaybackFrame(
        NativePlaybackFrameType.MEDIA_CODEC,
        frame.payload,
        metadata,
    )


def _timestamp(frame: NativePlaybackStreamFrame) -> int:
    """Return the 64-bit timestamp assembled by ``HandlePlaybackStreamImpl``."""
    return (frame.field_8 << 32) | frame.field_12


def _is_adts(payload: bytes) -> bool:
    return len(payload) >= 2 and payload[0] == 0xFF and (payload[1] & 0xF0) == 0xF0


def _is_annex_b(payload: bytes) -> bool:
    return payload.startswith((b"\x00\x00\x01", b"\x00\x00\x00\x01"))


def _has_random_access(payload: bytes, *, hevc: bool) -> bool:
    offset = 0
    while offset < len(payload) - 4:
        if payload[offset : offset + 3] == b"\x00\x00\x01":
            nal = offset + 3
        elif payload[offset : offset + 4] == b"\x00\x00\x00\x01":
            nal = offset + 4
        else:
            offset += 1
            continue
        if nal < len(payload):
            if hevc and nal + 1 < len(payload) and 16 <= (payload[nal] >> 1) & 0x3F <= 21:
                return True
            if not hevc and payload[nal] & 0x1F == 5:
                return True
        offset = nal + 1
    return False
