//! 100% Native Rust 2-Pass GoPro Quik / HyperSmooth Video Stabilizer (`rayon`).
//!
//! Computes accurate per-frame camera shake `(dx, dy, d_angle)` using multi-core
//! coarse-to-fine patch block matching with median/outlier-proof similarity fitting,
//! smooths the cumulative camera trajectory with an edge-safe Gaussian gimbal filter,
//! and produces BOTH:
//!   1. `StabilizeCurve` (JSON): lightweight per-frame `[tx_pct, ty_pct, angle_rad]` +
//!      minimal adaptive `zoom` so the browser applies 60fps GPU stabilization directly
//!      onto the instant zero-wait video stream (NEVER freezes or goes blank!).
//!   2. `stabilize_segment_native`: pure-Rust multi-core bilinear affine warping piped
//!      directly into `ffmpeg` (`h264_videotoolbox` / `libx264`) for baked 480p proxy
//!      segments — zero Python subprocess, zero OpenCV startup overhead.

use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::process::Stdio;
use tokio::io::AsyncWriteExt;
use tokio::process::Command;

const TRACK_W: usize = 160;
const TRACK_H: usize = 90;
const TRACK_FPS: f32 = 25.0;

#[derive(Clone, Copy, Debug)]
pub struct StabPreset {
    pub sigma_s: f64,
    pub max_crop_frac: f64,
    pub rot_strength: f64,
    pub max_rot_rad: f64,
}

/// Compute the exact minimum zoom factor required so an output rectangle of aspect ratio
/// `aspect` (`W/H`) inverse-mapped by rotation `-angle_rad` and normalized shift `(tx_norm, ty_norm)`
/// stays strictly inside the source frame with zero black corners.
pub(crate) fn exact_crop_zoom(
    tx_norm: f64,
    ty_norm: f64,
    angle_rad: f64,
    aspect: f64,
    max_zoom: f64,
) -> f64 {
    let ar = aspect.clamp(0.5, 2.5);
    let s = angle_rad.sin().abs();
    let c = angle_rad.cos().abs();
    let denom_x = (1.0 - 2.0 * tx_norm.abs()).max(0.55);
    let denom_y = (1.0 - 2.0 * ty_norm.abs()).max(0.55);
    let zx = (c + s / ar) / denom_x;
    let zy = (c + s * ar) / denom_y;
    (zx.max(zy) * 1.015).clamp(1.0, max_zoom)
}

pub fn preset_for(mode: &str) -> Option<StabPreset> {
    match mode {
        "gentle" => Some(StabPreset {
            sigma_s: 0.38,
            max_crop_frac: 0.06,
            rot_strength: 0.70,
            max_rot_rad: 4.5_f64.to_radians(),
        }),
        "quik" => Some(StabPreset {
            sigma_s: 0.75,
            max_crop_frac: 0.11,
            rot_strength: 0.92,
            max_rot_rad: 7.5_f64.to_radians(),
        }),
        "locked" => Some(StabPreset {
            sigma_s: 1.25,
            max_crop_frac: 0.15,
            rot_strength: 0.98,
            max_rot_rad: 10.5_f64.to_radians(),
        }),
        "horizon" => Some(StabPreset {
            sigma_s: 1.0,
            max_crop_frac: 0.18,
            rot_strength: 1.0,
            max_rot_rad: std::f64::consts::PI,
        }),
        _ => None,
    }
}

/// Per-frame GPU-ready stabilization curve for a cut window.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct StabilizeCurve {
    pub mode: String,
    pub fps: f32,
    pub zoom: f32,
    /// Each frame: `[tx_pct, ty_pct, angle_rad]` where `tx_pct`/`ty_pct` are CSS
    /// percentages of stage width/height (e.g. `1.45` = `+1.45%`) and `angle_rad`
    /// is clockwise rotation in radians.
    pub frames: Vec<[f32; 3]>,
    /// Tracking source: `"gpmf_gyro"` (200Hz GoPro IMU) or `"optical_flow"`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
}

