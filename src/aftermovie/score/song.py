"""Music analysis via librosa: tempo, beats, downbeats, intro boundary, sections."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


# Section taxonomy (Phase 4 / Phase C5):
# - intro:  the song's quiet opener (energy below song-median for the first N s)
# - verse:  the default "everything in between" (medium energy)
# - build:  a rising-energy run that leads into a drop (gradient > 0 for 4-8s)
# - drop:   a local energy peak (>1.4x median, preceded by a >50% rise in 4s)
# - outro:  the song's tail where energy drops below the median for >=4s
SECTION_KINDS = ("intro", "verse", "build", "drop", "outro")

# Detection knobs. Tuned for typical aftermovie songs (90-130 BPM, 60-300s).
# They are deliberately conservative: the *only* job here is to split the
# song into a handful of musically meaningful spans for the pacing-aware
# allocator. A track with no obvious drop should fall back to intro/verse/outro.
_INTRO_MAX_S = 12.0          # only the first 12s may be labelled intro
_OUTRO_MIN_TAIL_S = 4.0      # outro requires >=4s of below-median energy
_OUTRO_MAX_S = 12.0          # only the last 12s may be labelled outro
_DROP_MIN_RATIO = 1.4        # local-window energy >= 1.4x song median
_DROP_RISE_FRACTION = 0.5    # >50% rise across the prior 4s
_DROP_RISE_WINDOW_S = 4.0
_DROP_WINDOW_S = 1.0         # smoothing window for "local energy"
_BUILD_MIN_S = 4.0
_BUILD_MAX_S = 8.0


@dataclass(frozen=True)
class Section:
    """A musically meaningful span of the Song.

    `kind` is one of `SECTION_KINDS`. `intensity` in [0, 1] is a rough peak
    energy within the span (relative to the song's max), used by the scorer
    to size cut-density bumps inside builds and drops.
    """
    kind: str
    start_s: float
    end_s: float
    intensity: float

    def __post_init__(self) -> None:
        if self.kind not in SECTION_KINDS:
            raise ValueError(
                f"Section.kind={self.kind!r} not in {SECTION_KINDS!r}"
            )
        if self.end_s <= self.start_s:
            raise ValueError(
                f"Section.end_s ({self.end_s}) must exceed start_s ({self.start_s})"
            )
        if not (0.0 <= self.intensity <= 1.0):
            raise ValueError(
                f"Section.intensity ({self.intensity}) must be in [0, 1]"
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_sections(
    duration_s: float,
    tempo_bpm: float,
    beats: list[float],
    energy_per_s: list[float],
) -> list[Section]:
    """Split a song into a deterministic list of Sections.

    Inputs are the same numbers `analyze_song` already computes — this
    Module has no dependency on librosa so it can be unit-tested with a
    synthetic energy curve in `tests/test_song_sections.py`. The
    `tempo_bpm` / `beats` arguments are accepted for forward-compat with
    smarter detectors; the current heuristics only consume `duration_s`
    and `energy_per_s`.

    Returns a contiguous, non-overlapping list of `Section` values
    covering `[0, duration_s)`. Always returns at least one Section
    (everything is `verse` when the energy curve is degenerate).
    """
    sec_count = int(duration_s) if duration_s > 0 else len(energy_per_s)
    if sec_count <= 0 or not energy_per_s:
        return [Section(kind="verse", start_s=0.0,
                        end_s=max(float(duration_s), 1.0), intensity=0.0)]

    # Clamp the energy curve to `sec_count` so off-by-one curves (the song
    # ends mid-second) don't blow up our indexing below.
    energy = [float(e) for e in energy_per_s[:sec_count]]
    if len(energy) < sec_count:
        energy = energy + [energy[-1]] * (sec_count - len(energy))

    # Median is robust to a single late spike; mean would bias intro/outro
    # detection when the chorus dominates the curve.
    sorted_e = sorted(energy)
    median = sorted_e[len(sorted_e) // 2]
    emax = max(energy) if energy else 1.0
    if emax <= 0:
        return [Section(kind="verse", start_s=0.0,
                        end_s=float(duration_s) or 1.0, intensity=0.0)]

    # --- intro: first run of below-median energy at the head of the song ---
    intro_end = 0
    intro_cap = min(_INTRO_MAX_S, sec_count)
    for i in range(int(intro_cap)):
        if energy[i] < median:
            intro_end = i + 1
        else:
            break

    # --- outro: last run of below-median energy at the tail, length >=4s ---
    outro_start = sec_count
    tail_run = 0
    outro_cap = max(0, sec_count - int(_OUTRO_MAX_S))
    for i in range(sec_count - 1, outro_cap - 1, -1):
        if energy[i] < median:
            tail_run += 1
            outro_start = i
        else:
            break
    if tail_run < _OUTRO_MIN_TAIL_S:
        outro_start = sec_count
        tail_run = 0

    # --- drops: local energy peaks preceded by a rising edge ---
    # A "drop second" is one whose 1s-window energy is >=1.4x the median
    # AND whose energy rose by >50% across the prior 4s. We walk left-to-right,
    # collapse adjacent drop seconds into a single drop span, and skip any
    # second that already belongs to the intro or outro.
    drop_seconds: list[int] = []
    for i in range(intro_end, outro_start):
        if energy[i] < median * _DROP_MIN_RATIO:
            continue
        rise_start = max(0, i - int(_DROP_RISE_WINDOW_S))
        prior = energy[rise_start:i] or [energy[i]]
        prior_mean = sum(prior) / len(prior)
        if prior_mean <= 0:
            continue
        rise = (energy[i] - prior_mean) / max(prior_mean, 1e-6)
        if rise < _DROP_RISE_FRACTION:
            continue
        drop_seconds.append(i)

    # Merge adjacent drop seconds into spans. A gap of 1-2s within a drop
    # is normal (the chorus has a brief breath); a gap >=3s closes the span.
    drop_spans: list[tuple[int, int]] = []  # [start_s, end_s) in seconds
    for s in drop_seconds:
        if drop_spans and s - drop_spans[-1][1] <= 2:
            drop_spans[-1] = (drop_spans[-1][0], s + 1)
        else:
            drop_spans.append((s, s + 1))

    # --- builds: rising-energy runs that lead into a drop start ---
    # For each drop's start `s0`, walk backwards until either the gradient
    # goes negative or we've consumed `_BUILD_MAX_S` seconds. The span
    # must be at least `_BUILD_MIN_S` to count.
    build_spans: list[tuple[int, int]] = []
    for s0, _s1 in drop_spans:
        b_end = s0
        b_start = s0
        for j in range(s0 - 1, max(intro_end - 1, s0 - int(_BUILD_MAX_S) - 1), -1):
            if j < intro_end:
                break
            if j + 1 >= sec_count:
                continue
            if energy[j + 1] - energy[j] <= 0:
                # gradient went non-positive; stop extending the build
                break
            b_start = j
        if b_end - b_start >= int(_BUILD_MIN_S):
            build_spans.append((b_start, b_end))

    # --- compose the timeline as a contiguous list of Sections ---
    # Walk seconds, label each, then collapse runs of identical labels into
    # spans. Precedence: outro > drop > build > intro > verse.
    drop_set: set[int] = set()
    for s0, s1 in drop_spans:
        drop_set.update(range(s0, s1))
    build_set: set[int] = set()
    for s0, s1 in build_spans:
        build_set.update(range(s0, s1))

    labels: list[str] = []
    for i in range(sec_count):
        if i >= outro_start:
            labels.append("outro")
        elif i in drop_set:
            labels.append("drop")
        elif i in build_set:
            labels.append("build")
        elif i < intro_end:
            labels.append("intro")
        else:
            labels.append("verse")

    sections: list[Section] = []
    run_start = 0
    for i in range(1, sec_count):
        if labels[i] != labels[i - 1]:
            kind = labels[i - 1]
            peak = max(energy[run_start:i]) if i > run_start else 0.0
            sections.append(Section(
                kind=kind,
                start_s=float(run_start),
                end_s=float(i),
                intensity=float(peak / emax) if emax > 0 else 0.0,
            ))
            run_start = i
    # Trailing run runs through the song's true end (not int truncation).
    kind = labels[-1]
    tail_peak = max(energy[run_start:]) if sec_count > run_start else 0.0
    sections.append(Section(
        kind=kind,
        start_s=float(run_start),
        end_s=float(duration_s) if duration_s > run_start else float(sec_count),
        intensity=float(tail_peak / emax) if emax > 0 else 0.0,
    ))
    return sections


def choose_drop_start(song: dict[str, Any], target_len: float | None = None) -> float:
    """Pick the best high-energy drop / build lead-in start time in `song`.

    Used when `--start-at-drop` is enabled (great for short 30-45s Reels or
    songs with slow intros):
      1. Prefer a `build` leading directly into a `drop` (starting up to 4s
         before the drop so the opener rides the build into the impact).
      2. Fall back to the strongest `drop` section's start.
      3. If no `drop` section was detected, pick the start of the highest-
         energy sliding window in `energy_per_s`.
    Always snaps to the nearest beat within ±1.5s and clamps so at least
    `target_len` (when shorter than the song) remains available.
    """
    duration_s = float(song.get("duration_s") or 0.0)
    intro_end = float(song.get("intro_end_s") or 0.0)
    if duration_s <= 0:
        return intro_end

    wanted = float(target_len) if (target_len and target_len > 0) else duration_s
    # Latest start time that still leaves room for the edit (or at least 60% of it).
    max_start = max(0.0, duration_s - min(wanted, duration_s))
    if max_start <= intro_end + 1.0:
        return intro_end

    sections = song.get("sections") or []
    candidate: float | None = None
    best_score = -1.0

    for idx, sec in enumerate(sections):
        if not isinstance(sec, dict) or sec.get("kind") != "drop":
            continue
        drop_start = float(sec.get("start_s", 0.0))
        intensity = float(sec.get("intensity", 0.5))
        # Prefer leading in up to 4s from an immediately preceding `build`.
        start = drop_start
        if idx > 0 and isinstance(sections[idx - 1], dict) and sections[idx - 1].get("kind") == "build":
            build_start = float(sections[idx - 1].get("start_s", drop_start))
            start = max(build_start, drop_start - 4.0)
        if start <= max_start + 1.0 and intensity > best_score:
            best_score = intensity
            candidate = min(start, max_start)

    if candidate is None:
        energy = [float(e) for e in (song.get("energy_per_s") or [])]
        if energy:
            win = max(5, min(int(wanted), max(10, len(energy) // 2)))
            limit = min(len(energy) - win, int(max_start))
            if limit > int(intro_end):
                best_sum = -1.0
                best_i = int(intro_end)
                cur = sum(energy[best_i : best_i + win])
                best_sum = cur
                for i in range(best_i + 1, limit + 1):
                    cur += energy[i + win - 1] - energy[i - 1]
                    if cur > best_sum:
                        best_sum = cur
                        best_i = i
                candidate = float(best_i)

    if candidate is None or candidate <= intro_end:
        return intro_end

    # Snap cleanly onto the nearest beat within ±1.5s so cuts stay locked.
    beats = [float(b) for b in (song.get("beats") or []) if 0.0 <= float(b) <= max_start + 0.5]
    if beats:
        nearest = min(beats, key=lambda b: abs(b - candidate))
        if abs(nearest - candidate) <= 1.5:
            candidate = nearest

    return round(max(intro_end, min(candidate, max_start)), 3)


def detect_leading_silence_s(
    rms: list[float] | Any,
    rms_times: list[float] | Any,
    duration_s: float,
    *,
    peak_ratio: float = 0.015,
    breath_guard_s: float = 0.05,
) -> float:
    """Detect dead leading silence at the head of a song from its RMS envelope.

    Returns seconds to trim before the first audible sound (minus a small
    `breath_guard_s` so the first transient is never clipped), capped at 25% of
    song duration / 10s so ambient tracks aren't skipped wholesale.
    """
    if len(rms) == 0 or len(rms_times) == 0 or duration_s <= 0:
        return 0.0
    peak = float(max(rms))
    if peak <= 0.0:
        return 0.0
    threshold = peak * peak_ratio
    first_t = 0.0
    for val, t in zip(rms, rms_times):
        if float(val) > threshold:
            first_t = float(t)
            break
    else:
        return 0.0
    trimmed = max(0.0, first_t - breath_guard_s)
    cap = min(10.0, duration_s * 0.25)
    return round(min(trimmed, cap), 3)


def choose_song_start(
    song: dict[str, Any],
    *,
    start_at_drop: bool = False,
    target_len: float | None = None,
    trim_silence: bool = True,
) -> float:
    """Pick the playback start offset in `song`, combining drop-hook & silence trim."""
    if start_at_drop:
        return choose_drop_start(song, target_len)
    intro_end = float(song.get("intro_end_s") or 0.0)
    if not trim_silence:
        return intro_end
    leading = float(song.get("leading_silence_s") or 0.0)
    return max(intro_end, leading)


def snap_length_to_phrase(
    song: dict[str, Any],
    target_len: float,
    *,
    song_start_s: float = 0.0,
    max_delta_s: float = 2.0,
) -> float:
    """Snap an explicit mid-song `target_len` to the nearest musical downbeat.

    Prevents `--max-length 30` from cutting abruptly mid-bar: searches for a
    downbeat (4-beat phrase boundary) within `±max_delta_s` of `song_start_s + target_len`
    and adjusts the target length so the final cut & fade-out land right on the beat.
    Returns `target_len` unchanged if already near the natural song end or no
    downbeat sits within the window.
    """
    duration_s = float(song.get("duration_s") or 0.0)
    if target_len <= 4.0 or duration_s <= 0.0:
        return target_len
    raw_end = song_start_s + target_len
    # Don't snap if the edit already runs to the natural end of the song.
    if raw_end >= duration_s - 1.5:
        return target_len

    anchors = [float(d) for d in (song.get("downbeats") or []) if song_start_s + 4.0 <= float(d) <= duration_s]
    if not anchors:
        anchors = [float(b) for b in (song.get("beats") or []) if song_start_s + 4.0 <= float(b) <= duration_s]
    if not anchors:
        return target_len

    nearest = min(anchors, key=lambda t: abs(t - raw_end))
    if abs(nearest - raw_end) > max_delta_s:
        return target_len
    snapped_len = round(nearest - song_start_s, 3)
    return snapped_len if snapped_len >= 4.0 else target_len


_SONG_CACHE_VERSION = 2


def _song_cache_path(song_path: Path) -> Path | None:
    """Return cache path for `analyze_song(song_path)`, or None if unstatable."""
    import hashlib
    from aftermovie import config

    try:
        resolved = Path(song_path).expanduser().resolve()
        st = resolved.stat()
    except OSError:
        return None
    seed = f"v{_SONG_CACHE_VERSION}|{resolved}|{st.st_mtime_ns}|{st.st_size}"
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()
    return config.data_dir() / "song-cache" / f"{digest}.json"


def analyze_song(song_path: Path, *, use_cache: bool = True) -> dict[str, Any]:
    """
    Use librosa to get tempo, beat times, and estimated downbeats.
    Returns: {duration_s, tempo_bpm, beats, downbeats, intro_end_s,
              energy_per_s, onset_peaks, sections}

    Results are cached on disk under `~/.skills-data/aftermovie/song-cache/`
    keyed by `(abs_path, mtime_ns, size)` so repeat scores & renders skip
    librosa reload + beat tracking.
    """
    import json
    import os
    import tempfile

    cache_file = _song_cache_path(song_path) if use_cache else None
    if cache_file is not None and cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text())
            if isinstance(cached, dict) and "beats" in cached and "sections" in cached:
                return cached
        except (OSError, ValueError):
            pass

    import numpy as np
    import librosa

    y, sr = librosa.load(str(song_path), sr=22050, mono=True)
    duration = len(y) / sr

    tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr, units="time")
    beats = beat_frames.tolist() if hasattr(beat_frames, "tolist") else list(beat_frames)
    tempo_val = float(tempo) if not hasattr(tempo, "__len__") else float(tempo[0])

    downbeats = beats[::4] if len(beats) >= 4 else beats

    onset_env = librosa.onset.onset_strength(y=y, sr=sr)
    onset_times = librosa.times_like(onset_env, sr=sr)
    if len(onset_env) > 0:
        threshold = float(np.percentile(onset_env, 70))
        above = np.where(onset_env > threshold)[0]
        intro_end = float(onset_times[above[0]]) if len(above) else 0.0
    else:
        intro_end = 0.0

    # Strong onset peaks — used by the soft-transition heuristic to force a
    # hard cut on snare/kick hits so the visual cut lands with the song.
    onset_peaks: list[float] = []
    if len(onset_env) > 0:
        peak_frames = librosa.onset.onset_detect(
            onset_envelope=onset_env, sr=sr, units="frames",
        )
        if len(peak_frames):
            # 98th percentile is much stricter than 92 — keeps only the
            # genuine snare/kick hits, not every beat with a transient.
            strong_thr = float(np.percentile(onset_env, 98))
            peak_frames_arr = np.asarray(peak_frames, dtype=int)
            strong_mask = onset_env[peak_frames_arr] > strong_thr
            strong_frames = peak_frames_arr[strong_mask]
            if len(strong_frames):
                peak_times = onset_times[strong_frames]
                onset_peaks = sorted(float(t) for t in peak_times.tolist())

    # Per-second RMS energy — used for pace=auto so cuts pack tighter during
    # loud sections and breathe during quieter ones. Normalised to [0, 1].
    hop = 512
    rms = librosa.feature.rms(y=y, frame_length=2048, hop_length=hop)[0]
    rms_times = librosa.frames_to_time(np.arange(len(rms)), sr=sr, hop_length=hop)
    sec_count = int(np.ceil(duration))
    energy_per_s = np.zeros(sec_count, dtype=float)
    if sec_count > 0 and len(rms) > 0:
        for i in range(sec_count):
            mask = (rms_times >= i) & (rms_times < i + 1)
            if mask.any():
                energy_per_s[i] = float(rms[mask].mean())
        emax = float(energy_per_s.max())
        if emax > 0:
            energy_per_s = energy_per_s / emax

    energy_list = energy_per_s.tolist()
    leading_silence_s = detect_leading_silence_s(rms, rms_times, duration)
    sections = [
        s.to_dict()
        for s in detect_sections(duration, tempo_val, beats, energy_list)
    ]

    result = {
        "duration_s": duration,
        "tempo_bpm": tempo_val,
        "beats": beats,
        "downbeats": downbeats,
        "intro_end_s": intro_end,
        "leading_silence_s": leading_silence_s,
        "energy_per_s": energy_list,
        "onset_peaks": onset_peaks,
        "sections": sections,
    }
    if cache_file is not None:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(cache_file.parent), prefix=".song_", suffix=".tmp",
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(result, fh)
                os.replace(tmp_path, cache_file)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
        except OSError:
            pass
    return result
