import io
import struct
import subprocess

import av
import pytest

from custom_components.tuya_recordings.lib.native_frames import (
    NATIVE_PLAYBACK_EVENT_VERSION,
    NativePlaybackFrame,
    NativePlaybackFrameType,
    playback_frame_event,
)
from custom_components.tuya_recordings.lib.native_mux import (
    BROWSER_STREAM_MAGIC,
    browser_stream_header,
    BROWSER_STREAM_VIDEO,
    NativeMuxError,
    NativePlaybackBrowserStreamMuxer,
    NativePlaybackFmp4StreamMuxer,
    NativePlaybackInteractiveBrowserMuxer,
    NativePlaybackMuxer,
)

H264_CONFIGURED_PICTURE = b"\x00\x00\x01\x67sps\x00\x00\x01\x68pps\x00\x00\x01\x65picture"


def event(frame_type, payload=b"", info=None):
    return playback_frame_event(
        NativePlaybackFrame(frame_type, payload, info or {}),
        protocol=NATIVE_PLAYBACK_EVENT_VERSION,
    )


def media_info(codec_name, codec_id, *, frame_no=1, key_frame=False, sample_rate=None, channels=None):
    info = {
        "avChannel": 0,
        "frameNo": frame_no,
        "codecId": codec_id,
        "codecName": codec_name,
        "isKeyFrame": key_frame,
        "timestamp": frame_no,
        "frameInfoBase64": "",
    }
    if sample_rate is not None:
        info["sampleRate"] = sample_rate
    if channels is not None:
        info["channels"] = channels
    return info