/// Estimate `(dx, dy, d_angle)` in pixels/radians between two `w x h` luma frames
/// using an interior grid of 12 textured patches with coarse-to-fine SAD matching
/// + sub-pixel refinement + median robust outlier rejection.
pub fn estimate_pair_motion(prev: &[u8], curr: &[u8], w: usize, h: usize) -> (f64, f64, f64) {
    let r: isize = 7;
    let max_shift: isize = 14;
    let margin = (r + max_shift + 2) as usize;
    if w <= margin * 2 || h <= margin * 2 {
        return (0.0, 0.0, 0.0);
    }

    let xs = [
        margin + (w - 2 * margin) / 8,
        margin + (w - 2 * margin) * 3 / 8,
        margin + (w - 2 * margin) * 5 / 8,
        margin + (w - 2 * margin) * 7 / 8,
    ];
    let ys = [
        margin + (h - 2 * margin) / 6,
        margin + (h - 2 * margin) / 2,
        margin + (h - 2 * margin) * 5 / 6,
    ];

    let mut vectors: Vec<(f64, f64, f64, f64)> = Vec::with_capacity(12);

    for &py in &ys {
        for &px in &xs {
            // Skip flat/textureless sky/wall patches so they don't inject noise.
            if !patch_has_texture(prev, w, px, py, r) {
                continue;
            }
            // Coarse search (step 2).
            let mut best_dx = 0isize;
            let mut best_dy = 0isize;
            let mut best_sad = u64::MAX;
            let mut dy = -max_shift;
            while dy <= max_shift {
                let mut dx = -max_shift;
                while dx <= max_shift {
                    let s = patch_sad(prev, curr, w, px, py, r, dx, dy, 2);
                    if s < best_sad {
                        best_sad = s;
                        best_dx = dx;
                        best_dy = dy;
                    }
                    dx += 2;
                }
                dy += 2;
            }
            // Fine search (step 1) around coarse optimum.
            let c_dx = best_dx;
            let c_dy = best_dy;
            best_sad = u64::MAX;
            for oy in -2..=2 {
                for ox in -2..=2 {
                    let dx = (c_dx + ox).clamp(-max_shift, max_shift);
                    let dy = (c_dy + oy).clamp(-max_shift, max_shift);
                    let s = patch_sad(prev, curr, w, px, py, r, dx, dy, 1);
                    if s < best_sad {
                        best_sad = s;
                        best_dx = dx;
                        best_dy = dy;
                    }
                }
            }

            // Sub-pixel parabolic refinement along X and Y.
            let sub_x = if best_dx > -max_shift && best_dx < max_shift {
                let sl = patch_sad(prev, curr, w, px, py, r, best_dx - 1, best_dy, 1) as f64;
                let sc = best_sad as f64;
                let sr = patch_sad(prev, curr, w, px, py, r, best_dx + 1, best_dy, 1) as f64;
                let denom = sl - 2.0 * sc + sr;
                if denom.abs() > 1e-6 {
                    (0.5 * (sl - sr) / denom).clamp(-0.5, 0.5)
                } else {
                    0.0
                }
            } else {
                0.0
            };
            let sub_y = if best_dy > -max_shift && best_dy < max_shift {
                let su = patch_sad(prev, curr, w, px, py, r, best_dx, best_dy - 1, 1) as f64;
                let sc = best_sad as f64;
                let sd = patch_sad(prev, curr, w, px, py, r, best_dx, best_dy + 1, 1) as f64;
                let denom = su - 2.0 * sc + sd;
                if denom.abs() > 1e-6 {
                    (0.5 * (su - sd) / denom).clamp(-0.5, 0.5)
                } else {
                    0.0
                }
            } else {
                0.0
            };

            vectors.push((
                px as f64,
                py as f64,
                best_dx as f64 + sub_x,
                best_dy as f64 + sub_y,
            ));
        }
    }

    if vectors.len() < 3 {
        return (0.0, 0.0, 0.0);
    }

    let mut us: Vec<f64> = vectors.iter().map(|v| v.2).collect();
    let mut vs: Vec<f64> = vectors.iter().map(|v| v.3).collect();
    let dx = median(&mut us);
    let dy = median(&mut vs);

    // Robust median rotation estimate around frame center.
    let cx = w as f64 * 0.5;
    let cy = h as f64 * 0.5;
    let mut angles: Vec<f64> = Vec::with_capacity(vectors.len());
    for &(px, py, u, v) in &vectors {
        let rx = px - cx;
        let ry = py - cy;
        let r2 = rx * rx + ry * ry;
        if r2 < 100.0 {
            continue;
        }
        let ru = u - dx;
        let rv = v - dy;
        let da = (rx * rv - ry * ru) / r2;
        if da.abs() < 0.25 {
            angles.push(da);
        }
    }
    let da = if angles.len() >= 3 {
        median(&mut angles)
    } else {
        0.0
    };

    // Guard against extreme occlusion spikes.
    if dx.abs() > (w as f64) * 0.16 || dy.abs() > (h as f64) * 0.16 || da.abs() > 0.18 {
        return (0.0, 0.0, 0.0);
    }
    (dx, dy, da)
}

