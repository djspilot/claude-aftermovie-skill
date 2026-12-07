//! Native Rust editor server (`axum` + `tokio` + `rayon`) for `aftermovie select`.
//!
//! Handles all latency-sensitive editor routes natively in Rust:
//!   - Instant static asset serving (`/`, `/app.js`, `/style.css`)
//!   - Parallel source folder scanning + native MP4 `HMMT`/HDR box probing (`/api/sources`)
//!   - Parallel thumbnail generation & shared disk cache (`/thumbs/:key.jpg`)
//!   - Zero-blocking async HTTP `Range` media streaming (`/api/media/clip`, `/api/media/song`)
//!   - Atomic sidecar persistence (`/api/selection`, `/api/preferences`)
//!
//! Heavy ML/librosa/render/MTP endpoints (`/api/plan*`, `/api/render*`, `/api/status/*`,
//! `/api/song*`, `/api/import*`, `/api/options`) proxy seamlessly over loopback to the
//! co-launched Python `SelectionService` worker so every v0.8/v0.9 pipeline feature stays
//! 100% unified with zero duplication.

mod gpmf_gyro;
mod lut;
mod media;
mod mp4_probe;
mod plan_engine;
mod preview;
mod render_worker;
mod stabilize;
mod thumbs;
mod waveform;

use axum::body::Body;
use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, Method, Request, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{any, get, post};
use axum::{Json, Router};
use clap::{Parser, Subcommand};
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::{Arc, RwLock};
use std::time::UNIX_EPOCH;
use tokio::sync::Semaphore;
use walkdir::WalkDir;

const VIDEO_EXTS: &[&str] = &["mp4", "mov", "m4v", "insv", "lrv"];
const STILL_EXTS: &[&str] = &["heic", "heif", "jpg", "jpeg", "png"];
const LIVE_MOV_EXTS: &[&str] = &["mov"];
const SKIP_DIRS: &[&str] = &["__pycache__", ".git", ".aftermovie", "node_modules", ".Trashes"];

#[derive(Subcommand, Debug)]
enum Cmd {
    /// Run pure-Rust HyperSmooth stabilization (GPMF GYRO fast-path + multi-core optical fallback)
    /// directly on a video clip or trim window for fast 1080p/4K final renders.
    Stabilize {
        #[arg(long)]
        src: PathBuf,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value_t = 0.0)]
        start: f64,
        #[arg(long)]
        duration: Option<f64>,
        #[arg(long, default_value = "quik")]
        mode: String,
        #[arg(long, default_value_t = 1920)]
        width: u32,
        #[arg(long, default_value_t = 1080)]
        height: u32,
        #[arg(long, default_value_t = 30)]
        fps: u32,
        #[arg(long, default_value = "14M")]
        bitrate: String,
    },
    /// Pure-Rust parallel multi-core final render orchestrator: renders all cuts in
    /// parallel (with native GPMF CORI/GYRO/optical HyperSmooth + optional 3D LUT),
    /// assembles transitions, and muxes soundtrack with spotlight audio ducking.
    RenderPlan {
        #[arg(long)]
        plan: PathBuf,
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value_t = 1920)]
        width: u32,
        #[arg(long, default_value_t = 1080)]
        height: u32,
        #[arg(long, default_value_t = 30)]
        fps: u32,
        #[arg(long, default_value = "12M")]
        bitrate: String,
        #[arg(long)]
        lut: Option<PathBuf>,
        #[arg(long)]
        song: Option<PathBuf>,
        #[arg(long, default_value_t = 0.0)]
        song_start: f64,
        #[arg(long, default_value = "ducked")]
        audio_mix: String,
        #[arg(long)]
        workers: Option<usize>,
    },
}

#[derive(Parser, Debug)]
#[command(name = "aftermovie-editor", version = env!("CARGO_PKG_VERSION"))]
struct Args {
    #[command(subcommand)]
    cmd: Option<Cmd>,
    /// Folder containing source clips & photos.
    #[arg(long)]
    clips: Option<PathBuf>,
    /// Local loopback port to bind (0 = ephemeral).
    #[arg(long, default_value_t = 8765)]
    port: u16,
    /// Directory containing index.html, app.js, style.css.
    #[arg(long)]
    static_dir: Option<PathBuf>,
    /// Optional default song path.
    #[arg(long)]
    song: Option<PathBuf>,
    /// Optional loopback URL of the Python SelectionService backend (e.g. http://127.0.0.1:49152).
    #[arg(long)]
    python_backend: Option<String>,
    /// Optional path to the Python interpreter (for legacy compatibility).
    #[arg(long)]
    python_bin: Option<PathBuf>,
    /// Data directory (defaults to ~/.skills-data/aftermovie).
    #[arg(long)]
    data_dir: Option<PathBuf>,
}

struct AppState {
    clips_root: PathBuf,
    static_dir: PathBuf,
    data_dir: PathBuf,
    thumbs_dir: PathBuf,
    song_path: RwLock<Option<PathBuf>>,
    thumb_index: RwLock<HashMap<String, PathBuf>>,
    thumb_sem: Arc<Semaphore>,
    preview: Arc<preview::PreviewEngine>,
    plan_store: RwLock<plan_engine::PlanStore>,
    sources_cache: RwLock<Vec<plan_engine::SourceMeta>>,
    waveforms: waveform::WaveformCache,
    luts: lut::LutCache,
    lut_dirs: Vec<PathBuf>,
    python_backend: Option<String>,
    http_client: reqwest::Client,
    workers: usize,
}

