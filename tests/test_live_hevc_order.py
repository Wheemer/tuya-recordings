"""Bounded HEVC picture-order failure handling."""

from types import SimpleNamespace

import pytest

from custom_components.tuya_recordings.lib import native_packet_cache as module


@pytest.mark.parametrize("payload", [b"", b"\x00\x00\x01\x42\x01\x00"])
def test_sps_requires_complete_ordering_metadata(payload):
    with pytest.raises(ValueError, match="sequence parameter set"):
        module._hevc_reorder_depth(payload)


def test_sps_size_is_bounded():
    with pytest.raises(ValueError, match="exceeds bounds"):
        module._hevc_reorder_depth(b"\x00\x00\x01\x42\x01" + b"x" * 65537)


def stalled_decoder(monkeypatch):
    decoder = SimpleNamespace(thread_count=0, extradata=None, decode=lambda packet: [])
    monkeypatch.setattr(module, "_hevc_reorder_depth", lambda payload: 1)
    monkeypatch.setattr(module.av, "CodecContext", SimpleNamespace(create=lambda *args: decoder))
    source = SimpleNamespace(codec_context=SimpleNamespace(extradata=b""))
    return module._LivePictureOrder(source, b"config")


def test_decoder_cannot_buffer_unbounded_packets(monkeypatch):
    order = stalled_decoder(monkeypatch)
    for i in range(64):
        order.push(b"packet", i * 100000, i == 0)
    with pytest.raises(ValueError, match="buffer exceeds bounds"):
        order.push(b"packet", 6400000, False)


def test_incomplete_decoder_flush_is_not_silently_accepted(monkeypatch):
    order = stalled_decoder(monkeypatch)
    order.push(b"packet", 0, True)
    with pytest.raises(ValueError, match="every picture"):
        order.finish()


def test_duplicate_decoder_picture_is_rejected(monkeypatch):
    order = stalled_decoder(monkeypatch)
    order.push(b"packet", 0, True)
    with pytest.raises(ValueError, match="does not match"):
        order._frames([SimpleNamespace(pts=0), SimpleNamespace(pts=0)])


def test_nonincreasing_input_clock_is_rejected(monkeypatch):
    order = stalled_decoder(monkeypatch)
    order.push(b"packet", 100000, True)
    with pytest.raises(ValueError, match="not increasing"):
        order.push(b"packet", 100000, False)
