//! On-demand, sliding-window real-time preview segment & still engine.
//!
//! Instead of batch pre-rendering all N cuts (which can take 30-90s before a user
//! sees a single frame), this module renders ONLY the requested cut window (or a
//! small 3-4 cut lookahead window around the live playhead) into tiny 854x480 SDR
//! fast-start H.264 segments using macOS VideoToolbox (`h264_videotoolbox`) with
//! automatic `libx264` fallback.
//!
//! Key properties:
//! - Persistent SHA-1 disk cache under `<data_dir>/preview-cache/`
//! - In-flight request deduplication (concurrent requests for the same cut share one encode)
//! - Generation-stamped prefetch queue (scrubbing/editing drops stale prefetch work immediately)
//! - Cached 1280px JPEG still transcode for HEIC/HEIF/PNG/JPG Ken Burns live playback

use crate::stabilize::{self, StabilizeCurve};
use sha1::{Digest, Sha1};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::UNIX_EPOCH;
use tokio::process::Command;
use tokio::sync::{Notify, Semaphore};

const PREVIEW_W: u32 = 854;
const PREVIEW_H: u32 = 480;
const STILL_MAX_W: u32 = 1280;

#[derive(Clone, Debug)]
pub struct SegmentSpec {
    pub path: PathBuf,
    pub start_s: f64,
    pub end_s: f64,
    pub speed: f64,
    pub stabilize: String,
}

pub fn normalize_stabilize(raw: Option<&str>) -> String {
    match raw.unwrap_or("off").trim().to_ascii_lowercase().as_str() {
        "gentle" | "low" | "soft" | "light" => "gentle".to_string(),
        "locked" | "tripod" | "max" | "heavy" | "ultra" => "locked".to_string(),
        "horizon" | "horizon_lock" | "horizon-lock" | "level" | "360" => "horizon".to_string(),
        "quik" | "hypersmooth" | "smooth" | "strong" | "medium" | "on" | "1" | "true" | "yes" => {
            "quik".to_string()
        }
        _ => "off".to_string(),
    }
}

pub struct PreviewEngine {
    cache_dir: PathBuf,
    fg_sem: Arc<Semaphore>,
    bg_sem: Arc<Semaphore>,
    in_flight: Mutex<HashMap<String, Arc<Notify>>>,
    curve_in_flight: Mutex<HashMap<String, Arc<Notify>>>,
    curve_mem: RwLock<HashMap<String, StabilizeCurve>>,
    active_count: AtomicUsize,
    generation: AtomicU64,
    curve_generation: AtomicU64,
    has_videotoolbox: bool,
}

impl PreviewEngine {
    pub fn new(data_dir: &Path, workers: usize, _python_bin: Option<PathBuf>) -> Self {
        let cache_dir = data_dir.join("preview-cache");
        let _ = std::fs::create_dir_all(&cache_dir);
        let has_videotoolbox = cfg!(target_os = "macos");
        let fg_conc = (workers / 4).clamp(2, 4);
        let bg_conc = (workers / 6).clamp(1, 2);
        Self {
            cache_dir,
            fg_sem: Arc::new(Semaphore::new(fg_conc)),
            bg_sem: Arc::new(Semaphore::new(bg_conc)),
            in_flight: Mutex::new(HashMap::new()),
            curve_in_flight: Mutex::new(HashMap::new()),
            curve_mem: RwLock::new(HashMap::new()),
            active_count: AtomicUsize::new(0),
            generation: AtomicU64::new(0),
            curve_generation: AtomicU64::new(0),
            has_videotoolbox,
        }
    }

    pub fn current_generation(&self) -> u64 {
        self.generation.load(Ordering::SeqCst)
    }

    pub fn bump_generation(&self, requested: Option<u64>) -> u64 {
        match requested {
            Some(g) if g > 0 => {
                self.generation.fetch_max(g, Ordering::SeqCst).max(g)
            }
            _ => self.generation.fetch_add(1, Ordering::SeqCst) + 1,
        }
    }

    pub fn in_flight_count(&self) -> usize {
        self.active_count.load(Ordering::Relaxed)
    }

    pub fn cached_counts(&self) -> (usize, u64) {
        let Ok(rd) = std::fs::read_dir(&self.cache_dir) else {
            return (0, 0);
        };
        let mut count = 0usize;
        let mut bytes = 0u64;
        for entry in rd.flatten() {
            let p = entry.path();
            if p.file_name()
                .and_then(|n| n.to_str())
                .map(|s| s.starts_with('.'))
                .unwrap_or(true)
            {
                continue;
            }
            if let Ok(m) = entry.metadata() {
                if m.is_file() {
                    count += 1;
                    bytes = bytes.saturating_add(m.len());
                }
            }
        }
        (count, bytes)
    }