#[derive(Serialize)]
struct SourceRow {
    path: String,
    name: String,
    kind: String,
    thumb_url: String,
    selected: bool,
    captured_at: Option<f64>,
    size_bytes: Option<u64>,
    has_hilight: bool,
    has_face: bool,
    is_hdr: bool,
    duration_s: Option<f64>,
    in_plan: bool,
}

#[derive(Deserialize)]
struct ClipQuery {
    path: Option<String>,
}

#[derive(Deserialize)]
struct FilmstripQuery {
    path: Option<String>,
    duration: Option<f64>,
}

#[derive(Deserialize)]
struct WaveformQuery {
    buckets: Option<usize>,
}

#[derive(Deserialize)]
struct PreviewSegmentQuery {
    path: Option<String>,
    start: Option<f64>,
    end: Option<f64>,
    speed: Option<f64>,
    stabilize: Option<String>,
}

#[derive(Deserialize)]
struct PrefetchClip {
    path: String,
    start_s: f64,
    end_s: f64,
    #[serde(default = "default_speed")]
    speed: f64,
    #[serde(default)]
    stabilize: Option<String>,
}

fn default_speed() -> f64 {
    1.0
}

#[derive(Deserialize)]
struct PrefetchRequest {
    generation: Option<u64>,
    #[serde(default)]
    clips: Vec<PrefetchClip>,
}

fn default_data_dir() -> PathBuf {
    if let Ok(v) = std::env::var("AFTERMOVIE_DATA_DIR") {
        if !v.trim().is_empty() {
            return PathBuf::from(v);
        }
    }
    let home = std::env::var("HOME").unwrap_or_else(|_| ".".to_string());
    PathBuf::from(home).join(".skills-data").join("aftermovie")
}

fn is_allowed_origin(headers: &HeaderMap) -> bool {
    let Some(origin) = headers.get(header::ORIGIN).and_then(|v| v.to_str().ok()) else {
        return true;
    };
    let lower = origin.to_ascii_lowercase();
    let rest = if let Some(r) = lower.strip_prefix("http://") {
        r
    } else if let Some(r) = lower.strip_prefix("https://") {
        r
    } else {
        return false;
    };
    let authority = rest.split('/').next().unwrap_or("");
    let host = if authority.starts_with('[') {
        authority.split(']').next().map(|h| format!("{h}]")).unwrap_or_default()
    } else {
        authority.split(':').next().unwrap_or("").to_string()
    };
    matches!(host.as_str(), "localhost" | "127.0.0.1" | "[::1]")
}

fn load_excluded(clips_root: &Path) -> HashSet<String> {
    let p = clips_root.join(".aftermovie-selection.json");
    let Ok(raw) = std::fs::read_to_string(p) else {
        return HashSet::new();
    };
    let Ok(v) = serde_json::from_str::<Value>(&raw) else {
        return HashSet::new();
    };
    v.get("excluded")
        .and_then(|e| e.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect()
        })
        .unwrap_or_default()
}

fn is_excluded_output_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    lower.starts_with("aftermovie") || lower.contains("_aftermovie")
}

fn ext_lower(path: &Path) -> String {
    path.extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default()
}

fn file_mtime_secs(path: &Path) -> Option<f64> {
    std::fs::metadata(path)
        .ok()?
        .modified()
        .ok()?
        .duration_since(UNIX_EPOCH)
        .ok()
        .map(|d| d.as_secs_f64())
}

async fn handle_engine(State(st): State<Arc<AppState>>) -> Json<Value> {
    Json(json!({
        "engine": "rust",
        "version": env!("CARGO_PKG_VERSION"),
        "workers": st.workers,
        "realtime_preview": true,
        "gpmf_gyro": true,
        "horizon_lock": true,
        "rust_plan_engine": true,
        "rust_render_worker": true,
        "live_lut": true,
        "filmstrip": true,
        "waveform": true,
    }))
}

async fn handle_index(State(st): State<Arc<AppState>>) -> Response {
    serve_static_file(&st.static_dir.join("index.html"), "text/html; charset=utf-8").await
}

async fn handle_static_asset(
    State(st): State<Arc<AppState>>,
    AxumPath(name): AxumPath<String>,
) -> Response {
    if name.contains('/') || name.contains('\\') || name == "." || name == ".." {
        return (StatusCode::BAD_REQUEST, "invalid asset").into_response();
    }
    let target = st.static_dir.join(&name);
    let ctype = match ext_lower(&target).as_str() {
        "js" => "application/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "html" => "text/html; charset=utf-8",
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "ico" => "image/x-icon",
        _ => "application/octet-stream",
    };
    serve_static_file(&target, ctype).await
}

async fn serve_static_file(path: &Path, ctype: &'static str) -> Response {
    match tokio::fs::read(path).await {
        Ok(bytes) => {
            let mut resp = Response::new(Body::from(bytes));
            resp.headers_mut()
                .insert(header::CONTENT_TYPE, HeaderValue::from_static(ctype));
            resp
        }
        Err(_) => (StatusCode::NOT_FOUND, "not found").into_response(),
    }
}

