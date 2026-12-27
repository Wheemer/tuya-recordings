"""Offline regressions for the native binary, spool and publication contracts."""

import base64
import json
import sys
import threading
import time

import pytest

from custom_components.tuya_recordings.lib import ffmpeg, native_frames, native_mux, native_packet_cache
from custom_components.tuya_recordings.lib.commands import _WORK_CANCEL, CameraWorkCancelled
from custom_components.tuya_recordings.lib.native_playback import NativePlaybackEventAudit


@pytest.mark.parametrize("key", ["payloadBase64", "frameInfoBase64"])
def test_encoded_size_rejected_without_decode(monkeypatch, key):
    frame = native_frames.NativePlaybackFrame(native_frames.NativePlaybackFrameType.MEDIA_CODEC,
        b"data", {"avChannel": 0, "frameNo": 0, "codecId": 27, "isKeyFrame": True})
    event = native_frames.playback_frame_event(frame, protocol=1)
    target = event["payload"] if key == "payloadBase64" else event["payload"]["info"]
    target[key] = "A" * (4 * ((native_frames.MAX_FRAME_BYTES + 2) // 3) + 4)
    original = base64.b64decode
    def decode(value, **kwargs):
        assert len(value) < 100
        return original(value, **kwargs)
    monkeypatch.setattr(base64, "b64decode", decode)
    with pytest.raises(ValueError, match="too large"):
        native_frames.validate_playback_frame_event(event, protocol=1)


def test_binary_sink_audit_mux_never_serializes_payload(tmp_path, monkeypatch):
    payload = b"\x00\x00\x01\x67sps\x00\x00\x01\x68pps\x00\x00\x01\x65picture"
    def forbidden(*args, **kwargs):
        raise AssertionError("Binary media must not traverse base64")
    monkeypatch.setattr(base64, "b64decode", forbidden)
    muxer = native_mux.NativePlaybackMuxer(tmp_path / "clip.mp4")
    audit = NativePlaybackEventAudit(muxer.handle_event)
    sink = native_frames.NativePlaybackEventSink(audit.handle_event, protocol=1)
    muxer.open()
    try:
        sink.started()
        sink.media_codec(payload, av_channel=0, frame_no=1, codec_id=27, is_key_frame=True)
        sink.finished()
        assert audit.video_packets == 1 and audit.finished and audit.started
        handle = muxer._packet_handle
        sink.media_codec(payload, av_channel=0, frame_no=2, codec_id=27, is_key_frame=True, timestamp=40)
        assert muxer._packet_handle is handle
        handle.flush()
        data = muxer._packet_path.read_bytes()
        assert len(data) == 2 * (native_packet_cache.PACKET_HEADER.size + len(payload))
        assert not muxer._video_path.exists() and not muxer._audio_path.exists()
    finally:
        muxer.cleanup()
    assert handle.closed


def test_default_sink_remains_legacy_json():
    events = []
    sink = native_frames.NativePlaybackEventSink(events.append, protocol=1)
    sink.started()
    assert json.loads(json.dumps(events[0])) == {
        "protocol": 1, "event": "playbackFrame",
        "payload": {"type": "started", "payloadBase64": "", "info": {}}}


def test_annexb_mixed_prefixes_and_linear_search_work():
    class Counted(bytes):
        work = 0
        def find(self, needle, start=0, end=None):
            result = super().find(needle, start, len(self) if end is None else end)
            self.work += (len(self) if result < 0 else result + len(needle)) - start
            return result
    source = Counted(b"\x00\x00\x01\x65" + b"x" * 1024)
    source = Counted(source * 1000)
    assert len(native_mux._h264_nals(source)) == 1000
    assert source.work < len(source) * 3
    assert native_mux._h264_nals(b"\0\0\0\1\x67abc\0\0\1\x68def\0\0\0\1\x65ghi") == (
        b"\x67abc", b"\x68def", b"\x65ghi")


def test_owned_subprocess_cancel_terminates_and_joins(monkeypatch):
    cancel = threading.Event()
    processes = []
    real_popen = ffmpeg.subprocess.Popen
    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        processes.append(process)
        cancel.set()
        return process
    monkeypatch.setattr(ffmpeg.subprocess, "Popen", popen)
    start = time.monotonic()
    with pytest.raises(CameraWorkCancelled):
        ffmpeg._run_owned([sys.executable, "-c", "import time; time.sleep(60)"],
                          cancellation=cancel, timeout=60, capture_output=True, text=True, check=False)
    assert time.monotonic() - start < 5
    assert len(processes) == 1 and processes[0].poll() is not None
    assert processes[0].stdout.closed and processes[0].stderr.closed


def test_finalizer_cancel_before_launch_preserves_destination(tmp_path, monkeypatch):
    source, target = tmp_path / "source.mp4", tmp_path / "target.mp4"
    source.write_bytes(b"source")
    target.write_bytes(b"previous")
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(ffmpeg.subprocess, "Popen", lambda *a, **kw: pytest.fail("launched"))
    with pytest.raises(CameraWorkCancelled):
        ffmpeg.finalize_mp4_for_browser(source, target, cancellation=cancel)
    assert source.read_bytes() == b"source" and target.read_bytes() == b"previous"


def test_track_view_seek_and_truncated_index(tmp_path):
    path = tmp_path / "packets"
    header = native_packet_cache.PACKET_HEADER
    path.write_bytes(header.pack(1, 1, 0, 1000, 3) + b"abc" +
                     header.pack(2, 0, 0, 1000, 2) + b"12" +
                     header.pack(1, 0, 1, 1000, 3) + b"def")
    tracks = native_packet_cache._packet_tracks(path)
    with native_packet_cache._PacketTrack(path, tracks[1]) as track:
        assert track.read(4) == b"abcd"
        track.seek(-4, 2)
        assert track.read() == b"cdef"
        track.seek(100)
        assert track.read() == b""
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError, match="truncated"):
        native_packet_cache._packet_tracks(path)


def test_remux_precancel_precedes_any_av_open(tmp_path, monkeypatch):
    cancel = threading.Event()
    cancel.set()
    token = _WORK_CANCEL.set(cancel)
    monkeypatch.setattr(native_packet_cache.av, "open", lambda *a, **kw: pytest.fail("opened"))
    try:
        with pytest.raises(CameraWorkCancelled):
            native_packet_cache.mux_camera_packets(tmp_path / "v", tmp_path / "a", tmp_path / "p",
                tmp_path / "o", audio_codec="", sample_rate=0, channels=0, origin=0)
    finally:
        _WORK_CANCEL.reset(token)


@pytest.mark.parametrize("stage", ["probe", "copy", "publish"])
def test_finalizer_cancel_cleans_temp_and_preserves_previous_output(tmp_path, monkeypatch, stage):
    source, target = tmp_path / "source.mp4", tmp_path / "target.mp4"
    source.write_bytes(b"source")
    target.write_bytes(b"previous")
    temp = target.with_suffix(".faststart.tmp.mp4")
    cancel = threading.Event()
    probes = 0
    streams = [{"codec_type": "video"}, {"codec_type": "audio"}]
    def probe(*args, **kwargs):
        nonlocal probes
        probes += 1
        if (stage == "probe" and probes == 1) or (stage == "publish" and probes == 2):
            cancel.set()
        return streams
    def run(*args, **kwargs):
        ffmpeg._check_cancelled(cancel)
        temp.write_bytes(b"new output")
        if stage == "copy":
            cancel.set()
            ffmpeg._check_cancelled(cancel)
        return ffmpeg.subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(ffmpeg, "_probe_stream_codecs", probe)
    monkeypatch.setattr(ffmpeg, "_run_owned", run)
    with pytest.raises(CameraWorkCancelled):
        ffmpeg.finalize_mp4_for_browser(source, target, cancellation=cancel)
    assert target.read_bytes() == b"previous" and source.read_bytes() == b"source"
    assert not temp.exists()


def test_owned_subprocess_timeout_is_joined(monkeypatch):
    processes = []
    real_popen = ffmpeg.subprocess.Popen
    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(ffmpeg.subprocess, "Popen", popen)
    with pytest.raises(ffmpeg.subprocess.TimeoutExpired):
        ffmpeg._run_owned([sys.executable, "-c", "import time; time.sleep(60)"],
                          cancellation=threading.Event(), timeout=0.1, capture_output=True)
    assert processes[0].poll() is not None
    assert processes[0].stdout.closed and processes[0].stderr.closed


@pytest.mark.parametrize("limit", [3, 4, 5, 6, 7, 8])
def test_base64_precheck_accepts_exact_limit(monkeypatch, limit):
    monkeypatch.setattr(native_frames, "MAX_FRAME_BYTES", limit)
    native_frames._check_base64_length(base64.b64encode(b"x" * limit).decode())
    with pytest.raises(ValueError, match="too large"):
        native_frames._check_base64_length(base64.b64encode(b"x" * (limit + 1)).decode())


@pytest.mark.parametrize("layout", ["late_moov", "truncated", "no_moov", "unsupported", "silent"])
def test_native_output_contract_rejects_invalid_container_or_streams(tmp_path, monkeypatch, layout):
    import struct
    def box(kind, body=b"data"):
        return struct.pack(">I4s", len(body) + 8, kind) + body
    path = tmp_path / "native.mp4"
    valid = box(b"ftyp") + box(b"moov") + box(b"mdat")
    path.write_bytes({"late_moov": box(b"ftyp") + box(b"mdat") + box(b"moov"),
                      "truncated": valid[:-1], "no_moov": box(b"ftyp") + box(b"mdat")}.get(layout, valid))
    streams = [{"codec_type": "video", "codec_name": "h264"}]
    if layout != "silent":
        streams.append({"codec_type": "audio", "codec_name": "ac3" if layout == "unsupported" else "aac"})
    monkeypatch.setattr(ffmpeg, "_probe_native_stream_codecs", lambda *a, **kw: streams)
    with pytest.raises(RuntimeError):
        ffmpeg.validate_native_output(path)


@pytest.mark.parametrize("duck", [False, True])
def test_finalizer_does_not_trust_backend_flags_or_fabricated_token(tmp_path, monkeypatch, duck):
    from types import SimpleNamespace
    source = tmp_path / "source.mp4"
    source.write_bytes(b"unvalidated")
    evidence = (SimpleNamespace(matches=lambda *a, **kw: pytest.fail("Duck-typed evidence")) if duck else
                ffmpeg.ValidatedNativeOutput(source, ffmpeg._file_identity(source), True))
    calls = []
    monkeypatch.setattr(ffmpeg, "_finalize_mp4_for_browser", lambda *a, **kw: calls.append(kw))
    ffmpeg.finalize_mp4_for_browser(source, tmp_path / "final.mp4", validated_output=evidence)
    assert len(calls) == 1


def test_packet_index_compact_blocks_share_search_storage(tmp_path):
    from array import array
    from bisect import bisect_right
    count = native_packet_cache._INDEX_BLOCK_RECORDS + 3
    path = tmp_path / "compact-packets"
    header = native_packet_cache.PACKET_HEADER
    with path.open("wb") as source:
        for index in range(count):
            source.write(header.pack(1, int(index == 0), index, 1000, 3))
            source.write(b"abc")
    tracks = native_packet_cache._packet_tracks(path)
    entries = tracks[1]
    assert len(entries) == count and len(entries.blocks) == 2
    assert all(isinstance(block, array) and block.typecode == "Q" for block in entries.blocks)
    assert len(entries.blocks[0]) == native_packet_cache._INDEX_BLOCK_WORDS
    assert entries.budget is tracks[2].budget
    assert entries.budget.allocated == 2 * native_packet_cache._INDEX_BLOCK_RESERVATION
    assert entries.budget.allocated <= native_packet_cache.MAX_PACKET_INDEX_BYTES
    assert bisect_right(entries, 3 * (count - 2)) == count - 1
    with native_packet_cache._PacketTrack(path, entries) as track:
        assert track.entries is entries and not hasattr(track, "starts")
        track.seek(3 * (native_packet_cache._INDEX_BLOCK_RECORDS - 1) + 1)
        assert track.read(5) == b"bcabc"
        track.seek(-3, 2)
        assert track.read() == b"abc"
        track.seek(0)
        assert track.read(0) == b""
        assert track.read() == b"abc" * count


@pytest.mark.parametrize("next_track", [False, True])
def test_packet_index_aggregate_budget_rejects_before_allocation(monkeypatch, next_track):
    module = native_packet_cache
    monkeypatch.setattr(module, "MAX_PACKET_INDEX_BYTES", module._INDEX_BLOCK_RESERVATION)
    budget = module._PacketIndexBudget()
    video, audio = module._PacketIndex(budget), module._PacketIndex(budget)
    for offset in range(module._INDEX_BLOCK_RECORDS):
        video.append(offset, 1)
    target = audio if next_track else video
    before = (target.count, target.length, len(target.blocks), budget.allocated)
    monkeypatch.setattr(module, "array", lambda *a, **kw: pytest.fail("Allocated past metadata budget"))
    with pytest.raises(ValueError, match="aggregate byte budget"):
        target.append(10000, 1)
    assert (target.count, target.length, len(target.blocks), budget.allocated) == before


@pytest.mark.parametrize("existing_block", [False, True])
def test_packet_index_cancellation_precedes_append_and_allocation(monkeypatch, existing_block):
    module = native_packet_cache
    budget = module._PacketIndexBudget()
    index = module._PacketIndex(budget)
    if existing_block:
        index.append(0, 1)
    before = (index.count, index.length, len(index.blocks), budget.allocated)
    cancel = threading.Event()
    cancel.set()
    token = _WORK_CANCEL.set(cancel)
    monkeypatch.setattr(module, "array", lambda *a, **kw: pytest.fail("Allocated after cancellation"))
    try:
        with pytest.raises(CameraWorkCancelled):
            index.append(1, 1)
    finally:
        _WORK_CANCEL.reset(token)
    assert (index.count, index.length, len(index.blocks), budget.allocated) == before


def test_packet_index_guard_still_accepts_maximum_frame(tmp_path, monkeypatch):
    module = native_packet_cache
    monkeypatch.setattr(module, "MAX_PACKET_INDEX_BYTES", module._INDEX_BLOCK_RESERVATION)
    path = tmp_path / "maximum-packet"
    with path.open("wb") as source:
        source.write(module.PACKET_HEADER.pack(1, 1, 0, 1000, module.MAX_PACKET_BYTES))
        source.seek(module.MAX_PACKET_BYTES - 1, 1)
        source.write(b"x")
    tracks = module._packet_tracks(path)
    assert tracks[1].packet(0)[2] == 8 * 1024 * 1024
    with module._PacketTrack(path, tracks[1]) as track:
        assert track.read(4) == b"\0" * 4
        track.seek(-1, 2)
        assert track.read(4) == b"x"


def test_packet_track_builder_enforces_shared_budget(tmp_path, monkeypatch):
    module = native_packet_cache
    monkeypatch.setattr(module, "MAX_PACKET_INDEX_BYTES", module._INDEX_BLOCK_RESERVATION)
    path = tmp_path / "interleaved"
    path.write_bytes(module.PACKET_HEADER.pack(1, 1, 0, 1000, 1) + b"v" +
                     module.PACKET_HEADER.pack(2, 0, 0, 1000, 1) + b"a")
    with pytest.raises(ValueError, match="aggregate byte budget"):
        module._packet_tracks(path)