    /// Deterministic SHA-1 key for a cut segment (quantized to 50ms so minor float jitter hits cache).
    pub fn segment_key(spec: &SegmentSpec) -> String {
        let resolved = spec
            .path
            .canonicalize()
            .unwrap_or_else(|_| spec.path.clone());
        let (mtime_ns, size) = file_sig(&resolved);
        let q_start = (spec.start_s.max(0.0) * 20.0).round() as i64;
        let q_end = (spec.end_s.max(spec.start_s + 0.1) * 20.0).round() as i64;
        let q_spd = (spec.speed.clamp(0.25, 4.0) * 100.0).round() as i64;
        let stab = normalize_stabilize(Some(spec.stabilize.as_str()));
        let seed = format!(
            "seg-v2|{}|{}|{}|{}|{}|{}|{}",
            resolved.display(),
            mtime_ns,
            size,
            q_start,
            q_end,
            q_spd,
            stab
        );
        sha1_hex16(&seed)
    }

    pub fn still_key(path: &Path) -> String {
        let resolved = path.canonicalize().unwrap_or_else(|_| path.to_path_buf());
        let (mtime_ns, size) = file_sig(&resolved);
        let seed = format!("still-v1|{}|{}|{}", resolved.display(), mtime_ns, size);
        sha1_hex16(&seed)
    }

    pub fn is_segment_cached(&self, spec: &SegmentSpec) -> bool {
        let key = Self::segment_key(spec);
        let target = self.cache_dir.join(format!("seg_{key}.mp4"));
        target.metadata().map(|m| m.is_file() && m.len() > 256).unwrap_or(false)
    }

    pub fn curve_key(spec: &SegmentSpec) -> String {
        let resolved = spec
            .path
            .canonicalize()
            .unwrap_or_else(|_| spec.path.clone());
        let (mtime_ns, size) = file_sig(&resolved);
        let q_start = (spec.start_s.max(0.0) * 20.0).round() as i64;
        let q_end = (spec.end_s.max(spec.start_s + 0.1) * 20.0).round() as i64;
        let stab = normalize_stabilize(Some(spec.stabilize.as_str()));
        let seed = format!(
            "curve-v1|{}|{}|{}|{}|{}|{}",
            resolved.display(),
            mtime_ns,
            size,
            q_start,
            q_end,
            stab
        );
        sha1_hex16(&seed)
    }

    pub fn is_curve_cached(&self, spec: &SegmentSpec) -> bool {
        let key = Self::curve_key(spec);
        if self.curve_mem.read().ok().map(|m| m.contains_key(&key)).unwrap_or(false) {
            return true;
        }
        let target = self.cache_dir.join(format!("curve_{key}.json"));
        target.metadata().map(|m| m.is_file() && m.len() > 16).unwrap_or(false)
    }

