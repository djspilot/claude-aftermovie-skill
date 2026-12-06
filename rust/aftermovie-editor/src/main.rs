//! Native Rust realtime editing & playback server (`axum` + `tokio` + `rayon`) for `aftermovie select`.
//!
//! Handles all realtime-critical editor & playback paths natively in Rust:
//!   - Instant static asset serving (`/`, `/app.js`, `/style.css`)
//!   - Parallel source folder scanning + pure-Rust MP4 `HMMT`/HDR/`mvhd` probing (`/api/sources`)
//!   - Sub-millisecond in-memory Plan mutation engine + 50-step Undo/Redo + atomic disk persist
//!     (`/api/plan`, `/api/plan/edit`, `/api/plan/undo`, `/api/plan/redo`)
//!   - Background H.264 short-GOP edit-proxy pipeline & 8-frame filmstrip generator
//!     (`/api/media/proxy`, `/api/proxies/warm`, `/api/proxies/status`, `/api/media/filmstrip`)
//!   - Fast native song waveform peak extractor (`/api/media/waveform`)
//!   - Parallel thumbnail cache (`/thumbs/{filename}`) & zero-blocking HTTP `Range` streaming
//!     (`/api/media/clip`, `/api/media/song`)
//!   - Atomic sidecar persistence (`/api/selection`)
//!
//! Heavy ML/librosa/render/MTP endpoints (`/api/plan/generate`, `/api/render*`, `/api/status/*`,
//! `/api/song*`, `/api/import*`, `/api/options`) proxy seamlessly over loopback to the
//! co-launched Python `SelectionService` worker.

mod media;
mod mp4_probe;
mod plan_engine;
mod proxies;
mod thumbs;
mod waveform;

