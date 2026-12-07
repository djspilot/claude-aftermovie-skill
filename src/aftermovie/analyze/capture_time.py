"""Extract an accurate capture-time timestamp for sorting mixed-camera clips chronologically.

Priority order (most accurate first):
  - **GoPro MP4s**: Pure-Python `gpmd` track `GPSU` atomic UTC timestamp (<2 ms, zero
    subprocess) — completely immune to GoPro's infamous "local wall-clock labeled as Z"
    `creation_time` quirk.
  - **Apple iPhone / macOS MOV/MP4s**: `com.apple.quicktime.creationdate` (carries an
    explicit timezone offset like `+0100` or `+0000`).
  - **Other videos**: ffprobe `format.tags.creation_time` (with GoPro local-clock-as-Z
    correction when indoor without GPS lock).
  - **Stills (HEIC/JPG/PNG)**: EXIF `DateTimeOriginal` + `OffsetTimeOriginal` (sub-IFD).
  - **Metadata-stripped exports (WhatsApp / Android / DJI)**: filename timestamp patterns.
  - **Last resort**: filesystem `mtime`.
"""
from __future__ import annotations

import json
import re
import struct
import subprocess
from datetime import datetime, timezone
from pathlib import Path

# `...-2026-04-08-08-43-11.ext` (WhatsApp "export chat" style, full moment).
_NAME_FULL_TS = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})-(\d{2})-(\d{2})-(\d{2})")
# `IMG-20260408-WA0012.jpg` / `VID-20260408-WA0034.mp4` (in-app save style, date + sequence).
_NAME_WA_DAY = re.compile(r"(?:IMG|VID)-(\d{8})-WA(\d+)", re.IGNORECASE)
# `PXL_20260408_084311` / `IMG_20260408_084311` / `VID_20260408_084311` / `DJI_20260408084311`.
_NAME_COMPACT_TS = re.compile(
    r"(?:PXL|IMG|VID|DJI|MVIMG)[_-](\d{4})(\d{2})(\d{2})[_-]?(\d{2})(\d{2})(\d{2})",
    re.IGNORECASE,
)
_GOPRO_NAME_RE = re.compile(r"^(?:G[HXOP]\d{6}|GOPR\d{4})", re.IGNORECASE)


def _from_filename(path: Path) -> float | None:
    name = path.name
    m = _NAME_FULL_TS.search(name)
    if m:
        try:
            return datetime(*map(int, m.groups())).timestamp()
        except ValueError:
            pass
    m = _NAME_COMPACT_TS.search(name)
    if m:
        try:
            return datetime(*map(int, m.groups())).timestamp()
        except ValueError:
            pass
    m = _NAME_WA_DAY.search(name)
    if m:
        try:
            day = datetime.strptime(m.group(1), "%Y%m%d")
            return day.timestamp() + int(m.group(2))
        except ValueError:
            pass
    return None