@pytest.mark.parametrize("audio_codec, codec_id, stream_codec", [
    ("g711u", 133, "pcm_mulaw"), ("g711a", 132, "pcm_alaw"), ("opus", 86076, "opus"),
    ("aac", 4, "aac"),
])
@pytest.mark.parametrize("bframes,pyramid", [(0, 0), (3, 0), (8, 0), (3, 1), (8, 1)])
def test_hevc_video_audio_remux_and_thumbnail(tmp_path, audio_codec, codec_id, stream_codec, bframes, pyramid, monkeypatch):
    from custom_components.tuya_recordings.lib.native_mux import (
        BROWSER_STREAM_VIDEO_CODEC,
        BROWSER_STREAM_VIDEO_OFFSET,
        BROWSER_STREAM_AUDIO_G711U,
        BROWSER_STREAM_AUDIO_G711A,
        BROWSER_STREAM_AUDIO_OPUS_MP4,
        BROWSER_STREAM_AUDIO_AAC_MP4,
        _h264_nals,
    )
    from custom_components.tuya_recordings.lib.native_thumbnail import (
        NativePlaybackThumbnailExtractor,
        NativeThumbnailReady,
    )

    from custom_components.tuya_recordings.lib.native_playback import NativePlaybackEventAudit

    command = [
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=10",
        "-frames:v", "25", "-c:v", "libx265", "-threads", "1",
        "-x265-params", f"pools=none:frame-threads=1:bframes={bframes}:b-adapt=0:b-pyramid={pyramid}:keyint=10:open-gop=0:repeat-headers=1:log-level=error",
        "-f", "hevc", "pipe:1",
    ]
    raw = subprocess.run(command, capture_output=True, check=True, timeout=15).stdout
    with av.open(io.BytesIO(raw), format="hevc") as source:
        packets = [bytes(packet) for packet in source.demux(video=0) if packet.size]
    assert len(packets) == 25
    def pictures(source):
        import hashlib
        values = []
        for frame in source.decode(video=0):
            rgb = frame.reformat(format="rgb24")
            plane = rgb.planes[0]
            raw_pixels = bytes(plane)
            values.append(hashlib.sha256(b"".join(
                raw_pixels[y * plane.line_size:y * plane.line_size + rgb.width * 3]
                for y in range(rgb.height))).hexdigest())
        return values
    with av.open(io.BytesIO(raw), format="hevc") as source:
        expected_pictures = pictures(source)
    audio_payload = b"\xff\x99\x19\x7f" * 200
    if audio_codec == "aac":
        adts = subprocess.check_output([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "0.1", "-c:a", "aac", "-ac", "1", "-f", "adts", "pipe:1",
        ], timeout=15)
        size = ((adts[3] & 3) << 11) | (adts[4] << 3) | (adts[5] >> 5)
        audio_payload = adts[:size]
    if audio_codec == "opus":
        ogg = subprocess.check_output([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "0.1", "-c:a", "libopus", "-frame_duration", "100", "-f", "ogg", "pipe:1",
        ], timeout=15)
        with av.open(io.BytesIO(ogg)) as source:
            audio_payload = next(bytes(packet) for packet in source.demux(audio=0) if packet.size)
    chunks = []
    timeline_chunks = []
    timeline_events = []
    path = tmp_path / "clip.mp4"
    thumbnail = tmp_path / "clip.jpg"
    with (NativePlaybackMuxer(path) as cached,
          NativePlaybackBrowserStreamMuxer(chunks.append) as browser,
          NativePlaybackThumbnailExtractor(thumbnail) as thumb):
        audit = NativePlaybackEventAudit(cached.handle_event)
        browser.handle_event(event(NativePlaybackFrameType.STARTED))
        for index, packet in enumerate(packets):
            if index == 0:
                units = _h264_nals(packet)
                headers = b"".join(b"\x00\x00\x00\x01" + nal for nal in units
                                   if (nal[0] >> 1) & 63 in {32, 33, 34})
                packet = b"".join(b"\x00\x00\x00\x01" + nal for nal in units
                                  if (nal[0] >> 1) & 63 not in {32, 33, 34})
                config_event = event(NativePlaybackFrameType.MEDIA_CODEC, headers, {
                    **media_info("hevc", 173), "timestamp": 0, "timestampScale": 1000,
                })
                assert browser.handle_event(config_event) is False
                audit.handle_event(config_event)
                thumb.handle_event(config_event)
                timeline_events.append(config_event)
            video = event(NativePlaybackFrameType.MEDIA_CODEC, packet, {
                **media_info("", 173, frame_no=index, key_frame=index == 0),
                "timestamp": index * 100, "timestampScale": 1000,
            })
            audio = event(NativePlaybackFrameType.MEDIA_CODEC, audio_payload, {
                **media_info("", codec_id, frame_no=index, sample_rate=48000 if audio_codec in {"opus", "aac"} else 8000, channels=1),
                "timestamp": index * 100, "timestampScale": 1000,
            })
            for muxer in (audit, browser):
                muxer.handle_event(video)
                muxer.handle_event(audio)
            timeline_events.extend((video, audio))
            if not thumb.ready:
                with pytest.raises(NativeThumbnailReady):
                    thumb.handle_event(video)
            if index == 1:
                assert browser.handle_event(config_event) is False
                audit.handle_event(config_event)
        assert thumb.ready
        audit.require_audio_video()
    assert thumbnail.read_bytes().startswith(b"\xff\xd8")
    from custom_components.tuya_recordings.lib import ffmpeg
    original_output = path.read_bytes()
    final = tmp_path / "native-final.mp4"
    assert cached.validated_output.matches(path)
    with monkeypatch.context() as context:
        context.setattr(ffmpeg, "_run_owned", lambda *a, **kw: pytest.fail("Duplicate HEVC finalization"))
        ffmpeg.finalize_mp4_for_browser(path, final, validated_output=cached.validated_output)
    assert final.read_bytes() == original_output
    final.replace(path)
    with av.open(path) as output:
        assert output.streams.video[0].codec_context.name == "hevc"
        assert output.streams.audio[0].codec_context.name == stream_codec
        assert pictures(output) == expected_pictures
    with av.open(path) as output:
        assert any(any(bytes(plane)) for frame in output.decode(audio=0) for plane in frame.planes)
    records = [(chunk[0], chunk[13:]) for chunk in chunks if len(chunk) >= 13]
    assert next(data for kind, data in records if kind == BROWSER_STREAM_VIDEO_CODEC).startswith(b"hvc1.1.")
    audio_record = {132: BROWSER_STREAM_AUDIO_G711A, 133: BROWSER_STREAM_AUDIO_G711U,
                    86076: BROWSER_STREAM_AUDIO_OPUS_MP4, 4: BROWSER_STREAM_AUDIO_AAC_MP4}[codec_id]
    assert any(kind == audio_record for kind, _ in records)
    assert records.index(next(item for item in records if item[0] == BROWSER_STREAM_VIDEO_CODEC)) < (
        records.index(next(item for item in records if item[0] == BROWSER_STREAM_VIDEO))
    )
    fmp4 = b"".join(data for kind, data in records if kind == BROWSER_STREAM_VIDEO)
    with av.open(io.BytesIO(fmp4)) as output:
        assert output.streams.video[0].codec_context.codec_tag == "hvc1"
        assert pictures(output) == expected_pictures
    # MP4 changes Annex-B framing, but must not encode or alter VCL NAL units.
    expected_vcl = [nal for packet in packets for nal in _h264_nals(packet)
                    if (nal[0] >> 1) & 63 < 32]
    with av.open(io.BytesIO(fmp4)) as output:
        actual_vcl = []
        for packet in output.demux(video=0):
            data = bytes(packet)
            offset = 0
            while offset < len(data):
                size = int.from_bytes(data[offset:offset + 4], "big")
                offset += 4
                assert 0 < size <= len(data) - offset
                nal = data[offset:offset + size]
                if (nal[0] >> 1) & 63 < 32:
                    actual_vcl.append(nal)
                offset += size
        assert actual_vcl == expected_vcl
    with av.open(io.BytesIO(fmp4)) as output:
        times = [float(frame.pts * frame.time_base) for frame in output.decode(video=0)]
        offsets = [struct.unpack(">d", data)[0] for kind, data in records if kind == BROWSER_STREAM_VIDEO_OFFSET]
        assert len(offsets) == int(bool(bframes))
        assert [t - (offsets[0] if offsets else 0) for t in times] == pytest.approx([i / 10 for i in range(25)], abs=0.001)

    with NativePlaybackInteractiveBrowserMuxer(timeline_chunks.append) as timeline:
        for generation, position in ((1, 100), (2, 300), (3, 200)):
            timeline.handle_event(event(NativePlaybackFrameType.STARTED, info={
                "generation": generation, "position": position,
            }))
            for media in timeline_events:
                timeline.handle_event(media)
    headers = [chunk for chunk in timeline_chunks if chunk.startswith(BROWSER_STREAM_MAGIC)]
    assert headers == [browser_stream_header(1, 100), browser_stream_header(2, 300), browser_stream_header(3, 200)]
    assert sum(chunk[0] == BROWSER_STREAM_VIDEO_CODEC for chunk in timeline_chunks) == 3