use axum::body::Body;
use axum::extract::{Path as AxumPath, Query, State};
use axum::http::{header, HeaderMap, HeaderName, HeaderValue, Method, Request, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{any, get, post};
use axum::{Json, Router};
use clap::Parser;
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

#[derive(Parser, Debug)]
#[command(name = "aftermovie-editor", version = "0.10.0")]
struct Args {
    /// Folder containing source clips & photos.
    #[arg(long)]
    clips: PathBuf,
    /// Local loopback port to bind (0 = ephemeral).
    #[arg(long, default_value_t = 8765)]
    port: u16,
    /// Directory containing index.html, app.js, style.css.
    #[arg(long)]
    static_dir: PathBuf,
    /// Optional default song path.
    #[arg(long)]
    song: Option<PathBuf>,
    /// Optional loopback URL of the Python SelectionService backend (e.g. http://127.0.0.1:49152).
    #[arg(long)]
    python_backend: Option<String>,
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
    sources_cache: RwLock<Vec<plan_engine::SourceMeta>>,
    plan_store: RwLock<plan_engine::PlanStore>,
    proxies: proxies::ProxyManager,
    waveforms: waveform::WaveformCache,
    thumb_sem: Arc<Semaphore>,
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
struct WaveformQuery {
    buckets: Option<usize>,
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
        authority
            .split(']')
            .next()
            .map(|h| format!("{h}]"))
            .unwrap_or_default()
    } else {
        authority.split(':').next().unwrap_or("").to_string()
    };
    matches!(host.as_str(), "localhost" | "127.0.0.1" | "[::1]")
}

fn resolve_allowed_clip(st: &AppState, raw: &str) -> Result<PathBuf, StatusCode> {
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

async fn resolve_active_song(st: &AppState) -> Option<PathBuf> {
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

/// Ensure Rust's in-memory PlanStore is hydrated (fetches once from Python backend if empty)
/// and triggers non-blocking H.264 proxy warming for the plan's clips.
async fn ensure_plan_loaded(st: &AppState) -> Option<Value> {
    if let Ok(guard) = st.plan_store.read() {
        if let Some(active) = guard.get_active() {
            return Some(active);
        }
    }
    let base = st.python_backend.as_ref()?;
    let resp = st
        .http_client
        .get(format!("{base}/api/plan"))
        .timeout(std::time::Duration::from_millis(1200))
        .send()
        .await
        .ok()?;
    if !resp.status().is_success() {
        return None;
    }
    let plan = resp.json::<Value>().await.ok()?;
    let video_paths = {
        let Ok(mut guard) = st.plan_store.write() else {
            return Some(plan);
        };
        guard.set_active(plan);
        guard.unique_video_paths()
    };
    if !video_paths.is_empty() {
        st.proxies
            .warm_paths(video_paths.into_iter().map(PathBuf::from).collect());
    }
    st.plan_store.read().ok().and_then(|g| g.get_active())
}

async fn handle_engine(State(st): State<Arc<AppState>>) -> Json<Value> {
    Json(json!({
        "engine": "rust",
        "version": env!("CARGO_PKG_VERSION"),
        "workers": st.workers,
        "realtime": true,
        "features": ["plan_engine", "h264_proxies", "filmstrip", "waveform"],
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

/// Parallel native Rust source scan + streaming MP4 `HMMT`/HDR/`mvhd` box probe (`rayon`).
async fn handle_sources(State(st): State<Arc<AppState>>) -> Response {
    let clips_root = st.clips_root.clone();
    let st_clone = st.clone();

    // Hydrate plan store if needed so `in_plan` badges reflect live RAM state.
    let _ = ensure_plan_loaded(&st).await;
    let plan_sources = st
        .plan_store
        .read()
        .map(|g| g.plan_source_paths())
        .unwrap_or_default();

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

        let meta_cache: Vec<plan_engine::SourceMeta> = rows
            .iter()
            .map(|r| plan_engine::SourceMeta {
                path: r.path.clone(),
                selected: r.selected,
                duration_s: r.duration_s,
                captured_at: r.captured_at,
            })
            .collect();

        if let Ok(mut idx) = st_clone.thumb_index.write() {
            *idx = new_index;
        }
        if let Ok(mut sc) = st_clone.sources_cache.write() {
            *sc = meta_cache;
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

// ---- Native Rust Realtime Plan Endpoints -----------------------------------

async fn handle_get_plan(State(st): State<Arc<AppState>>) -> Response {
    match ensure_plan_loaded(&st).await {
        Some(plan) => Json(plan).into_response(),
        None => (StatusCode::NOT_FOUND, Json(json!({"error": "no_plan"}))).into_response(),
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
    let Some(ops) = body.get("ops").and_then(|v| v.as_array()) else {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "bad_request", "detail": "expected 'ops' array"})),
        )
            .into_response();
    };
    if ensure_plan_loaded(&st).await.is_none() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "bad_request", "detail": "No plan exists yet — generate a plan first."})),
        )
            .into_response();
    }
    let sources = st
        .sources_cache
        .read()
        .map(|g| g.clone())
        .unwrap_or_default();
    let result = {
        let Ok(mut store) = st.plan_store.write() else {
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        };
        store.apply_ops(ops, &sources, &st.data_dir)
    };
    match result {
        Ok(plan) => {
            // Warm edit-proxies for any newly added/swapped clips in the background.
            if let Ok(guard) = st.plan_store.read() {
                let vids = guard.unique_video_paths();
                if !vids.is_empty() {
                    st.proxies
                        .warm_paths(vids.into_iter().map(PathBuf::from).collect());
                }
            }
            Json(plan).into_response()
        }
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
    let result = {
        let Ok(mut store) = st.plan_store.write() else {
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        };
        store.undo(&st.data_dir)
    };
    match result {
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
    let result = {
        let Ok(mut store) = st.plan_store.write() else {
            return StatusCode::INTERNAL_SERVER_ERROR.into_response();
        };
        store.redo(&st.data_dir)
    };
    match result {
        Ok(plan) => Json(plan).into_response(),
        Err(msg) => (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "bad_request", "detail": msg})),
        )
            .into_response(),
    }
}

