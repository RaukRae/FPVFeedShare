"""Tests for HaloOS Fast USB Video protocol helpers."""

from __future__ import annotations

import json

from src.halo_usb import (
    A_CNXN,
    A_MAXDATA,
    A_VERSION,
    H26SDeframer,
    SRC_CAMERA_ONLY,
    SRC_WITH_OSD,
    STREAM_PARAMS,
    build_hq_pipeline_json,
    build_watchdog_cmd,
    decode_adb_header,
    encode_adb_header,
    h26s_frame,
    inspect_access_unit,
    prepare_access_unit,
    strip_trailing_aud,
)


def test_h26s_deframer_single_and_multi():
    d = H26SDeframer()
    f1 = h26s_frame(1, b"\x00\x00\x00\x01\x65" + b"A" * 16)
    f2 = h26s_frame(2, b"\x00\x00\x00\x01\x41" + b"B" * 24)
    out = d.push(f1 + f2)
    assert len(out) == 2
    assert out[0][0] == 1 and out[0][1].endswith(b"A" * 16)
    assert out[1][0] == 2 and out[1][1].endswith(b"B" * 24)
    assert d.resyncs == 0


def test_h26s_deframer_split_chunks_and_resync():
    d = H26SDeframer()
    garbage = b"NOISE_PREFIX_123"
    frame = h26s_frame(7, b"\x00\x00\x00\x01\x41XYZ")
    stream = garbage + frame
    got = []
    for i in range(0, len(stream), 3):
        got.extend(d.push(stream[i : i + 3]))
    assert len(got) == 1
    assert got[0] == (7, b"\x00\x00\x00\x01\x41XYZ")
    assert d.resyncs >= 1


def test_strip_trailing_aud_and_sps_injection():
    idr_no_sps = b"\x00\x00\x00\x01\x65\x88\x84\x00\x00\x00\x01\x09\xf0"
    stripped = strip_trailing_aud(idr_no_sps)
    assert stripped == b"\x00\x00\x00\x01\x65\x88\x84"

    is_key, sps = inspect_access_unit(stripped)
    assert is_key is True
    assert sps is None

    prepared, _ = prepare_access_unit(idr_no_sps)
    assert prepared.startswith(STREAM_PARAMS)
    assert prepared.endswith(b"\x00\x00\x00\x01\x65\x88\x84")


def test_prepare_access_unit_keeps_p_frame_and_inline_sps():
    p_frame = b"\x00\x00\x00\x01\x41\x9a\x01"
    prepared, _ = prepare_access_unit(p_frame)
    assert prepared == p_frame

    idr_with_sps = STREAM_PARAMS + b"\x00\x00\x00\x01\x65\xaa\xbb"
    prepared_idr, _ = prepare_access_unit(idr_with_sps)
    assert prepared_idr == idr_with_sps


def test_adb_header_roundtrip():
    payload = b"host::fpvfeedshare\x00"
    hdr = encode_adb_header(A_CNXN, A_VERSION, A_MAXDATA, payload)
    decoded = decode_adb_header(hdr)
    assert decoded is not None
    cmd, a0, a1, length, checksum = decoded
    assert cmd == A_CNXN
    assert a0 == A_VERSION
    assert a1 == A_MAXDATA
    assert length == len(payload)
    assert checksum == (sum(payload) & 0xFFFFFFFF)
    assert decode_adb_header(b"\x00" * 24) is None


def test_build_hq_pipeline_json():
    doc_osd = json.loads(build_hq_pipeline_json(with_osd=True, stream_mbps=20))
    assert SRC_WITH_OSD in doc_osd["Nodes"][0]["parameter"]["url"]
    assert doc_osd["Nodes"][1]["parameter"]["portDef"][1]["bitRate"] == 40_000_000

    doc_clean = json.loads(build_hq_pipeline_json(with_osd=False, stream_mbps=50))
    assert SRC_CAMERA_ONLY in doc_clean["Nodes"][0]["parameter"]["url"]
    assert doc_clean["Nodes"][1]["parameter"]["portDef"][1]["bitRate"] == 100_000_000


def test_watchdog_cmd():
    cmd = build_watchdog_cmd(1234, timeout_sec=25, restore_clean=True)
    assert "kill 1234" in cmd
    assert "--srctype 1" in cmd