/// Parallel native Rust source scan + streaming MP4 `HMMT`/HDR box probe (`rayon`).
/// Merges `in_plan`, `has_face`, `duration_s` from the Python backend's cached plan/catalog
/// if available, while adding pure-Rust instant `has_hilight` & `is_hdr` detection even
/// before the folder has ever been analyzed!
async fn handle_sources(State(st): State<Arc<AppState>>) -> Response {
    let clips_root = st.clips_root.clone();
    let st_clone = st.clone();

    // Prefer native Rust RAM plan sources (0ms); hydrate from Python backend once on cold start.
    let mut plan_sources: HashSet<String> = st
        .plan_store
        .read()
        .ok()
        .map(|s| s.plan_source_paths())
        .unwrap_or_default();
    if plan_sources.is_empty() && hydrate_plan_from_python(&st).await.is_some() {
        plan_sources = st
            .plan_store
            .read()
            .ok()
            .map(|s| s.plan_source_paths())
            .unwrap_or_default();
    }

    let rows_res = tokio::task::spawn_blocking(move || {
        let excluded = load_excluded(&clips_root);
        let mut by_stem: HashMap<(PathBuf, String), Vec<PathBuf>> = HashMap::new();

        for entry in WalkDir::new(&clips_root).into_iter().filter_entry(|e| {
            let name = e.file_name().to_string_lossy();
            !(e.depth() > 0 && (name.starts_with('.') || SKIP_DIRS.contains(&name.as_ref())))
        }) {
            let Ok(entry) = entry else { continue };
            if !entry.file_type().is_file() {
                continue;
            }
            let p = entry.path().to_path_buf();
            let Some(parent) = p.parent().map(|x| x.to_path_buf()) else {
                continue;
            };
            let stem = p
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_string();
            by_stem.entry((parent, stem)).or_default().push(p);
        }

        let mut live_movs: HashSet<PathBuf> = HashSet::new();
        let mut paired_stills: HashSet<PathBuf> = HashSet::new();
        for files in by_stem.values() {
            let movs: Vec<_> = files
                .iter()
                .filter(|f| LIVE_MOV_EXTS.contains(&ext_lower(f).as_str()))
                .collect();
            let stills: Vec<_> = files
                .iter()
                .filter(|f| STILL_EXTS.contains(&ext_lower(f).as_str()))
                .collect();
            if !movs.is_empty() && !stills.is_empty() {
                for m in movs {
                    if let Ok(c) = m.canonicalize() {
                        live_movs.insert(c);
                    }
                }
                for s in stills {
                    if let Ok(c) = s.canonicalize() {
                        paired_stills.insert(c);
                    }
                }
            }
        }

        let mut candidates: Vec<PathBuf> = Vec::new();
        for files in by_stem.values() {
            for p in files {
                let ext = ext_lower(p);
                let is_vid = VIDEO_EXTS.contains(&ext.as_str());
                let is_still = STILL_EXTS.contains(&ext.as_str());
                if !is_vid && !is_still {
                    continue;
                }
                if is_vid {
                    let fname = p.file_name().and_then(|n| n.to_str()).unwrap_or("");
                    if is_excluded_output_name(fname) {
                        continue;
                    }
                }
                let resolved = p.canonicalize().unwrap_or_else(|_| p.clone());
                if paired_stills.contains(&resolved) {
                    continue;
                }
                candidates.push(resolved);
            }
        }

        // Parallel metadata + streaming MP4 HiLight/HDR scan across all CPU cores!
        let scanned: Vec<(String, PathBuf, SourceRow)> = candidates
            .into_par_iter()
            .map(|resolved| {
                let abs_p = resolved.to_string_lossy().to_string();
                let name = resolved
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or("")
                    .to_string();
                let ext = ext_lower(&resolved);
                let kind = if live_movs.contains(&resolved) {
                    "live_photo"
                } else if STILL_EXTS.contains(&ext.as_str()) {
                    "still"
                } else {
                    "video"
                }
                .to_string();

                let size_bytes = std::fs::metadata(&resolved).ok().map(|m| m.len());
                let captured_at = file_mtime_secs(&resolved);
                let key = thumbs::thumb_cache_key(&resolved);
                let mp4_meta = if kind != "still" && matches!(ext.as_str(), "mp4" | "mov" | "m4v") {
                    mp4_probe::quick_probe_mp4(&resolved)
                } else {
                    mp4_probe::Mp4QuickMeta::default()
                };

                let row = SourceRow {
                    path: abs_p.clone(),
                    name,
                    kind,
                    thumb_url: format!("/thumbs/{key}.jpg"),
                    selected: !excluded.contains(&abs_p),
                    captured_at,
                    size_bytes,
                    has_hilight: mp4_meta.has_hilight,
                    has_face: false,
                    is_hdr: mp4_meta.is_hdr,
                    duration_s: mp4_meta.duration_s,
                    in_plan: plan_sources.contains(&abs_p),
                };
                (key, resolved, row)
            })
            .collect();

        let mut new_index = HashMap::with_capacity(scanned.len());
        let mut rows = Vec::with_capacity(scanned.len());
        for (k, p, r) in scanned {
            new_index.insert(k, p);
            rows.push(r);
        }
        rows.sort_by(|a, b| {
            let ta = a.captured_at.unwrap_or(f64::INFINITY);
            let tb = b.captured_at.unwrap_or(f64::INFINITY);
            ta.total_cmp(&tb).then_with(|| a.name.cmp(&b.name))
        });

        if let Ok(mut idx) = st_clone.thumb_index.write() {
            *idx = new_index;
        }
        let source_metas: Vec<plan_engine::SourceMeta> = rows
            .iter()
            .map(|r| plan_engine::SourceMeta {
                path: r.path.clone(),
                duration_s: r.duration_s,
                captured_at: r.captured_at,
            })
            .collect();
        if let Ok(mut sc) = st_clone.sources_cache.write() {
            *sc = source_metas;
        }
        rows
    })
    .await;

    match rows_res {
        Ok(rows) => Json(rows).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": "scan_failed", "detail": e.to_string()})),
        )
            .into_response(),
    }
}