#[inline]
fn patch_has_texture(img: &[u8], w: usize, px: usize, py: usize, r: isize) -> bool {
    let mut min_v = 255u8;
    let mut max_v = 0u8;
    let mut dy = -r;
    while dy <= r {
        let row = (py as isize + dy) as usize * w;
        let mut dx = -r;
        while dx <= r {
            let v = img[row + (px as isize + dx) as usize];
            if v < min_v {
                min_v = v;
            }
            if v > max_v {
                max_v = v;
            }
            dx += 3;
        }
        dy += 3;
    }
    (max_v - min_v) >= 18
}

#[inline]
#[allow(clippy::too_many_arguments)]
fn patch_sad(
    prev: &[u8],
    curr: &[u8],
    w: usize,
    px: usize,
    py: usize,
    r: isize,
    ox: isize,
    oy: isize,
    step: isize,
) -> u64 {
    let mut sum = 0u64;
    let mut dy = -r;
    while dy <= r {
        let pr = (py as isize + dy) as usize * w;
        let cr = (py as isize + dy + oy) as usize * w;
        let mut dx = -r;
        while dx <= r {
            let a = prev[pr + (px as isize + dx) as usize] as i32;
            let b = curr[cr + (px as isize + dx + ox) as usize] as i32;
            sum += (a - b).unsigned_abs() as u64;
            dx += step;
        }
        dy += step;
    }
    sum
}

fn median(vals: &mut [f64]) -> f64 {
    vals.sort_by(|a, b| a.total_cmp(b));
    let n = vals.len();
    if n == 0 {
        0.0
    } else if n % 2 == 1 {
        vals[n / 2]
    } else {
        0.5 * (vals[n / 2 - 1] + vals[n / 2])
    }
}

pub(crate) fn gaussian_smooth_1d(data: &[f64], sigma: f64) -> Vec<f64> {
    let n = data.len();
    if n <= 2 || sigma <= 0.25 {
        return data.to_vec();
    }
    let radius = ((sigma * 3.0).round() as usize).max(1);
    let mut kernel = Vec::with_capacity(radius * 2 + 1);
    let mut ksum = 0.0;
    for i in -(radius as isize)..=(radius as isize) {
        let x = i as f64 / sigma;
        let v = (-0.5 * x * x).exp();
        kernel.push(v);
        ksum += v;
    }
    for v in &mut kernel {
        *v /= ksum;
    }

    let mut out = vec![0.0; n];
    for (i, slot) in out.iter_mut().enumerate() {
        let mut acc = 0.0;
        for (k, &kv) in kernel.iter().enumerate() {
            let idx = (i as isize + k as isize - radius as isize).clamp(0, (n - 1) as isize) as usize;
            acc += data[idx] * kv;
        }
        *slot = acc;
    }
    out
}