/// Proxy `POST /api/plan/generate` to Python ML/librosa scorer, then immediately
/// ingest the new plan into Rust's RAM PlanStore & warm H.264 edit-proxies.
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
    match st
        .http_client
        .post(format!("{base}/api/plan/generate"))
        .json(&body)
        .send()
        .await
    {
        Ok(up) => {
            let status = StatusCode::from_u16(up.status().as_u16())
                .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
            let Ok(mut val) = up.json::<Value>().await else {
                return (status, Json(json!({"error": "invalid_backend_json"}))).into_response();
            };
            if status.is_success() {
                if let Some(plan) = val.get("plan").cloned() {
                    let vids = {
                        let Ok(mut store) = st.plan_store.write() else {
                            return (status, Json(val)).into_response();
                        };
                        store.set_active(plan);
                        if let Some(decorated) = store.get_active() {
                            if let Some(obj) = val.as_object_mut() {
                                obj.insert("plan".to_string(), decorated);
                            }
                        }
                        store.unique_video_paths()
                    };
                    if !vids.is_empty() {
                        st.proxies
                            .warm_paths(vids.into_iter().map(PathBuf::from).collect());
                    }
                }
            }
            (status, Json(val)).into_response()
        }
        Err(e) => (
            StatusCode::BAD_GATEWAY,
            Json(json!({"error": "backend_unreachable", "detail": e.to_string()})),
        )
            .into_response(),
    }
}

// ---- Native Rust H.264 Proxy, Filmstrip & Waveform Endpoints ---------------

async fn handle_media_proxy(
    State(st): State<Arc<AppState>>,
    Query(q): Query<ClipQuery>,
    headers: HeaderMap,
) -> Response {
    let Some(raw) = q.path else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "missing path"}))).into_response();
    };
    let target = match resolve_allowed_clip(&st, &raw) {
        Ok(p) => p,
        Err(code) => return (code, Json(json!({"error": "forbidden"}))).into_response(),
    };
    let (stream_path, kind_hdr) = match st.proxies.get_ready_or_enqueue(&target) {
        Some(proxy_path) => (proxy_path, "proxy"),
        None => (target, "raw"),
    };
    let mut resp = media::serve_media_range(&stream_path, &headers).await;
    resp.headers_mut().insert(
        HeaderName::from_static("x-aftermovie-media"),
        HeaderValue::from_static(kind_hdr),
    );
    resp
}

async fn handle_proxies_warm(
    State(st): State<Arc<AppState>>,
    headers: HeaderMap,
    body: Option<Json<Value>>,
) -> Response {
    if !is_allowed_origin(&headers) {
        return StatusCode::FORBIDDEN.into_response();
    }
    let mut paths: Vec<PathBuf> = Vec::new();
    if let Some(Json(val)) = body {
        if let Some(arr) = val.get("paths").and_then(|v| v.as_array()) {
            for item in arr {
                if let Some(s) = item.as_str() {
                    if let Ok(resolved) = resolve_allowed_clip(&st, s) {
                        paths.push(resolved);
                    }
                }
            }
        }
    }
    if paths.is_empty() {
        let _ = ensure_plan_loaded(&st).await;
        if let Ok(guard) = st.plan_store.read() {
            for s in guard.unique_video_paths() {
                if let Ok(resolved) = resolve_allowed_clip(&st, &s) {
                    paths.push(resolved);
                }
            }
        }
    }
    Json(st.proxies.warm_paths(paths)).into_response()
}

async fn handle_proxies_status(State(st): State<Arc<AppState>>) -> Json<Value> {
    Json(st.proxies.status())
}

