"""Title card and lower-third generation.

ffmpeg's drawtext filter requires a libfreetype-enabled build, which homebrew's
default `ffmpeg` formula does NOT include. Instead we render titles to RGBA
PNGs via PIL and ask ffmpeg to overlay them — guaranteed portable.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from aftermovie.config import fonts_dir

# Per-theme typography. font_kind selects which file in assets/fonts to prefer.
_THEME_TYPO = {
    "cinematic": {"font_kind": "display", "size_frac": 0.07, "color": (255, 255, 255, 255),
                  "shadow": (0, 0, 0, 160), "tracking": 0.04, "align": "center"},
    "punchy":    {"font_kind": "display", "size_frac": 0.11, "color": (255, 255, 255, 255),
                  "shadow": (0, 0, 0, 200), "tracking": 0.06, "align": "center", "upper": True},
    "chill":     {"font_kind": "sans",    "size_frac": 0.06, "color": (255, 255, 255, 220),
                  "shadow": None, "tracking": 0.02, "align": "center"},
    "nostalgic": {"font_kind": "display", "size_frac": 0.08, "color": (245, 230, 197, 255),
                  "shadow": (60, 30, 0, 180), "tracking": 0.05, "align": "center"},
}

_SYS_FALLBACKS = [
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Avenir.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
]


def _resolve_font_path(kind: str) -> str | None:
    d = fonts_dir()
    if d.is_dir():
        for pattern in (f"*{kind}*.ttf", f"*{kind}*.otf", "*.ttf", "*.otf"):
            for f in sorted(d.glob(pattern)):
                return str(f)
    for p in _SYS_FALLBACKS:
        if Path(p).is_file():
            return p
    return None


def _clean_folder_title(name: str) -> str:
    """Turn a folder name like `2026-07-12_Iceland_Trip` into `Iceland Trip`."""
    s = re.sub(r"^\d{4}[-_]\d{2}[-_]\d{2}(?:[-_ ]*to[-_ ]*\d{4}[-_]\d{2}[-_]\d{2})?[-_ ]*", "", name)
    s = re.sub(r"[_-]+", " ", s).strip()
    if not s:
        s = re.sub(r"[_-]+", " ", name).strip()
    return s.title() if s.islower() else s


def format_date_range_subtitle(timestamps: list[float]) -> str:
    """Format a compact uppercase date span from POSIX capture timestamps."""
    valid = sorted(ts for ts in timestamps if isinstance(ts, (int, float)) and ts > 946_684_800)
    if not valid:
        return ""
    d0 = datetime.fromtimestamp(valid[0])
    d1 = datetime.fromtimestamp(valid[-1])
    if (d0.year, d0.month, d0.day) == (d1.year, d1.month, d1.day):
        return d0.strftime("%b %d, %Y").upper().replace(" 0", " ")
    if (d0.year, d0.month) == (d1.year, d1.month):
        return f"{d0.strftime('%b').upper()} {d0.day}–{d1.day}, {d0.year}"
    if d0.year == d1.year:
        return f"{d0.strftime('%b').upper()} {d0.day} – {d1.strftime('%b').upper()} {d1.day}, {d0.year}"
    return (
        f"{d0.strftime('%b').upper()} {d0.day}, {d0.year} – "
        f"{d1.strftime('%b').upper()} {d1.day}, {d1.year}"
    )


def auto_trip_titles(
    catalog: dict[str, Any],
    clips_root: Path | None = None,
    *,
    title_text: str | None = None,
) -> list[dict[str, Any]]:
    """Generate an automatic intro title card from folder name + EXIF capture dates."""
    raw_name = (title_text or "").strip()
    if not raw_name and clips_root is not None:
        raw_name = _clean_folder_title(clips_root.name)
    if not raw_name:
        raw_name = "Aftermovie"
    timestamps = [
        float(c["captured_at"])
        for c in (catalog.get("clips") or [])
        if isinstance(c.get("captured_at"), (int, float))
    ]
    subtitle = format_date_range_subtitle(timestamps)
    card: dict[str, Any] = {
        "kind": "intro",
        "text": raw_name,
        "duration_s": 2.4,
    }
    if subtitle:
        card["subtitle"] = subtitle
    return [card]


def auto_chapter_titles(
    entries: list[dict[str, Any]],
    *,
    min_spacing_s: float = 6.0,
) -> list[dict[str, Any]]:
    """Detect multi-day transitions across `entries` and generate lower-third chapter cards.

    For multi-day trips (2+ distinct capture dates in EXIF `captured_at`), emits
    subtle `lower_third` cards (`DAY 1`, `DAY 2`, … with date subtitle `JUL 12`)
    at the first cut of each new day and stamps `chapter_start=True` on subsequent
    day-boundary entries so transitions can insert a brief `fadeblack` breath.
    Returns `[]` for single-day or undated folders.
    """
    from datetime import date, datetime

    valid_days: set[date] = set()
    for e in entries:
        ts = e.get("captured_at")
        if isinstance(ts, (int, float)) and float(ts) > 946684800:
            valid_days.add(datetime.fromtimestamp(float(ts)).date())
    if len(valid_days) < 2:
        return []

    day_order = sorted(valid_days)
    day_index = {d: idx + 1 for idx, d in enumerate(day_order)}

    cards: list[dict[str, Any]] = []
    seen: set[date] = set()
    last_card_t = -999.0

    # Index 0 may be a hoisted trailer hook from a later day; start chapter
    # tracking at index 1 if index 0's date is newer than index 1's date.
    start_idx = 0
    if len(entries) >= 2:
        ts0 = entries[0].get("captured_at")
        ts1 = entries[1].get("captured_at")
        if (isinstance(ts0, (int, float)) and isinstance(ts1, (int, float))
                and float(ts0) > float(ts1)):
            start_idx = 1

    for idx in range(start_idx, len(entries)):
        e = entries[idx]
        ts = e.get("captured_at")
        if not isinstance(ts, (int, float)) or float(ts) <= 946684800:
            continue
        dt = datetime.fromtimestamp(float(ts))
        d = dt.date()
        if d in seen:
            continue
        beat_t = float(e.get("beat_time_s", 0.0))
        if beat_t - last_card_t < min_spacing_s:
            continue
        seen.add(d)
        day_num = day_index[d]
        sub = dt.strftime("%b %d").upper().replace(" 0", " ")
        if cards and idx > 0:
            e["chapter_start"] = True
        cards.append({
            "kind": "chapter",
            "text": f"DAY {day_num}",
            "subtitle": sub,
            "at_s": round(beat_t, 3),
            "duration_s": 2.2,
            "layout": "lower_third",
        })
        last_card_t = beat_t
    return cards


def render_title_png(text: str, theme: str, frame_w: int, frame_h: int,
                     out_path: Path, *, subtitle: str = "",
                     layout: str = "center") -> Path:
    """Render a transparent RGBA PNG with title (+ optional subtitle) & legible scrim."""
    typo = _THEME_TYPO.get(theme, _THEME_TYPO["cinematic"])
    display_text = text.upper() if typo.get("upper") else text

    scale_mult = 0.65 if layout == "lower_third" else 1.0
    font_size = max(20, int(frame_h * typo["size_frac"] * scale_mult))
    font_path = _resolve_font_path(typo["font_kind"])
    try:
        font = ImageFont.truetype(font_path, font_size) if font_path else ImageFont.load_default()
    except (OSError, ValueError):
        font = ImageFont.load_default()

    sub_text = subtitle.strip().upper() if subtitle else ""
    sub_size = max(14, int(font_size * 0.34))
    sub_font_path = _resolve_font_path("sans")
    try:
        sub_font = (
            ImageFont.truetype(sub_font_path, sub_size)
            if sub_font_path else ImageFont.load_default()
        )
    except (OSError, ValueError):
        sub_font = ImageFont.load_default()

    img = Image.new("RGBA", (frame_w, frame_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Measure text bbox.
    try:
        left, top, right, bottom = draw.textbbox((0, 0), display_text, font=font)
        tw, th = right - left, bottom - top
        offset_x, offset_y = -left, -top
    except AttributeError:
        tw, th = draw.textsize(display_text, font=font)
        offset_x = offset_y = 0

    sub_w = sub_h = sub_ox = sub_oy = 0
    if sub_text:
        try:
            sl, st, sr, sb = draw.textbbox((0, 0), sub_text, font=sub_font)
            sub_w, sub_h = sr - sl, sb - st
            sub_ox, sub_oy = -sl, -st
        except AttributeError:
            sub_w, sub_h = draw.textsize(sub_text, font=sub_font)

    gap = max(10, int(font_size * 0.28)) if sub_text else 0
    total_h = th + gap + sub_h

    if layout == "lower_third":
        margin_x = max(28, int(frame_w * 0.05))
        margin_y = max(28, int(frame_h * 0.08))
        bx = margin_x
        by = frame_h - margin_y - total_h
        # Soft dark pill scrim for readability over bright footage.
        pad = max(14, font_size // 3)
        draw.rounded_rectangle(
            [bx - pad, by - pad // 2, bx + max(tw, sub_w) + pad, by + total_h + pad // 2],
            radius=max(8, pad // 2),
            fill=(0, 0, 0, 125),
        )
        x = bx + offset_x
        y = by + offset_y
    else:
        # Subtle centered cinema band scrim when a subtitle is present.
        if sub_text:
            band_pad = max(24, int(font_size * 0.55))
            cy0 = max(0, (frame_h - total_h) // 2 - band_pad)
            cy1 = min(frame_h, (frame_h + total_h) // 2 + band_pad)
            draw.rectangle([0, cy0, frame_w, cy1], fill=(0, 0, 0, 80))
        x = (frame_w - tw) // 2 + offset_x
        y = (frame_h - total_h) // 2 + offset_y

    shadow = typo.get("shadow")
    if shadow:
        draw.text((x + 3, y + 3), display_text, font=font, fill=shadow)
    draw.text((x, y), display_text, font=font, fill=typo["color"])

    if sub_text:
        sx = (
            (frame_w - sub_w) // 2 + sub_ox
            if layout != "lower_third"
            else (x - offset_x) + sub_ox
        )
        sy = (y - offset_y) + th + gap + sub_oy
        if shadow:
            draw.text((sx + 2, sy + 2), sub_text, font=sub_font, fill=shadow)
        draw.text((sx, sy), sub_text, font=sub_font, fill=(235, 240, 248, 225))

    img.save(out_path)
    return out_path


def build_overlay_chain(input_label: str, title_inputs: list[tuple[int, dict]],
                        out_label: str = "v_titled") -> str:
    """
    Build the filter_complex segment that overlays each title PNG on top of
    `input_label` with smooth alpha fade-in/fade-out and a gentle drift-up
    entrance, producing `out_label`.

    title_inputs is a list of (ffmpeg_input_index, title_dict). Each title
    dict contains kind, text, start_s, duration_s.
    """
    if not title_inputs:
        return ""
    parts = []
    cur = input_label
    for n, (idx, t) in enumerate(title_inputs):
        start = float(t["start_s"])
        dur = max(0.4, float(t["duration_s"]))
        end = start + dur
        fade_in = min(0.35, dur * 0.25)
        fade_out = min(0.45, dur * 0.30)
        fade_out_st = max(start + fade_in, end - fade_out)
        t_label = f"t_anim_{n}"
        next_label = f"v_t{n}" if n < len(title_inputs) - 1 else out_label
        enable = f"between(t,{start:.3f},{end:.3f})"
        # Smooth alpha fade-in/out so titles breathe on/off instead of snapping.
        parts.append(
            f"[{idx}:v]format=rgba,"
            f"fade=t=in:st={start:.3f}:d={fade_in:.3f}:alpha=1,"
            f"fade=t=out:st={fade_out_st:.3f}:d={fade_out:.3f}:alpha=1[{t_label}]"
        )
        # Subtle 10px quadratic ease-out drift-up during the entrance fade.
        y_expr = f"10*pow(max(0,1-(t-{start:.3f})/{fade_in:.3f}),2)"
        parts.append(
            f"[{cur}][{t_label}]overlay=enable='{enable}':x=0:y='{y_expr}':shortest=1[{next_label}]"
        )
        cur = next_label
    return ";".join(parts)


def resolve_title_times(titles: list[dict[str, Any]],
                        total_duration_s: float) -> list[dict[str, Any]]:
    """Fill in `start_s` on each title based on its `kind`."""
    out: list[dict[str, Any]] = []
    for t in titles:
        kind = t.get("kind", "intro")
        duration = float(t.get("duration_s", 2.0))
        if kind == "intro":
            start = 0.0
        elif kind == "outro":
            start = max(0.0, total_duration_s - duration)
        else:
            start = float(t.get("at_s", 0.0) or 0.0)
        out.append({
            "kind": kind,
            "text": t.get("text", ""),
            "subtitle": t.get("subtitle", ""),
            "layout": t.get("layout", "center"),
            "start_s": start,
            "duration_s": duration,
        })
    return out
