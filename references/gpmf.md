# GPMF Telemetry — Quick Reference

GoPro's binary metadata format, parsed in [src/aftermovie/telemetry/gpmf.py](../src/aftermovie/telemetry/gpmf.py). Aftermovie reads four sensor streams from it:

- **`ACCL`** — 3-axis accelerometer (~200 Hz). Used for jump/impact detection (`accl_jump` score component).
- **`GYRO`** — 3-axis gyroscope (~400 Hz). Used for fast-rotation scoring (`gyro_spin` score component) and optional gyro-guided stabilization (`--stabilize`).
- **`GPS5`** — GPS samples (~18 Hz) containing `[lat, lon, alt, speed_2d, speed_3d]` (HERO5–HERO10).
- **`GPS9`** — Newer 9-field GPS packet used on HERO11–HERO13 (`[lat, lon, alt, speed_2d, speed_3d, days, secs, dop, fix]`).

Both `GPS5` and `GPS9` populate per-second speed curves for the `gps_speed` score component.

## Where the data lives

A GoPro MP4 carries a `meta` track (`codec_tag_string=gpmd`, handler `"GoPro MET"`).

Inspect with `ffprobe`:

```bash
ffprobe -i GH010001.MP4 -show_streams 2>&1 | grep -A2 'codec_tag_string=gpmd'
```

Extract raw stream manually:

```bash
ffmpeg -i GH010001.MP4 -map 0:m:handler_name:'GoPro MET' -c copy -f data telemetry.bin
```

`extract_gpmf_track()` in [src/aftermovie/telemetry/gpmf.py](../src/aftermovie/telemetry/gpmf.py) locates the `gpmd` stream index via `ffprobe` and streams it out via `ffmpeg`.

## The binary KLV format

GPMF is a nested Key-Length-Value (KLV) format:

```text
[4-byte FourCC]  [1-byte type]  [1-byte struct size]  [2-byte repeat count]  [payload]
```

Payloads are 32-bit aligned (padded with zero bytes to a 4-byte boundary).

Important keys:

| Key | Meaning |
| --- | --- |
| `DEVC` | Device container (root nested container, type `\x00`) |
| `STRM` | Stream container (nested container, type `\x00`; scopes `SCAL`) |
| `STNM` | Human-readable stream name |
| `SCAL` | Scale divisor(s) — divide raw integers to obtain SI units |
| `SIUN` | SI units (e.g. `m/s²`, `rad/s`) |
| `ACCL` | Accelerometer samples (3 axes) |
| `GYRO` | Gyroscope samples (3 axes) |
| `GPS5` | 5-field GPS samples (`lat, lon, alt, speed_2d, speed_3d`) |
| `GPS9` | 9-field GPS samples (HERO11–HERO13) |
| `CORI` / `IORI` | Camera / image orientation quaternions |
| `GRAV` | Gravity vector |

Type bytes:
- `b` int8, `B` uint8, `s` int16, `S` uint16, `l` int32, `L` uint32
- `f` float32, `d` float64
- `c` ASCII string
- `\x00` nested container (`DEVC`, `STRM`, etc.) — recursively descended by `_parse_gpmf_range`

## `SCAL` scoping

`SCAL` applies only to subsequent sensor entries **within the same `STRM` nesting level**. Our recursive parser resets `SCAL` on each `STRM` boundary and supports single-value, per-axis, integer, and float/double `SCAL` arrays across HERO5–HERO13.

## HiLight tags (`HMMT` atom) — separate from GPMF

HiLight tags live in the MP4 container's `moov/udta/HMMT` atom rather than the GPMF track:

```text
HMMT box:
  uint32 box_size
  4-byte 'HMMT'
  uint32 count
  uint32 timestamp_ms[count]
```

[src/aftermovie/telemetry/hilight.py](../src/aftermovie/telemetry/hilight.py) walks top-level ISO BMFF boxes in streaming mode — seeking directly over multi-GB `mdat` video payloads without loading the file into RAM — and descends into `moov → udta → HMMT` (handling both 32-bit and 64-bit `largesize` boxes).

## When telemetry is unavailable

- **Re-encoded clips lose telemetry.** Clips processed through HandBrake, iMovie, or messaging apps strip the `gpmd` track; the analyzer falls back cleanly to motion energy, audio RMS, sharpness/exposure, and faces.
- **GoPro Quik exports lose HiLight tags.** Clips trimmed inside Quik drop `HMMT`. Use originals from the SD card.
- **MAX/Fusion 360 clips** may use slightly different stream layouts; HERO5–HERO13 standard MP4s are directly supported.

## References

- Official spec: <https://github.com/gopro/gpmf-parser>
- JavaScript reference: <https://github.com/JuanIrache/gopro-telemetry>
- Telemetry Extractor: <https://goprotelemetryextractor.com>
