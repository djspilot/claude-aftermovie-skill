"""Deduplication & burst-suppression filters extracted from `aftermovie.score.scorer`.

Keeps `scorer.py` focused on scoring and beat allocation while preserving 100%
backwards-compatible imports via re-exports in `scorer.py`.
"""
from __future__ import annotations

from typing import Any

from aftermovie.analyze.duplicates import group_duplicates
from aftermovie.analyze.embedding import cosine
from aftermovie.ffmpeg_cmd import log
from aftermovie.types import Candidate

SEMANTIC_DUP_COSINE = 0.92


def source_captured_at(src_clip: dict[str, Any]) -> float | None:
    """Best-effort capture timestamp for a source clip. Returns None when missing."""
    ts = src_clip.get("captured_at")
    if ts is None:
        return None
    try:
        return float(ts)
    except (TypeError, ValueError):
        return None


def keep_best_per_group(
    candidates: list[Candidate],
    groups: dict[str, str | None],
    *,
    log_line: str,
) -> list[Candidate]:
    """For each non-None group id, keep only the source with the highest-scoring candidate."""
    group_best_source: dict[str, tuple[float, str]] = {}
    for c in candidates:
        gid = groups.get(c.source)
        if not gid:
            continue
        prev = group_best_source.get(gid)
        if prev is None or c.score > prev[0]:
            group_best_source[gid] = (c.score, c.source)

    if not group_best_source:
        return candidates

    suppressed_sources: set[str] = set()
    cluster_members: dict[str, list[str]] = {}
    for src, gid in groups.items():
        if gid:
            cluster_members.setdefault(gid, []).append(src)
    for gid, members in cluster_members.items():
        keep = group_best_source.get(gid, (0.0, None))[1]
        for src in members:
            if src != keep:
                suppressed_sources.add(src)

    if not suppressed_sources:
        return candidates
    log(log_line.format(n=len(suppressed_sources)))
    return [c for c in candidates if c.source not in suppressed_sources]


def suppress_visual_duplicates(
    candidates: list[Candidate],
    by_source: dict[str, dict[str, Any]],
    threshold: int = 12,
) -> list[Candidate]:
    """Collapse candidates whose sources are visual twins via perceptual hash clustering."""
    if threshold <= 0 or not candidates:
        return candidates
    groups = group_duplicates(
        [(src, info.get("phash")) for src, info in by_source.items()],
        threshold=threshold,
    )
    return keep_best_per_group(
        candidates,
        groups,
        log_line=(
            f"visual-dup suppress: dropped {{n}} source(s) visually "
            f"twinned with a higher-scored sibling (threshold={threshold})"
        ),
    )


def suppress_semantic_duplicates(
    candidates: list[Candidate],
    by_source: dict[str, dict[str, Any]],
    sim_threshold: float = SEMANTIC_DUP_COSINE,
) -> list[Candidate]:
    """Collapse candidates whose sources are semantically the same scene."""
    if not candidates:
        return candidates
    embs = [
        (src, info["embedding"])
        for src, info in by_source.items()
        if info.get("embedding")
    ]
    if len(embs) < 2:
        return candidates

    n = len(embs)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            if cosine(embs[i][1], embs[j][1]) >= sim_threshold:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[max(ri, rj)] = min(ri, rj)

    sizes: dict[int, int] = {}
    for i in range(n):
        sizes[find(i)] = sizes.get(find(i), 0) + 1
    groups: dict[str, str | None] = {
        src: (f"s{find(i)}" if sizes[find(i)] >= 2 else None)
        for i, (src, _) in enumerate(embs)
    }
    return keep_best_per_group(
        candidates,
        groups,
        log_line=(
            f"semantic-dup suppress: dropped {{n}} source(s) showing "
            f"the same scene as a higher-scored sibling "
            f"(cosine>={sim_threshold})"
        ),
    )


def suppress_bursts(
    candidates: list[Candidate],
    by_source: dict[str, dict[str, Any]],
    window_s: float = 5.0,
) -> list[Candidate]:
    """Drop candidates from sources whose capture time is within `window_s` of a better sibling."""
    if window_s <= 0 or not candidates:
        return candidates

    max_score: dict[str, float] = {}
    for c in candidates:
        if c.score > max_score.get(c.source, float("-inf")):
            max_score[c.source] = c.score

    timed: list[tuple[float, str]] = []
    for src in max_score:
        ts = source_captured_at(by_source.get(src, {"path": src}))
        if ts is not None:
            timed.append((ts, src))
    timed.sort()

    suppressed: set[str] = set()
    cluster: list[str] = []
    last_ts: float | None = None
    for ts, src in timed:
        if last_ts is None or (ts - last_ts) <= window_s:
            cluster.append(src)
        else:
            if len(cluster) > 1:
                best = max(cluster, key=lambda s: max_score[s])
                suppressed.update(s for s in cluster if s != best)
            cluster = [src]
        last_ts = ts
    if len(cluster) > 1:
        best = max(cluster, key=lambda s: max_score[s])
        suppressed.update(s for s in cluster if s != best)

    if not suppressed:
        return candidates
    if len(timed) >= 3 and len(suppressed) / max(len(timed), 1) > 0.50:
        return candidates
    log(
        f"burst-suppress: dropped {len(suppressed)} source(s) within "
        f"{window_s:.1f}s of a higher-scored sibling"
    )
    return [c for c in candidates if c.source not in suppressed]