def test_opus_packets_are_copied_into_decodable_browser_audio():
    from custom_components.tuya_recordings.lib.native_packet_cache import TimestampedOpusMuxer, opus_duration

    ogg = subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", "0.2", "-c:a", "libopus", "-f", "ogg", "pipe:1",
    ], timeout=15)
    with av.open(io.BytesIO(ogg)) as source:
        packets = [bytes(packet) for packet in source.demux(audio=0) if packet.size]
    chunks = []
    mux = TimestampedOpusMuxer(1, chunks.append)
    for index, packet in enumerate(packets):
        assert float(opus_duration(packet)) == 0.02
        mux.push(packet, index * 20, 1000, True)
    mux.close()
    mp4 = b"".join(chunks)
    with av.open(io.BytesIO(mp4)) as output:
        assert output.streams.audio[0].codec_context.name == "opus"
        assert [bytes(packet) for packet in output.demux(audio=0) if packet.size] == packets
    with av.open(io.BytesIO(mp4)) as output:
        assert any(any(bytes(plane)) for frame in output.decode(audio=0) for plane in frame.planes)


def test_native_muxer_remuxes_raw_video_and_audio_packets(tmp_path, monkeypatch):
    from custom_components.tuya_recordings.lib import native_mux
    received = []

    def mux(video_path, audio_path, packet_path, output, **kwargs):
        from custom_components.tuya_recordings.lib.native_packet_cache import _PacketTrack, _packet_tracks
        assert not video_path.exists() and not audio_path.exists()
        tracks = _packet_tracks(packet_path)
        with _PacketTrack(packet_path, tracks[1]) as video, _PacketTrack(packet_path, tracks[2]) as audio:
            received.append((video.read(), audio.read(), packet_path.read_bytes(), kwargs))
        output.write_bytes(b"mp4")

    monkeypatch.setattr(native_mux, "mux_camera_packets", mux)
    from custom_components.tuya_recordings.lib.ffmpeg import _native_output_evidence
    monkeypatch.setattr(native_mux, "validate_native_output",
                        lambda path, **kwargs: _native_output_evidence(path, True))
    output = tmp_path / "clip.mp4"
    with NativePlaybackMuxer(output) as muxer:
        muxer.handle_event(event(NativePlaybackFrameType.STARTED))
        muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, H264_CONFIGURED_PICTURE, media_info("h264", 27, key_frame=True)))
        muxer.handle_event(
            event(
                NativePlaybackFrameType.MEDIA_CODEC,
                b"aac",
                media_info("aac", 86018, frame_no=2, sample_rate=8000, channels=1),
            )
        )
        muxer.handle_event(event(NativePlaybackFrameType.FINISHED))

    assert output.read_bytes() == b"mp4"
    assert received[0][0] == H264_CONFIGURED_PICTURE
    assert received[0][1].endswith(b"aac")
    assert received[0][3]["audio_codec"] == "aac"
    assert not output.with_suffix(".packets.tmp").exists()
    assert not output.with_suffix(".video.h264").exists()
    assert not output.with_suffix(".audio.aac").exists()