async fn handle_thumb(
    State(st): State<Arc<AppState>>,
    AxumPath(filename): AxumPath<String>,
) -> Response {
    let Some(key) = filename.strip_suffix(".jpg") else {
        return StatusCode::NOT_FOUND.into_response();
    };
    if !key.chars().all(|c| c.is_ascii_hexdigit()) {
        return StatusCode::BAD_REQUEST.into_response();
    }
    let src = {
        let idx = st.thumb_index.read().ok();
        idx.and_then(|m| m.get(key).cloned())
    };
    let Some(src_path) = src else {
        // Fallback to Python backend if thumb key was generated by Python.
        if let Some(ref base) = st.python_backend {
            if let Ok(resp) = st
                .http_client
                .get(format!("{base}/thumbs/{filename}"))
                .send()
                .await
            {
                if resp.status().is_success() {
                    if let Ok(bytes) = resp.bytes().await {
                        let mut r = Response::new(Body::from(bytes));
                        r.headers_mut()
                            .insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
                        return r;
                    }
                }
            }
        }
        return StatusCode::NOT_FOUND.into_response();
    };
    match thumbs::get_or_extract_thumb(&src_path, key, &st.thumbs_dir, st.thumb_sem.clone()).await {
        Some(bytes) => {
            let mut resp = Response::new(Body::from(bytes));
            resp.headers_mut()
                .insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
            resp.headers_mut().insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=86400"),
            );
            resp
        }
        None => StatusCode::NOT_FOUND.into_response(),
    }
}

fn resolve_allowed_media_path(st: &AppState, raw: &str) -> Result<PathBuf, StatusCode> {
    let target = PathBuf::from(raw)
        .canonicalize()
        .map_err(|_| StatusCode::NOT_FOUND)?;
    let stills_root = st.data_dir.join("cache").join("stills");
    let allowed = target.starts_with(&st.clips_root)
        || stills_root
            .canonicalize()
            .map(|r| target.starts_with(r))
            .unwrap_or(false);
    if !allowed || !target.is_file() {
        return Err(StatusCode::FORBIDDEN);
    }
    Ok(target)
}

async fn handle_media_clip(
    State(st): State<Arc<AppState>>,
    Query(q): Query<ClipQuery>,
    headers: HeaderMap,
) -> Response {
    let Some(raw) = q.path else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "missing path"}))).into_response();
    };
    let target = match resolve_allowed_media_path(&st, &raw) {
        Ok(p) => p,
        Err(StatusCode::FORBIDDEN) => {
            return (StatusCode::FORBIDDEN, Json(json!({"error": "forbidden"}))).into_response();
        }
        Err(code) => return code.into_response(),
    };
    media::serve_media_range(&target, &headers).await
}

async fn handle_preview_segment(
    State(st): State<Arc<AppState>>,
    Query(q): Query<PreviewSegmentQuery>,
    headers: HeaderMap,
) -> Response {
    let Some(raw) = q.path else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "missing path"}))).into_response();
    };
    let target = match resolve_allowed_media_path(&st, &raw) {
        Ok(p) => p,
        Err(StatusCode::FORBIDDEN) => {
            return (StatusCode::FORBIDDEN, Json(json!({"error": "forbidden"}))).into_response();
        }
        Err(code) => return code.into_response(),
    };
    let start_s = q.start.unwrap_or(0.0).max(0.0);
    let end_s = q.end.unwrap_or(start_s + 2.5).max(start_s + 0.15);
    let speed = q.speed.unwrap_or(1.0).clamp(0.25, 4.0);
    let stabilize = preview::normalize_stabilize(q.stabilize.as_deref());
    let spec = preview::SegmentSpec {
        path: target,
        start_s,
        end_s,
        speed,
        stabilize,
    };
    match st.preview.get_or_render_segment(&spec).await {
        Some((seg_path, was_cached)) => {
            let mut resp = media::serve_media_range(&seg_path, &headers).await;
            resp.headers_mut().insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=3600"),
            );
            if let Ok(v) = HeaderValue::from_str(if was_cached { "1" } else { "0" }) {
                resp.headers_mut()
                    .insert(header::HeaderName::from_static("x-preview-cached"), v);
            }
            resp
        }
        None => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": "preview_segment_failed"})),
        )
            .into_response(),
    }
}

async fn handle_preview_still(
    State(st): State<Arc<AppState>>,
    Query(q): Query<ClipQuery>,
) -> Response {
    let Some(raw) = q.path else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "missing path"}))).into_response();
    };
    let target = match resolve_allowed_media_path(&st, &raw) {
        Ok(p) => p,
        Err(StatusCode::FORBIDDEN) => {
            return (StatusCode::FORBIDDEN, Json(json!({"error": "forbidden"}))).into_response();
        }
        Err(code) => return code.into_response(),
    };
    match st.preview.get_or_render_still(&target).await {
        Some((jpg_path, _)) => match tokio::fs::read(&jpg_path).await {
            Ok(bytes) => {
                let mut resp = Response::new(Body::from(bytes));
                resp.headers_mut()
                    .insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
                resp.headers_mut().insert(
                    header::CACHE_CONTROL,
                    HeaderValue::from_static("public, max-age=86400"),
                );
                resp
            }
            Err(_) => StatusCode::NOT_FOUND.into_response(),
        },
        None => StatusCode::NOT_FOUND.into_response(),
    }
}

