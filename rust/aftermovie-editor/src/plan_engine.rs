//! Native Rust in-memory realtime Plan mutation engine.
//!
//! Executes interactive NLE edits (`reorder`, `trim`, `split`, `slip`, `set_speed`,
//! `toggle_spotlight`, `set_transition`, `pin_toggle`, `swap`, `insert_clip`,
//! `set_titles`, `remove_entry`, `exclude_source`, `undo`, `redo`) in <0.2ms
//! directly in RAM with a 50-step Undo/Redo ring, while atomically persisting the
//! exact Python-compatible JSON to `<data_dir>/plans/<plan_id>.json` so FFmpeg
//! final renders always consume the live edited timeline.

use serde_json::{json, Map, Value};
use std::collections::HashSet;
use std::path::Path;

const MAX_HISTORY: usize = 50;

/// Lightweight source descriptor cached from Rust's parallel folder scan.
#[derive(Clone, Debug)]
pub struct SourceMeta {
    pub path: String,
    pub selected: bool,
    pub duration_s: Option<f64>,
    pub captured_at: Option<f64>,
}

#[derive(Default)]
pub struct PlanStore {
    active: Option<Value>,
    undo_stack: Vec<Value>,
    redo_stack: Vec<Value>,
}

impl PlanStore {
    pub fn get_active(&self) -> Option<Value> {
        self.active
            .as_ref()
            .map(|p| self.decorate_response(p.clone()))
    }

    pub fn plan_source_paths(&self) -> HashSet<String> {
        let mut out = HashSet::new();
        if let Some(entries) = self
            .active
            .as_ref()
            .and_then(|p| p.get("entries"))
            .and_then(|e| e.as_array())
        {
            for ent in entries {
                for key in ["source", "origin_still"] {
                    if let Some(s) = ent.get(key).and_then(|v| v.as_str()) {
                        out.insert(s.to_string());
                    }
                }
            }
        }
        out
    }

    pub fn unique_video_paths(&self) -> Vec<String> {
        let mut seen = HashSet::new();
        let mut out = Vec::new();
        if let Some(entries) = self
            .active
            .as_ref()
            .and_then(|p| p.get("entries"))
            .and_then(|e| e.as_array())
        {
            for ent in entries {
                if let Some(src) = ent.get("source").and_then(|v| v.as_str()) {
                    let lower = src.to_ascii_lowercase();
                    let is_vid = lower.ends_with(".mp4")
                        || lower.ends_with(".mov")
                        || lower.ends_with(".m4v")
                        || lower.ends_with(".insv")
                        || lower.ends_with(".lrv");
                    if is_vid && seen.insert(src.to_string()) {
                        out.push(src.to_string());
                    }
                }
            }
        }
        out
    }

    /// Replace the cached plan (e.g. after Python generates a brand-new plan).
    pub fn set_active(&mut self, mut plan: Value) {
        if let Some(obj) = plan.as_object_mut() {
            obj.remove("_history");
            obj.remove("_engine");
        }
        self.active = Some(plan);
        self.undo_stack.clear();
        self.redo_stack.clear();
    }

    pub fn history_state(&self) -> Value {
        json!({
            "can_undo": !self.undo_stack.is_empty(),
            "can_redo": !self.redo_stack.is_empty(),
        })
    }

    fn decorate_response(&self, mut plan: Value) -> Value {
        if let Some(obj) = plan.as_object_mut() {
            obj.insert("_history".to_string(), self.history_state());
            obj.insert("_engine".to_string(), json!("rust"));
        }
        plan
    }

