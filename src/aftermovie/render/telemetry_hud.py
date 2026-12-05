"""GoPro / DJI telemetry HUD overlay renderer (PIL RGBA PNG, zero libfreetype dep).

Renders a sleek, minimal translucent bottom-left telemetry pill on high-action
Entries (speed in km/h or mph + peak G-force when accel exceeds 13 m/s²).
Returns `None` for calm clips so the HUD appears only when there is genuine
action worth highlighting.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from aftermovie.render.titles import _resolve_font_path

_MIN_SPEED_MPS = 2.5     # ~9 km/h (skip walking / stationary GPS noise)
_MIN_ACCL_MPS2 = 13.0    # ~1.33 G (skip gravity baseline 9.8 m/s²)
_G_STANDARD = 9.80665


def format_telemetry_label(entry: dict[str, Any], *, unit: str = "kmh") -> str | None:
    """Build the compact HUD readout string for `entry`, or None if below action thresholds."""
    speed_mps = float(entry.get("peak_speed_mps") or 0.0)
    accl_mps2 = float(entry.get("peak_accl_mps2") or 0.0)

    parts: list[str] = []
    if speed_mps >= _MIN_SPEED_MPS:
        if unit == "mph":
            val = speed_mps * 2.236936
            parts.append(f"{val:.0f} MPH")
        else:
            val = speed_mps * 3.6
            parts.append(f"{val:.0f} KM/H")
    if accl_mps2 >= _MIN_ACCL_MPS2:
        g_val = accl_mps2 / _G_STANDARD
        parts.append(f"{g_val:.1f} G")

    if not parts:
        return None
    return "  ·  ".join(parts)


def render_telemetry_hud_png(
    entry: dict[str, Any],
    frame_w: int,
    frame_h: int,
    out_path: Path,
    *,
    unit: str = "kmh",
) -> Path | None:
    """Render a transparent full-frame RGBA PNG carrying the bottom-left telemetry pill."""
    label = format_telemetry_label(entry, unit=unit)
    if not label:
        return None

    font_size = max(14, int(min(frame_w, frame_h) * 0.028))
    font_path = _resolve_font_path("sans")
    try:
        font = ImageFont.truetype(font_path, font_size) if font_path else ImageFont.load_default()
    except (OSError, ValueError):
        font = ImageFont.load_default()

    img = Image.new("RGBA", (frame_w, frame_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    try:
        left, top, right, bottom = draw.textbbox((0, 0), label, font=font)
        tw, th = right - left, bottom - top
        ox, oy = -left, -top
    except AttributeError:
        tw, th = draw.textsize(label, font=font)
        ox = oy = 0

    pad_x = max(12, int(font_size * 0.7))
    pad_y = max(7, int(font_size * 0.42))
    margin_x = max(20, int(frame_w * 0.035))
    margin_y = max(20, int(frame_h * 0.055))

    pill_w = tw + pad_x * 2 + max(10, int(font_size * 0.5))
    pill_h = th + pad_y * 2
    x0 = margin_x
    y0 = max(margin_y, frame_h - margin_y - pill_h)
    x1 = min(frame_w - margin_x, x0 + pill_w)
    y1 = y0 + pill_h
    radius = max(6, pill_h // 2)

    draw.rounded_rectangle(
        [x0, y0, x1, y1],
        radius=radius,
        fill=(12, 14, 18, 178),
        outline=(255, 255, 255, 70),
        width=max(1, font_size // 18),
    )

    # Small cyan action indicator dot inside the left edge of the pill.
    dot_r = max(3, font_size // 5)
    dot_cx = x0 + pad_x
    dot_cy = (y0 + y1) // 2
    draw.ellipse(
        [dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r],
        fill=(78, 242, 201, 240),
    )

    tx = dot_cx + dot_r + max(8, font_size // 3) + ox
    ty = y0 + (pill_h - th) // 2 + oy
    draw.text((tx, ty), label, font=font, fill=(248, 250, 252, 245))

    img.save(out_path)
    return out_path