async fn handle_preview_prefetch(
    State(st): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<PrefetchRequest>,
) -> Response {
    if !is_allowed_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let mut specs = Vec::with_capacity(body.clips.len().min(6));
    for c in body.clips.into_iter().take(6) {
        if let Ok(resolved) = resolve_allowed_media_path(&st, &c.path) {
            specs.push(preview::SegmentSpec {
                path: resolved,
                start_s: c.start_s.max(0.0),
                end_s: c.end_s.max(c.start_s.max(0.0) + 0.15),
                speed: c.speed.clamp(0.25, 4.0),
                stabilize: preview::normalize_stabilize(c.stabilize.as_deref()),
            });
        }
    }
    let (queued, cached, generation) = st.preview.prefetch_window(specs, body.generation);
    Json(json!({
        "ok": true,
        "queued": queued,
        "cached": cached,
        "generation": generation,
        "in_flight": st.preview.in_flight_count(),
    }))
    .into_response()
}

async fn handle_preview_status(State(st): State<Arc<AppState>>) -> Json<Value> {
    let (cached_segments, cache_bytes) = st.preview.cached_counts();
    Json(json!({
        "engine": "rust",
        "cached_segments": cached_segments,
        "cache_bytes": cache_bytes,
        "in_flight": st.preview.in_flight_count(),
        "generation": st.preview.current_generation(),
    }))
}

async fn handle_preview_stabilize_curve(
    State(st): State<Arc<AppState>>,
    Query(q): Query<PreviewSegmentQuery>,
) -> Response {
    let Some(raw) = q.path else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "missing path"}))).into_response();
    };
    let target = match resolve_allowed_media_path(&st, &raw) {
        Ok(p) => p,
        Err(StatusCode::FORBIDDEN) => {
            return (StatusCode::FORBIDDEN, Json(json!({"error": "forbidden"}))).into_response();
        }
        Err(code) => return code.into_response(),
    };
    let start_s = q.start.unwrap_or(0.0).max(0.0);
    let end_s = q.end.unwrap_or(start_s + 2.5).max(start_s + 0.15);
    let speed = q.speed.unwrap_or(1.0).clamp(0.25, 4.0);
    let stabilize = preview::normalize_stabilize(q.stabilize.as_deref());
    let spec = preview::SegmentSpec {
        path: target,
        start_s,
        end_s,
        speed,
        stabilize,
    };
    match st.preview.get_or_compute_curve(&spec, true).await {
        Some((curve, was_cached)) => {
            let mut resp = Json(curve).into_response();
            resp.headers_mut().insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=3600"),
            );
            if let Ok(v) = HeaderValue::from_str(if was_cached { "1" } else { "0" }) {
                resp.headers_mut()
                    .insert(header::HeaderName::from_static("x-preview-cached"), v);
            }
            resp
        }
        None => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": "stabilize_curve_failed"})),
        )
            .into_response(),
    }
}

async fn handle_preview_prefetch_curves(
    State(st): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<PrefetchRequest>,
) -> Response {
    if !is_allowed_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let mut specs = Vec::with_capacity(body.clips.len().min(8));
    for c in body.clips.into_iter().take(8) {
        if let Ok(resolved) = resolve_allowed_media_path(&st, &c.path) {
            specs.push(preview::SegmentSpec {
                path: resolved,
                start_s: c.start_s.max(0.0),
                end_s: c.end_s.max(c.start_s.max(0.0) + 0.15),
                speed: c.speed.clamp(0.25, 4.0),
                stabilize: preview::normalize_stabilize(c.stabilize.as_deref()),
            });
        }
    }
    let (queued, cached, generation) = st.preview.prefetch_curves(specs, body.generation);
    Json(json!({
        "ok": true,
        "queued": queued,
        "cached": cached,
        "generation": generation,
        "in_flight": st.preview.in_flight_count(),
    }))
    .into_response()
}

async fn resolve_current_song_path(st: &AppState) -> Option<PathBuf> {
    if let Some(ref base) = st.python_backend {
        if let Ok(resp) = st
            .http_client
            .get(format!("{base}/api/song"))
            .timeout(std::time::Duration::from_millis(500))
            .send()
            .await
        {
            if let Ok(v) = resp.json::<Value>().await {
                if let Some(p) = v.get("path").and_then(|x| x.as_str()) {
                    let pb = PathBuf::from(p);
                    if pb.is_file() {
                        if let Ok(mut guard) = st.song_path.write() {
                            *guard = Some(pb.clone());
                        }
                        return Some(pb);
                    }
                }
            }
        }
    }
    st.song_path
        .read()
        .ok()
        .and_then(|g| g.clone())
        .filter(|p| p.is_file())
}

async fn handle_media_song(State(st): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    match resolve_current_song_path(&st).await {
        Some(p) => media::serve_media_range(&p, &headers).await,
        None => StatusCode::NOT_FOUND.into_response(),
    }
}

async fn handle_media_filmstrip(
    State(st): State<Arc<AppState>>,
    Query(q): Query<FilmstripQuery>,
) -> Response {
    let Some(raw) = q.path else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "missing path"}))).into_response();
    };
    let target = match resolve_allowed_media_path(&st, &raw) {
        Ok(p) => p,
        Err(StatusCode::FORBIDDEN) => {
            return (StatusCode::FORBIDDEN, Json(json!({"error": "forbidden"}))).into_response();
        }
        Err(code) => return code.into_response(),
    };
    match st.preview.get_or_build_filmstrip(&target, q.duration).await {
        Some(bytes) => {
            let mut resp = Response::new(Body::from(bytes));
            resp.headers_mut()
                .insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
            resp.headers_mut().insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=86400"),
            );
            resp
        }
        None => StatusCode::NOT_FOUND.into_response(),
    }
}