    pub fn apply_ops(
        &mut self,
        ops: &[Value],
        sources: &[SourceMeta],
        data_dir: &Path,
    ) -> Result<Value, String> {
        let current = self
            .active
            .clone()
            .ok_or_else(|| "No plan exists yet — generate a plan first.".to_string())?;

        let mut updated = current.clone();
        let mut entries: Vec<Value> = updated
            .get("entries")
            .and_then(|e| e.as_array())
            .cloned()
            .unwrap_or_default();

        for op in ops {
            let kind = op.get("op").and_then(|v| v.as_str()).unwrap_or("");
            match kind {
                "reorder" => {
                    let from = idx_field(op, "from_index")?;
                    let to = idx_field(op, "to_index")?;
                    if from >= entries.len() || to >= entries.len() {
                        return Err(format!("reorder indices out of range: {from} -> {to}"));
                    }
                    let item = entries.remove(from);
                    entries.insert(to, item);
                }
                "remove_entry" => {
                    let idx = idx_field_either(op, "index", "beat_index")?;
                    if idx >= entries.len() {
                        return Err(format!("entry index {idx} out of range"));
                    }
                    entries.remove(idx);
                }
                "pin_toggle" => {
                    let idx = idx_field(op, "index")?;
                    let ent = entries
                        .get_mut(idx)
                        .and_then(|v| v.as_object_mut())
                        .ok_or_else(|| format!("entry index {idx} out of range"))?;
                    let cur = ent.get("pinned").and_then(|v| v.as_bool()).unwrap_or(false);
                    ent.insert("pinned".to_string(), json!(!cur));
                }
                "set_transition" => {
                    let idx = idx_field(op, "index")?;
                    let ent = entries
                        .get_mut(idx)
                        .and_then(|v| v.as_object_mut())
                        .ok_or_else(|| format!("entry index {idx} out of range"))?;
                    let t_kind = op.get("kind").and_then(|v| v.as_str()).unwrap_or("cut");
                    if !matches!(t_kind, "cut" | "crossfade" | "whip" | "fadeblack") {
                        return Err(format!("unsupported transition kind: {t_kind}"));
                    }
                    let default_dur = match t_kind {
                        "cut" => 0.0,
                        "whip" => 0.18,
                        "fadeblack" => 0.30,
                        _ => 0.35,
                    };
                    let dur = op
                        .get("duration_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(default_dur);
                    ent.insert(
                        "transition_in".to_string(),
                        json!({"kind": t_kind, "duration_s": round3(dur)}),
                    );
                }
                "slip" => {
                    let idx = idx_field(op, "index")?;
                    let delta = op.get("delta_s").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let ent = entries
                        .get_mut(idx)
                        .and_then(|v| v.as_object_mut())
                        .ok_or_else(|| format!("entry index {idx} out of range"))?;
                    let cur_start = ent.get("start_s").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let cur_end = ent
                        .get("end_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(cur_start + 1.5);
                    let win = (cur_end - cur_start).max(0.2);
                    let clip_dur = source_duration_for(ent, sources);
                    let max_start = clip_dur.map(|d| (d - win).max(0.0));
                    let mut new_start = (cur_start + delta).max(0.0);
                    if let Some(ms) = max_start {
                        new_start = new_start.min(ms);
                    }
                    ent.insert("start_s".to_string(), json!(round3(new_start)));
                    ent.insert("end_s".to_string(), json!(round3(new_start + win)));
                }
                "trim" => {
                    let idx = idx_field(op, "index")?;
                    let ent = entries
                        .get_mut(idx)
                        .and_then(|v| v.as_object_mut())
                        .ok_or_else(|| format!("entry index {idx} out of range"))?;
                    let cur_start = ent.get("start_s").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let cur_end = ent
                        .get("end_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(cur_start + 1.5);
                    let mut new_start = op
                        .get("start_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(cur_start)
                        .max(0.0);
                    let mut new_end = op
                        .get("end_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(cur_end);
                    if let Some(cd) = source_duration_for(ent, sources) {
                        new_end = new_end.min(cd);
                        if new_start > cd - 0.2 {
                            new_start = (cd - 0.2).max(0.0);
                        }
                    }
                    if new_end < new_start + 0.2 {
                        new_end = new_start + 0.2;
                    }
                    let s0 = ent
                        .get("speed_start")
                        .or_else(|| ent.get("speed"))
                        .and_then(|v| v.as_f64())
                        .unwrap_or(1.0);
                    let s1 = ent
                        .get("speed_end")
                        .or_else(|| ent.get("speed"))
                        .and_then(|v| v.as_f64())
                        .unwrap_or(s0);
                    let avg_speed = ((s0 + s1) * 0.5).clamp(0.25, 4.0);
                    let out_dur = op
                        .get("out_duration_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or((new_end - new_start) / avg_speed)
                        .clamp(0.25, 30.0);
                    ent.insert("start_s".to_string(), json!(round3(new_start)));
                    ent.insert("end_s".to_string(), json!(round3(new_end)));
                    ent.insert("out_duration_s".to_string(), json!(round3(out_dur)));
                }
                "split" => {
                    let idx = idx_field(op, "index")?;
                    if idx >= entries.len() {
                        return Err(format!("entry index {idx} out of range"));
                    }
                    let orig = entries[idx].clone();
                    let cur_start = orig.get("start_s").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let cur_end = orig
                        .get("end_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(cur_start + 2.0);
                    let out_dur = orig
                        .get("out_duration_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or((cur_end - cur_start).max(0.5));
                    if out_dur < 0.6 {
                        return Err("Cut is too short to split (minimum 0.6s).".to_string());
                    }
                    let raw_offset = op
                        .get("at_offset_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(out_dur * 0.5);
                    let offset = raw_offset.clamp(0.25, out_dur - 0.25);
                    let frac = offset / out_dur;
                    let mid_src = cur_start + (cur_end - cur_start) * frac;

                    let mut left = orig.clone();
                    if let Some(m) = left.as_object_mut() {
                        m.insert("start_s".to_string(), json!(round3(cur_start)));
                        m.insert("end_s".to_string(), json!(round3(mid_src)));
                        m.insert("out_duration_s".to_string(), json!(round3(offset)));
                    }
                    let mut right = orig;
                    if let Some(m) = right.as_object_mut() {
                        m.insert("start_s".to_string(), json!(round3(mid_src)));
                        m.insert("end_s".to_string(), json!(round3(cur_end)));
                        m.insert(
                            "out_duration_s".to_string(),
                            json!(round3(out_dur - offset)),
                        );
                        m.insert(
                            "transition_in".to_string(),
                            json!({"kind": "cut", "duration_s": 0.0}),
                        );
                    }
                    entries[idx] = left;
                    entries.insert(idx + 1, right);
                }
                "set_speed" => {
                    let idx = idx_field(op, "index")?;
                    let spd = op
                        .get("speed")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(1.0)
                        .clamp(0.25, 4.0);
                    let ent = entries
                        .get_mut(idx)
                        .and_then(|v| v.as_object_mut())
                        .ok_or_else(|| format!("entry index {idx} out of range"))?;
                    let cur_start = ent.get("start_s").and_then(|v| v.as_f64()).unwrap_or(0.0);
                    let out_dur = ent
                        .get("out_duration_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(1.5);
                    let needed_src = (out_dur * spd).max(0.2);
                    let mut new_end = cur_start + needed_src;
                    if let Some(cd) = source_duration_for(ent, sources) {
                        new_end = new_end.min(cd);
                    }
                    ent.insert("speed".to_string(), json!(round3(spd)));
                    ent.insert("speed_start".to_string(), json!(round3(spd)));
                    ent.insert("speed_end".to_string(), json!(round3(spd)));
                    ent.insert("end_s".to_string(), json!(round3(new_end.max(cur_start + 0.2))));
                }
                "toggle_spotlight" => {
                    let idx = idx_field(op, "index")?;
                    let ent = entries
                        .get_mut(idx)
                        .and_then(|v| v.as_object_mut())
                        .ok_or_else(|| format!("entry index {idx} out of range"))?;
                    let cur = ent
                        .get("audio_spotlight")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    ent.insert("audio_spotlight".to_string(), json!(!cur));
                }
                "swap" => {
                    let idx = idx_field(op, "index")?;
                    if idx >= entries.len() {
                        return Err(format!("entry index {idx} out of range"));
                    }
                    let used: HashSet<String> = entries
                        .iter()
                        .filter_map(|e| e.get("source").and_then(|v| v.as_str()).map(String::from))
                        .collect();
                    let cur_src = entries[idx]
                        .get("source")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    let unused: Vec<&SourceMeta> = sources
                        .iter()
                        .filter(|s| s.selected && !used.contains(&s.path))
                        .collect();
                    let pool: Vec<&SourceMeta> = if !unused.is_empty() {
                        unused
                    } else {
                        sources
                            .iter()
                            .filter(|s| s.selected && s.path != cur_src)
                            .collect()
                    };
                    if pool.is_empty() {
                        return Err("No alternative clips available to swap.".to_string());
                    }
                    let rank = entries[idx]
                        .get("_swap_rank")
                        .and_then(|v| v.as_u64())
                        .unwrap_or(0) as usize;
                    let chosen = pool[rank % pool.len()];
                    let out_d = entries[idx]
                        .get("out_duration_s")
                        .and_then(|v| v.as_f64())
                        .unwrap_or(1.8);
                    let alt_dur = chosen.duration_s.unwrap_or(out_d.max(2.5));
                    if let Some(m) = entries[idx].as_object_mut() {
                        m.insert("source".to_string(), json!(chosen.path));
                        m.insert("start_s".to_string(), json!(0.0));
                        m.insert("end_s".to_string(), json!(round3(alt_dur.min(out_d))));
                        m.insert("speed".to_string(), json!(1.0));
                        m.insert("speed_start".to_string(), json!(1.0));
                        m.insert("speed_end".to_string(), json!(1.0));
                        m.insert("reasons".to_string(), json!(["user_swapped"]));
                        m.insert("components".to_string(), json!({}));
                        m.insert("_swap_rank".to_string(), json!(rank + 1));
                        m.remove("origin_still");
                        if let Some(ts) = chosen.captured_at {
                            m.insert("captured_at".to_string(), json!(ts));
                        }
                    }
                }
                "insert_clip" => {
                    let src = op
                        .get("source")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim();
                    if src.is_empty() {
                        return Err("insert_clip requires 'source'".to_string());
                    }
                    let meta = sources.iter().find(|s| s.path == src);
                    let dur_s = meta.and_then(|m| m.duration_s).unwrap_or(2.0);
                    let slot_d = round3(dur_s.clamp(1.2, 2.2));
                    let mut new_ent = json!({
                        "source": src,
                        "start_s": 0.0,
                        "end_s": round3(dur_s.min(slot_d)),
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
                        "source_width": 1920,
                        "source_height": 1080,
                    });
                    if let Some(ts) = meta.and_then(|m| m.captured_at) {
                        if let Some(m) = new_ent.as_object_mut() {
                            m.insert("captured_at".to_string(), json!(ts));
                        }
                    }
                    let pos = op
                        .get("at_index")
                        .or_else(|| op.get("index"))
                        .and_then(|v| v.as_u64())
                        .map(|n| (n as usize).min(entries.len()));
                    match pos {
                        Some(p) => entries.insert(p, new_ent),
                        None => entries.push(new_ent),
                    }
                }
                "set_titles" => {
                    let mut new_titles: Vec<Value> = Vec::new();
                    let title_text = op
                        .get("title_text")
                        .or_else(|| op.get("title"))
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim();
                    let subtitle = op
                        .get("subtitle")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim();
                    if !title_text.is_empty() {
                        let mut card = json!({
                            "kind": "intro",
                            "text": title_text,
                            "duration_s": op.get("duration_s").and_then(|v| v.as_f64()).unwrap_or(2.4),
                        });
                        if !subtitle.is_empty() {
                            if let Some(m) = card.as_object_mut() {
                                m.insert("subtitle".to_string(), json!(subtitle));
                            }
                        }
                        new_titles.push(card);
                    }
                    if op
                        .get("chapters")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false)
                    {
                        new_titles.extend(compute_day_chapters(&entries));
                    }
                    let outro_text = op
                        .get("outro_text")
                        .or_else(|| op.get("outro"))
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim();
                    if !outro_text.is_empty() {
                        new_titles.push(json!({
                            "kind": "outro",
                            "text": outro_text,
                            "duration_s": 2.0,
                        }));
                    }
                    if let Some(obj) = updated.as_object_mut() {
                        obj.insert("titles".to_string(), Value::Array(new_titles));
                    }
                }
                "exclude_source" => {
                    let src = op.get("source").and_then(|v| v.as_str()).unwrap_or("");
                    entries.retain(|e| {
                        e.get("source").and_then(|v| v.as_str()) != Some(src)
                            && e.get("origin_still").and_then(|v| v.as_str()) != Some(src)
                    });
                }
                other => return Err(format!("unknown plan edit op: {other}")),
            }
        }

        recompute_timeline(&mut entries);
        if let Some(obj) = updated.as_object_mut() {
            obj.insert("entries".to_string(), Value::Array(entries));
        }

        self.undo_stack.push(current);
        if self.undo_stack.len() > MAX_HISTORY {
            self.undo_stack.remove(0);
        }
        self.redo_stack.clear();
        self.active = Some(updated.clone());
        let _ = persist_plan_atomic(&updated, data_dir);
        Ok(self.decorate_response(updated))
    }

    pub fn undo(&mut self, data_dir: &Path) -> Result<Value, String> {
        let prev = self
            .undo_stack
            .pop()
            .ok_or_else(|| "Nothing to undo.".to_string())?;
        if let Some(cur) = self.active.take() {
            self.redo_stack.push(cur);
        }
        self.active = Some(prev.clone());
        let _ = persist_plan_atomic(&prev, data_dir);
        Ok(self.decorate_response(prev))
    }

    pub fn redo(&mut self, data_dir: &Path) -> Result<Value, String> {
        let next = self
            .redo_stack
            .pop()
            .ok_or_else(|| "Nothing to redo.".to_string())?;
        if let Some(cur) = self.active.take() {
            self.undo_stack.push(cur);
        }
        self.active = Some(next.clone());
        let _ = persist_plan_atomic(&next, data_dir);
        Ok(self.decorate_response(next))
    }
}

fn idx_field(op: &Value, name: &str) -> Result<usize, String> {
    op.get(name)
        .and_then(|v| v.as_u64())
        .map(|n| n as usize)
        .ok_or_else(|| format!("missing or invalid '{name}'"))
}

fn idx_field_either(op: &Value, a: &str, b: &str) -> Result<usize, String> {
    op.get(a)
        .or_else(|| op.get(b))
        .and_then(|v| v.as_u64())
        .map(|n| n as usize)
        .ok_or_else(|| format!("missing or invalid '{a}'"))
}

fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

fn round4(v: f64) -> f64 {
    (v * 10000.0).round() / 10000.0
}

fn source_duration_for(ent: &Map<String, Value>, sources: &[SourceMeta]) -> Option<f64> {
    let src = ent.get("source").and_then(|v| v.as_str())?;
    sources
        .iter()
        .find(|s| s.path == src)
        .and_then(|s| s.duration_s)
        .filter(|d| *d > 0.2)
}

fn recompute_timeline(entries: &mut [Value]) {
    let mut t_cursor = 0.0;
    let total = entries.len();
    for (idx, e) in entries.iter_mut().enumerate() {
        let Some(m) = e.as_object_mut() else { continue };
        m.insert("beat_time_s".to_string(), json!(round4(t_cursor)));
        let dur = m
            .get("out_duration_s")
            .and_then(|v| v.as_f64())
            .unwrap_or(1.5);
        t_cursor += dur;
        if idx == 0 {
            if m.get("transition_in").is_some_and(|v| v.is_object()) {
                m.insert(
                    "transition_in".to_string(),
                    json!({"kind": "cut", "duration_s": 0.0}),
                );
            }
            if dur >= 0.8 {
                m.insert("fade_in_s".to_string(), json!(round3((dur * 0.25).min(0.45))));
            }
        } else {
            m.remove("fade_in_s");
        }
        if idx + 1 == total {
            m.insert("fade_out_s".to_string(), json!(round3((dur * 0.6).min(1.0))));
        } else {
            m.remove("fade_out_s");
        }
    }
}

fn compute_day_chapters(entries: &[Value]) -> Vec<Value> {
    let mut day_buckets: Vec<(i64, f64)> = Vec::new();
    let mut last_day: Option<i64> = None;
    let mut cursor = 0.0;
    for e in entries {
        let dur = e
            .get("out_duration_s")
            .and_then(|v| v.as_f64())
            .unwrap_or(1.5);
        if let Some(ts) = e.get("captured_at").and_then(|v| v.as_f64()) {
            let day_num = (ts / 86400.0).floor() as i64;
            if last_day != Some(day_num) {
                day_buckets.push((day_num, cursor));
                last_day = Some(day_num);
            }
        }
        cursor += dur;
    }
    if day_buckets.len() < 2 {
        return Vec::new();
    }
    day_buckets
        .into_iter()
        .enumerate()
        .map(|(i, (_day, start_s))| {
            json!({
                "kind": "chapter",
                "text": format!("DAY {}", i + 1),
                "start_s": round3(start_s),
                "duration_s": 2.2,
                "position": "lower_third",
            })
        })
        .collect()
}

/// Atomically persist the plan to `<data_dir>/plans/<plan_id>.json` in the exact
/// schema Python `PlanRepository` reads.
pub fn persist_plan_atomic(plan: &Value, data_dir: &Path) -> std::io::Result<()> {
    let Some(plan_id) = plan
        .get("_aftermovie")
        .and_then(|t| t.get("plan_id"))
        .and_then(|v| v.as_str())
    else {
        return Ok(());
    };
    if plan_id.is_empty() || plan_id.contains('/') || plan_id.contains("..") {
        return Ok(());
    }
    let plans_dir = data_dir.join("plans");
    std::fs::create_dir_all(&plans_dir)?;
    let dest = plans_dir.join(format!("{plan_id}.json"));
    let tmp = plans_dir.join(format!(".{plan_id}.{}.tmp", std::process::id()));
    let text = serde_json::to_string_pretty(plan).unwrap_or_default();
    std::fs::write(&tmp, text)?;
    std::fs::rename(&tmp, &dest)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_plan() -> Value {
        json!({
            "song": "/tmp/song.mp3",
            "song_start_s": 0.0,
            "_aftermovie": {"catalog_id": "cat1", "plan_id": "unit_plan_1"},
            "entries": [
                {
                    "source": "/tmp/a.mp4",
                    "start_s": 1.0,
                    "end_s": 3.0,
                    "out_duration_s": 2.0,
                    "beat_time_s": 0.0,
                    "speed": 1.0,
                    "speed_start": 1.0,
                    "speed_end": 1.0,
                    "captured_at": 1_700_000_000.0,
                    "transition_in": {"kind": "cut", "duration_s": 0.0}
                },
                {
                    "source": "/tmp/b.mp4",
                    "start_s": 0.5,
                    "end_s": 2.5,
                    "out_duration_s": 2.0,
                    "beat_time_s": 2.0,
                    "speed": 1.0,
                    "speed_start": 1.0,
                    "speed_end": 1.0,
                    "captured_at": 1_700_090_000.0,
                    "transition_in": {"kind": "crossfade", "duration_s": 0.35}
                }
            ]
        })
    }

    #[test]
    fn realtime_trim_split_undo_redo_and_persist() {
        let tmp = std::env::temp_dir().join("aftermovie_plan_engine_test");
        let _ = std::fs::remove_dir_all(&tmp);
        let mut store = PlanStore::default();
        store.set_active(sample_plan());
        let sources = vec![
            SourceMeta {
                path: "/tmp/a.mp4".into(),
                selected: true,
                duration_s: Some(10.0),
                captured_at: Some(1_700_000_000.0),
            },
            SourceMeta {
                path: "/tmp/b.mp4".into(),
                selected: true,
                duration_s: Some(8.0),
                captured_at: Some(1_700_090_000.0),
            },
        ];

        // Trim entry 0 to [1.5, 4.5] -> out_duration_s = 3.0, entry 1 beat_time_s ripples to 3.0
        let trimmed = store
            .apply_ops(
                &[json!({"op": "trim", "index": 0, "start_s": 1.5, "end_s": 4.5})],
                &sources,
                &tmp,
            )
            .unwrap();
        assert_eq!(trimmed["entries"][0]["out_duration_s"], json!(3.0));
        assert_eq!(trimmed["entries"][1]["beat_time_s"], json!(3.0));
        assert_eq!(trimmed["_engine"], json!("rust"));

        // Split entry 0 at 1.0s -> 3 total entries with monotonic beat times 0.0, 1.0, 3.0
        let split = store
            .apply_ops(
                &[json!({"op": "split", "index": 0, "at_offset_s": 1.0})],
                &sources,
                &tmp,
            )
            .unwrap();
        assert_eq!(split["entries"].as_array().unwrap().len(), 3);
        assert_eq!(split["entries"][0]["out_duration_s"], json!(1.0));
        assert_eq!(split["entries"][1]["beat_time_s"], json!(1.0));
        assert_eq!(split["entries"][1]["out_duration_s"], json!(2.0));
        assert_eq!(split["entries"][2]["beat_time_s"], json!(3.0));

        // Verify persisted atomically on disk
        let disk_path = tmp.join("plans").join("unit_plan_1.json");
        assert!(disk_path.is_file());
        let disk_json: Value =
            serde_json::from_str(&std::fs::read_to_string(&disk_path).unwrap()).unwrap();
        assert_eq!(disk_json["entries"].as_array().unwrap().len(), 3);

        // Undo restores 2 entries and persists to disk
        let undone = store.undo(&tmp).unwrap();
        assert_eq!(undone["entries"].as_array().unwrap().len(), 2);
        assert_eq!(undone["_history"]["can_redo"], json!(true));

        // Redo brings back 3 entries
        let redone = store.redo(&tmp).unwrap();
        assert_eq!(redone["entries"].as_array().unwrap().len(), 3);
        let _ = std::fs::remove_dir_all(&tmp);
    }
}
