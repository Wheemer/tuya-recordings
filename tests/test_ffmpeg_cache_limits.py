"""Configured media binaries and local storage safety, without camera access."""

import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import av
import pytest

from custom_components.tuya_recordings import client as module
from custom_components.tuya_recordings.config_flow import _user_schema
from custom_components.tuya_recordings.lib import storage_budget as budget_module
from custom_components.tuya_recordings.lib.commands import CameraWorkBusy, _WORK_CANCEL
from custom_components.tuya_recordings.lib.ffmpeg import (
    extract_thumbnail_from_mp4, finalize_mp4_for_browser,
)
from custom_components.tuya_recordings.lib.native_setup import build_recordings_backend


def test_new_defaults_and_existing_retention_choices():
    assert _user_schema({})({})["media_retention_hours"] == 168
    for value in (0, 24, 720):
        assert module.TuyaRecordingsClient({"media_retention_hours": value}).media_retention_hours == value
        assert _user_schema({"media_retention_hours": value})({})["media_retention_hours"] == value
    assert module.TuyaRecordingsClient({"media_sync_hours": 48}).media_retention_hours == 48
    assert module.TuyaRecordingsClient({}).media_retention_hours == 0


def test_budget_throttles_and_latches_low_space(monkeypatch, tmp_path):
    clock = [0]
    free = [budget_module.MIN_FREE_BYTES + 100]
    read = Mock(side_effect=lambda path: SimpleNamespace(free=free[0]))
    monkeypatch.setattr(budget_module.shutil, "disk_usage", read)
    monkeypatch.setattr(budget_module.time, "monotonic", lambda: clock[0])
    budget = budget_module.StorageBudget(tmp_path)
    assert not budget.is_set()
    free[0] = 0
    assert not budget.is_set()
    assert read.call_count == 1
    clock[0] = 1
    assert budget.is_set()
    free[0] = budget_module.MIN_FREE_BYTES * 4
    clock[0] = 2
    assert budget.is_set()
    assert not budget_module.StorageBudget(tmp_path).is_set()


def test_budget_reserves_finalization_copy_and_handles_stat_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(budget_module.shutil, "disk_usage",
                        lambda path: SimpleNamespace(free=budget_module.MIN_FREE_BYTES + 99))
    budget = budget_module.StorageBudget(tmp_path)
    assert budget.can_fit(99)
    assert not budget.can_fit(100)
    monkeypatch.setattr(budget_module.shutil, "disk_usage", Mock(side_effect=OSError("unavailable")))
    assert budget.is_set()


@pytest.mark.parametrize("stage", ["before", "during", "finalization"])
def test_download_defers_and_cleans_partials_on_low_space(monkeypatch, tmp_path, stage):
    free = [0 if stage == "before" else budget_module.MIN_FREE_BYTES + 4096]
    clock = [0]
    monkeypatch.setattr(budget_module.shutil, "disk_usage",
                        lambda path: SimpleNamespace(free=free[0]))
    monkeypatch.setattr(budget_module.time, "monotonic", lambda: clock[0])
    calls = []

    def receive(dev, config, session, start, end, output, *, cancel_event, **kwargs):
        calls.append("receive")
        output.write_bytes(b"partial")
        if stage == "during":
            free[0] = 0
            clock[0] = 1
            assert cancel_event.is_set()
            assert _WORK_CANCEL.get().is_set()
        elif stage == "finalization":
            free[0] = budget_module.MIN_FREE_BYTES

    backend = SimpleNamespace(apk_native=True, clip_playback_available=True, receive_clip=receive)
    client = module.TuyaRecordingsClient({}, recordings_backend=backend, media_storage_path=tmp_path)
    monkeypatch.setattr(client, "_clip_playback_metadata", lambda *args: {})
    finalize = Mock()
    monkeypatch.setattr(module, "_finalize_mp4_for_browser", finalize)
    output = tmp_path / "videos" / "clip.mp4"
    with pytest.raises(CameraWorkBusy, match="storage"):
        client.download_clip("camera", 100, 110, output)
    assert calls == ([] if stage == "before" else ["receive"])
    finalize.assert_not_called()
    assert not output.exists()
    assert not output.with_suffix(".tmp.mp4").exists()