    /// Compute or return cached pure-Rust 2-pass HyperSmooth `StabilizeCurve`.
    /// Uses `fg_sem` when `high_priority` is true so active live playback is never
    /// blocked behind background prefetch jobs.
    pub async fn get_or_compute_curve(
        self: &Arc<Self>,
        spec: &SegmentSpec,
        high_priority: bool,
    ) -> Option<(StabilizeCurve, bool)> {
        let stab = normalize_stabilize(Some(spec.stabilize.as_str()));
        if stab == "off" {
            return Some((
                StabilizeCurve {
                    mode: "off".to_string(),
                    fps: 25.0,
                    zoom: 1.0,
                    frames: Vec::new(),
                    source: Some("off".to_string()),
                },
                true,
            ));
        }

        let key = Self::curve_key(spec);
        if let Some(c) = self.curve_mem.read().ok().and_then(|m| m.get(&key).cloned()) {
            return Some((c, true));
        }
        let disk_path = self.cache_dir.join(format!("curve_{key}.json"));
        if let Ok(raw) = tokio::fs::read_to_string(&disk_path).await {
            if let Ok(c) = serde_json::from_str::<StabilizeCurve>(&raw) {
                if let Ok(mut mem) = self.curve_mem.write() {
                    mem.insert(key, c.clone());
                }
                return Some((c, true));
            }
        }

        let (notify, is_leader) = {
            let mut map = self.curve_in_flight.lock().ok()?;
            if let Some(existing) = map.get(&key) {
                (existing.clone(), false)
            } else {
                let n = Arc::new(Notify::new());
                map.insert(key.clone(), n.clone());
                (n, true)
            }
        };

        if !is_leader {
            notify.notified().await;
            if let Some(c) = self.curve_mem.read().ok().and_then(|m| m.get(&key).cloned()) {
                return Some((c, true));
            }
            return None;
        }

        let _guard = CurveInFlightGuard {
            engine: self.clone(),
            key: key.clone(),
            notify,
        };

        let sem = if high_priority { &self.fg_sem } else { &self.bg_sem };
        let _permit = sem.acquire().await.ok()?;

        if let Some(c) = self.curve_mem.read().ok().and_then(|m| m.get(&key).cloned()) {
            return Some((c, true));
        }

        let start = spec.start_s.max(0.0);
        let dur = (spec.end_s - start).clamp(0.2, 30.0) + 0.25;
        self.active_count.fetch_add(1, Ordering::Relaxed);
        let curve_opt = stabilize::compute_stabilize_curve(&spec.path, start, dur, &stab).await;
        self.active_count.fetch_sub(1, Ordering::Relaxed);

        let curve = curve_opt?;
        if let Ok(mut mem) = self.curve_mem.write() {
            mem.insert(key.clone(), curve.clone());
        }
        if let Ok(json_str) = serde_json::to_string(&curve) {
            let _ = tokio::fs::create_dir_all(&self.cache_dir).await;
            let tmp = self
                .cache_dir
                .join(format!(".curve_{key}.{}.tmp.json", std::process::id()));
            if tokio::fs::write(&tmp, json_str).await.is_ok() {
                let _ = tokio::fs::rename(&tmp, &disk_path).await;
            }
        }
        Some((curve, false))
    }

    pub fn prefetch_curves(
        self: &Arc<Self>,
        specs: Vec<SegmentSpec>,
        requested_gen: Option<u64>,
    ) -> (usize, usize, u64) {
        let gen = match requested_gen {
            Some(g) if g > 0 => self.curve_generation.fetch_max(g, Ordering::SeqCst).max(g),
            _ => self.curve_generation.fetch_add(1, Ordering::SeqCst) + 1,
        };
        let mut queued = 0usize;
        let mut cached = 0usize;
        for spec in specs.into_iter().take(8) {
            if normalize_stabilize(Some(spec.stabilize.as_str())) == "off" {
                continue;
            }
            if self.is_curve_cached(&spec) {
                cached += 1;
                continue;
            }
            queued += 1;
            let engine = self.clone();
            tokio::spawn(async move {
                if engine.curve_generation.load(Ordering::SeqCst) != gen {
                    return;
                }
                let _ = engine.get_or_compute_curve(&spec, false).await;
            });
        }
        (queued, cached, gen)
    }

    /// Ensure a fast-start 854x480 H.264 SDR micro-segment exists on disk, returning `(path, was_cached)`.
    pub async fn get_or_render_segment(
        self: &Arc<Self>,
        spec: &SegmentSpec,
    ) -> Option<(PathBuf, bool)> {
        self.get_or_render_segment_prio(spec, true).await
    }

    pub async fn get_or_render_segment_prio(
        self: &Arc<Self>,
        spec: &SegmentSpec,
        high_priority: bool,
    ) -> Option<(PathBuf, bool)> {
        let key = Self::segment_key(spec);
        let target = self.cache_dir.join(format!("seg_{key}.mp4"));
        if is_nonempty_file(&target, 256).await {
            return Some((target, true));
        }

        // Deduplicate concurrent requests for the same segment key.
        let (notify, is_leader) = {
            let mut map = self.in_flight.lock().ok()?;
            if let Some(existing) = map.get(&key) {
                (existing.clone(), false)
            } else {
                let n = Arc::new(Notify::new());
                map.insert(key.clone(), n.clone());
                (n, true)
            }
        };

        if !is_leader {
            notify.notified().await;
            return if is_nonempty_file(&target, 256).await {
                Some((target, true))
            } else {
                None
            };
        }

        // Leader renders the micro-segment under the concurrency semaphore.
        let _guard = InFlightGuard {
            engine: self.clone(),
            key: key.clone(),
            notify: notify.clone(),
        };

        if is_nonempty_file(&target, 256).await {
            return Some((target, true));
        }

        let sem = if high_priority { &self.fg_sem } else { &self.bg_sem };
        let _permit = sem.acquire().await.ok()?;
        if is_nonempty_file(&target, 256).await {
            return Some((target, true));
        }

        self.active_count.fetch_add(1, Ordering::Relaxed);
        let ok = self.encode_segment(spec, &target).await;
        self.active_count.fetch_sub(1, Ordering::Relaxed);

        if ok && is_nonempty_file(&target, 256).await {
            Some((target, false))
        } else {
            None
        }
    }

