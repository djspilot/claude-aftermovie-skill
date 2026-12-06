//! Native Rust H.264 short-GOP edit-proxy pipeline & 8-frame filmstrip generator.
//!
//! Raw 4K 10-bit HEVC GoPro/iPhone clips stall browser `<video>` seeking for
//! 500–2000ms per cut. This pipeline transcodes clips in the background into
//! fast-seek 540p H.264 (`-g 15`, `yuv420p`, `+faststart`) proxies cached under
//! `<data_dir>/proxies/<sha1>.mp4` — using Apple Silicon `h264_videotoolbox`
//! automatically on macOS (falling back to `libx264 -preset ultrafast`).

use crate::thumbs;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use tokio::process::Command;
use tokio::sync::Semaphore;

static TMP_SEQ: AtomicU64 = AtomicU64::new(1);

#[derive(Clone)]
pub struct ProxyManager {
    proxies_dir: PathBuf,
    filmstrips_dir: PathBuf,
    sem: Arc<Semaphore>,
    in_flight: Arc<Mutex<HashSet<String>>>,
    tracked: Arc<Mutex<Vec<PathBuf>>>,
}

impl ProxyManager {
    pub fn new(data_dir: &Path, concurrency: usize) -> Self {
        Self {
            proxies_dir: data_dir.join("proxies"),
            filmstrips_dir: data_dir.join("filmstrips"),
            sem: Arc::new(Semaphore::new(concurrency.clamp(2, 6))),
            in_flight: Arc::new(Mutex::new(HashSet::new())),
            tracked: Arc::new(Mutex::new(Vec::new())),
        }
    }

    pub fn proxy_file_for(&self, src: &Path) -> (String, PathBuf) {
        let key = thumbs::thumb_cache_key(src);
        let dest = self.proxies_dir.join(format!("{key}.mp4"));
        (key, dest)
    }

    #[cfg(test)]
    pub fn is_ready(&self, src: &Path) -> bool {
        let (_key, dest) = self.proxy_file_for(src);
        is_valid_media_file(&dest)
    }

    /// Return the cached proxy path immediately if ready; otherwise trigger a
    /// non-blocking background transcode and return `None` so callers can stream
    /// the original clip without ever blocking playback.
    pub fn get_ready_or_enqueue(&self, src: &Path) -> Option<PathBuf> {
        let (key, dest) = self.proxy_file_for(src);
        if is_valid_media_file(&dest) {
            return Some(dest);
        }
        self.spawn_transcode(src.to_path_buf(), key, dest);
        None
    }

    /// Enqueue background proxy generation for a batch of clips (e.g. active plan).
    pub fn warm_paths(&self, paths: Vec<PathBuf>) -> Value {
        let mut unique: Vec<PathBuf> = Vec::new();
        let mut seen = HashSet::new();
        for p in paths {
            if p.is_file() && seen.insert(p.clone()) {
                unique.push(p);
            }
        }
        if let Ok(mut guard) = self.tracked.lock() {
            *guard = unique.clone();
        }
        let mut ready = 0usize;
        let mut queued = 0usize;
        for p in &unique {
            let (key, dest) = self.proxy_file_for(p);
            if is_valid_media_file(&dest) {
                ready += 1;
            } else {
                self.spawn_transcode(p.clone(), key, dest);
                queued += 1;
            }
        }
        json!({
            "total": unique.len(),
            "ready": ready,
            "queued": queued,
        })
    }

    /// Report live readiness across tracked plan clips.
    pub fn status(&self) -> Value {
        let tracked = self
            .tracked
            .lock()
            .map(|g| g.clone())
            .unwrap_or_default();
        let in_flight = self
            .in_flight
            .lock()
            .map(|g| g.clone())
            .unwrap_or_default();

        let mut ready = 0usize;
        let mut building = 0usize;
        let mut items: HashMap<String, &'static str> = HashMap::new();
        for p in &tracked {
            let (key, dest) = self.proxy_file_for(p);
            let state = if is_valid_media_file(&dest) {
                ready += 1;
                "ready"
            } else if in_flight.contains(&key) {
                building += 1;
                "building"
            } else {
                "pending"
            };
            items.insert(p.to_string_lossy().to_string(), state);
        }
        json!({
            "total": tracked.len(),
            "ready": ready,
            "in_progress": building,
            "items": items,
        })
    }

    fn spawn_transcode(&self, src: PathBuf, key: String, dest: PathBuf) {
        {
            let Ok(mut guard) = self.in_flight.lock() else {
                return;
            };
            if !guard.insert(key.clone()) {
                return; // already encoding this clip
            }
        }
        let mgr = self.clone();
        tokio::spawn(async move {
            let _permit = mgr.sem.acquire().await;
            if !is_valid_media_file(&dest) {
                let _ = transcode_proxy(&src, &dest, &mgr.proxies_dir, &key).await;
            }
            if let Ok(mut guard) = mgr.in_flight.lock() {
                guard.remove(&key);
            }
        });
    }

