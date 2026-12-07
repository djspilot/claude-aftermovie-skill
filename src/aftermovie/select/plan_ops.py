"""Plan edit operations extracted from SelectionService (`aftermovie.select.service`).

Provides pure, unit-testable plan mutation ops matching the Rust `plan_engine.rs`
behavior (`remove_entry`, `reorder`, `pin_toggle`, `set_transition`, `slip`, `trim`,
`split`, `set_speed`, `toggle_spotlight`, `set_stabilize`, `quik_smooth`, `swap`,
`insert_clip`, `set_titles`, `deduplicate`, `exclude_source`).
"""
from __future__ import annotations

import copy
from typing import Any, Callable


def recompute_plan_timeline(entries: list[dict[str, Any]]) -> float:
    """Recompute monotonic `beat_time_s`, opening breath, and outro fade in place."""
    t_cursor = 0.0
    total = len(entries)
    for idx, e in enumerate(entries):
        e["beat_time_s"] = round(t_cursor, 4)
        dur = float(e.get("out_duration_s") or 1.5)
        t_cursor += dur
        if idx == 0:
            if isinstance(e.get("transition_in"), dict):
                e["transition_in"] = {"kind": "cut", "duration_s": 0.0}
            if dur >= 0.8:
                e["fade_in_s"] = round(min(0.45, dur * 0.25), 3)
        else:
            e.pop("fade_in_s", None)
        if idx == total - 1:
            e["fade_out_s"] = round(min(1.0, dur * 0.6), 3)
        else:
            e.pop("fade_out_s", None)
    return t_cursor