/// Compute a smooth GPU-ready `StabilizeCurve` from a sequence of `w x h` grayscale frames.
pub fn compute_curve_from_gray(
    gray_frames: &[Vec<u8>],
    w: usize,
    h: usize,
    fps: f32,
    mode: &str,
) -> StabilizeCurve {
    let n = gray_frames.len();
    let Some(preset) = preset_for(mode) else {
        return StabilizeCurve {
            mode: "off".to_string(),
            fps,
            zoom: 1.0,
            frames: vec![[0.0, 0.0, 0.0]; n],
            source: None,
        };
    };
    if n < 3 {
        return StabilizeCurve {
            mode: mode.to_string(),
            fps,
            zoom: 1.0,
            frames: vec![[0.0, 0.0, 0.0]; n],
            source: Some("optical_flow".to_string()),
        };
    }

    // Parallel consecutive-frame motion estimation across all CPU cores!
    let deltas: Vec<(f64, f64, f64)> = (1..n)
        .into_par_iter()
        .map(|i| estimate_pair_motion(&gray_frames[i - 1], &gray_frames[i], w, h))
        .collect();

    let mut traj_x = vec![0.0; n];
    let mut traj_y = vec![0.0; n];
    let mut traj_a = vec![0.0; n];
    for (i, &(dx, dy, da)) in deltas.iter().enumerate() {
        traj_x[i + 1] = traj_x[i] + dx;
        traj_y[i + 1] = traj_y[i] + dy;
        traj_a[i + 1] = traj_a[i] + da;
    }

    let sigma_frames = (preset.sigma_s * fps as f64).max(2.5);
    let sm_x = gaussian_smooth_1d(&traj_x, sigma_frames);
    let sm_y = gaussian_smooth_1d(&traj_y, sigma_frames);
    let sm_a = gaussian_smooth_1d(&traj_a, sigma_frames);

    let max_shift_norm = preset.max_crop_frac * 0.68;
    let wf = w as f64;
    let hf = h as f64;

    let mut frames = Vec::with_capacity(n);
    let mut zoom_req = 1.02_f64;
    let max_zoom = if mode == "horizon" { 2.20 } else { 1.48 };
    let aspect = wf / hf.max(1.0);

    for i in 0..n {
        let diff_x_norm = (sm_x[i] - traj_x[i]) / wf;
        let diff_y_norm = (sm_y[i] - traj_y[i]) / hf;
        let diff_a = (sm_a[i] - traj_a[i]) * preset.rot_strength;

        let tx_n = max_shift_norm * (diff_x_norm / max_shift_norm.max(1e-4)).tanh();
        let ty_n = max_shift_norm * (diff_y_norm / max_shift_norm.max(1e-4)).tanh();
        let ang = preset.max_rot_rad * (diff_a / preset.max_rot_rad.max(1e-4)).tanh();

        zoom_req = zoom_req.max(exact_crop_zoom(tx_n, ty_n, ang, aspect, max_zoom));

        // Express tx/ty in CSS percentage of stage size (`* 100.0`).
        frames.push([(tx_n * 100.0) as f32, (ty_n * 100.0) as f32, ang as f32]);
    }

    let zoom = zoom_req as f32;

    StabilizeCurve {
        mode: mode.to_string(),
        fps,
        zoom,
        frames,
        source: Some("optical_flow".to_string()),
    }
}

/// Fast-compute a pure-Rust 2-pass HyperSmooth `StabilizeCurve` for `src[start_s : start_s + dur_s]`.
/// Tries pure-Rust GoPro GPMF `GYRO` extraction first (<2ms, zero video decode), falling back
/// transparently to `160x90` multi-core optical patch tracking on non-GoPro clips.
pub async fn compute_stabilize_curve(
    src: &Path,
    start_s: f64,
    dur_s: f64,
    mode: &str,
) -> Option<StabilizeCurve> {
    let src_owned = src.to_path_buf();
    let mode_gyro = mode.to_string();
    if let Ok(Some(gyro_curve)) = tokio::task::spawn_blocking(move || {
        crate::gpmf_gyro::compute_gyro_stabilize_curve(
            &src_owned,
            start_s.max(0.0),
            dur_s.clamp(0.2, 30.0),
            TRACK_FPS,
            &mode_gyro,
        )
    })
    .await
    {
        return Some(gyro_curve);
    }

    let output = Command::new("ffmpeg")
        .arg("-v")
        .arg("error")
        .arg("-ss")
        .arg(format!("{:.3}", start_s.max(0.0)))
        .arg("-i")
        .arg(src)
        .arg("-t")
        .arg(format!("{:.3}", dur_s.clamp(0.2, 30.0)))
        .arg("-an")
        .arg("-threads")
        .arg("4")
        .arg("-vf")
        .arg(format!(
            "scale={TRACK_W}:{TRACK_H}:flags=fast_bilinear,fps={}",
            TRACK_FPS as u32
        ))
        .arg("-pix_fmt")
        .arg("gray")
        .arg("-f")
        .arg("rawvideo")
        .arg("pipe:1")
        .output()
        .await
        .ok()?;

    if !output.status.success() {
        return None;
    }
    let frame_len = TRACK_W * TRACK_H;
    let n_frames = output.stdout.len() / frame_len;
    if n_frames < 2 {
        return None;
    }

    let raw = output.stdout;
    let mode_owned = mode.to_string();
    tokio::task::spawn_blocking(move || {
        let mut frames = Vec::with_capacity(n_frames);
        for i in 0..n_frames {
            let s = i * frame_len;
            frames.push(raw[s..s + frame_len].to_vec());
        }
        compute_curve_from_gray(&frames, TRACK_W, TRACK_H, TRACK_FPS, &mode_owned)
    })
    .await
    .ok()
}