def test_native_muxer_rejects_decoded_frames_for_no_transcoding_path(tmp_path):
    muxer = NativePlaybackMuxer(tmp_path / "clip.mp4")
    muxer.open()
    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, H264_CONFIGURED_PICTURE, media_info("h264", 27, key_frame=True)))
    with pytest.raises(NativeMuxError, match="decoded frames"):
        muxer.handle_event(
            event(
                NativePlaybackFrameType.AUDIO_PCM,
                b"\0\0",
                {"sampleRate": 8000, "channels": 1, "bitWidth": 16, "timestamp": 1},
            )
        )
    muxer.cleanup()


def test_native_muxer_requires_audio_by_default(tmp_path):
    muxer = NativePlaybackMuxer(tmp_path / "clip.mp4")
    muxer.open()
    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, H264_CONFIGURED_PICTURE, media_info("h264", 27, key_frame=True)))
    with pytest.raises(NativeMuxError, match="no audio"):
        muxer.finish()
    muxer.cleanup()


def test_native_muxer_rejects_unknown_raw_packet_codec(tmp_path):
    muxer = NativePlaybackMuxer(tmp_path / "clip.mp4")
    muxer.open()
    with pytest.raises(NativeMuxError, match="Unsupported"):
        muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, b"data", media_info("vp9", 99)))
    muxer.cleanup()


def test_native_muxer_rejects_raw_aac_without_audio_metadata(tmp_path):
    muxer = NativePlaybackMuxer(tmp_path / "clip.mp4")
    muxer.open()
    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, H264_CONFIGURED_PICTURE, media_info("h264", 1, key_frame=True)))
    with pytest.raises(NativeMuxError, match="sampleRate"):
        muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, b"aac", media_info("aac", 86018)))
    muxer.cleanup()


def test_native_stream_muxer_requires_posix_pipes():
    with pytest.raises(NativeMuxError, match="POSIX pipes"):
        NativePlaybackFmp4StreamMuxer(lambda chunk: None, pipe_factory=None).open()


def test_cache_never_accepts_audio_before_sps_pps_even_with_keyframe_flag(tmp_path):
    output = tmp_path / "clip.mp4"
    with pytest.raises(NativeMuxError, match="no video packets"):
        with NativePlaybackMuxer(output) as muxer:
            muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC,
                b"\x00\x00\x01\x65picture", media_info("h264", 27, key_frame=True)))
            muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC,
                b"aac", media_info("aac", 86018, sample_rate=8000, channels=1)))
            assert muxer._video_bytes == 0 and muxer._audio_bytes == 0
    assert not output.exists()
    assert not list(tmp_path.glob("*.tmp*"))


def test_cached_idr_without_keyframe_flag_is_indexed_as_seekable(tmp_path):
    from custom_components.tuya_recordings.lib.native_packet_cache import PACKET_HEADER
    muxer = NativePlaybackMuxer(tmp_path / "clip.mp4")
    muxer.open()
    try:
        muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC,
            H264_CONFIGURED_PICTURE, media_info("h264", 27, key_frame=False)))
        muxer._packet_handle.flush()
        kind, flags, *_ = PACKET_HEADER.unpack_from(muxer._packet_path.read_bytes())
        assert kind == 1 and flags == 1
    finally:
        muxer.cleanup()


