"""Filename-based capture-time extraction (WhatsApp strips EXIF)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import struct

from aftermovie.analyze.capture_time import (
    _from_filename,
    _from_gopro_gpsu,
    _parse_iso_ts,
    captured_at_for,
)


def test_whatsapp_export_style_full_timestamp():
    ts = _from_filename(Path("00003021-PHOTO-2026-04-08-08-43-11.jpg"))
    assert ts == datetime(2026, 4, 8, 8, 43, 11).timestamp()
    vid = _from_filename(Path("00003032-VIDEO-2026-04-09-23-38-23.mp4"))
    assert vid == datetime(2026, 4, 9, 23, 38, 23).timestamp()
    # Photos and videos from the same chat interleave by real send moment.
    assert ts < vid


def test_whatsapp_inapp_style_date_plus_sequence():
    a = _from_filename(Path("IMG-20260408-WA0012.jpg"))
    b = _from_filename(Path("VID-20260408-WA0034.mp4"))
    assert a is not None and b is not None
    assert a < b  # same day; WA sequence keeps the send order
    assert a == datetime(2026, 4, 8).timestamp() + 12


def test_no_timestamp_in_name_returns_none():
    assert _from_filename(Path("GOPR0042.MP4")) is None
    assert _from_filename(Path("IMG_1234.HEIC")) is None
    # Garbage date must not raise.
    assert _from_filename(Path("x-2026-99-99-99-99-99.jpg")) is None


def test_captured_at_prefers_filename_over_mtime(tmp_path: Path):
    """A metadata-less file whose NAME carries the moment must not fall
    back to (download-time) mtime."""
    p = tmp_path / "00000001-PHOTO-2026-04-08-08-43-11.jpg"
    p.write_bytes(b"not a real jpeg")  # EXIF read fails → next strategies
    ts = captured_at_for(p)
    assert ts == datetime(2026, 4, 8, 8, 43, 11).timestamp()


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _build_synthetic_gopro_mp4(gpmd_payload: bytes) -> bytes:
    """Build a minimal valid MP4 container with an mdat + moov/trak(gpmd)."""
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    mdat_header_len = 8
    gpmd_offset = len(ftyp) + mdat_header_len
    mdat = _box(b"mdat", gpmd_payload)

    stsd = _box(b"stsd", b"\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x10gpmd\x00\x00\x00\x00")
    stsz = _box(b"stsz", struct.pack(">IIII", 0, 0, 1, len(gpmd_payload)))
    stco = _box(b"stco", struct.pack(">III", 0, 1, gpmd_offset))
    stbl = _box(b"stbl", stsd + stsz + stco)
    minf = _box(b"minf", stbl)
    mdia = _box(b"mdia", minf)
    trak = _box(b"trak", mdia)
    moov = _box(b"moov", trak)
    return ftyp + mdat + moov


def test_gopro_gpsu_atomic_utc_extracted_from_mp4(tmp_path: Path):
    gpsf = b"GPSFL" + bytes([4, 0, 1]) + struct.pack(">I", 3)  # 3D GPS lock
    gpsu = b"GPSUU" + bytes([16, 0, 1]) + b"261203142210.500"
    mp4 = tmp_path / "GX010123.MP4"
    mp4.write_bytes(_build_synthetic_gopro_mp4(b"DEVC\x00\x00\x00\x00" + gpsf + gpsu))

    expected = datetime(2026, 12, 3, 14, 22, 10, 500000, tzinfo=timezone.utc).timestamp()
    assert _from_gopro_gpsu(mp4) == expected
    assert captured_at_for(mp4) == expected


def test_gopro_gpsu_ignored_when_gps_fix_is_zero(tmp_path: Path):
    gpsf = b"GPSFL" + bytes([4, 0, 1]) + struct.pack(">I", 0)  # no satellite fix
    gpsu = b"GPSUU" + bytes([16, 0, 1]) + b"261201080000.000"  # stale cached timestamp
    mp4 = tmp_path / "GX010124.MP4"
    mp4.write_bytes(_build_synthetic_gopro_mp4(b"DEVC\x00\x00\x00\x00" + gpsf + gpsu))

    assert _from_gopro_gpsu(mp4) is None


def test_parse_iso_ts_apple_offset_and_gopro_local_z():
    apple_ts = _parse_iso_ts("2026-12-03T15:22:10+0100", treat_z_as_local=False)
    utc_ts = _parse_iso_ts("2026-12-03T14:22:10Z", treat_z_as_local=False)
    assert apple_ts is not None and utc_ts is not None
    assert apple_ts == utc_ts

    local_ts = _parse_iso_ts("2026-12-03T14:22:10.000000Z", treat_z_as_local=True)
    assert local_ts == datetime(2026, 12, 3, 14, 22, 10).timestamp()


def test_compact_camera_filenames():
    pxl = _from_filename(Path("PXL_20261203_142210.mp4"))
    dji = _from_filename(Path("DJI_20261203142215.MP4"))
    img = _from_filename(Path("IMG_20261203_142220.jpg"))
    assert pxl == datetime(2026, 12, 3, 14, 22, 10).timestamp()
    assert dji == datetime(2026, 12, 3, 14, 22, 15).timestamp()
    assert img == datetime(2026, 12, 3, 14, 22, 20).timestamp()
    assert pxl < dji < img