async fn handle_media_waveform(
    State(st): State<Arc<AppState>>,
    Query(q): Query<WaveformQuery>,
) -> Response {
    let Some(song_path) = resolve_current_song_path(&st).await else {
        return (StatusCode::NOT_FOUND, Json(json!({"error": "no_song"}))).into_response();
    };
    let buckets = q.buckets.unwrap_or(360).clamp(64, 1200);
    match st.waveforms.get_or_extract(&song_path, buckets).await {
        Some(data) => {
            let mut resp = Json(data).into_response();
            resp.headers_mut().insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=3600"),
            );
            resp
        }
        None => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": "waveform_failed"})),
        )
            .into_response(),
    }
}

async fn handle_lut(
    State(st): State<Arc<AppState>>,
    AxumPath(name): AxumPath<String>,
) -> Response {
    match st.luts.get_or_load(&name, &st.lut_dirs) {
        Some(lut_data) => {
            let mut resp = Json(lut_data).into_response();
            resp.headers_mut().insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("public, max-age=86400"),
            );
            resp
        }
        None => (
            StatusCode::NOT_FOUND,
            Json(json!({"error": "lut_not_found", "name": name})),
        )
            .into_response(),
    }
}

async fn hydrate_plan_from_python(st: &AppState) -> Option<Value> {
    let base = st.python_backend.as_ref()?;
    let resp = st
        .http_client
        .get(format!("{base}/api/plan"))
        .timeout(std::time::Duration::from_secs(5))
        .send()
        .await
        .ok()?;
    if !resp.status().is_success() {
        return None;
    }
    let val = resp.json::<Value>().await.ok()?;
    if val.get("entries").and_then(|e| e.as_array()).is_some() {
        if let Ok(mut guard) = st.plan_store.write() {
            guard.set_active(val.clone());
            return guard.get_active();
        }
    }
    Some(val)
}

async fn handle_plan_get(State(st): State<Arc<AppState>>) -> Response {
    if let Some(plan) = st.plan_store.read().ok().and_then(|g| g.get_active()) {
        return Json(plan).into_response();
    }
    match hydrate_plan_from_python(&st).await {
        Some(val) => Json(val).into_response(),
        None => Json(json!({
            "plan": null,
            "_history": {"can_undo": false, "can_redo": false}
        }))
        .into_response(),
    }
}

async fn handle_plan_generate(
    State(st): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Response {
    if !is_allowed_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let Some(ref base) = st.python_backend else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({"error": "python_backend_not_configured"})),
        )
            .into_response();
    };
    let res = st
        .http_client
        .post(format!("{base}/api/plan/generate"))
        .json(&body)
        .send()
        .await;
    match res {
        Ok(up) => {
            let status = StatusCode::from_u16(up.status().as_u16())
                .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
            match up.json::<Value>().await {
                Ok(val) => {
                    if status.is_success() {
                        if let Some(plan) = val.get("plan").cloned() {
                            if plan.get("entries").and_then(|e| e.as_array()).is_some() {
                                if let Ok(mut guard) = st.plan_store.write() {
                                    guard.set_active(plan);
                                }
                            }
                        }
                    }
                    (status, Json(val)).into_response()
                }
                Err(e) => (
                    StatusCode::BAD_GATEWAY,
                    Json(json!({"error": "invalid_backend_json", "detail": e.to_string()})),
                )
                    .into_response(),
            }
        }
        Err(e) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({"error": "backend_unreachable", "detail": e.to_string()})),
        )
            .into_response(),
    }
}

async fn handle_plan_edit(
    State(st): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Response {
    if !is_allowed_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let ops: Vec<Value> = body
        .get("ops")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();

    // Hydrate from Python once if Rust hasn't seen the active plan yet.
    let has_active = st
        .plan_store
        .read()
        .ok()
        .is_some_and(|g| g.get_active().is_some());
    if !has_active {
        let _ = hydrate_plan_from_python(&st).await;
    }

    // Catalog-heavy bulk ops (`deduplicate`, `quik_smooth`, `swap`) delegate to Python,
    // then sync the updated plan back onto Rust's own 50-step Undo/Redo ring.
    if plan_engine::needs_python_catalog(&ops) {
        let Some(ref base) = st.python_backend else {
            return (
                StatusCode::SERVICE_UNAVAILABLE,
                Json(json!({"error": "python_backend_not_configured"})),
            )
                .into_response();
        };
        return match st
            .http_client
            .post(format!("{base}/api/plan/edit"))
            .json(&body)
            .send()
            .await
        {
            Ok(up) => {
                let status = StatusCode::from_u16(up.status().as_u16())
                    .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
                match up.json::<Value>().await {
                    Ok(val) => {
                        if status.is_success() && val.get("entries").is_some() {
                            if let Ok(mut guard) = st.plan_store.write() {
                                let decorated = guard.push_external_update(val);
                                return (status, Json(decorated)).into_response();
                            }
                        }
                        (status, Json(val)).into_response()
                    }
                    Err(e) => (
                        StatusCode::BAD_GATEWAY,
                        Json(json!({"error": "invalid_backend_json", "detail": e.to_string()})),
                    )
                        .into_response(),
                }
            }
            Err(e) => (
                StatusCode::BAD_GATEWAY,
                Json(json!({"error": "backend_unreachable", "detail": e.to_string()})),
            )
                .into_response(),
        };
    }

    let sources = st
        .sources_cache
        .read()
        .ok()
        .map(|g| g.clone())
        .unwrap_or_default();
    let res = match st.plan_store.write() {
        Ok(mut guard) => guard.apply_ops(&ops, &sources, &st.data_dir),
        Err(_) => Err("plan store lock poisoned".to_string()),
    };
    match res {
        Ok(updated) => Json(updated).into_response(),
        Err(msg) => (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "bad_request", "detail": msg})),
        )
            .into_response(),
    }
}

