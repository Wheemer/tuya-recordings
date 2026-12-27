"""Remux native callback packets with their camera clock; never encode frames."""

from bisect import bisect_right
from array import array
from contextlib import ExitStack
from dataclasses import dataclass
from fractions import Fraction
import io
import logging
from pathlib import Path
import struct
import sys

import av

from .commands import _WORK_CANCEL, CameraWorkCancelled

PACKET_HEADER = struct.Struct(">BBQQI")
MAX_PACKET_BYTES = 8 * 1024 * 1024
MAX_PACKET_INDEX_BYTES = 32 * 1024 * 1024
_INDEX_BLOCK_RECORDS = 1024
_INDEX_BLOCK_WORDS = 3 * _INDEX_BLOCK_RECORDS
_INDEX_BLOCK_BYTES = _INDEX_BLOCK_WORDS * array("Q").itemsize
# Fixed blocks avoid array growth over-allocation and per-packet Python objects.
# Reserve array headers and ample block-list pointer capacity before allocation.
_INDEX_BLOCK_RESERVATION = _INDEX_BLOCK_BYTES + sys.getsizeof(array("Q")) + 128
RAW_AUDIO_FORMATS = {"pcm_s16le": "s16le", "g711u": "mulaw", "g711a": "alaw"}
_LOGGER = logging.getLogger(__name__)
_SD_CLOCK_GAP = Fraction(1050, 1000)


def _owned_packet(payload: bytes):
    """Give libav independent storage with its required zero tail padding."""
    # Packet(bytes) wraps Python storage directly; av_new_packet owns a padded
    # buffer and prevents decoder/bitstream-filter writes changing our evidence.
    packet = av.Packet(len(payload))
    packet.update(payload)
    return packet


@dataclass
class _ClockTrack:
    source: Fraction
    presented: Fraction
    interval: Fraction
    offset: Fraction
    epoch: int
    scale: int


class NativePresentationClock:
    """Re-anchor discontinuous SD clocks without changing encoded media.

    CameraSDK's SD no-drop dispatcher re-anchors a delay over 1049 ms using
    its audio clock and frame cadence; its synchronizer also resets backwards
    clocks. Share the new epoch between tracks, allowing queued old-fragment
    packets on the other track to finish first.
    """

    def __init__(self):
        self._tracks = {}
        self._epoch = 0
        self._offset = Fraction(0)
        self._latest_source = None

    def map(self, kind, timestamp, scale, *, duration=None):
        if (type(timestamp) is not int or not 0 <= timestamp < 1 << 64
                or type(scale) is not int or not 0 < scale <= 1_000_000):
            raise ValueError("Native packet has invalid camera timing")
        stamp = Fraction(timestamp, scale)
        previous = self._tracks.get(kind)
        interval = duration or (previous.interval if previous else Fraction(1, 25))
        offset = previous.offset if previous else Fraction(0)
        epoch = previous.epoch if previous else 0
        delta = stamp - previous.source if previous else None
        repeated_audio = previous is not None and kind == 2 and duration is not None and delta == 0
        if previous and delta is not None and 0 < delta < _SD_CLOCK_GAP:
            interval = duration or delta
        elif previous and not repeated_audio:
            if epoch != self._epoch and self._latest_source is not None and abs(stamp - self._latest_source) < _SD_CLOCK_GAP:
                offset, epoch = self._offset, self._epoch
            else:
                audio = self._tracks.get(2)
                end = audio.presented + audio.interval if audio else None
                # Use the audio sample clock as master, rather than stretching
                # a final video frame and introducing a hole in copied audio.
                if end is None or end <= max(track.presented for track in self._tracks.values()):
                    end = max(track.presented + track.interval for track in self._tracks.values())
                self._epoch += 1
                offset = self._offset = end - stamp
                epoch = self._epoch
                self._latest_source = stamp
                if epoch <= 8:
                    _LOGGER.debug(
                        "Native presentation clock reset: track=%s epoch=%s previous=%s/%s source=%s/%s delta_seconds=%s",
                        kind, epoch, previous.source.numerator, previous.source.denominator,
                        timestamp, scale, float(delta),
                    )
        elif self._epoch and self._latest_source is not None and abs(stamp - self._latest_source) < _SD_CLOCK_GAP:
            offset, epoch = self._offset, self._epoch
        if epoch == self._epoch and previous and previous.epoch == epoch:
            # A late joining track may have moved the shared synchronizer
            # forward since this track's last packet. Adopt that same reset.
            offset = self._offset
        # Multiple audio blocks can share one camera timestamp. Advance their
        # sample clock without moving the shared video/fragment epoch.
        presented = previous.presented + previous.interval if repeated_audio else stamp + offset
        if previous and presented <= previous.presented:
            # Old-fragment frames can finish after the other track has already
            # started a new epoch. Re-anchor both tracks at the completed tail;
            # do not emit backwards MP4 time or fail a valid SDK transition.
            presented = previous.presented + previous.interval
            offset = presented - stamp
            self._offset = offset
            epoch = self._epoch
        output_scale = previous.scale if previous else scale
        value = round(presented * output_scale)
        if not 0 <= value < 1 << 64:
            raise ValueError("Native presentation timestamp is outside its wire range")
        self._tracks[kind] = _ClockTrack(stamp, presented, interval, offset, epoch, output_scale)
        if epoch == self._epoch:
            self._latest_source = stamp
        return value, output_scale