    /// Ensure a 1280px browser-safe JPEG exists for a still image (handles HEIC/HEIF/PNG/JPG).
    pub async fn get_or_render_still(
        self: &Arc<Self>,
        src: &Path,
    ) -> Option<(PathBuf, bool)> {
        let key = Self::still_key(src);
        let target = self.cache_dir.join(format!("still_{key}.jpg"));
        if is_nonempty_file(&target, 128).await {
            return Some((target, true));
        }

        let _permit = self.fg_sem.acquire().await.ok()?;
        if is_nonempty_file(&target, 128).await {
            return Some((target, true));
        }

        let _ = tokio::fs::create_dir_all(&self.cache_dir).await;
        let tmp = self
            .cache_dir
            .join(format!(".still_{key}.{}.tmp.jpg", std::process::id()));

        // On macOS, `sips` decodes HEIC/HEIF instantaneously using ImageIO; fall back to ffmpeg.
        let mut ok = false;
        let ext = src
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();
        if cfg!(target_os = "macos") && matches!(ext.as_str(), "heic" | "heif") {
            let status = Command::new("sips")
                .arg("-s")
                .arg("format")
                .arg("jpeg")
                .arg("-s")
                .arg("formatOptions")
                .arg("82")
                .arg("-Z")
                .arg(STILL_MAX_W.to_string())
                .arg(src)
                .arg("--out")
                .arg(&tmp)
                .output()
                .await;
            ok = status
                .map(|o| o.status.success())
                .unwrap_or(false)
                && is_nonempty_file(&tmp, 128).await;
        }
        if !ok {
            let vf = format!("scale={STILL_MAX_W}:-2:force_original_aspect_ratio=decrease");
            let status = Command::new("ffmpeg")
                .arg("-y")
                .arg("-v")
                .arg("error")
                .arg("-i")
                .arg(src)
                .arg("-frames:v")
                .arg("1")
                .arg("-vf")
                .arg(vf)
                .arg("-q:v")
                .arg("3")
                .arg(&tmp)
                .output()
                .await;
            ok = status
                .map(|o| o.status.success())
                .unwrap_or(false)
                && is_nonempty_file(&tmp, 128).await;
        }
        if !ok {
            let _ = tokio::fs::remove_file(&tmp).await;
            return None;
        }
        if tokio::fs::rename(&tmp, &target).await.is_err() {
            let _ = tokio::fs::remove_file(&tmp).await;
            return None;
        }
        Some((target, false))
    }

    /// Spawn background sliding-window prefetch for the next few upcoming cuts.
    /// Returns `(queued_count, already_cached_count, active_generation)`.
    pub fn prefetch_window(
        self: &Arc<Self>,
        specs: Vec<SegmentSpec>,
        requested_gen: Option<u64>,
    ) -> (usize, usize, u64) {
        let gen = self.bump_generation(requested_gen);
        let mut queued = 0usize;
        let mut cached = 0usize;
        // Cap each prefetch burst to 6 segments so we never batch-render a whole movie.
        for spec in specs.into_iter().take(6) {
            if self.is_segment_cached(&spec) {
                cached += 1;
                continue;
            }
            queued += 1;
            let engine = self.clone();
            tokio::spawn(async move {
                // Drop stale prefetch jobs if the user scrubbed or edited the plan.
                if engine.current_generation() != gen {
                    return;
                }
                let _ = engine.get_or_render_segment_prio(&spec, false).await;
            });
        }
        (queued, cached, gen)
    }