/// 100% Pure-Rust multi-core 2-pass HyperSmooth video segment encoder (ZERO Python!).
/// Decodes `out_w x out_h` RGB24 frames, tracks & smooths motion in parallel with `rayon`,
/// warps every frame in parallel with bilinear interpolation, and pipes straight into
/// `ffmpeg` (`h264_videotoolbox` / `libx264`) with original audio preserved.
#[allow(clippy::too_many_arguments)]
pub async fn stabilize_segment_native(
    src: &Path,
    out: &Path,
    start_s: f64,
    dur_s: f64,
    mode: &str,
    out_w: u32,
    out_h: u32,
    use_videotoolbox: bool,
) -> bool {
    stabilize_segment_with_opts(
        src,
        out,
        start_s,
        dur_s,
        mode,
        out_w,
        out_h,
        30,
        "2200k",
        use_videotoolbox,
    )
    .await
}

/// High-throughput pure-Rust 2-pass HyperSmooth segment stabilizer used for both
/// 480p previews AND 1080p/4K final renders (`aftermovie-editor stabilize`).
/// Uses GoPro GPMF `GYRO` natively when present, else multi-core optical patch tracking.
#[allow(clippy::too_many_arguments)]
pub async fn stabilize_segment_with_opts(
    src: &Path,
    out: &Path,
    start_s: f64,
    dur_s: f64,
    mode: &str,
    out_w: u32,
    out_h: u32,
    fps: u32,
    bitrate: &str,
    use_videotoolbox: bool,
) -> bool {
    let fps = fps.clamp(15, 60);
    let w = (out_w & !1).max(2) as usize;
    let h = (out_h & !1).max(2) as usize;
    let start = start_s.max(0.0);
    let dur = dur_s.clamp(0.2, 30.0);

    let vf_exact = format!(
        "scale={w}:{h}:force_original_aspect_ratio=decrease:flags=fast_bilinear,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,fps={fps}"
    );

    let dec = match Command::new("ffmpeg")
        .arg("-v")
        .arg("error")
        .arg("-ss")
        .arg(format!("{start:.3}"))
        .arg("-i")
        .arg(src)
        .arg("-t")
        .arg(format!("{dur:.3}"))
        .arg("-an")
        .arg("-threads")
        .arg("4")
        .arg("-vf")
        .arg(&vf_exact)
        .arg("-pix_fmt")
        .arg("rgb24")
        .arg("-f")
        .arg("rawvideo")
        .arg("pipe:1")
        .output()
        .await
    {
        Ok(o) if o.status.success() => o,
        _ => return false,
    };

    let frame_bytes = w * h * 3;
    let n_frames = (dec.stdout.len() / frame_bytes).min(1800);
    if n_frames < 3 {
        return false;
    }
    let raw_rgb = dec.stdout;
    let mode_owned = mode.to_string();
    let src_owned = src.to_path_buf();

    // Pure-Rust multi-core tracking (GPMF gyro first, optical-flow fallback) + bilinear affine warp!
    let warped_buf = match tokio::task::spawn_blocking(move || {
        let curve = crate::gpmf_gyro::compute_gyro_stabilize_curve(
            &src_owned,
            start,
            dur,
            fps as f32,
            &mode_owned,
        )
        .filter(|c| !c.frames.is_empty())
        .unwrap_or_else(|| {
            let gray_frames: Vec<Vec<u8>> = (0..n_frames)
                .into_par_iter()
                .map(|fi| {
                    downsample_rgb_to_gray(
                        &raw_rgb[fi * frame_bytes..(fi + 1) * frame_bytes],
                        w,
                        h,
                        TRACK_W,
                        TRACK_H,
                    )
                })
                .collect();
            compute_curve_from_gray(&gray_frames, TRACK_W, TRACK_H, fps as f32, &mode_owned)
        });

        let c_len = curve.frames.len();
        let mut out_all = vec![0u8; n_frames * frame_bytes];
        out_all
            .par_chunks_mut(frame_bytes)
            .enumerate()
            .for_each(|(fi, dst_frame)| {
                let src_frame = &raw_rgb[fi * frame_bytes..(fi + 1) * frame_bytes];
                let ci = if n_frames > 1 && c_len > 1 {
                    ((fi * (c_len - 1)) / (n_frames - 1)).min(c_len - 1)
                } else {
                    0
                };
                let [tx_pct, ty_pct, ang] = curve.frames[ci];
                warp_rgb24_bilinear(
                    src_frame,
                    dst_frame,
                    w,
                    h,
                    (tx_pct as f64 / 100.0) * (w as f64),
                    (ty_pct as f64 / 100.0) * (h as f64),
                    ang as f64,
                    curve.zoom as f64,
                );
            });
        out_all
    })
    .await
    {
        Ok(b) => b,
        Err(_) => return false,
    };

    // Pipe warped RGB24 frames straight into ffmpeg hardware encoder (+ original audio).
    if encode_rgb24_with_audio(&warped_buf, w, h, fps, src, start, dur, out, bitrate, use_videotoolbox)
        .await
    {
        return true;
    }
    if use_videotoolbox {
        return encode_rgb24_with_audio(&warped_buf, w, h, fps, src, start, dur, out, bitrate, false)
            .await;
    }
    false
}