def _parse_iso_ts(raw: str, *, treat_z_as_local: bool = False) -> float | None:
    s = raw.strip()
    if not s:
        return None
    # Normalize compact offsets like +0100 -> +01:00 (Python 3.10 compat).
    m_off = re.search(r"([+-]\d{2})(\d{2})$", s)
    if m_off:
        s = s[: m_off.start()] + f"{m_off.group(1)}:{m_off.group(2)}"
    if s.endswith("Z"):
        if treat_z_as_local:
            s = s[:-1]
        else:
            s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _read_mp4_boxes(fh, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        size, kind = struct.unpack(">I4s", hdr)
        hdr_len = 8
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            hdr_len = 16
        elif size == 0:
            size = end - pos
        if size < hdr_len:
            break
        box_end = min(pos + size, end)
        yield kind, pos + hdr_len, box_end
        pos = box_end


def _find_gpmd_first_sample(fh, start: int, end: int) -> tuple[int, int] | None:
    """Walk MP4 `moov -> trak -> mdia -> minf -> stbl` and return `(offset, size)` of
    the first `gpmd` metadata sample if present."""
    for kind, body_s, body_e in _read_mp4_boxes(fh, start, end):
        if kind == b"moov":
            for tk, ts, te in _read_mp4_boxes(fh, body_s, body_e):
                if tk != b"trak":
                    continue
                is_gpmd = False
                first_off: int | None = None
                first_sz: int | None = None
                stack = [(ts, te)]
                while stack:
                    cs, ce = stack.pop()
                    for bk, bs, be in _read_mp4_boxes(fh, cs, ce):
                        if bk in (b"mdia", b"minf", b"stbl"):
                            stack.append((bs, be))
                        elif bk == b"stsd" and 16 <= (be - bs) <= 4096:
                            fh.seek(bs)
                            if b"gpmd" in fh.read(be - bs):
                                is_gpmd = True
                        elif bk == b"stsz" and (be - bs) >= 16:
                            fh.seek(bs)
                            raw = fh.read(16)
                            _, uniform, count, first_entry = struct.unpack(">IIII", raw)
                            if uniform > 0:
                                first_sz = uniform
                            elif count > 0:
                                first_sz = first_entry
                        elif bk == b"stco" and (be - bs) >= 12:
                            fh.seek(bs)
                            _, count, off32 = struct.unpack(">III", fh.read(12))
                            if count > 0:
                                first_off = off32
                        elif bk == b"co64" and (be - bs) >= 16:
                            fh.seek(bs)
                            _, count, off64 = struct.unpack(">IIQ", fh.read(16))
                            if count > 0:
                                first_off = off64
                if is_gpmd and first_off is not None and first_sz and 16 <= first_sz <= 4 * 1024 * 1024:
                    return (first_off, first_sz)
    return None


def _from_gopro_gpsu(path: Path) -> float | None:
    """Read atomic UTC `GPSU` timestamp directly from a GoPro MP4's `gpmd` track (<2 ms)."""
    if path.suffix.lower() not in (".mp4", ".mov", ".m4v"):
        return None
    try:
        file_len = path.stat().st_size
        if file_len < 64:
            return None
        with path.open("rb") as fh:
            loc = _find_gpmd_first_sample(fh, 0, file_len)
            if loc is None:
                return None
            off, sz = loc
            if off + sz > file_len:
                return None
            fh.seek(off)
            blob = fh.read(sz)
        # If GPSF (GPS Fix) is present and 0 (no satellite lock), GPSU can be
        # empty or stale from a previous session — fall back to creation_time.
        gpsf_idx = blob.find(b"GPSFL")
        if gpsf_idx >= 0 and gpsf_idx + 12 <= len(blob):
            fix_val = struct.unpack(">I", blob[gpsf_idx + 8 : gpsf_idx + 12])[0]
            if fix_val == 0:
                return None
        # GPMF KLV: b"GPSU" + b'U' (UTC date/time) + struct_size(16) + repeat(1) + b"YYMMDDHHMMSS.sss"
        idx = blob.find(b"GPSUU")
        if idx < 0 or idx + 8 + 12 > len(blob):
            return None
        struct_sz = blob[idx + 5]
        if struct_sz < 12 or idx + 8 + struct_sz > len(blob):
            return None
        raw = blob[idx + 8 : idx + 8 + struct_sz].decode("ascii", errors="ignore").strip("\x00 ")
        m = re.match(r"^(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:\.(\d+))?", raw)
        if not m:
            return None
        yy, mo, dd, hh, mm, ss, frac = m.groups()
        year = 2000 + int(yy)
        if not (2015 <= year <= 2045):
            return None
        micro = int((frac or "0")[:6].ljust(6, "0"))
        dt = datetime(year, int(mo), int(dd), int(hh), int(mm), int(ss), micro, tzinfo=timezone.utc)
        return dt.timestamp()
    except (OSError, ValueError, struct.error):
        return None


def _from_ffprobe(path: Path) -> float | None:
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries",
                "format_tags=creation_time,com.apple.quicktime.creationdate,encoder,handler_name",
                "-of", "json", str(path),
            ],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout
        data = json.loads(out)
        tags = (data.get("format", {}) or {}).get("tags") or {}
        # Prefer Apple's timezone-aware creationdate on iPhone MOV/MP4 clips.
        apple_dt = tags.get("com.apple.quicktime.creationdate")
        if isinstance(apple_dt, str) and apple_dt.strip():
            ts = _parse_iso_ts(apple_dt, treat_z_as_local=False)
            if ts is not None:
                return ts

        ct = tags.get("creation_time")
        if not isinstance(ct, str) or not ct.strip():
            return None

        # GoPro cameras without GPS lock write local wall-clock time labeled with 'Z'.
        meta_blob = f"{tags.get('encoder', '')} {tags.get('handler_name', '')}".lower()
        is_gopro = bool(_GOPRO_NAME_RE.match(path.name)) or ("gopro" in meta_blob)
        return _parse_iso_ts(ct, treat_z_as_local=is_gopro)
    except (FileNotFoundError, OSError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired, json.JSONDecodeError, ValueError, KeyError):
        return None


