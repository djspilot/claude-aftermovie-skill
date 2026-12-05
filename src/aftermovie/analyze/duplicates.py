"""Visual duplicate detection via 8x8 dHash + union-find grouping.

Per-clip perceptual hash so the scorer can collapse near-identical shots
(e.g. ten near-identical photos of the same sunset, or two GoPros pointed
at the same trick) BEYOND the existing timestamp-burst suppression. The
two filters compose: burst-dedup catches same-moment-from-same-camera,
duplicate-grouping catches same-look-from-anywhere-in-the-folder.

Hash algorithm: dHash (Zauner 2010). Load → grayscale → resize to 9x8 →
compare each pixel to its right neighbour → 64 bits → 16-char hex. dHash
is cheap, robust to mild crop / exposure shifts, and gives us a useful
Hamming distance metric.

Frame source: for video files we grab frames at 25/50/75% of the clip via
ffmpeg into temp PNGs and hash each (':'-joined signature). For still images
(materialized stills are mp4s by the time they reach the catalog, so this
mostly matters for direct callers / tests) we load straight via PIL.

Dependency posture: PIL is already a required dep; ffmpeg is the project's
universal hard requirement. If either is somehow missing at call time we
log ONCE (via aftermovie.optional_dep) and return None — the catalog still
writes, downstream phash consumers treat None as "singleton, leave alone".
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from aftermovie.optional_dep import optional_command, optional_import

# One-shot warning state lives in the optional_dep registry so a missing dep
# doesn't spam the log for every clip in the folder. First clip logs, the
# rest are silent — same warn-once contract every analyzer shares.
_PIL_IMAGE = optional_import(
    "PIL.Image",
    warning="phash: Pillow unavailable — perceptual hashing disabled",
)
# Back-compat alias kept for tests that inspect `_PIL`.
_PIL = _PIL_IMAGE
_FFPROBE = optional_command(
    "ffprobe",
    warning="phash: ffprobe unavailable or failed — perceptual hashing disabled",
)

VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm",
                  ".insv", ".lrv"}
STILL_SUFFIXES = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".webp",
                  ".bmp", ".tiff", ".tif"}


def _probe_duration(path: Path) -> float | None:
    """ffprobe the container duration; None on failure (corrupt clip etc.)."""
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, check=True, timeout=10,
        )
        return float(probe.stdout.strip() or "0")
    except (FileNotFoundError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired, ValueError):
        # Route the warn-once through the shared registry so the missing-PATH
        # message fires at most once per process.
        _FFPROBE.require()
        return None


def _extract_frame_png(path: Path, ts: float, *, max_dim: int = 64) -> Path | None:
    """Grab a single PNG frame at `ts` seconds into a temp file.

    Caller is responsible for unlinking the returned path. Returns None if
    ffmpeg fails (corrupt file, no ffmpeg on PATH, etc.)."""
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp.close()
    out = Path(tmp.name)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{max(0.0, ts):.3f}", "-i", str(path),
        "-frames:v", "1",
        "-vf", f"scale={max_dim}:{max_dim}:force_original_aspect_ratio=decrease",
        str(out),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=15)
    except (FileNotFoundError, subprocess.CalledProcessError,
            subprocess.TimeoutExpired):
        try:
            out.unlink()
        except OSError:
            pass
        return None
    if not out.is_file() or out.stat().st_size == 0:
        try:
            out.unlink()
        except OSError:
            pass
        return None
    return out


def _dhash_from_pil_image(img) -> str:
    """Compute 64-bit dHash → 16-char zero-padded hex.

    Compares each pixel in the 9x8 grayscale image to its right neighbour;
    bit = 1 if left > right. Reading order is row-major (top-left first).
    """
    from PIL import Image  # local import: kept off the module top so a
                            # broken PIL install can't break `import aftermovie.analyze.duplicates`.

    small = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = small.load()
    bits = 0
    for y in range(8):
        for x in range(8):
            bit = 1 if px[x, y] > px[x + 1, y] else 0
            bits = (bits << 1) | bit
    return f"{bits:016x}"


def compute_phash(path: Path) -> str | None:
    """Return the dHash signature of `path`, or None if hashing failed.

    Videos are sampled at 25/50/75% of their duration and the per-frame
    hashes are joined with ':' (e.g. "aabb..:ccdd..:eeff.."), so two clips
    of the same scene with offset timing can still match on ANY shared
    frame. A single midpoint frame missed exactly that case. Stills load
    straight through PIL (with pillow-heif's HEIC opener if registered)
    and yield a single 16-hex-char hash — the legacy single-hash format,
    which `group_duplicates` still understands.
    Any failure mode (missing PIL, missing ffmpeg, unreadable file, weird
    codec) returns None — never raises — so callers can keep going.
    """
    Image = _PIL.require()
    if Image is None:
        return None
    # Support tests that monkeypatch `_PIL` with a fake PIL top-level package
    # exposing `.Image`, as well as real `PIL.Image` imported directly.
    if hasattr(Image, "Image") and not hasattr(Image, "open"):
        Image = Image.Image
    try:
        from PIL import ImageOps
    except ImportError:
        ImageOps = None

    suffix = path.suffix.lower()
    tmp_png: Path | None = None
    try:
        if suffix in STILL_SUFFIXES:
            # Best-effort HEIC registration — silent if pillow-heif missing
            # since PIL will raise UnidentifiedImageError below and we'll
            # return None gracefully.
            if suffix in (".heic", ".heif"):
                try:
                    import pillow_heif  # type: ignore[import-not-found]
                    pillow_heif.register_heif_opener()
                except ImportError:
                    pass
            try:
                with Image.open(path) as img:
                    if ImageOps is not None:
                        img = ImageOps.exif_transpose(img)
                    return _dhash_from_pil_image(img)
            except (OSError, ValueError):
                return None
        elif suffix in VIDEO_SUFFIXES:
            dur = _probe_duration(path)
            if dur is None:
                return None
            hashes: list[str] = []
            for frac in (0.25, 0.5, 0.75):
                tmp_png = _extract_frame_png(path, dur * frac)
                if tmp_png is None:
                    continue
                try:
                    with Image.open(tmp_png) as img:
                        hashes.append(_dhash_from_pil_image(img))
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        tmp_png.unlink()
                    except OSError:
                        pass
                    tmp_png = None
            return ":".join(hashes) if hashes else None
        else:
            # Unknown extension — try PIL as a last resort.
            try:
                with Image.open(path) as img:
                    return _dhash_from_pil_image(img)
            except (OSError, ValueError):
                return None
    finally:
        if tmp_png is not None:
            try:
                tmp_png.unlink()
            except OSError:
                pass


def hamming_distance(a: str, b: str) -> int:
    """Bit-level Hamming distance between two equal-length hex strings.

    Mismatched lengths return 64 (i.e. "definitely different") rather than
    raising — keeps the grouping code linear and crash-free against any
    legacy catalog rows with a different hash format."""
    if len(a) != len(b):
        return 64
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return 64


def signature_distance(a: str, b: str) -> int:
    """Distance between two (possibly multi-frame) phash signatures.

    Signatures are ':'-joined per-frame dHashes; the distance is the MIN
    pairwise Hamming distance across all frame combinations — two clips
    sharing ANY visually-identical sampled frame count as twins, so offset
    timing can't hide a duplicate. Single legacy hashes are the 1-frame
    special case."""
    return min(hamming_distance(ha, hb)
               for ha in a.split(":") for hb in b.split(":"))


def group_duplicates(items: list[tuple[str, str | None]],
                     threshold: int = 8) -> dict[str, str | None]:
    """Group paths whose phashes are within `threshold` bits of each other.

    `items` is a list of (path, phash | None). Items without a phash map to
    None (they're treated as singletons; the renderer mustn't dedupe them).
    Singletons (no near-twin) also map to None — group ids are only minted
    when at least two paths cluster.

    Grouping uses union-find: hash distance is not transitive, but we WANT
    transitive closure here ("if A≈B and B≈C, treat A,B,C as one shot")
    because long sequences of nearly-identical frames otherwise drip-feed
    into the plan one at a time.

    Returns `{path: group_id_or_None}`. Group ids are deterministic strings
    `"g1", "g2", ...` numbered by first-occurrence order in `items`.
    """
    n = len(items)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            # Lower index wins so group numbering follows input order.
            if ri < rj:
                parent[rj] = ri
            else:
                parent[ri] = rj

    # O(n^2) is fine here — a folder of 5000 clips is 12.5M cheap XOR ops;
    # we already pay way more than that on motion/audio extraction.
    for i in range(n):
        _, hi = items[i]
        if hi is None:
            continue
        for j in range(i + 1, n):
            _, hj = items[j]
            if hj is None:
                continue
            if signature_distance(hi, hj) <= threshold:
                union(i, j)

    # Count cluster sizes so we can suppress singleton "groups".
    sizes: dict[int, int] = {}
    for i in range(n):
        if items[i][1] is None:
            continue
        sizes[find(i)] = sizes.get(find(i), 0) + 1

    # Assign group ids deterministically by first-occurrence of the root.
    group_id_for_root: dict[int, str] = {}
    next_id = 1
    result: dict[str, str | None] = {}
    for i, (path, phash) in enumerate(items):
        if phash is None:
            result[path] = None
            continue
        root = find(i)
        if sizes.get(root, 0) < 2:
            result[path] = None
            continue
        gid = group_id_for_root.get(root)
        if gid is None:
            gid = f"g{next_id}"
            next_id += 1
            group_id_for_root[root] = gid
        result[path] = gid
    return result