async fn handle_media_filmstrip(
    State(st): State<Arc<AppState>>,
    Query(q): Query<ClipQuery>,
) -> Response {
    let Some(raw) = q.path else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "missing path"}))).into_response();
    };
    let target = match resolve_allowed_clip(&st, &raw) {
        Ok(p) => p,
        Err(code) => return (code, Json(json!({"error": "forbidden"}))).into_response(),
    };
    let dur = st
        .sources_cache
        .read()
        .ok()
        .and_then(|list| {
            let s = target.to_string_lossy();
            list.iter().find(|m| m.path == s).and_then(|m| m.duration_s)
        })
        .or_else(|| mp4_probe::quick_probe_mp4(&target).duration_s);

    match st.proxies.get_or_build_filmstrip(&target, dur).await {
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
    let Some(song) = resolve_active_song(&st).await else {
        return (StatusCode::NOT_FOUND, Json(json!({"error": "no_song"}))).into_response();
    };
    let buckets = q.buckets.unwrap_or(360);
    match st.waveforms.get_or_extract(&song, buckets).await {
        Some(data) => Json(data).into_response(),
        None => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({"error": "waveform_failed"})),
        )
            .into_response(),
    }
}

// ---- Existing Fast Native Media & Sidecar Endpoints ------------------------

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

async fn handle_media_clip(
    State(st): State<Arc<AppState>>,
    Query(q): Query<ClipQuery>,
    headers: HeaderMap,
) -> Response {
    let Some(raw) = q.path else {
        return (StatusCode::BAD_REQUEST, Json(json!({"error": "missing path"}))).into_response();
    };
    match resolve_allowed_clip(&st, &raw) {
        Ok(target) => media::serve_media_range(&target, &headers).await,
        Err(code) => (code, Json(json!({"error": "forbidden"}))).into_response(),
    }
}

async fn handle_media_song(State(st): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    match resolve_active_song(&st).await {
        Some(p) => media::serve_media_range(&p, &headers).await,
        None => StatusCode::NOT_FOUND.into_response(),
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
/// for ML/librosa/render/MTP endpoints (`/api/render*`, `/api/import*`, `/api/options`, etc.).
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
        .route("/api/plan", get(handle_get_plan))
        .route("/api/plan/edit", post(handle_plan_edit))
        .route("/api/plan/undo", post(handle_plan_undo))
        .route("/api/plan/redo", post(handle_plan_redo))
        .route("/api/plan/generate", post(handle_plan_generate))
        .route("/api/media/clip", get(handle_media_clip))
        .route("/api/media/proxy", get(handle_media_proxy))
        .route("/api/media/filmstrip", get(handle_media_filmstrip))
        .route("/api/media/waveform", get(handle_media_waveform))
        .route("/api/media/song", get(handle_media_song))
        .route("/api/proxies/warm", post(handle_proxies_warm))
        .route("/api/proxies/status", get(handle_proxies_status))
        .route("/thumbs/{filename}", get(handle_thumb))
        .route("/api/{*rest}", any(proxy_to_python))
        .route("/{name}", get(handle_static_asset))
        .with_state(state)
}

#[tokio::main]
async fn main() {
    let args = Args::parse();
    let clips_root = args
        .clips
        .canonicalize()
        .unwrap_or_else(|_| args.clips.clone());
    let static_dir = args
        .static_dir
        .canonicalize()
        .unwrap_or_else(|_| args.static_dir.clone());
    let data_dir = args.data_dir.unwrap_or_else(default_data_dir);
    let thumbs_dir = thumbs::default_thumbs_dir(&data_dir);
    let workers = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4);

    let proxies = proxies::ProxyManager::new(&data_dir, workers.clamp(2, 6));
    let state = Arc::new(AppState {
        clips_root,
        static_dir,
        data_dir,
        thumbs_dir,
        song_path: RwLock::new(args.song),
        thumb_index: RwLock::new(HashMap::new()),
        sources_cache: RwLock::new(Vec::new()),
        plan_store: RwLock::new(plan_engine::PlanStore::default()),
        proxies,
        waveforms: waveform::WaveformCache::default(),
        thumb_sem: Arc::new(Semaphore::new(workers.clamp(2, 8))),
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