    /// Generate or fetch an 8-frame horizontal JPEG contact strip for Inspector scrubbing.
    pub async fn get_or_build_filmstrip(&self, src: &Path, duration_s: Option<f64>) -> Option<Vec<u8>> {
        let key = thumbs::thumb_cache_key(src);
        let dest = self.filmstrips_dir.join(format!("{key}.jpg"));
        if let Ok(bytes) = tokio::fs::read(&dest).await {
            if bytes.len() > 200 {
                return Some(bytes);
            }
        }

        let _permit = self.sem.acquire().await.ok()?;
        if let Ok(bytes) = tokio::fs::read(&dest).await {
            if bytes.len() > 200 {
                return Some(bytes);
            }
        }

        let _ = tokio::fs::create_dir_all(&self.filmstrips_dir).await;
        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp = self
            .filmstrips_dir
            .join(format!(".{key}.{}.{seq}.tmp.jpg", std::process::id()));
        let dur = duration_s.unwrap_or(4.0).max(0.8);
        let fps = (8.0 / dur).clamp(0.15, 10.0);
        let vf = format!(
            "fps={fps:.4},scale=120:68:force_original_aspect_ratio=decrease,pad=120:68:(ow-iw)/2:(oh-ih)/2:black,tile=8x1"
        );
        let ok = Command::new("ffmpeg")
            .args(["-y", "-v", "error", "-i"])
            .arg(src)
            .args(["-frames:v", "1", "-vf", &vf, "-q:v", "5"])
            .arg(&tmp)
            .output()
            .await
            .map(|o| o.status.success() && is_valid_media_file(&tmp))
            .unwrap_or(false);

        if ok {
            let _ = tokio::fs::rename(&tmp, &dest).await;
            return tokio::fs::read(&dest).await.ok();
        }
        let _ = tokio::fs::remove_file(&tmp).await;
        None
    }
}

fn is_valid_media_file(p: &Path) -> bool {
    std::fs::metadata(p).map(|m| m.is_file() && m.len() > 512).unwrap_or(false)
}

async fn transcode_proxy(src: &Path, dest: &Path, dir: &Path, key: &str) -> bool {
    let _ = tokio::fs::create_dir_all(dir).await;
    let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = dir.join(format!(".{key}.{}.{seq}.tmp.mp4", std::process::id()));
    let vf = "scale=w='min(960,iw)':h='min(540,ih)':force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p";

    #[cfg(target_os = "macos")]
    {
        let hw_ok = run_ffmpeg_proxy(
            src,
            &tmp,
            vf,
            &["-c:v", "h264_videotoolbox", "-b:v", "2200k", "-g", "15"],
        )
        .await;
        if hw_ok {
            let _ = tokio::fs::rename(&tmp, dest).await;
            return true;
        }
        let _ = tokio::fs::remove_file(&tmp).await;
    }

    let sw_ok = run_ffmpeg_proxy(
        src,
        &tmp,
        vf,
        &[
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-crf",
            "25",
            "-g",
            "15",
            "-keyint_min",
            "15",
        ],
    )
    .await;

    if sw_ok {
        let _ = tokio::fs::rename(&tmp, dest).await;
        return true;
    }
    let _ = tokio::fs::remove_file(&tmp).await;
    false
}

async fn run_ffmpeg_proxy(src: &Path, out: &Path, vf: &str, vcodec_args: &[&str]) -> bool {
    let mut cmd = Command::new("ffmpeg");
    cmd.args(["-y", "-v", "error", "-i"])
        .arg(src)
        .args(["-vf", vf])
        .args(vcodec_args)
        .args([
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
        ])
        .arg(out);

    match cmd.output().await {
        Ok(res) => res.status.success() && is_valid_media_file(out),
        Err(_) => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn proxy_status_starts_empty_and_computes_stable_key() {
        let tmp = std::env::temp_dir().join("aftermovie_proxy_unit_test");
        let _ = std::fs::create_dir_all(&tmp);
        let sample = tmp.join("dummy.mp4");
        std::fs::write(&sample, vec![0u8; 1024]).unwrap();

        let mgr = ProxyManager::new(&tmp, 2);
        assert!(!mgr.is_ready(&sample));
        let st = mgr.status();
        assert_eq!(st["total"], json!(0));
        assert_eq!(st["ready"], json!(0));

        let (k1, p1) = mgr.proxy_file_for(&sample);
        let (k2, p2) = mgr.proxy_file_for(&sample);
        assert_eq!(k1, k2);
        assert_eq!(p1, p2);
        assert!(p1.to_string_lossy().ends_with(".mp4"));

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
