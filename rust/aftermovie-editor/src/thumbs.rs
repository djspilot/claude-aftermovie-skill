//! Parallel thumbnail cache & extraction, sharing the exact same SHA-1 keys and
//! `~/.skills-data/aftermovie/thumbs/` directory as Python `select/thumbnails.py`.

use sha1::{Digest, Sha1};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::UNIX_EPOCH;
use tokio::process::Command;
use tokio::sync::Semaphore;

const THUMB_W: u32 = 320;

/// Compute the exact same 16-hex SHA-1 cache key as Python `thumbnails._cache_key`.
pub fn thumb_cache_key(path: &Path) -> String {
    let resolved = path.canonicalize().unwrap_or_else(|_| path.to_path_buf());
    let (mtime_ns, size) = match std::fs::metadata(&resolved) {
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
    };
    let seed = format!("{}|{}|{}", resolved.display(), mtime_ns, size);
    let mut hasher = Sha1::new();
    hasher.update(seed.as_bytes());
    let digest = hasher.finalize();
    hex::encode(&digest[..8])
}

/// Fetch cached thumbnail bytes or extract asynchronously via `ffmpeg` (bounded by `sem`).
pub async fn get_or_extract_thumb(
    src: &Path,
    key: &str,
    cache_dir: &Path,
    sem: Arc<Semaphore>,
) -> Option<Vec<u8>> {
    let cached = cache_dir.join(format!("{key}.jpg"));
    if let Ok(bytes) = tokio::fs::read(&cached).await {
        if !bytes.is_empty() {
            return Some(bytes);
        }
    }

    let _permit = sem.acquire().await.ok()?;
    // Double-check after acquiring permit (another concurrent request may have written it).
    if let Ok(bytes) = tokio::fs::read(&cached).await {
        if !bytes.is_empty() {
            return Some(bytes);
        }
    }

    let _ = tokio::fs::create_dir_all(cache_dir).await;
    let tmp = cache_dir.join(format!(".{key}.{}.tmp.jpg", std::process::id()));
    let vf = format!("scale={THUMB_W}:-2:force_original_aspect_ratio=decrease");

    // Try fast seek at 0.5s first (skips black first frames), then fall back to 0.0s.
    let ok = run_ffmpeg_thumb(src, &tmp, &vf, Some("0.5")).await
        || run_ffmpeg_thumb(src, &tmp, &vf, None).await;
    if !ok {
        let _ = tokio::fs::remove_file(&tmp).await;
        return None;
    }
    let _ = tokio::fs::rename(&tmp, &cached).await;
    tokio::fs::read(&cached).await.ok()
}

async fn run_ffmpeg_thumb(src: &Path, out: &Path, vf: &str, seek: Option<&str>) -> bool {
    let mut cmd = Command::new("ffmpeg");
    cmd.arg("-y").arg("-v").arg("error");
    if let Some(s) = seek {
        cmd.arg("-ss").arg(s);
    }
    cmd.arg("-i")
        .arg(src)
        .arg("-frames:v")
        .arg("1")
        .arg("-vf")
        .arg(vf)
        .arg("-q:v")
        .arg("4")
        .arg(out);
    match cmd.output().await {
        Ok(res) => res.status.success() && out.metadata().map(|m| m.len() > 100).unwrap_or(false),
        Err(_) => false,
    }
}

pub fn default_thumbs_dir(data_dir: &Path) -> PathBuf {
    data_dir.join("thumbs")
}