async fn handle_plan_undo(State(st): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_allowed_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let res = match st.plan_store.write() {
        Ok(mut guard) => guard.undo(&st.data_dir),
        Err(_) => Err("plan store lock poisoned".to_string()),
    };
    match res {
        Ok(plan) => Json(plan).into_response(),
        Err(msg) => (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "bad_request", "detail": msg})),
        )
            .into_response(),
    }
}

async fn handle_plan_redo(State(st): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    if !is_allowed_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let res = match st.plan_store.write() {
        Ok(mut guard) => guard.redo(&st.data_dir),
        Err(_) => Err("plan store lock poisoned".to_string()),
    };
    match res {
        Ok(plan) => Json(plan).into_response(),
        Err(msg) => (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "bad_request", "detail": msg})),
        )
            .into_response(),
    }
}

async fn handle_save_selection(
    State(st): State<Arc<AppState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Response {
    if !is_allowed_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let Some(arr) = body.get("excluded").and_then(|x| x.as_array()) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "bad_request", "detail": "expected 'excluded' array"})),
        )
            .into_response();
    };
    let mut seen = HashSet::new();
    let mut cleaned: Vec<String> = Vec::new();
    for item in arr {
        if let Some(s) = item.as_str() {
            if seen.insert(s.to_string()) {
                cleaned.push(s.to_string());
            }
        }
    }
    let sidecar = st.clips_root.join(".aftermovie-selection.json");
    let payload = json!({"version": 1, "excluded": cleaned});
    let tmp = st
        .clips_root
        .join(format!(".aftermovie-selection.{}.tmp", std::process::id()));
    if let Ok(text) = serde_json::to_string_pretty(&payload) {
        if tokio::fs::write(&tmp, text).await.is_ok()
            && tokio::fs::rename(&tmp, &sidecar).await.is_ok()
        {
            return Json(json!({
                "ok": true,
                "sidecar": sidecar.to_string_lossy(),
                "filename": ".aftermovie-selection.json",
                "n_excluded": cleaned.len(),
            }))
            .into_response();
        }
        let _ = tokio::fs::remove_file(&tmp).await;
    }
    StatusCode::INTERNAL_SERVER_ERROR.into_response()
}

/// Transparent streaming reverse-proxy to the co-launched Python `SelectionService`
/// for ML/librosa/render/MTP endpoints (`/api/plan*`, `/api/render*`, `/api/import*`, etc.).
async fn proxy_to_python(State(st): State<Arc<AppState>>, req: Request<Body>) -> Response {
    if req.method() == Method::POST && !is_allowed_origin(req.headers()) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let Some(ref base) = st.python_backend else {
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({"error": "python_backend_not_configured"})),
        )
            .into_response();
    };
    let path_and_query = req
        .uri()
        .path_and_query()
        .map(|pq| pq.as_str())
        .unwrap_or("/");
    let url = format!("{base}{path_and_query}");
    let method = reqwest::Method::from_bytes(req.method().as_str().as_bytes())
        .unwrap_or(reqwest::Method::GET);

    let mut builder = st.http_client.request(method, &url);
    for (k, v) in req.headers() {
        if k == header::HOST || k == header::CONNECTION {
            continue;
        }
        if let Ok(val) = reqwest::header::HeaderValue::from_bytes(v.as_bytes()) {
            builder = builder.header(k.as_str(), val);
        }
    }
    let body_bytes = match axum::body::to_bytes(req.into_body(), 160 * 1024 * 1024).await {
        Ok(b) => b,
        Err(_) => return StatusCode::PAYLOAD_TOO_LARGE.into_response(),
    };
    if !body_bytes.is_empty() {
        builder = builder.body(body_bytes);
    }

    match builder.send().await {
        Ok(up) => {
            let status = StatusCode::from_u16(up.status().as_u16())
                .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
            let mut resp_builder = Response::builder().status(status);
            for (k, v) in up.headers() {
                if k == header::TRANSFER_ENCODING || k == header::CONNECTION {
                    continue;
                }
                if let Ok(hv) = HeaderValue::from_bytes(v.as_bytes()) {
                    resp_builder = resp_builder.header(k.as_str(), hv);
                }
            }
            let stream = up.bytes_stream();
            resp_builder
                .body(Body::from_stream(stream))
                .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
        }
        Err(e) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({"error": "backend_unreachable", "detail": e.to_string()})),
        )
            .into_response(),
    }
}

fn build_router(state: Arc<AppState>) -> Router {
    Router::new()
        .route("/", get(handle_index))
        .route("/index.html", get(handle_index))
        .route("/api/engine", get(handle_engine))
        .route("/api/sources", get(handle_sources))
        .route("/api/selection", post(handle_save_selection))
        .route("/api/plan", get(handle_plan_get))
        .route("/api/plan/generate", post(handle_plan_generate))
        .route("/api/plan/edit", post(handle_plan_edit))
        .route("/api/plan/undo", post(handle_plan_undo))
        .route("/api/plan/redo", post(handle_plan_redo))
        .route("/api/lut/{name}", get(handle_lut))
        .route("/api/media/clip", get(handle_media_clip))
        .route("/api/media/song", get(handle_media_song))
        .route("/api/media/filmstrip", get(handle_media_filmstrip))
        .route("/api/media/waveform", get(handle_media_waveform))
        .route("/api/preview/segment", get(handle_preview_segment))
        .route("/api/preview/still", get(handle_preview_still))
        .route("/api/preview/prefetch", post(handle_preview_prefetch))
        .route("/api/preview/stabilize-curve", get(handle_preview_stabilize_curve))
        .route("/api/preview/prefetch-curves", post(handle_preview_prefetch_curves))
        .route("/api/preview/status", get(handle_preview_status))
        .route("/thumbs/{filename}", get(handle_thumb))
        .route("/api/{*rest}", any(proxy_to_python))
        .route("/{name}", get(handle_static_asset))
        .with_state(state)
}

