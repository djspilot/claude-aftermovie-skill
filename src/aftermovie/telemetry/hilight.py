"""GoPro HiLight tag reader (HMMT atom in MP4 udta box)."""
from __future__ import annotations

import struct
from pathlib import Path
from typing import BinaryIO

_CONTAINERS = frozenset({b"moov", b"udta"})
_MAX_FALLBACK_SCAN_BYTES = 8 * 1024 * 1024  # 8 MB cap for non-MP4 synthetic blobs


def _parse_hmmt_payload(payload: bytes) -> list[int]:
    if len(payload) < 4:
        return []
    count = struct.unpack(">I", payload[:4])[0]
    if count > 1000 or len(payload) < 4 + count * 4:
        return []
    return list(struct.unpack(f">{count}I", payload[4 : 4 + count * 4]))


def _walk_mp4_for_hmmt(f: BinaryIO, start: int, end: int) -> list[int] | None:
    """Stream-walk ISO BMFF boxes inside `[start, end)` looking for `HMMT`.

    Skips `mdat` and unrelated top-level boxes via `seek()` so multi-GB 4K
    GoPro recordings never load their video payload into RAM.
    """
    pos = start
    found_valid_box = False
    while pos + 8 <= end:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size32, box_type = struct.unpack(">I4s", hdr)
        hdr_len = 8
        if size32 == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            box_size = struct.unpack(">Q", ext)[0]
            hdr_len = 16
        elif size32 == 0:
            box_size = end - pos
        else:
            box_size = size32

        if box_size < hdr_len or pos + box_size > end:
            break
        found_valid_box = True

        if box_type == b"HMMT":
            payload_len = box_size - hdr_len
            if payload_len <= 64 * 1024:
                return _parse_hmmt_payload(f.read(payload_len))
            return []
        if box_type in _CONTAINERS:
            nested = _walk_mp4_for_hmmt(f, pos + hdr_len, pos + box_size)
            if nested:
                return nested
        pos += box_size

    return [] if found_valid_box else None


def read_hilight_tags(path: Path) -> list[int]:
    """
    Extract HiLight tag timestamps (in milliseconds) from a GoPro MP4.

    HiLight tags live in the moov/udta/HMMT atom, NOT in the GPMF metadata
    stream. Structure:
        HMMT box header (8 bytes: size + 'HMMT')
        uint32_be count
        uint32_be timestamp_ms[count]

    Uses streaming MP4 box traversal (`seek` over `mdat`) so multi-GB files
    consume only a few kilobytes of RAM. Falls back to bounded raw scan only
    for small non-MP4 / synthetic files.
    """
    try:
        file_size = path.stat().st_size
        if file_size < 12:
            return []
        with path.open("rb") as f:
            walked = _walk_mp4_for_hmmt(f, 0, file_size)
            if walked is not None:
                return walked
            if file_size > _MAX_FALLBACK_SCAN_BYTES:
                return []
            f.seek(0)
            data = f.read()
    except OSError:
        return []

    idx = data.find(b"HMMT")
    if idx < 4:
        return []
    try:
        box_size = struct.unpack(">I", data[idx - 4 : idx])[0]
    except struct.error:
        return []
    if box_size < 12 or idx - 4 + box_size > len(data):
        return []
    return _parse_hmmt_payload(data[idx + 4 : idx - 4 + box_size])