def _from_pil_exif(path: Path) -> float | None:
    try:
        from PIL import Image
        try:
            import pillow_heif  # noqa: F401 — registers HEIC support
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        with Image.open(path) as img:
            exif = img.getexif() if hasattr(img, "getexif") else None
            if not exif:
                return None
            sub_ifd = exif.get_ifd(0x8769) if hasattr(exif, "get_ifd") else {}
            offset_raw = sub_ifd.get(36881) if isinstance(sub_ifd, dict) else None
            for src_ifd, tag in (
                (sub_ifd, 36867), (sub_ifd, 36868),
                (exif, 36867), (exif, 36868), (exif, 306),
            ):
                if not isinstance(src_ifd, dict) and not hasattr(src_ifd, "get"):
                    continue
                raw = src_ifd.get(tag)
                if not raw or not isinstance(raw, str):
                    continue
                try:
                    dt = datetime.strptime(raw.strip(), "%Y:%m:%d %H:%M:%S")
                    if isinstance(offset_raw, str) and re.fullmatch(r"[+-]\d{2}:\d{2}", offset_raw.strip()):
                        dt = datetime.fromisoformat(
                            dt.strftime("%Y-%m-%dT%H:%M:%S") + offset_raw.strip()
                        )
                    return dt.timestamp()
                except ValueError:
                    continue
    except (OSError, ValueError, ImportError):
        return None
    return None


def captured_at_for(path: Path) -> float | None:
    """Return a Unix timestamp for `path`'s capture moment, or None.

    Videos check GoPro GPMF `GPSU` (atomic UTC) -> Apple `com.apple.quicktime.creationdate`
    -> ffprobe `creation_time` (with GoPro local-as-Z fix) -> EXIF -> filename -> mtime.
    Stills check EXIF `DateTimeOriginal` (+ timezone offset) -> ffprobe -> filename -> mtime.
    """
    ext = path.suffix.lower()
    is_image = ext in (".heic", ".heif", ".jpg", ".jpeg", ".png")
    is_video = ext in (".mp4", ".mov", ".m4v", ".insv", ".lrv")

    if is_image:
        t = _from_pil_exif(path)
        if t is not None:
            return t
        t = _from_ffprobe(path)
        if t is not None:
            return t
    elif is_video:
        t = _from_gopro_gpsu(path)
        if t is not None:
            return t
        t = _from_ffprobe(path)
        if t is not None:
            return t
        t = _from_pil_exif(path)
        if t is not None:
            return t
    else:
        t = _from_pil_exif(path) or _from_gopro_gpsu(path) or _from_ffprobe(path)
        if t is not None:
            return t

    t = _from_filename(path)
    if t is not None:
        return t

    try:
        return path.stat().st_mtime
    except OSError:
        return None
