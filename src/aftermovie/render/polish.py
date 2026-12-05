"""Cinematic visual polish helpers: blurred vertical backdrops & theme finishing.

- `portrait_backdrop_filter`: fills landscape frames behind narrow/portrait
  video clips with a darkened Gaussian-blurred backdrop (matching Quik / YouTube
  / Reels style) instead of harsh black pillarboxes.
- `theme_polish_filters`: subtle theme-appropriate finishing touches (vignette
  and organic film grain for `nostalgic` / `cinematic` / `punchy`), skipped in
  `--preview` mode or when `--no-polish` is passed.
"""
from __future__ import annotations

PORTRAIT_BG_MODES = ("blur", "black")


def portrait_backdrop_filter(
    target_w: int,
    target_h: int,
    *,
    mode: str = "blur",
) -> str:
    """Return an ffmpeg filter fragment fitting a narrow/portrait video into `target_w x target_h`.

    `mode="blur"` composes a darkened Gaussian-blurred copy behind the crisp
    centered foreground. `mode="black"` uses classic black pillarbox bars.
    """
    if mode == "black":
        return (
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black"
        )
    return (
        f"split=2[pbg][pfg];"
        f"[pbg]scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
        f"crop={target_w}:{target_h},setsar=1,gblur=sigma=24,eq=brightness=-0.14[pbg_b];"
        f"[pfg]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,setsar=1[pfg_s];"
        f"[pbg_b][pfg_s]overlay=(W-w)/2:(H-h)/2,setsar=1"
    )


def theme_polish_filters(
    theme: str | None,
    *,
    enabled: bool = True,
    is_preview: bool = False,
) -> list[str]:
    """Return subtle finishing polish filters for `theme` (applied after LUT)."""
    if not enabled or is_preview or not theme:
        return []
    name = str(theme).strip().lower()
    if name == "cinematic":
        return ["vignette=PI/6"]
    if name == "nostalgic":
        return ["vignette=PI/5", "noise=alls=4:allf=t+u"]
    if name == "punchy":
        return ["vignette=PI/7"]
    return []


def drop_punch_filter(
    target_w: int,
    target_h: int,
    *,
    strength: float = 0.07,
    duration_s: float = 0.28,
) -> str:
    """Return a fast quadratic ease-out micro zoom-punch ffmpeg filter (`1+strength` → `1.0`).

    Applied on high-energy drop downbeat hits (enabled by default on `punchy`
    theme, skipped on static stills and `--preview` renders). Resets PTS to 0
    first so `t=0` aligns with the exact start of the cut.
    """
    s = max(0.01, min(0.18, float(strength)))
    d = max(0.08, min(0.8, float(duration_s)))
    zoom_expr = f"(1+{s:.3f}*pow(max(0,1-t/{d:.3f}),2))"
    return (
        "setpts=PTS-STARTPTS,"
        f"scale=w='max({target_w},trunc(iw*{zoom_expr}/2)*2)':"
        f"h='max({target_h},trunc(ih*{zoom_expr}/2)*2)':eval=frame,"
        f"crop={target_w}:{target_h}:(iw-{target_w})/2:(ih-{target_h})/2,"
        "setsar=1"
    )