class _ChunkWriter(io.RawIOBase):
    def __init__(self, callback):
        self.callback = callback
        self.enabled = True

    def writable(self):
        return True

    def write(self, data):
        if self.enabled:
            self.callback(bytes(data))
        return len(data)


def _hevc_reorder_depth(payload):
    """Read the SPS sub-layer ordering limits (HEVC 7.3.2.2.1)."""
    from .native_mux import _h264_nals
    sps = next((nal for nal in _h264_nals(payload) if (nal[0] >> 1) & 63 == 33), None)
    if sps is None:
        raise ValueError("Native HEVC has no sequence parameter set")
    rbsp = sps[2:].replace(b"\x00\x00\x03", b"\x00\x00")
    if len(rbsp) > 65536:
        raise ValueError("Native HEVC sequence parameter set exceeds bounds")
    bits = int.from_bytes(rbsp, "big")
    remaining = len(rbsp) * 8

    def read(count):
        nonlocal remaining
        if count > remaining:
            raise ValueError("Native HEVC sequence parameter set is truncated")
        remaining -= count
        return (bits >> remaining) & ((1 << count) - 1)

    def ue():
        zeros = 0
        while read(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("Native HEVC sequence parameter set exceeds bounds")
        return (1 << zeros) - 1 + read(zeros)

    read(4)
    layers = read(3)
    read(1)
    read(96)  # general profile_tier_level
    profiles = [(read(1), read(1)) for _ in range(layers)]
    if layers:
        read((8 - layers) * 2)
    for profile, level in profiles:
        if profile:
            read(88)
        if level:
            read(8)
    ue()  # sps_seq_parameter_set_id
    chroma = ue()
    if chroma == 3:
        read(1)
    ue()  # width
    ue()  # height
    if read(1):
        for _ in range(4):
            ue()
    ue()  # bit_depth_luma_minus8
    ue()  # bit_depth_chroma_minus8
    ue()  # log2_max_pic_order_cnt_lsb_minus4
    all_layers = read(1)
    depths = []
    for _ in range(0 if all_layers else layers, layers + 1):
        buffering, reorder = ue(), ue()
        ue()  # sps_max_latency_increase_plus1
        if not 0 <= reorder <= buffering < 16:
            raise ValueError("Native HEVC picture buffering exceeds bounds")
        depths.append(reorder)
    return max(depths)


class _LivePictureOrder:
    """Recover display order without encoding or retaining an entire recording."""

    def __init__(self, source, first_packet):
        self.depth = _hevc_reorder_depth(first_packet)
        self.decoder = av.CodecContext.create("hevc", "r")
        self.decoder.thread_count = 1
        self.decoder.extradata = source.codec_context.extradata
        self.times = {}
        self.pictures = {}
        self.count = self.rank = self.next = self.bytes = 0
        self.interval = None

    def push(self, payload, stamp, keyframe):
        index = self.count
        if index and stamp <= self.times[index - 1]:
            raise ValueError("Native video timestamps are not increasing")
        if index == 1:
            self.interval = stamp - self.times[0]
        self.times[index] = stamp
        self.pictures[index] = [payload, keyframe, None]
        self.count += 1
        self.bytes += len(payload)
        if len(self.pictures) > 64 or self.bytes > 32 * 1024 * 1024:
            raise ValueError("Native HEVC picture-order buffer exceeds bounds")
        packet = _owned_packet(payload)
        packet.pts = index
        packet.time_base = Fraction(1, 1000)
        self._frames(self.decoder.decode(packet))

    def _frames(self, frames):
        for frame in frames:
            index = frame.pts
            if index not in self.pictures or self.pictures[index][2] is not None:
                raise ValueError("Native HEVC picture order does not match its packets")
            self.pictures[index][2] = self.times[self.rank]
            self.rank += 1

    def ready(self, *, final=False):
        while self.next in self.pictures:
            payload, keyframe, pts = self.pictures[self.next]
            if pts is None or (self.interval is None and not final):
                break
            index = self.next
            interval = self.interval or 40000
            dts = (self.times[index - self.depth] if index >= self.depth
                   else self.times[0] + (index - self.depth) * interval)
            if pts < dts:
                raise ValueError("Native HEVC picture exceeds its declared reorder depth")
            del self.pictures[index]
            self.bytes -= len(payload)
            self.next += 1
            yield payload, keyframe, pts, dts
            for old in list(self.times):
                if old < min(self.rank, self.next - self.depth, self.count - 1):
                    del self.times[old]

    def finish(self):
        self._frames(self.decoder.decode(None))
        if self.rank != self.count:
            raise ValueError("Native HEVC decoder did not return every picture")


class TimestampedVideoMuxer:
    """Copy timestamped video access units into live fMP4 fragments."""

    picture_order = None

    def __init__(self, first_packet, callback, *, video_codec="h264"):
        self.origin = None
        self.pending = None
        self.pending_pts = None
        self.interval = 40000
        self.source = av.open(io.BytesIO(first_packet), format=video_codec)
        self.writer = _ChunkWriter(callback)
        self.target = None
        self.picture_order = None
        try:
            if self.source.streams.video[0].codec_context.has_b_frames:
                if video_codec != "hevc":
                    raise ValueError("Native recording has B frames but no decode timestamps")
                self.picture_order = _LivePictureOrder(self.source.streams.video[0], first_packet)
            self.target = av.open(self.writer, "w", format="mp4", buffer_size=1024,
                options={"movflags": "frag_every_frame+empty_moov+default_base_moof", "flush_packets": "1"})
            self.stream = self.target.add_stream_from_template(self.source.streams.video[0])
            if video_codec == "hevc":
                self.stream.codec_context.codec_tag = "hvc1"
        except BaseException as error:
            try:
                self.close(flush=False)
            except Exception as cleanup_error:
                error.add_note(
                    f"Packet mux cleanup also failed: {type(cleanup_error).__name__}"
                )
            raise

    def push(self, payload, timestamp, scale, keyframe):
        stamp = Fraction(timestamp, scale)
        if self.origin is None:
            self.origin = stamp
        pts = round((stamp - self.origin) * 1_000_000)
        if self.picture_order is not None:
            self.picture_order.push(payload, pts, keyframe)
            for data, key, presentation, decode in self.picture_order.ready():
                self._push_packet(data, presentation, decode, key)
            return
        self._push_packet(payload, pts, pts, keyframe)

    def _push_packet(self, payload, pts, dts, keyframe):
        packet = _owned_packet(payload)
        packet.stream = self.stream
        packet.is_keyframe = bool(keyframe)
        packet.time_base = Fraction(1, 1_000_000)
        packet.pts, packet.dts = pts, dts
        if self.pending is not None:
            interval = dts - self.pending_pts
            if interval <= 0:
                raise ValueError("Native video timestamps are not increasing")
            if interval > 0x7fffffff:
                raise ValueError(f"Native packet duration exceeds the MP4 limit: duration_us={interval}")
            self.pending.duration = self.interval = interval
            self.target.mux(self.pending)
        self.pending = packet
        self.pending_pts = dts

    @property
    def presentation_offset(self):
        # Fragmented MP4 has an unsigned decode-time origin. MSE subtracts
        # this initial decode lead so the first picture and camera audio align.
        return (self.picture_order.depth * (self.picture_order.interval or 40000) / 1_000_000
                if self.picture_order is not None else 0)

    def close(self, *, flush=True):
        try:
            if flush and self.target is not None and self.picture_order is not None:
                self.picture_order.finish()
                for data, key, pts, dts in self.picture_order.ready(final=True):
                    self._push_packet(data, pts, dts, key)
        except BaseException as error:
            try:
                self.close(flush=False)
            except Exception as cleanup_error:
                error.add_note(f"HEVC cleanup also failed: {type(cleanup_error).__name__}")
            raise
        target, self.target = self.target, None
        if not flush:
            self.writer.enabled = False
        try:
            if target is not None:
                try:
                    if flush and self.pending is not None:
                        self.pending.duration = self.interval
                        target.mux(self.pending)
                finally:
                    target.close()
        finally:
            self.source.close()
            self.writer.enabled = False
            self.picture_order = None


class TimestampedAacMuxer(TimestampedVideoMuxer):
    """Copy AAC access units to a browser-native audio MediaSource track."""

    def __init__(self, first_adts_packet, callback):
        self.config, _ = _aac_packet_config(first_adts_packet)
        self.origin = None
        self.pending = None
        self.pending_pts = None
        self.source = av.open(io.BytesIO(first_adts_packet), format="aac")
        self.writer = _ChunkWriter(callback)
        self.target = None
        try:
            source = self.source.streams.audio[0]
            profile, frequency, channels = self.config
            if profile != 2 or frequency >= 13 or not channels:
                raise ValueError("Native live AAC requires an AAC-LC decoder configuration")
            source.codec_context.extradata = (
                (profile << 11) | (frequency << 7) | (channels << 3)
            ).to_bytes(2, "big")
            self.interval = round(Fraction(1024, source.codec_context.sample_rate) * 1_000_000)
            self.target = av.open(self.writer, "w", format="mp4", buffer_size=1024,
                options={"movflags": "frag_every_frame+empty_moov+default_base_moof", "flush_packets": "1"})
            self.stream = self.target.add_stream_from_template(source)
            self.stream.codec_context.extradata = source.codec_context.extradata
        except BaseException as error:
            try:
                self.close(flush=False)
            except Exception as cleanup_error:
                error.add_note(f"AAC cleanup also failed: {type(cleanup_error).__name__}")
            raise

    def push(self, payload, timestamp, scale, keyframe=True):
        # MP4 carries raw AAC access units, not ADTS transport headers.
        config, header_size = _aac_packet_config(payload)
        if config != self.config:
            raise ValueError("Native AAC decoder configuration changed")
        super().push(payload[header_size:], timestamp, scale, keyframe)


def opus_duration(payload: bytes) -> Fraction:
    if not payload:
        raise ValueError("Native Opus packet is empty")
    config, count_code = payload[0] >> 3, payload[0] & 3
    if config < 12:
        samples = (480, 960, 1920, 2880)[config & 3]
    elif config < 16:
        samples = (480, 960)[config & 1]
    else:
        samples = (120, 240, 480, 960)[config & 3]
    count = (payload[1] & 63 if len(payload) > 1 else 0) if count_code == 3 else (1 if count_code == 0 else 2)
    if not 0 < samples * count <= 5760:
        raise ValueError("Native Opus packet has invalid duration")
    return Fraction(samples * count, 48000)


def _add_opus_stream(target, channels):
    stream = target.add_stream("opus", rate=48000)
    stream.codec_context.layout = "mono" if channels == 1 else "stereo"
    stream.codec_context.extradata = struct.pack("<8sBBHIhB", b"OpusHead", 1, channels, 0, 48000, 0, 0)
    return stream


class TimestampedOpusMuxer(TimestampedVideoMuxer):
    """Copy Opus packets into a separate browser audio track."""

    def __init__(self, channels, callback):
        self.origin = self.pending = self.pending_pts = None
        self.interval = 20000
        self.writer = _ChunkWriter(callback)
        self.target = av.open(self.writer, "w", format="mp4", buffer_size=1024,
            options={"movflags": "frag_every_frame+empty_moov+default_base_moof", "flush_packets": "1"})
        try:
            self.stream = _add_opus_stream(self.target, channels)
        except BaseException:
            self.close(flush=False)
            raise

    def close(self, *, flush=True):
        target, self.target = self.target, None
        try:
            if target is not None:
                try:
                    if flush and self.pending is not None:
                        self.pending.duration = round(opus_duration(bytes(self.pending)) * 1_000_000)
                        target.mux(self.pending)
                finally:
                    target.close()
        finally:
            self.writer.enabled = False


def _aac_packet_config(payload):
    if len(payload) < 7 or payload[0] != 0xff or payload[1] & 0xf6 != 0xf0:
        raise ValueError("Native AAC transport header is invalid")
    header_size = 7 if payload[1] & 1 else 9
    size = ((payload[3] & 3) << 11) | (payload[4] << 3) | (payload[5] >> 5)
    if size != len(payload) or size <= header_size or payload[6] & 3:
        raise ValueError("Native AAC requires one complete access unit per packet")
    return (((payload[2] >> 6) + 1, (payload[2] >> 2) & 15,
             ((payload[2] & 1) << 2) | (payload[3] >> 6)), header_size)


def _reordered_video_timing(video, packet_path: Path, origin: Fraction):
    """Decode picture order only; retain the original encoded access units."""
    if not video.streams.video[0].codec_context.has_b_frames:
        return None
    times = []
    order = []
    decoder = av.CodecContext.create(video.streams.video[0].codec_context.name, "r")
    decoder.thread_count = 1
    decoder.extradata = video.streams.video[0].codec_context.extradata
    cancellation = _WORK_CANCEL.get()
    length = packet_path.stat().st_size
    with packet_path.open("rb") as source:
        while header := source.read(PACKET_HEADER.size):
            if cancellation is not None and cancellation.is_set():
                raise CameraWorkCancelled("Native picture-order analysis cancelled")
            if len(header) != PACKET_HEADER.size:
                raise ValueError("Native packet index is truncated")
            kind, flags, stamp, scale, size = PACKET_HEADER.unpack(header)
            if not 0 < size <= MAX_PACKET_BYTES or source.tell() + size > length:
                raise ValueError("Native packet data is truncated")
            if kind == 1:
                if not 0 < scale <= 1_000_000 or len(times) >= 1_000_000:
                    raise ValueError("Native video reorder metadata exceeds bounds")
                times.append(round((Fraction(stamp, scale) - origin) * 1_000_000))
                # The index preserves the camera callback's picture boundary
                # and its buffered SPS/PPS. Re-demuxing the concatenated raw
                # file can split those boundaries or create a header-only tail.
                data = source.read(size)
                packet = _owned_packet(data)
                packet.pts = len(times) - 1
                packet.dts = None
                packet.time_base = Fraction(1, 1000)
                from .native_mux import h264_packet_diagnostics
                summary = h264_packet_diagnostics(data) if len(times) <= 8 and _LOGGER.isEnabledFor(logging.DEBUG) else None
                if len(times) <= 8:
                    _LOGGER.debug("Native H264 trace schema=2 stage=before_decode picture=%s timestamp=%s/%s packet=%s",
                                  len(times) - 1, stamp, scale, summary)
                try:
                    order.extend(frame.pts for frame in decoder.decode(packet))
                except av.error.FFmpegError as err:
                    # Report framing, never compressed footage or credentials.
                    raise ValueError(
                        f"Native indexed H264 picture decode failed: picture={len(times) - 1} "
                        f"bytes={size} timestamp={stamp}/{scale} "
                        f"keyframe={bool(flags & 1)} pre_decode={summary or h264_packet_diagnostics(data)} "
                        f"packet_unchanged={bytes(packet) == data}: {err}"
                    ) from err
            else:
                source.seek(size, 1)
    order.extend(frame.pts for frame in decoder.decode(None))
    count = len(times)
    if sorted(order) != list(range(count)):
        raise ValueError("Native video picture order does not match the packet index")
    ranks = {packet_index: rank for rank, packet_index in enumerate(order)}
    delay = max((times[i] - times[ranks[i]] for i in range(count)), default=0)
    return [(times[ranks[i]], times[i] - delay) for i in range(count)]


def _check_cancelled():
    cancellation = _WORK_CANCEL.get()
    if cancellation is not None and cancellation.is_set():
        raise CameraWorkCancelled("Native packet remux cancelled")


@dataclass
class _PacketIndexBudget:
    allocated: int = 0

    def reserve_block(self):
        if self.allocated + _INDEX_BLOCK_RESERVATION > MAX_PACKET_INDEX_BYTES:
            raise ValueError("Native packet index exceeds aggregate byte budget")
        self.allocated += _INDEX_BLOCK_RESERVATION


class _PacketIndex:
    """Compact fixed blocks; sequence access exposes starts without a copy."""

    def __init__(self, budget):
        self.budget = budget
        self.blocks = []
        self.count = 0
        self.length = 0

    def __len__(self):
        return self.count

    def __getitem__(self, index):
        if index < 0:
            index += self.count
        if not 0 <= index < self.count:
            raise IndexError(index)
        return self.blocks[index // _INDEX_BLOCK_RECORDS][3 * (index % _INDEX_BLOCK_RECORDS)]

    def append(self, offset, size):
        _check_cancelled()
        slot = self.count % _INDEX_BLOCK_RECORDS
        if slot == 0:
            self.budget.reserve_block()
            self.blocks.append(array("Q", [0]) * _INDEX_BLOCK_WORDS)
        block = self.blocks[-1]
        word = slot * 3
        block[word] = self.length
        block[word + 1] = offset
        block[word + 2] = size
        self.length += size
        self.count += 1

    def packet(self, index):
        block = self.blocks[index // _INDEX_BLOCK_RECORDS]
        word = 3 * (index % _INDEX_BLOCK_RECORDS)
        return block[word], block[word + 1], block[word + 2]


class _PacketTrack(io.RawIOBase):
    """Seekable elementary view over the one canonical packet payload store."""

    def __init__(self, path, entries):
        super().__init__()
        self.source = path.open("rb")
        self.entries = entries
        self.length = entries.length
        self.position = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        position = offset + (self.position if whence == 1 else self.length if whence == 2 else 0)
        if whence not in (0, 1, 2) or position < 0:
            raise ValueError("Invalid packet track seek")
        self.position = position
        return position

    def read(self, size=-1):
        _check_cancelled()
        remaining = max(0, self.length - self.position)
        remaining = remaining if size < 0 else min(size, remaining)
        chunks = []
        while remaining:
            _check_cancelled()
            index = bisect_right(self.entries, self.position) - 1
            start, offset, length = self.entries.packet(index)
            count = min(remaining, start + length - self.position)
            self.source.seek(offset + self.position - start)
            data = self.source.read(count)
            if len(data) != count:
                raise ValueError("Native packet data is truncated")
            chunks.append(data)
            self.position += count
            remaining -= count
        return b"".join(chunks)

    def close(self):
        self.source.close()
        super().close()


def _packet_tracks(path):
    budget = _PacketIndexBudget()
    entries = {1: _PacketIndex(budget), 2: _PacketIndex(budget)}
    length = path.stat().st_size
    with path.open("rb") as source:
        while header := source.read(PACKET_HEADER.size):
            _check_cancelled()
            if len(header) != PACKET_HEADER.size:
                raise ValueError("Native packet index is truncated")
            kind, flags, stamp, scale, size = PACKET_HEADER.unpack(header)
            if kind not in entries or not 0 < scale <= 1_000_000 or not 0 < size <= MAX_PACKET_BYTES:
                raise ValueError("Native packet index contains invalid metadata")
            if source.tell() + size > length:
                raise ValueError("Native packet data is truncated")
            entries[kind].append(source.tell(), size)
            source.seek(size, 1)
    return entries


def mux_camera_packets(video_path: Path, audio_path: Path, packet_path: Path,
                       output_path: Path, *, audio_codec: str, sample_rate: int,
                       channels: int, origin: Fraction, video_codec: str = "h264") -> None:
    """Copy compressed/PCM packets into an ISO/QuickTime-family container."""
    _check_cancelled()
    with ExitStack() as stack:
        tracks = _packet_tracks(packet_path)
        video_source = stack.enter_context(_PacketTrack(packet_path, tracks[1]))
        video = stack.enter_context(av.open(video_source, format=video_codec))
        video_timing = _reordered_video_timing(video, packet_path, origin)
        video_index = 0
        audio = None
        if audio_codec and audio_codec != "opus":
            audio_format = RAW_AUDIO_FORMATS.get(audio_codec, "aac")
            options = ({"sample_rate": str(sample_rate), "ch_layout": "mono" if channels == 1 else "stereo"}
                       if audio_codec in RAW_AUDIO_FORMATS else {})
            audio_source = stack.enter_context(_PacketTrack(packet_path, tracks[2]))
            audio = stack.enter_context(av.open(audio_source, format=audio_format, options=options))
        # QuickTime sample entries retain G.711/PCM bytes without conversion.
        container = "mov" if audio_codec in RAW_AUDIO_FORMATS else "mp4"
        target = stack.enter_context(av.open(str(output_path), "w", format=container,
                                             options={"movflags": "+faststart"}))
        streams = {1: target.add_stream_from_template(video.streams.video[0])}
        if video_codec == "hevc":
            streams[1].codec_context.codec_tag = "hvc1"
        if audio is not None:
            streams[2] = target.add_stream_from_template(audio.streams.audio[0])
        elif audio_codec == "opus":
            streams[2] = _add_opus_stream(target, channels)
        pending = {}
        intervals = {}
        previous = {}
        with packet_path.open("rb") as source:
            while header := source.read(PACKET_HEADER.size):
                _check_cancelled()
                if len(header) != PACKET_HEADER.size:
                    raise ValueError("Native packet index is truncated")
                kind, flags, timestamp, scale, size = PACKET_HEADER.unpack(header)
                if kind not in streams or not 0 < scale <= 1_000_000 or not 0 < size <= MAX_PACKET_BYTES:
                    raise ValueError("Native packet index contains invalid metadata")
                payload = source.read(size)
                if len(payload) != size:
                    raise ValueError("Native packet data is truncated")
                time = Fraction(timestamp, scale) - origin
                if kind in previous and time <= previous[kind]:
                    raise ValueError("Native camera packet timestamps are not increasing")
                previous[kind] = time
                packet = _owned_packet(payload)
                packet.is_keyframe = kind == 1 and bool(flags & 1)
                packet.stream = streams[kind]
                packet.time_base = Fraction(1, 1_000_000)
                packet.pts = packet.dts = round(time * 1_000_000)
                if kind == 1 and video_timing is not None:
                    packet.pts, packet.dts = video_timing[video_index]
                    video_index += 1
                if kind in pending:
                    old = pending.pop(kind)
                    old.duration = packet.dts - old.dts
                    intervals[kind] = old.duration
                    target.mux(old)
                pending[kind] = packet
        for kind, packet in pending.items():
            _check_cancelled()
            if kind == 2 and audio_codec in RAW_AUDIO_FORMATS:
                width = 2 if audio_codec == "pcm_s16le" else 1
                packet.duration = round(Fraction(packet.size, width * channels * sample_rate) * 1_000_000)
            elif kind == 2 and audio_codec == "opus":
                packet.duration = round(opus_duration(bytes(packet)) * 1_000_000)
            elif kind == 2:
                packet.duration = round(Fraction(1024, sample_rate) * 1_000_000)
            else:
                packet.duration = intervals.get(kind, 40_000)
            target.mux(packet)
        _check_cancelled()
