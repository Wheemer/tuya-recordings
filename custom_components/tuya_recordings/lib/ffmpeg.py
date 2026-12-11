"""ffmpeg helpers for Tuya recording media files."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
import av

_LOGGER = logging.getLogger(__name__)


def finalize_mp4_for_browser(input_path: Path, output_path: Path, *, require_audio: bool = True, ffmpeg_binary: str = "ffmpeg") -> None:
    temp_path = output_path.with_suffix(".faststart.tmp.mp4")
    temp_path.unlink(missing_ok=True)
    streams = _probe_stream_codecs(input_path, ffmpeg_binary=ffmpeg_binary)
    _log_streams(streams, "before_finalization", input_path.name)
    _validate_audio_video_streams(streams, "before_finalization", require_audio=require_audio)
    raw_audio = any(stream.get("codec_name") in {"pcm_s16le", "pcm_mulaw", "pcm_alaw"}
                    for stream in streams or [])
    result = subprocess.run(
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
    )
    if result.returncode != 0:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed to finalize Tuya recording for browser playback: {result.stderr.strip() or result.stdout.strip()}")
    if not temp_path.exists() or temp_path.stat().st_size <= 0:
        temp_path.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg did not create a browser-playable Tuya recording")
    try:
        _require_audio_video_streams(temp_path, require_audio=require_audio, ffmpeg_binary=ffmpeg_binary)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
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


def _require_audio_video_streams(path: Path, *, require_audio: bool = True, ffmpeg_binary: str = "ffmpeg") -> None:
    streams = _probe_stream_codecs(path, ffmpeg_binary=ffmpeg_binary)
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


def _probe_stream_codecs(path: Path, *, ffmpeg_binary: str = "ffmpeg") -> list[dict] | None:
    try:
        result = subprocess.run(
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
        )
    except FileNotFoundError:
        try:
            with av.open(str(path)) as container:
                return [{"codec_type": stream.type, "codec_name": stream.codec_context.name}
                        for stream in container.streams if stream.type in {"audio", "video"}]
        except Exception as err:
            raise RuntimeError("Could not inspect cached recording audio/video streams") from err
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
