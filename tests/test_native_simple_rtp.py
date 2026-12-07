import struct

import pytest

from custom_components.tuya_recordings.lib.native_simple_rtp import (
    NativeH264RtpDepacketizer,
    NativeHevcRtpDepacketizer,
    NativeRtpPacket,
    NativeSimpleMediaParser,
    NativeSimpleRtpError,
    parse_rtp_packet,
    simple_audio_payload,
    SIMPLE_AUDIO_CODECS,
)


def test_audio_dispatch_matches_native_jump_table():
    assert SIMPLE_AUDIO_CODECS == {0: 133, 8: 132, 97: 4, 99: 0xFFFE, 111: 86076}


def test_hevc_aggregation_and_fragmentation_preserve_annex_b_and_camera_time():
    unpacker = NativeHevcRtpDepacketizer()
    config = (b"\x40\x01vps", b"\x42\x01sps", b"\x44\x01pps")
    aggregate = b"\x60\x01" + b"".join(struct.pack(">H", len(nal)) + nal for nal in config)
    assert unpacker.push(NativeRtpPacket(95, False, 65534, 90000, 1, aggregate),
                         presentation_timestamp=1790000000000, timestamp_scale=1000) == ()
    assert unpacker.push(NativeRtpPacket(95, False, 65535, 90000, 1, b"\x62\x01\x93start")) == ()
    units = unpacker.push(NativeRtpPacket(95, True, 0, 90000, 1, b"\x62\x01\x53end"))
    assert units == (b"".join(b"\x00\x00\x00\x01" + nal for nal in (*config, b"\x26\x01startend")),)
    assert unpacker.completed_timestamps == (1790000000000,)
    assert unpacker.completed_timestamp_scales == (1000,)


@pytest.mark.parametrize("malformed", [b"\x60\x01\x00\x09\x40\x01a", b"\x62\x01\x53end"])
def test_hevc_discards_invalid_units_and_recovers_at_next_frame(malformed):
    unpacker = NativeHevcRtpDepacketizer()
    with pytest.raises(NativeSimpleRtpError):
        unpacker.push(NativeRtpPacket(95, True, 2, 90000, 1, malformed))
    assert unpacker.push(NativeRtpPacket(95, True, 3, 93000, 1, b"\x26\x01idr")) == (
        b"\x00\x00\x00\x01\x26\x01idr",
    )


def test_hevc_loss_discards_remainder_and_duplicate_does_not_damage_next_picture():
    unpacker = NativeHevcRtpDepacketizer()
    start = NativeRtpPacket(95, False, 1, 90000, 1, b"\x62\x01\x93start")
    assert unpacker.push(start) == unpacker.push(start) == ()
    assert unpacker.push(NativeRtpPacket(95, False, 3, 90000, 1, b"\x62\x01\x53end")) == ()
    assert unpacker.push(NativeRtpPacket(95, True, 4, 90000, 1, b"\x26\x01late")) == ()
    assert unpacker.push(NativeRtpPacket(95, True, 5, 93000, 1, b"\x26\x01next")) == (
        b"\x00\x00\x00\x01\x26\x01next",
    )


def test_unmarked_access_unit_keeps_its_own_camera_timestamp():
    unpacker = NativeH264RtpDepacketizer()
    assert unpacker.push(NativeRtpPacket(96, False, 1, 100, 1, b"\x61first"),
        presentation_timestamp=1790000000000) == ()
    assert unpacker.push(NativeRtpPacket(96, True, 2, 200, 1, b"\x61second"),
        presentation_timestamp=1790000000200) == (b"\x00\x00\x00\x01\x61first", b"\x00\x00\x00\x01\x61second")
    assert unpacker.completed_timestamps == (1790000000000, 1790000000200)


def test_unmarked_access_unit_keeps_its_clock_scale_when_next_packet_switches_clock():
    unpacker = NativeH264RtpDepacketizer()
    assert unpacker.push(NativeRtpPacket(96, False, 1, 90000, 1, b"\x61first"),
        presentation_timestamp=90000, timestamp_scale=90000) == ()
    assert len(unpacker.push(NativeRtpPacket(96, True, 2, 108000, 1, b"\x61second"),
        presentation_timestamp=1790000000200, timestamp_scale=1000)) == 2
    assert unpacker.completed_timestamps == (90000, 1790000000200)
    assert unpacker.completed_timestamp_scales == (90000, 1000)


def test_audio_extension_supplies_format_indices():
    header = bytes(16) + struct.pack("<I", 1) + bytes(4)
    extension = struct.pack("<BB3H", 0, 0, 3, 1, 1)
    packet = NativeSimpleMediaParser().feed(header + extension + struct.pack("<I", 1) + b"x")[0]
    assert packet.audio_format_indices == (3, 1, 1)