def test_browser_stream_reader_emits_a_small_fragment_without_waiting_for_64k():
    fragment = b"small-initial-fmp4-fragment"

    class Stdout:
        def __init__(self):
            self.reads = 0

        def read1(self, size):
            assert size == 64 * 1024
            self.reads += 1
            return fragment if self.reads == 1 else b""

        def read(self, _size):
            raise AssertionError("Buffered read() would delay initial playback")

    chunks = []
    muxer = NativePlaybackBrowserStreamMuxer(chunks.append)
    muxer._proc = type("Process", (), {"stdout": Stdout()})()
    muxer._first_video_timestamp = 90000

    muxer._read_stdout()

    assert muxer._output_bytes == len(fragment)
    assert len(chunks) == 1
    assert chunks[0][0] == BROWSER_STREAM_VIDEO
    assert int.from_bytes(chunks[0][1:9], "big") == 90000
    assert chunks[0][13:] == fragment


def test_interactive_browser_muxer_replaces_only_media_segment_on_seek():
    instances = []
    chunks = []

    class SegmentMuxer:
        def __init__(self, callback):
            self.callback = callback
            self.opened = False
            self.cleaned = False
            self.finished = False
            self.events = []
            instances.append(self)

        def open(self):
            self.opened = True

        def handle_event(self, item):
            self.events.append(item)

        def cleanup(self):
            self.cleaned = True

        def finish(self):
            self.finished = True

    muxer = NativePlaybackInteractiveBrowserMuxer(
        chunks.append,
        muxer_factory=SegmentMuxer,
    )
    muxer.handle_event(event(NativePlaybackFrameType.STARTED, info={"generation": 1, "position": 100}))
    muxer.handle_event(
        event(
            NativePlaybackFrameType.MEDIA_CODEC,
            b"h264",
            media_info("h264", 27, key_frame=True),
        )
    )
    muxer.handle_event(event(NativePlaybackFrameType.STARTED, info={"generation": 2, "position": 100, "recovered_seek": 7}))
    muxer.finish()

    assert len(instances) == 2
    assert instances[0].opened and instances[0].cleaned
    assert len(instances[0].events) == 2
    assert instances[0].events[0]["payload"]["type"] == "started"
    assert instances[1].opened and instances[1].finished
    assert chunks == [{"type": "seek-recovered", "seek_id": 7, "position": 100}]


def test_browser_stream_header_carries_generation_and_camera_position():
    header = browser_stream_header(42, 1_728_000_123)

    assert header[:4] == BROWSER_STREAM_MAGIC
    assert int.from_bytes(header[4:8], "big") == 42
    assert int.from_bytes(header[8:16], "big") == 1_728_000_123


def test_interactive_muxer_applies_native_seek_identity_to_browser_segment():
    instances = []

    class HeaderMuxer(NativePlaybackBrowserStreamMuxer):
        def __init__(self, callback):
            super().__init__(callback)
            self.opened = False
            self.cleaned = False
            self.finished = False
            self.events = []
            instances.append(self)

        def open(self):
            self.opened = True

        def handle_event(self, item):
            self.events.append(item)

        def cleanup(self):
            self.cleaned = True

        def finish(self):
            self.finished = True

    muxer = NativePlaybackInteractiveBrowserMuxer(
        lambda chunk: None,
        muxer_factory=HeaderMuxer,
    )
    muxer.handle_event(
        event(NativePlaybackFrameType.STARTED, info={"generation": 7, "position": 1_728_000_123})
    )
    muxer.finish()

    assert len(instances) == 1
    assert instances[0].stream_header == browser_stream_header(7, 1_728_000_123)
    assert instances[0].opened and instances[0].finished


def test_browser_stream_waits_for_decoder_config_and_idr_before_writing():
    written = []

    class RecordingMuxer(NativePlaybackBrowserStreamMuxer):
        def _write_video(self, data):
            written.append(data)

    muxer = RecordingMuxer(lambda chunk: None)
    sps = b"\x00\x00\x00\x01\x67sps"
    pps = b"\x00\x00\x00\x01\x68pps"
    inter = b"\x00\x00\x00\x01\x41inter"
    idr = b"\x00\x00\x00\x01\x65idr"

    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, sps, media_info("h264", 27)))
    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, pps, media_info("h264", 27)))
    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, inter, media_info("h264", 27)))
    assert written == []

    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, idr, media_info("h264", 27)))

    assert written == [sps + pps + idr]


def test_browser_stream_skips_video_until_first_sps():
    muxer = NativePlaybackBrowserStreamMuxer(lambda chunk: None)
    muxer.handle_event(event(NativePlaybackFrameType.MEDIA_CODEC, b"\x00\x00\x00\x01\x41abc", media_info("h264", 27)))
    assert muxer._video_bytes == 0