def test_backend_factories_keep_configured_binary_per_entry(tmp_path):
    data = {
        "native_app_session": {
            "sid": "sid", "ecode": "ecode", "uid": "uid", "partner_identity": "partner",
            "mobile_mqtts_url": "mqtt.example.test", "device_fingerprint": "fixture",
        },
        "device_local_keys": {"camera": "key"},
        "_native_app_call": lambda *args: {},
    }
    for binary in ("/custom one/ffmpeg", "/custom two/ffmpeg"):
        backend = build_recordings_backend(data, ffmpeg_binary=binary)
        assert backend._stream_muxer_factory(lambda data: None).ffmpeg_binary == binary
        interactive = backend._interactive_muxer_factory(lambda data: None)
        assert interactive.muxer_factory(lambda data: None).ffmpeg_binary == binary
        assert backend._thumbnail_extractor_factory(tmp_path / "thumb.jpg").ffmpeg_binary == binary
        backend.close()


def test_sync_defers_low_space_then_resumes_without_refresh(monkeypatch, tmp_path):
    free = [0]
    monkeypatch.setattr(budget_module.shutil, "disk_usage",
                        lambda path: SimpleNamespace(free=free[0]))
    receive = Mock(side_effect=lambda *args, **kwargs: args[5].write_bytes(b"source"))
    backend = SimpleNamespace(apk_native=True, clip_playback_available=True, receive_clip=receive)
    client = module.TuyaRecordingsClient(
        {"media_sync_enabled": True}, recordings_backend=backend, media_storage_path=tmp_path,
        ffmpeg_binary="/configured ffmpeg",
    )
    client._camera_index_cache = {"cameras": [{
        "devId": "camera", "clips": [{"start": 100, "end": 110}],
    }]}
    maintenance = Mock(return_value={})
    monkeypatch.setattr(client, "_maintain_local_media_locked", maintenance)
    monkeypatch.setattr(client, "_recover_interrupted_media_sync", lambda: 0)
    monkeypatch.setattr(client, "_clip_playback_metadata", lambda *args: {})
    monkeypatch.setattr(client, "ensure_thumbnail", Mock())

    def finalize(source, output, *, ffmpeg_binary, require_audio):
        assert ffmpeg_binary == "/configured ffmpeg"
        output.write_bytes(b"ftypmoov" + bytes(2048))

    monkeypatch.setattr(module, "_finalize_mp4_for_browser", finalize)
    first = client.sync_recordings(refresh_catalog=False)
    assert first["deferred"] == 1
    assert first["failed"] == first["downloaded"] == 0
    receive.assert_not_called()
    assert not client._media_failures
    free[0] = budget_module.MIN_FREE_BYTES * 4
    second = client.sync_recordings(refresh_catalog=False)
    assert second["downloaded"] == 1
    assert second["failed"] == second["deferred"] == 0
    assert receive.call_count == 1
    assert maintenance.call_count == 2


@pytest.mark.parametrize("sibling_probe", [True, False])
def test_configured_binary_remuxes_audio_video_without_path(monkeypatch, tmp_path, sibling_probe):
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "Media integration tests require FFmpeg"
    source, output, image = (tmp_path / name for name in ("source.mp4", "output.mp4", "thumb.jpg"))
    subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=10:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-c:v", "libx264", "-c:a", "aac", "-shortest", "-y", str(source),
    ], check=True, timeout=30)
    directory = tmp_path / "custom binary directory"
    directory.mkdir()
    binary = directory / "ffmpeg"
    binary.symlink_to(ffmpeg)
    if sibling_probe:
        (directory / "ffprobe").symlink_to(shutil.which("ffprobe"))
    monkeypatch.setenv("PATH", "")
    finalize_mp4_for_browser(source, output, ffmpeg_binary=str(binary))
    extract_thumbnail_from_mp4(output, image, ffmpeg_binary=str(binary))
    with av.open(str(output)) as container:
        assert len(list(container.decode(video=0))) == 10
    with av.open(str(output)) as container:
        assert list(container.decode(audio=0))
    assert image.read_bytes().startswith(b"\xff\xd8")