fn downsample_rgb_to_gray(rgb: &[u8], w: usize, h: usize, tw: usize, th: usize) -> Vec<u8> {
    let mut out = vec![0u8; tw * th];
    for ty in 0..th {
        let sy = (ty * h) / th;
        let srow = sy * w * 3;
        let drow = ty * tw;
        for tx in 0..tw {
            let sx = (tx * w) / tw;
            let p = srow + sx * 3;
            // Fast Rec.601 integer luma.
            let y = (77 * rgb[p] as u32 + 150 * rgb[p + 1] as u32 + 29 * rgb[p + 2] as u32) >> 8;
            out[drow + tx] = y as u8;
        }
    }
    out
}

#[allow(clippy::too_many_arguments)]
fn warp_rgb24_bilinear(
    src: &[u8],
    dst: &mut [u8],
    w: usize,
    h: usize,
    tx: f64,
    ty: f64,
    ang: f64,
    zoom: f64,
) {
    let cx = w as f64 * 0.5;
    let cy = h as f64 * 0.5;
    let inv_z = 1.0 / zoom.max(1.0);
    let ca = ang.cos() * inv_z;
    let sa = ang.sin() * inv_z;
    let max_x = (w - 2) as f64;
    let max_y = (h - 2) as f64;

    // Inverse mapping: dst = R(+ang) * zoom * (src - c) + c + t
    // => src - c = R(-ang) * (dst - c - t) / zoom
    for y in 0..h {
        let dy = y as f64 - cy - ty;
        let drow = y * w * 3;
        for x in 0..w {
            let dx = x as f64 - cx - tx;
            let sx = (ca * dx + sa * dy + cx).clamp(0.0, max_x);
            let sy = (-sa * dx + ca * dy + cy).clamp(0.0, max_y);

            let x0 = sx as usize;
            let y0 = sy as usize;
            let fx = (sx - x0 as f64) as f32;
            let fy = (sy - y0 as f64) as f32;
            let ifx = 1.0 - fx;
            let ify = 1.0 - fy;

            let w00 = ifx * ify;
            let w10 = fx * ify;
            let w01 = ifx * fy;
            let w11 = fx * fy;

            let i00 = (y0 * w + x0) * 3;
            let i10 = i00 + 3;
            let i01 = i00 + w * 3;
            let i11 = i01 + 3;
            let di = drow + x * 3;

            for c in 0..3 {
                let val = src[i00 + c] as f32 * w00
                    + src[i10 + c] as f32 * w10
                    + src[i01 + c] as f32 * w01
                    + src[i11 + c] as f32 * w11;
                dst[di + c] = val.clamp(0.0, 255.0) as u8;
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn encode_rgb24_with_audio(
    raw_rgb: &[u8],
    w: usize,
    h: usize,
    fps: u32,
    src_audio: &Path,
    start: f64,
    dur: f64,
    out: &Path,
    bitrate: &str,
    use_videotoolbox: bool,
) -> bool {
    let mut cmd = Command::new("ffmpeg");
    cmd.arg("-y")
        .arg("-v")
        .arg("error")
        .arg("-f")
        .arg("rawvideo")
        .arg("-pix_fmt")
        .arg("rgb24")
        .arg("-s")
        .arg(format!("{w}x{h}"))
        .arg("-r")
        .arg(fps.to_string())
        .arg("-i")
        .arg("pipe:0")
        .arg("-ss")
        .arg(format!("{start:.3}"))
        .arg("-t")
        .arg(format!("{dur:.3}"))
        .arg("-i")
        .arg(src_audio)
        .arg("-map")
        .arg("0:v:0")
        .arg("-map")
        .arg("1:a:0?")
        .arg("-pix_fmt")
        .arg("yuv420p");

    let high_quality = w >= 1200;
    if use_videotoolbox {
        cmd.arg("-c:v")
            .arg("h264_videotoolbox")
            .arg("-b:v")
            .arg(bitrate)
            .arg("-allow_sw")
            .arg("1");
    } else {
        cmd.arg("-c:v")
            .arg("libx264")
            .arg("-preset")
            .arg(if high_quality { "veryfast" } else { "ultrafast" })
            .arg("-crf")
            .arg(if high_quality { "19" } else { "25" });
    }

    cmd.arg("-c:a")
        .arg("aac")
        .arg("-b:a")
        .arg(if high_quality { "192k" } else { "96k" })
        .arg("-ac")
        .arg("2")
        .arg("-shortest")
        .arg("-movflags")
        .arg("+faststart")
        .arg(out)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null());

    let Ok(mut child) = cmd.spawn() else {
        return false;
    };
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(raw_rgb).await;
        let _ = stdin.shutdown().await;
    }
    match child.wait().await {
        Ok(st) => {
            st.success()
                && tokio::fs::metadata(out)
                    .await
                    .map(|m| m.is_file() && m.len() > 256)
                    .unwrap_or(false)
        }
        Err(_) => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn synthetic_textured_frame(w: usize, h: usize, shift_x: f64, shift_y: f64) -> Vec<u8> {
        let mut out = vec![0u8; w * h];
        for y in 0..h {
            for x in 0..w {
                let sx = x as f64 - shift_x;
                let sy = y as f64 - shift_y;
                let v = 128.0
                    + 55.0 * (sx * 0.23).sin() * (sy * 0.19).cos()
                    + 45.0 * ((sx * 0.11 + sy * 0.17).sin());
                out[y * w + x] = v.clamp(0.0, 255.0) as u8;
            }
        }
        out
    }

    #[test]
    fn recovers_translation_and_cancels_shake() {
        let f0 = synthetic_textured_frame(TRACK_W, TRACK_H, 0.0, 0.0);
        let f1 = synthetic_textured_frame(TRACK_W, TRACK_H, 4.0, -3.0);
        let (dx, dy, da) = estimate_pair_motion(&f0, &f1, TRACK_W, TRACK_H);
        assert!((dx - 4.0).abs() < 0.6, "expected dx≈4.0, got {dx}");
        assert!((dy - (-3.0)).abs() < 0.6, "expected dy≈-3.0, got {dy}");
        assert!(da.abs() < 0.02, "expected da≈0, got {da}");

        // Shaky 20-frame sequence oscillating +/-4px -> curve produces opposing compensation.
        let frames: Vec<Vec<u8>> = (0..20)
            .map(|i| {
                let sx = if i % 2 == 0 { 3.5 } else { -3.5 };
                synthetic_textured_frame(TRACK_W, TRACK_H, sx, 0.0)
            })
            .collect();
        let curve = compute_curve_from_gray(&frames, TRACK_W, TRACK_H, 25.0, "quik");
        assert_eq!(curve.frames.len(), 20);
        assert!(curve.zoom > 1.03 && curve.zoom < 1.35);
        // Even frames shifted +3.5px should get negative tx correction; odd frames positive.
        assert!(curve.frames[4][0] < -0.5, "got {:?}", curve.frames[4]);
        assert!(curve.frames[5][0] > 0.5, "got {:?}", curve.frames[5]);
    }
}
