"""ffmpeg helpers for Tuya recording media files."""

from __future__ import annotations

import json
import logging
import subprocess
import time
import struct
from dataclasses import dataclass, field
from pathlib import Path
import av

from .commands import _WORK_CANCEL, CameraWorkCancelled

_LOGGER = logging.getLogger(__name__)
_NATIVE_OUTPUT_PROOF = object()


def _check_cancelled(cancellation=None):
    cancellation = cancellation if cancellation is not None else _WORK_CANCEL.get()
    if cancellation is not None and cancellation.is_set():
        raise CameraWorkCancelled("Cached media finalization cancelled")


def _run_owned(command, *, cancellation=None, timeout, **kwargs):
    cancellation = cancellation if cancellation is not None else _WORK_CANCEL.get()
    _check_cancelled(cancellation)
    if cancellation is None:
        return subprocess.run(command, timeout=timeout, **kwargs)
    kwargs.pop("check", None)
    kwargs.pop("capture_output", None)
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
    try:
        while True:
            _check_cancelled(cancellation)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                stdout, stderr = process.communicate(timeout=min(0.1, remaining))
                _check_cancelled(cancellation)
                return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
        else:
            process.wait()
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def _file_identity(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@dataclass(frozen=True, slots=True)
class ValidatedNativeOutput:
    """Stat-bound evidence of a validated fast-start native cache output."""

    path: Path
    identity: tuple[int, ...]
    has_audio: bool
    _proof: object = field(default=None, repr=False, compare=False)

    def matches(self, path, *, require_audio=True):
        try:
            return (self._proof is _NATIVE_OUTPUT_PROOF
                    and Path(path).absolute() == self.path and _file_identity(path) == self.identity
                    and (self.has_audio or not require_audio))
        except OSError:
            return False


def _native_output_evidence(path, has_audio):
    return ValidatedNativeOutput(Path(path).absolute(), _file_identity(path), has_audio, _NATIVE_OUTPUT_PROOF)


def _probe_native_stream_codecs(path):
    """Inspect native mux output in-process; never select a system binary."""
    _check_cancelled()
    try:
        with av.open(str(path)) as container:
            streams = [{"codec_type": stream.type, "codec_name": stream.codec_context.name}
                       for stream in container.streams]
    except Exception as err:
        raise RuntimeError("Could not inspect native recording audio/video streams") from err
    _check_cancelled()
    return streams


def validate_native_output(path: Path, *, require_audio=True, ffmpeg_binary="ffmpeg") -> ValidatedNativeOutput:
    """Validate container order and A/V once before native atomic publication."""
    path = Path(path).absolute()
    _check_cancelled()
    identity = _file_identity(path)
    found_ftyp = found_moov = found_mdat = False
    with path.open("rb") as source:
        while source.tell() < identity[2]:
            _check_cancelled()
            offset = source.tell()
            header = source.read(8)
            if len(header) != 8:
                raise RuntimeError("Native container has a truncated box")
            size, kind = struct.unpack(">I4s", header)
            header_size = 8
            if size == 1:
                extended = source.read(8)
                if len(extended) != 8:
                    raise RuntimeError("Native container has a truncated box")
                size = struct.unpack(">Q", extended)[0]
                header_size = 16
            elif size == 0:
                size = identity[2] - offset
            if size < header_size or offset + size > identity[2]:
                raise RuntimeError("Native container has an invalid box")
            if kind == b"ftyp":
                found_ftyp = True
            if kind == b"moov":
                if found_mdat:
                    raise RuntimeError("Native container is not fast-start")
                found_moov = True
            if kind == b"mdat":
                found_mdat = True
            source.seek(offset + size)
    if not (found_ftyp and found_moov and found_mdat):
        raise RuntimeError("Native container is incomplete")
    streams = _probe_native_stream_codecs(path)
    _log_streams(streams, "native_output", path.name)
    _validate_audio_video_streams(streams, "native_output", require_audio=require_audio)
    supported = {"video": {"h264", "hevc"},
                 "audio": {"aac", "opus", "pcm_s16le", "pcm_mulaw", "pcm_alaw"}}
    if not streams or any(stream.get("codec_name") not in supported.get(stream.get("codec_type"), set())
                          for stream in streams):
        raise RuntimeError("Native output contains an unsupported stream codec")
    _check_cancelled()
    if _file_identity(path) != identity:
        raise RuntimeError("Native output changed during validation")
    return ValidatedNativeOutput(path, identity, any(s.get("codec_type") == "audio" for s in streams or []), _NATIVE_OUTPUT_PROOF)


def finalize_mp4_for_browser(input_path: Path, output_path: Path, *, require_audio: bool = True, ffmpeg_binary: str = "ffmpeg", cancellation=None, validated_output: ValidatedNativeOutput | None = None) -> None:
    _check_cancelled(cancellation)
    if (type(validated_output) is ValidatedNativeOutput
            and validated_output.matches(input_path, require_audio=require_audio)):
        _check_cancelled(cancellation)
        Path(input_path).replace(output_path)
        return
    temp_path = output_path.with_suffix(".faststart.tmp.mp4")
    try:
        _finalize_mp4_for_browser(input_path, output_path, require_audio=require_audio,
                                  ffmpeg_binary=ffmpeg_binary, cancellation=cancellation)
    finally:
        temp_path.unlink(missing_ok=True)


def _finalize_mp4_for_browser(input_path, output_path, *, require_audio, ffmpeg_binary, cancellation):
    temp_path = output_path.with_suffix(".faststart.tmp.mp4")
    temp_path.unlink(missing_ok=True)
    streams = _probe_stream_codecs(input_path, ffmpeg_binary=ffmpeg_binary, cancellation=cancellation)
    _log_streams(streams, "before_finalization", input_path.name)
    _validate_audio_video_streams(streams, "before_finalization", require_audio=require_audio)
    raw_audio = any(stream.get("codec_name") in {"pcm_s16le", "pcm_mulaw", "pcm_alaw"}
                    for stream in streams or [])
    result = _run_owned(
        [
            ffmpeg_binary,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-i",
            str(input_path),
            "-map",
            "0",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            *(["-f", "mov"] if raw_audio else []),
            "-y",
            str(temp_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cancellation=cancellation,
    )
    if result.returncode != 0:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed to finalize Tuya recording for browser playback: {result.stderr.strip() or result.stdout.strip()}")
    if not temp_path.exists() or temp_path.stat().st_size <= 0:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg did not create a browser-playable Tuya recording")
    try:
        _require_audio_video_streams(temp_path, require_audio=require_audio, ffmpeg_binary=ffmpeg_binary, cancellation=cancellation)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    _check_cancelled(cancellation)
    temp_path.replace(output_path)


def extract_thumbnail_from_mp4(input_path: Path, output_path: Path, *, ffmpeg_binary: str = "ffmpeg") -> None:
    """Decode one JPEG from an already-cached MP4 without camera activity."""
    input_path = Path(input_path)
    output_path = Path(output_path)
    if not input_path.is_file() or input_path.stat().st_size <= 0:
        raise RuntimeError("Cached Tuya recording is unavailable for thumbnail extraction")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_suffix(f"{output_path.suffix}.tmp")
    temp_path.unlink(missing_ok=True)
    try:
        result = subprocess.run(
            [
                ffmpeg_binary,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(input_path),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-vf",
                "scale=min(640\\,iw):-2",
                "-q:v",
                "3",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "ffmpeg failed to create a cached recording thumbnail: "
                f"{result.stderr.decode(errors='replace').strip()}"
            )
        image = result.stdout
        if not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
            raise RuntimeError("ffmpeg did not create a valid cached recording JPEG")
        temp_path.write_bytes(image)
        temp_path.replace(output_path)
    finally:
        temp_path.unlink(missing_ok=True)


def _require_audio_video_streams(path: Path, *, require_audio: bool = True, ffmpeg_binary: str = "ffmpeg", cancellation=None) -> None:
    streams = _probe_stream_codecs(path, ffmpeg_binary=ffmpeg_binary, cancellation=cancellation)
    _log_streams(streams, "after_finalization", path.name)
    _validate_audio_video_streams(streams, "after_finalization", require_audio=require_audio)


def _log_streams(streams: list[dict] | None, stage: str, recording: str) -> None:
    summary = [{key: stream.get(key) for key in ("codec_type", "codec_name", "width", "height", "sample_rate", "channels")}
               for stream in (streams or [])[:8]]
    _LOGGER.debug("Tuya cached recording streams: recording=%s stage=%s streams=%s", recording, stage, summary)


def _validate_audio_video_streams(streams: list[dict] | None, stage: str, *, require_audio: bool = True) -> None:
    if streams is None:
        return
    has_video = any(stream.get("codec_type") == "video" for stream in streams)
    has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
    if not has_video or (require_audio and not has_audio):
        raise RuntimeError(
            "Tuya recording is not playable with audio: "
            f"video_stream={has_video} audio_stream={has_audio} stage={stage}"
        )


def _probe_stream_codecs(path: Path, *, ffmpeg_binary: str = "ffmpeg", cancellation=None) -> list[dict] | None:
    try:
        result = _run_owned(
            [
                str(Path(ffmpeg_binary).with_name("ffprobe")),
                "-hide_banner",
                "-loglevel",
                "error",
                "-print_format",
                "json",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            cancellation=cancellation,
        )
    except FileNotFoundError:
        _check_cancelled(cancellation)
        try:
            with av.open(str(path)) as container:
                streams = [{"codec_type": stream.type, "codec_name": stream.codec_context.name}
                           for stream in container.streams if stream.type in {"audio", "video"}]
        except Exception as err:
            raise RuntimeError("Could not inspect cached recording audio/video streams") from err
        _check_cancelled(cancellation)
        return streams
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed to inspect Tuya recording: {result.stderr.strip() or result.stdout.strip()}")
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError("ffprobe returned invalid Tuya recording stream data") from exc
    streams = payload.get("streams")
    if not isinstance(streams, list):
        raise RuntimeError("ffprobe returned no Tuya recording stream list")
    return [stream for stream in streams if isinstance(stream, dict)]