def apply_plan_ops(
    plan: dict[str, Any],
    ops: list[dict[str, Any]],
    *,
    catalog_lookup: Callable[[], tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]],
    list_sources: Callable[[], list[Any]],
) -> dict[str, Any]:
    """Return a deep-copied plan with `ops` applied and timeline times recomputed."""
    updated = copy.deepcopy(plan)
    entries: list[dict[str, Any]] = list(updated.get("entries") or [])

    for op in ops:
        if not isinstance(op, dict):
            continue
        kind = op.get("op")
        if kind == "remove_entry":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            entries.pop(idx)
        elif kind == "reorder":
            src_i = int(op["from_index"])
            dst_i = int(op["to_index"])
            if not (0 <= src_i < len(entries)) or not (0 <= dst_i < len(entries)):
                raise ValueError(f"reorder ({src_i} -> {dst_i}) out of range")
            item = entries.pop(src_i)
            entries.insert(dst_i, item)
        elif kind == "pin_toggle":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            entries[idx]["pinned"] = not bool(entries[idx].get("pinned", False))
        elif kind == "set_transition":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            t_kind = str(op.get("kind") or "cut")
            if t_kind not in ("cut", "crossfade", "whip", "fadeblack"):
                raise ValueError(f"unsupported transition kind: {t_kind}")
            t_dur = 0.0 if t_kind == "cut" else float(op.get("duration_s", 0.35))
            tr: dict[str, Any] = {"kind": t_kind, "duration_s": max(0.0, min(0.9, t_dur))}
            if t_kind == "whip":
                tr["direction"] = str(op.get("direction") or "wipeleft")
            entries[idx]["transition_in"] = tr
        elif kind == "slip":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            delta_s = float(op.get("delta_s", 0.0))
            ent = entries[idx]
            s0 = float(ent.get("start_s", 0.0))
            s1 = float(ent.get("end_s", s0 + 1.5))
            span = max(0.25, s1 - s0)
            _, by_path = catalog_lookup()
            clip_info = by_path.get(str(ent.get("source") or "")) or {}
            max_dur = float(clip_info.get("duration_s") or max(s1 + max(0.0, delta_s), s1))
            new_s0 = max(0.0, min(s0 + delta_s, max(0.0, max_dur - span)))
            ent["start_s"] = round(new_s0, 3)
            ent["end_s"] = round(min(max_dur, new_s0 + span), 3)
        elif kind == "trim":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            ent = entries[idx]
            spd = max(0.25, min(2.0, float(ent.get("speed", 1.0))))
            _, by_path = catalog_lookup()
            clip_info = by_path.get(str(ent.get("source") or "")) or {}
            if "delta_s" in op and op["delta_s"] is not None:
                delta_s = float(op["delta_s"])
                cur_out = float(ent.get("out_duration_s") or 1.5)
                new_out = max(0.4, min(12.0, cur_out + delta_s))
                s0 = float(ent.get("start_s", 0.0))
                max_dur = float(clip_info.get("duration_s") or (s0 + new_out * spd + 1.0))
                if s0 + new_out * spd > max_dur:
                    new_out = max(0.4, (max_dur - s0) / spd)
                ent["out_duration_s"] = round(new_out, 3)
                ent["end_s"] = round(min(max_dur, s0 + new_out * spd), 3)
            else:
                s0 = max(0.0, float(op.get("start_s", ent.get("start_s", 0.0))))
                s1 = float(op.get("end_s", ent.get("end_s", s0 + 1.5)))
                max_dur = float(clip_info.get("duration_s") or max(s1, s0 + 0.4))
                s1 = min(max_dur, max(s0 + 0.25, s1))
                ent["start_s"] = round(s0, 3)
                ent["end_s"] = round(s1, 3)
                ent["out_duration_s"] = round(max(0.4, (s1 - s0) / spd), 3)
        elif kind == "split":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            ent = entries[idx]
            spd = max(0.25, min(2.0, float(ent.get("speed_start") or ent.get("speed") or 1.0)))
            s0 = float(ent.get("start_s", 0.0))
            s1 = float(ent.get("end_s", s0 + 2.0))
            out_d = float(ent.get("out_duration_s") or max(0.8, (s1 - s0) / spd))
            if out_d < 0.7:
                raise ValueError("cut is too short to split")
            raw_off = op.get("at_offset_s")
            first_out = float(raw_off) if raw_off is not None else out_d * 0.5
            first_out = max(0.35, min(out_d - 0.35, first_out))
            second_out = max(0.35, out_d - first_out)
            mid_src = min(s1, s0 + first_out * spd)

            left = copy.deepcopy(ent)
            right = copy.deepcopy(ent)
            left["end_s"] = round(mid_src, 3)
            left["out_duration_s"] = round(first_out, 3)
            right["start_s"] = round(mid_src, 3)
            right["end_s"] = round(max(mid_src + 0.25, s1), 3)
            right["out_duration_s"] = round(second_out, 3)
            right["transition_in"] = {"kind": "cut", "duration_s": 0.0}
            entries[idx] = left
            entries.insert(idx + 1, right)
        elif kind == "set_speed":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            spd = max(0.25, min(2.0, float(op.get("speed", 1.0))))
            ent = entries[idx]
            ent["speed"] = spd
            ent["speed_start"] = spd
            ent["speed_end"] = spd
            out_d = float(ent.get("out_duration_s") or 1.5)
            s0 = float(ent.get("start_s", 0.0))
            ent["end_s"] = round(s0 + out_d * spd, 3)
        elif kind == "toggle_spotlight":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            entries[idx]["audio_spotlight"] = not bool(entries[idx].get("audio_spotlight", False))
        elif kind == "set_stabilize":
            from aftermovie.render.stabilize import normalize_stabilize_mode

            mode = normalize_stabilize_mode(op.get("mode", "quik"))
            apply_all = bool(op.get("all", False))
            if apply_all:
                updated["stabilize_mode"] = mode
                for ent in entries:
                    if ent.get("is_still"):
                        continue
                    ent["stabilize"] = mode != "off"
                    ent["stabilize_mode"] = mode
            else:
                idx = int(op["index"])
                if not (0 <= idx < len(entries)):
                    raise ValueError(f"entry index {idx} out of range")
                entries[idx]["stabilize"] = mode != "off"
                entries[idx]["stabilize_mode"] = mode
        elif kind == "quik_smooth":
            from aftermovie.render.stabilize import normalize_stabilize_mode

            mode = normalize_stabilize_mode(op.get("mode", "quik"))
            slow_wild = bool(op.get("slow_wild", True))
            updated["stabilize_mode"] = mode
            updated["transitions"] = "soft"
            _, by_path = catalog_lookup()
            for i_ent, ent in enumerate(entries):
                if ent.get("is_still"):
                    continue
                ent["stabilize"] = mode != "off"
                ent["stabilize_mode"] = mode
                if i_ent > 0:
                    tr = ent.get("transition_in")
                    tr_kind = tr.get("kind") if isinstance(tr, dict) else "cut"
                    if tr_kind in ("whip", "cut"):
                        ent["transition_in"] = {"kind": "crossfade", "duration_s": 0.4}
                if slow_wild and "gyro_spin" in (ent.get("reasons") or []):
                    clip_info = by_path.get(str(ent.get("source") or "")) or {}
                    src_fps = float(clip_info.get("fps") or 0.0)
                    cur_spd = float(ent.get("speed_start") or ent.get("speed") or 1.0)
                    if src_fps >= 45.0 and cur_spd >= 0.9:
                        spd = 0.65
                        ent["speed"] = spd
                        ent["speed_start"] = spd
                        ent["speed_end"] = spd
                        out_d = float(ent.get("out_duration_s") or 1.8)
                        s0 = float(ent.get("start_s", 0.0))
                        ent["end_s"] = round(s0 + out_d * spd, 3)
        elif kind == "swap":
            idx = int(op["index"])
            if not (0 <= idx < len(entries)):
                raise ValueError(f"entry index {idx} out of range")
            ent = entries[idx]
            cat, _ = catalog_lookup()
            used_srcs = {str(e.get("source")) for e in entries}
            alt_clip: dict[str, Any] | None = None
            if isinstance(cat, dict) and cat.get("clips"):
                unused = [
                    c for c in cat["clips"]
                    if isinstance(c, dict) and str(c.get("path")) not in used_srcs
                    and float(c.get("duration_s") or 0.0) >= 0.6
                ]
                if unused:
                    rank_idx = int(ent.get("_swap_rank", 0))
                    unused.sort(
                        key=lambda c: (
                            10.0 if c.get("hilight_tags_ms") else 0.0
                        ) + max((float(v) for v in (c.get("motion_energy") or [0.0])), default=0.0),
                        reverse=True,
                    )
                    alt_clip = unused[rank_idx % len(unused)]
            if alt_clip is None:
                folder_rows = list_sources()
                alt_rows = [r for r in folder_rows if r.selected and r.path not in used_srcs]
                if not alt_rows:
                    raise ValueError(
                        "All selected clips are already in the timeline — "
                        "remove a cut or select more clips in the library to swap without duplicates."
                    )
                rank_idx = int(ent.get("_swap_rank", 0))
                chosen = alt_rows[rank_idx % len(alt_rows)]
                alt_clip = {"path": chosen.path, "duration_s": chosen.duration_s or 2.5}
            out_d = float(ent.get("out_duration_s") or 1.5)
            alt_dur = float(alt_clip.get("duration_s") or out_d)
            new_ent = copy.deepcopy(ent)
            new_ent["source"] = str(alt_clip["path"])
            new_ent["start_s"] = 0.0
            new_ent["end_s"] = round(min(alt_dur, out_d), 3)
            new_ent["speed"] = 1.0
            new_ent["speed_start"] = 1.0
            new_ent["speed_end"] = 1.0
            new_ent["reasons"] = ["user_swapped"]
            new_ent["components"] = {}
            new_ent["_swap_rank"] = int(ent.get("_swap_rank", 0)) + 1
            if alt_clip.get("origin_still"):
                new_ent["origin_still"] = alt_clip["origin_still"]
            else:
                new_ent.pop("origin_still", None)
            if alt_clip.get("width"):
                new_ent["source_width"] = int(alt_clip["width"])
            if alt_clip.get("height"):
                new_ent["source_height"] = int(alt_clip["height"])
            if alt_clip.get("captured_at"):
                new_ent["captured_at"] = alt_clip["captured_at"]
            entries[idx] = new_ent
        elif kind == "insert_clip":
            src = str(op.get("source") or "").strip()
            if not src:
                raise ValueError("insert_clip requires 'source'")
            _, by_path = catalog_lookup()
            clip_info = by_path.get(src) or {}
            src_path = str(clip_info.get("path") or src)
            dur_s = float(clip_info.get("duration_s") or 2.0)
            slot_d = round(min(max(1.2, dur_s), 2.2), 3)
            new_entry: dict[str, Any] = {
                "source": src_path,
                "start_s": 0.0,
                "end_s": round(min(dur_s, slot_d), 3),
                "out_duration_s": slot_d,
                "speed": 1.0,
                "speed_start": 1.0,
                "speed_end": 1.0,
                "beat_time_s": 0.0,
                "score": 5.0,
                "reasons": ["user_added"],
                "components": {"user_favorite": 2.0},
                "audio_interest": 0.5,
                "transition_in": {"kind": "crossfade", "duration_s": 0.3},
                "source_width": int(clip_info.get("width") or 1920),
                "source_height": int(clip_info.get("height") or 1080),
            }
            if clip_info.get("origin_still"):
                new_entry["origin_still"] = clip_info["origin_still"]
            if clip_info.get("captured_at"):
                new_entry["captured_at"] = clip_info["captured_at"]
            at_idx = op.get("at_index")
            if at_idx is None:
                entries.append(new_entry)
            else:
                pos = max(0, min(len(entries), int(at_idx)))
                entries.insert(pos, new_entry)
        elif kind == "set_titles":
            from aftermovie.render.titles import auto_chapter_titles

            new_titles: list[dict[str, Any]] = []
            title_text = str(op.get("title_text") or "").strip()
            subtitle = str(op.get("subtitle") or "").strip()
            if title_text:
                card: dict[str, Any] = {
                    "kind": "intro",
                    "text": title_text,
                    "duration_s": float(op.get("duration_s") or 2.4),
                }
                if subtitle:
                    card["subtitle"] = subtitle
                new_titles.append(card)
            if bool(op.get("chapters", False)):
                for ent in entries:
                    ent.pop("chapter_start", None)
                new_titles.extend(auto_chapter_titles(entries))
            outro_text = str(op.get("outro_text") or "").strip()
            if outro_text:
                new_titles.append({
                    "kind": "outro",
                    "text": outro_text,
                    "duration_s": 2.0,
                })
            updated["titles"] = new_titles
        elif kind == "deduplicate":
            from aftermovie.analyze.duplicates import signature_distance

            vis_thresh = int(op.get("visual_threshold", 14))
            _, by_path = catalog_lookup()
            orig_total = sum(float(e.get("out_duration_s") or 1.5) for e in entries)

            best_idx_by_src: dict[str, int] = {}
            for i_e, e in enumerate(entries):
                src_key = str(e.get("origin_still") or e.get("source") or "")
                if not src_key:
                    continue
                prev_i = best_idx_by_src.get(src_key)
                if prev_i is None:
                    best_idx_by_src[src_key] = i_e
                else:
                    prev_e = entries[prev_i]
                    prev_rank = (1 if prev_e.get("pinned") else 0, float(prev_e.get("score") or 0.0))
                    cur_rank = (1 if e.get("pinned") else 0, float(e.get("score") or 0.0))
                    if cur_rank > prev_rank:
                        best_idx_by_src[src_key] = i_e

            keep_indices = set(best_idx_by_src.values())
            deduped = [e for i_e, e in enumerate(entries) if i_e in keep_indices]

            if vis_thresh > 0 and len(deduped) > 1:
                kept_vis: list[dict[str, Any]] = []
                kept_hashes: list[tuple[int, str, bool, float]] = []
                for e in deduped:
                    src_p = str(e.get("source") or "")
                    c_info = by_path.get(src_p) or by_path.get(str(e.get("origin_still") or "")) or {}
                    ph = c_info.get("phash")
                    is_pin = bool(e.get("pinned"))
                    sc_val = float(e.get("score") or 0.0)
                    if not ph or is_pin:
                        kept_vis.append(e)
                        if ph:
                            kept_hashes.append((len(kept_vis) - 1, str(ph), is_pin, sc_val))
                        continue
                    twin_pos = None
                    for pos, prev_ph, prev_pin, prev_sc in kept_hashes:
                        dist = signature_distance(str(ph), prev_ph)
                        if dist is not None and dist <= vis_thresh:
                            twin_pos = (pos, prev_pin, prev_sc)
                            break
                    if twin_pos is None:
                        kept_vis.append(e)
                        kept_hashes.append((len(kept_vis) - 1, str(ph), is_pin, sc_val))
                    else:
                        pos, prev_pin, prev_sc = twin_pos
                        if not prev_pin and sc_val > prev_sc:
                            kept_vis[pos] = e
                            for hi in range(len(kept_hashes)):
                                if kept_hashes[hi][0] == pos:
                                    kept_hashes[hi] = (pos, str(ph), is_pin, sc_val)
                                    break
                deduped = kept_vis

            if deduped and len(deduped) < len(entries) and orig_total > 0:
                new_total = sum(float(e.get("out_duration_s") or 1.5) for e in deduped)
                if 0 < new_total < orig_total:
                    ratio = min(1.8, orig_total / new_total)
                    for e in deduped:
                        c_info = by_path.get(str(e.get("source") or "")) or {}
                        max_src = float(c_info.get("duration_s") or 30.0)
                        spd = max(0.25, float(e.get("speed_start") or e.get("speed") or 1.0))
                        s0 = float(e.get("start_s") or 0.0)
                        cur_out = float(e.get("out_duration_s") or 1.5)
                        target_out = min(6.0, cur_out * ratio)
                        avail_out = max(cur_out, (max_src - s0) / spd)
                        final_out = round(min(target_out, avail_out), 3)
                        e["out_duration_s"] = final_out
                        e["end_s"] = round(min(max_src, s0 + final_out * spd), 3)

            entries = deduped
        elif kind == "exclude_source":
            src = str(op.get("source") or "")
            entries = [
                e for e in entries
                if e.get("source") != src and e.get("origin_still") != src
            ]
        elif kind == "sort_chronological":
            from pathlib import Path
            from aftermovie.analyze.capture_time import captured_at_for

            _, by_path = catalog_lookup()
            ts_cache: dict[str, float | None] = {}

            def _entry_ts(ent: dict[str, Any]) -> float:
                src_p = str(ent.get("origin_still") or ent.get("source") or "")
                if src_p and src_p not in ts_cache:
                    p = Path(src_p)
                    ts_cache[src_p] = captured_at_for(p) if p.is_file() else None
                fresh = ts_cache.get(src_p)
                if fresh is not None:
                    ent["captured_at"] = fresh
                    return float(fresh)
                c_info = by_path.get(str(ent.get("source") or "")) or by_path.get(src_p) or {}
                raw = ent.get("captured_at")
                if raw is None:
                    raw = c_info.get("captured_at")
                try:
                    if raw is not None:
                        val = float(raw)
                        ent["captured_at"] = val
                        return val
                except (TypeError, ValueError):
                    pass
                return float("inf")

            indexed = list(enumerate(entries))
            indexed.sort(
                key=lambda pair: (
                    _entry_ts(pair[1]),
                    float(pair[1].get("start_s") or 0.0),
                    pair[0],
                )
            )
            entries = [e for _, e in indexed]
        else:
            raise ValueError(f"unknown plan edit op: {kind}")

    t_cursor = recompute_plan_timeline(entries)
    updated["entries"] = entries
    updated["target_length_s"] = round(t_cursor, 2)
    return updated