    async fn encode_segment(&self, spec: &SegmentSpec, target: &Path) -> bool {
        let _ = tokio::fs::create_dir_all(&self.cache_dir).await;
        let key = Self::segment_key(spec);
        let tmp = self
            .cache_dir
            .join(format!(".seg_{key}.{}.tmp.mp4", std::process::id()));

        let start = spec.start_s.max(0.0);
        // Add a small 0.25s tail pad so crossfades & browser timing jitter never freeze early.
        let dur = (spec.end_s - start).clamp(0.15, 30.0) + 0.25;
        let stab = normalize_stabilize(Some(spec.stabilize.as_str()));

        // 100% Pure-Rust multi-core 2-pass HyperSmooth video stabilization (ZERO Python!).
        if stab != "off" {
            let ok_native = stabilize::stabilize_segment_native(
                &spec.path,
                &tmp,
                start,
                dur,
                &stab,
                PREVIEW_W,
                PREVIEW_H,
                self.has_videotoolbox,
            )
            .await;
            if ok_native && is_nonempty_file(&tmp, 256).await {
                if tokio::fs::rename(&tmp, target).await.is_ok() {
                    return true;
                }
                let _ = tokio::fs::remove_file(&tmp).await;
                return false;
            }
            let _ = tokio::fs::remove_file(&tmp).await;
        }

        let vf = if stab != "off" {
            format!(
                "deshake=rx=48:ry=48:edge=mirror:blocksize=16:contrast=100,crop=iw*0.92:ih*0.92,scale={PREVIEW_W}:{PREVIEW_H}:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2,format=yuv420p"
            )
        } else {
            format!(
                "scale={PREVIEW_W}:{PREVIEW_H}:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2,format=yuv420p"
            )
        };

        let mut ok = false;
        if self.has_videotoolbox {
            ok = run_ffmpeg_segment(&spec.path, &tmp, start, dur, &vf, true).await;
        }
        if !ok {
            let _ = tokio::fs::remove_file(&tmp).await;
            ok = run_ffmpeg_segment(&spec.path, &tmp, start, dur, &vf, false).await;
        }
        if !ok {
            let _ = tokio::fs::remove_file(&tmp).await;
            return false;
        }
        if tokio::fs::rename(&tmp, target).await.is_err() {
            let _ = tokio::fs::remove_file(&tmp).await;
            return false;
        }
        true
    }

    /// Generate or load a cached 8-frame horizontal JPEG contact filmstrip (`960x68`)
    /// for instant trim/slip scrubbing in the right-hand Studio clip editor.
    pub async fn get_or_build_filmstrip(
        &self,
        src: &Path,
        dur_hint_s: Option<f64>,
    ) -> Option<Vec<u8>> {
        let resolved = src.canonicalize().unwrap_or_else(|_| src.to_path_buf());
        let (mtime_ns, size) = file_sig(&resolved);
        let key = sha1_hex16(&format!("strip8-v1|{}|{}|{}", resolved.display(), mtime_ns, size));
        let out_path = self.cache_dir.join(format!("strip_{key}.jpg"));
        if let Ok(bytes) = tokio::fs::read(&out_path).await {
            if bytes.len() >= 128 {
                return Some(bytes);
            }
        }

        let _permit = self.fg_sem.acquire().await.ok()?;
        if let Ok(bytes) = tokio::fs::read(&out_path).await {
            if bytes.len() >= 128 {
                return Some(bytes);
            }
        }

        let dur = dur_hint_s
            .filter(|d| *d > 0.2)
            .or_else(|| crate::mp4_probe::quick_probe_mp4(&resolved).duration_s)
            .unwrap_or(8.0)
            .clamp(0.4, 3600.0);
        let fps = (8.0 / dur).clamp(0.05, 16.0);
        let vf = format!(
            "fps={fps:.4},scale=120:68:force_original_aspect_ratio=increase,crop=120:68,tile=8x1"
        );
        let tmp = self
            .cache_dir
            .join(format!(".strip_{key}.{}.jpg", std::process::id()));

        let status = Command::new("ffmpeg")
            .args(["-y", "-v", "error", "-i"])
            .arg(&resolved)
            .args([
                "-vf",
                &vf,
                "-frames:v",
                "1",
                "-q:v",
                "6",
                "-update",
                "1",
            ])
            .arg(&tmp)
            .output()
            .await
            .ok();

        let ok = status
            .as_ref()
            .is_some_and(|o| o.status.success())
            && is_nonempty_file(&tmp, 128).await;

        if !ok {
            let _ = tokio::fs::remove_file(&tmp).await;
            // Fallback: single-frame scaled thumbnail (works for stills & ultra-short clips).
            let fb = Command::new("ffmpeg")
                .args(["-y", "-v", "error", "-i"])
                .arg(&resolved)
                .args([
                    "-vf",
                    "scale=120:68:force_original_aspect_ratio=increase,crop=120:68",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "6",
                    "-update",
                    "1",
                ])
                .arg(&tmp)
                .output()
                .await
                .ok();
            if !fb.is_some_and(|o| o.status.success()) || !is_nonempty_file(&tmp, 128).await {
                let _ = tokio::fs::remove_file(&tmp).await;
                return None;
            }
        }

        let _ = tokio::fs::rename(&tmp, &out_path).await;
        tokio::fs::read(&out_path).await.ok()
    }
}