#[tokio::main]
async fn main() {
    let args = Args::parse();

    // Direct CLI subcommand modes: `stabilize` and `render-plan`.
    match args.cmd {
        Some(Cmd::Stabilize {
            src,
            out,
            start,
            duration,
            mode,
            width,
            height,
            fps,
            bitrate,
        }) => {
            let dur_s = duration
                .filter(|d| *d > 0.05)
                .or_else(|| mp4_probe::quick_probe_mp4(&src).duration_s)
                .unwrap_or(30.0);
            let use_vt = cfg!(target_os = "macos");
            let ok = stabilize::stabilize_segment_with_opts(
                &src,
                &out,
                start.max(0.0),
                dur_s.max(0.1),
                &mode,
                width.max(16),
                height.max(16),
                fps.clamp(12, 120),
                &bitrate,
                use_vt,
            )
            .await;
            if ok {
                std::process::exit(0);
            } else {
                eprintln!("aftermovie-editor stabilize failed for {}", src.display());
                std::process::exit(1);
            }
        }
        Some(Cmd::RenderPlan {
            plan,
            out,
            width,
            height,
            fps,
            bitrate,
            lut,
            song,
            song_start,
            audio_mix,
            workers,
        }) => {
            let default_w = std::thread::available_parallelism()
                .map(|n| (n.get() / 2).clamp(2, 6))
                .unwrap_or(2);
            let opts = render_worker::RenderPlanOpts {
                plan_path: plan,
                output_path: out,
                width: width.max(64),
                height: height.max(64),
                fps: fps.clamp(12, 120),
                bitrate,
                lut_path: lut,
                song_path: song,
                song_start_s: song_start.max(0.0),
                audio_mix,
                workers: workers.unwrap_or(default_w),
                use_videotoolbox: cfg!(target_os = "macos"),
            };
            match render_worker::run_render_plan(opts).await {
                Ok(()) => std::process::exit(0),
                Err(e) => {
                    eprintln!("aftermovie-editor render-plan failed: {e}");
                    std::process::exit(1);
                }
            }
        }
        None => {}
    }

    let clips_arg = args.clips.unwrap_or_else(|| {
        eprintln!("error: --clips <PATH> is required in server mode");
        std::process::exit(2);
    });
    let static_arg = args.static_dir.unwrap_or_else(|| {
        eprintln!("error: --static-dir <PATH> is required in server mode");
        std::process::exit(2);
    });

    let clips_root = clips_arg.canonicalize().unwrap_or(clips_arg);
    let static_dir = static_arg.canonicalize().unwrap_or(static_arg);
    let data_dir = args.data_dir.unwrap_or_else(default_data_dir);
    let thumbs_dir = thumbs::default_thumbs_dir(&data_dir);
    let lut_dirs = lut::default_lut_search_dirs(&static_dir, &data_dir);
    let workers = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4);

    let preview = Arc::new(preview::PreviewEngine::new(
        &data_dir,
        workers,
        args.python_bin,
    ));

    let state = Arc::new(AppState {
        clips_root,
        static_dir,
        data_dir,
        thumbs_dir,
        song_path: RwLock::new(args.song),
        thumb_index: RwLock::new(HashMap::new()),
        thumb_sem: Arc::new(Semaphore::new(workers.clamp(2, 8))),
        preview,
        plan_store: RwLock::new(plan_engine::PlanStore::default()),
        sources_cache: RwLock::new(Vec::new()),
        waveforms: waveform::WaveformCache::default(),
        luts: lut::LutCache::default(),
        lut_dirs,
        python_backend: args.python_backend,
        http_client: reqwest::Client::builder()
            .no_proxy()
            .build()
            .expect("reqwest client"),
        workers,
    });

    let app = build_router(state);
    let addr = SocketAddr::from(([127, 0, 0, 1], args.port));
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .expect("bind loopback port");
    let local_addr = listener.local_addr().expect("local addr");
    // Emit a machine-readable READY line so Python `aftermovie select` knows
    // the exact bound port immediately (even with --port 0).
    println!("READY http://{}", local_addr);
    axum::serve(listener, app).await.expect("axum serve");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn origin_guard_allows_only_loopback() {
        let mut h = HeaderMap::new();
        assert!(is_allowed_origin(&h));

        for ok in [
            "http://localhost:8765",
            "http://127.0.0.1:8765",
            "https://localhost",
            "http://[::1]:8765",
        ] {
            h.insert(header::ORIGIN, HeaderValue::from_static(ok));
            assert!(is_allowed_origin(&h), "expected allowed: {ok}");
        }
        for bad in [
            "http://evil.example",
            "http://localhost.evil.com",
            "https://127.0.0.1.evil.com",
            "ftp://localhost",
        ] {
            h.insert(header::ORIGIN, HeaderValue::from_static(bad));
            assert!(!is_allowed_origin(&h), "expected rejected: {bad}");
        }
    }
}