@pytest.mark.parametrize("header", [b"\x00\x10\x00\x50", b"\x00\x00\x00\x00"])
def test_aac_audio_strips_sdk_au_header_without_changing_bytes(header):
    payload = b"aac-packet"
    packet = NativeRtpPacket(97, True, 1, 90000, 1, header + payload)
    assert simple_audio_payload(packet) == payload
    with pytest.raises(NativeSimpleRtpError, match="ADTS frame"):
        simple_audio_payload(NativeRtpPacket(97, True, 1, 90000, 1, header))
    with pytest.raises(NativeSimpleRtpError, match="ADTS frame"):
        simple_audio_payload(NativeRtpPacket(97, True, 1, 90000, 1, header + b"x" * 8185))


def test_parses_captured_simple_media_packet_incrementally():
    captured = bytes.fromhex(
        "040001000000000025280bb6a00100000800000000000000"
        "0100800738040f00"
        "10000000"
        "80600001c13fbc9000000000a28ee3c8"
    )
    parser = NativeSimpleMediaParser()
    assert parser.feed(captured[:31]) == ()
    packets = parser.feed(captured[31:])
    assert len(packets) == 1
    assert len(packets[0].header) == 24
    assert packets[0].stream_id == 0x00010004
    assert len(packets[0].extension) == 8
    assert packets[0].codec_info == b""
    rtp = parse_rtp_packet(packets[0].payload)
    assert rtp.payload_type == 96
    assert rtp.sequence == 1
    assert rtp.timestamp == 0xC13FBC90
    assert rtp.payload == bytes.fromhex("a28ee3c8")


def test_parses_codec_info_and_rtp_extension():
    header = bytes(16) + struct.pack("<I", 1) + bytes(4)
    extension = b"\x00\x01" + bytes(6)
    codec_info = bytes(range(52))
    rtp = (
        b"\x90\xe1\x00\x02\x00\x00\x00\x03\x00\x00\x00\x04"
        b"\x12\x34\x00\x01" + b"abcd" + b"payload"
    )
    framed = header + extension + codec_info + struct.pack("<I", len(rtp)) + rtp
    packet = NativeSimpleMediaParser().feed(framed)[0]
    assert packet.codec_info == codec_info
    parsed = parse_rtp_packet(packet.payload)
    assert parsed.payload_type == 97
    assert parsed.marker
    assert parsed.payload == b"payload"


def test_reads_payload_after_fixed_header_when_first_byte_is_0xb8():
    rtp = parse_rtp_packet(bytes.fromhex("b860450e28e65dc80000000a3c81e201"))
    assert rtp.sequence == 0x450E
    assert rtp.payload == bytes.fromhex("3c81e201")


@pytest.mark.parametrize("first", [0x80, 0x81, 0x90, 0xa0, 0xb0, 0xb8, 0xbf])
def test_native_sdk_payload_always_starts_at_twelve_bytes(first):
    payload = b"\x3c\x81" + bytes(100) + b"\x03"
    data = struct.pack(">BBHII", first, 0xe0, 17, 90000, 5) + payload
    packet = parse_rtp_packet(data, native_fixed_header=True)
    assert packet.payload == payload
    assert packet.sequence == 17 and packet.marker


def test_rejects_invalid_rtp_version():
    with pytest.raises(NativeSimpleRtpError, match="version"):
        parse_rtp_packet(bytes(12))


def test_reassembles_h264_fu_a_as_annex_b():
    depacketizer = NativeH264RtpDepacketizer()
    first = NativeRtpPacket(96, False, 10, 90_000, 1, b"\x7c\x85abc")
    last = NativeRtpPacket(96, True, 11, 90_000, 1, b"\x7c\x45def")
    assert depacketizer.push(first) == ()
    assert depacketizer.push(last) == (b"\x00\x00\x00\x01\x65abcdef",)


def test_reassembles_h264_stap_a():
    depacketizer = NativeH264RtpDepacketizer()
    payload = b"\x78\x00\x02\x67a\x00\x02\x68b"
    packet = NativeRtpPacket(96, True, 1, 2, 3, payload)
    assert depacketizer.push(packet) == (
        b"\x00\x00\x00\x01\x67a\x00\x00\x00\x01\x68b",
    )


def test_finishes_unmarked_access_unit_on_timestamp_change():
    depacketizer = NativeH264RtpDepacketizer()
    assert depacketizer.push(
        NativeRtpPacket(96, False, 1, 100, 1, b"\x61one")
    ) == ()
    assert depacketizer.push(
        NativeRtpPacket(96, False, 2, 200, 1, b"\x61two")
    ) == (b"\x00\x00\x00\x01\x61one",)