struct InFlightGuard {
    engine: Arc<PreviewEngine>,
    key: String,
    notify: Arc<Notify>,
}

impl Drop for InFlightGuard {
    fn drop(&mut self) {
        if let Ok(mut map) = self.engine.in_flight.lock() {
            map.remove(&self.key);
        }
        self.notify.notify_waiters();
    }
}

struct CurveInFlightGuard {
    engine: Arc<PreviewEngine>,
    key: String,
    notify: Arc<Notify>,
}

impl Drop for CurveInFlightGuard {
    fn drop(&mut self) {
        if let Ok(mut map) = self.engine.curve_in_flight.lock() {
            map.remove(&self.key);
        }
        self.notify.notify_waiters();
    }
}

async fn run_ffmpeg_segment(
    src: &Path,
    out: &Path,
    start_s: f64,
    dur_s: f64,
    vf: &str,
    use_videotoolbox: bool,
) -> bool {
    let mut cmd = Command::new("ffmpeg");
    cmd.arg("-y")
        .arg("-v")
        .arg("error")
        .arg("-ss")
        .arg(format!("{start_s:.3}"))
        .arg("-i")
        .arg(src)
        .arg("-t")
        .arg(format!("{dur_s:.3}"))
        .arg("-vf")
        .arg(vf)
        .arg("-r")
        .arg("30");

    if use_videotoolbox {
        cmd.arg("-c:v")
            .arg("h264_videotoolbox")
            .arg("-b:v")
            .arg("2200k")
            .arg("-allow_sw")
            .arg("1");
    } else {
        cmd.arg("-c:v")
            .arg("libx264")
            .arg("-preset")
            .arg("ultrafast")
            .arg("-crf")
            .arg("26");
    }

    cmd.arg("-c:a")
        .arg("aac")
        .arg("-b:a")
        .arg("96k")
        .arg("-ac")
        .arg("2")
        .arg("-movflags")
        .arg("+faststart")
        .arg(out);

    match cmd.output().await {
        Ok(res) => res.status.success() && is_nonempty_file(out, 256).await,
        Err(_) => false,
    }
}

async fn is_nonempty_file(path: &Path, min_bytes: u64) -> bool {
    tokio::fs::metadata(path)
        .await
        .map(|m| m.is_file() && m.len() >= min_bytes)
        .unwrap_or(false)
}

fn file_sig(path: &Path) -> (u128, u64) {
    match std::fs::metadata(path) {
        Ok(m) => {
            let ns = m
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            (ns, m.len())
        }
        Err(_) => (0, 0),
    }
}

fn sha1_hex16(seed: &str) -> String {
    let mut hasher = Sha1::new();
    hasher.update(seed.as_bytes());
    let digest = hasher.finalize();
    hex::encode(&digest[..8])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn segment_key_quantizes_minor_float_jitter() {
        let p = PathBuf::from("/tmp/example.mp4");
        let a = SegmentSpec {
            path: p.clone(),
            start_s: 1.001,
            end_s: 3.004,
            speed: 1.0,
            stabilize: "off".to_string(),
        };
        let b = SegmentSpec {
            path: p,
            start_s: 1.012,
            end_s: 2.996,
            speed: 1.0,
            stabilize: "off".to_string(),
        };
        assert_eq!(PreviewEngine::segment_key(&a), PreviewEngine::segment_key(&b));
    }

    #[test]
    fn segment_key_changes_when_window_slips() {
        let p = PathBuf::from("/tmp/example.mp4");
        let a = SegmentSpec {
            path: p.clone(),
            start_s: 1.0,
            end_s: 3.0,
            speed: 1.0,
            stabilize: "off".to_string(),
        };
        let b = SegmentSpec {
            path: p.clone(),
            start_s: 1.5,
            end_s: 3.5,
            speed: 1.0,
            stabilize: "off".to_string(),
        };
        let c = SegmentSpec {
            path: p,
            start_s: 1.0,
            end_s: 3.0,
            speed: 1.0,
            stabilize: "quik".to_string(),
        };
        assert_ne!(PreviewEngine::segment_key(&a), PreviewEngine::segment_key(&b));
        assert_ne!(PreviewEngine::segment_key(&a), PreviewEngine::segment_key(&c));
    }
}
