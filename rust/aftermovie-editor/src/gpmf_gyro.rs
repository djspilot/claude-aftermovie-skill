//! Pure-Rust GoPro GPMF `GYRO` track reader & Gyroflow-style stabilization curve solver.
//!
//! Reads the `gpmd` data track directly from GoPro MP4 boxes (`moov -> trak -> mdia -> minf -> stbl`)
//! via `Seek` (skipping video/audio `mdat` payloads completely), parses 200 Hz `GYRO` 3-axis
//! angular velocity triplets (`[wx, wy, wz]` in rad/s), integrates them into camera pitch/yaw/roll
//! trajectories over `[start_s, start_s + dur_s]`, and smooths them with the exact same Gaussian
//! gimbal filter as `stabilize.rs`.
//!
//! Returns `None` on non-GoPro clips (iPhone, DJI, synthetic MP4s) so `stabilize.rs` falls back
//! transparently to multi-core optical patch-tracking.

use crate::stabilize::{gaussian_smooth_1d, preset_for, StabilizeCurve};
use std::fs::File;
use std::io::{BufReader, Read, Seek, SeekFrom};
use std::path::Path;

/// Typical GoPro wide-angle horizontal FOV (~100 deg -> ~1.75 rad, vertical ~1.05 rad).
const GOPRO_HFOV_RAD: f64 = 1.75;
const GOPRO_VFOV_RAD: f64 = 1.05;

#[derive(Default)]
struct GpmdTrackMeta {
    is_gpmd: bool,
    timescale: u32,
    sample_sizes: Vec<u32>,
    chunk_offsets: Vec<u64>,
    stsc_entries: Vec<(u32, u32)>, // (first_chunk 1-based, samples_per_chunk)
    stts_entries: Vec<(u32, u32)>, // (sample_count, sample_delta)
}

/// Extract a pure-Rust GPMF `GYRO` stabilization curve for `src[start_s : start_s + dur_s]`.
/// Returns `None` if `src` has no GoPro `gpmd` track or insufficient `GYRO` samples.
pub fn compute_gyro_stabilize_curve(
    src: &Path,
    start_s: f64,
    dur_s: f64,
    fps: f32,
    mode: &str,
) -> Option<StabilizeCurve> {
    let preset = preset_for(mode)?;
    let samples = read_gpmd_gyro_window(src, start_s, dur_s)?;
    if samples.len() < 12 {
        return None;
    }

    let n_out = ((dur_s.max(0.2) * fps as f64).round() as usize).max(3);
    let dt_sample = dur_s / samples.len() as f64;

    // Integrate 3-axis angular velocity (rad/s) into cumulative pitch, yaw, roll angles.
    // GoPro HERO8-13 GYRO axes (after SCAL): typically (Z=yaw/pan, X=pitch/tilt, Y=roll) or
    // (X, Y, Z) depending on ORIN; we integrate all 3 and map roll -> image rotation,
    // yaw -> horizontal shift, pitch -> vertical shift.
    let mut cum_yaw = Vec::with_capacity(samples.len());
    let mut cum_pitch = Vec::with_capacity(samples.len());
    let mut cum_roll = Vec::with_capacity(samples.len());
    let (mut sy, mut sp, mut sr) = (0.0_f64, 0.0_f64, 0.0_f64);
    for &[gx, gy, gz] in &samples {
        sy += gz * dt_sample;
        sp += gx * dt_sample;
        sr += gy * dt_sample;
        cum_yaw.push(sy);
        cum_pitch.push(sp);
        cum_roll.push(sr);
    }

    // Resample cumulative angles cleanly onto output frame timestamps.
    let mut traj_x = Vec::with_capacity(n_out);
    let mut traj_y = Vec::with_capacity(n_out);
    let mut traj_a = Vec::with_capacity(n_out);
    let last_idx = (samples.len() - 1) as f64;
    for i in 0..n_out {
        let frac = if n_out > 1 {
            i as f64 / (n_out - 1) as f64
        } else {
            0.0
        };
        let pos = frac * last_idx;
        let lo = (pos.floor() as usize).min(samples.len() - 1);
        let hi = (lo + 1).min(samples.len() - 1);
        let a = pos - lo as f64;
        let yaw = cum_yaw[lo] * (1.0 - a) + cum_yaw[hi] * a;
        let pitch = cum_pitch[lo] * (1.0 - a) + cum_pitch[hi] * a;
        let roll = cum_roll[lo] * (1.0 - a) + cum_roll[hi] * a;
        traj_x.push(yaw / GOPRO_HFOV_RAD);
        traj_y.push(pitch / GOPRO_VFOV_RAD);
        traj_a.push(roll);
    }

    let sigma_frames = (preset.sigma_s * fps as f64).max(2.5);
    let sm_x = gaussian_smooth_1d(&traj_x, sigma_frames);
    let sm_y = gaussian_smooth_1d(&traj_y, sigma_frames);
    let sm_a = gaussian_smooth_1d(&traj_a, sigma_frames);

    let max_shift_norm = preset.max_crop_frac * 0.72;
    let mut frames = Vec::with_capacity(n_out);
    let mut peak_tx_norm = 0.0_f64;
    let mut peak_ty_norm = 0.0_f64;
    let mut peak_rot = 0.0_f64;

    for i in 0..n_out {
        let diff_x = sm_x[i] - traj_x[i];
        let diff_y = sm_y[i] - traj_y[i];
        let diff_a = (sm_a[i] - traj_a[i]) * preset.rot_strength;

        let tx_n = max_shift_norm * (diff_x / max_shift_norm.max(1e-4)).tanh();
        let ty_n = max_shift_norm * (diff_y / max_shift_norm.max(1e-4)).tanh();
        let ang = preset.max_rot_rad * (diff_a / preset.max_rot_rad.max(1e-4)).tanh();

        peak_tx_norm = peak_tx_norm.max(tx_n.abs());
        peak_ty_norm = peak_ty_norm.max(ty_n.abs());
        peak_rot = peak_rot.max(ang.abs());

        frames.push([(tx_n * 100.0) as f32, (ty_n * 100.0) as f32, ang as f32]);
    }

    let aspect_rot_margin = 0.5 * peak_rot * (16.0 / 9.0 + 9.0 / 16.0) * 0.5;
    let needed_margin = (peak_tx_norm.max(peak_ty_norm) * 1.18 + aspect_rot_margin)
        .clamp(0.025, preset.max_crop_frac);
    let zoom = (1.0 / (1.0 - 2.0 * needed_margin).max(0.75)) as f32;

    Some(StabilizeCurve {
        mode: mode.to_string(),
        fps,
        zoom,
        frames,
        source: Some("gpmf_gyro".to_string()),
    })
}

/// Locate the MP4 `gpmd` track and extract `[gx, gy, gz]` (rad/s) samples covering `[start_s, start_s + dur_s]`.
fn read_gpmd_gyro_window(path: &Path, start_s: f64, dur_s: f64) -> Option<Vec<[f64; 3]>> {
    let file = File::open(path).ok()?;
    let file_len = file.metadata().ok()?.len();
    let mut reader = BufReader::with_capacity(16 * 1024, file);

    let track = find_gpmd_track(&mut reader, 0, file_len)?;
    if !track.is_gpmd || track.timescale == 0 || track.sample_sizes.is_empty() || track.chunk_offsets.is_empty() {
        return None;
    }

    // Build per-sample byte offset list from stco + stsc + stsz.
    let offsets = compute_sample_offsets(&track);
    if offsets.is_empty() {
        return None;
    }

    // Build per-sample timestamp intervals from stts.
    let times = compute_sample_times(&track, offsets.len());
    let win_start = start_s.max(0.0);
    let win_end = win_start + dur_s.max(0.2);

    let mut all_gyro: Vec<[f64; 3]> = Vec::new();
    for (idx, &(off, size)) in offsets.iter().enumerate() {
        let (t0, t1) = times.get(idx).copied().unwrap_or((0.0, 1.0));
        if t1 < win_start || t0 > win_end {
            continue;
        }
        if size == 0 || size > 4 * 1024 * 1024 || off + size as u64 > file_len {
            continue;
        }
        if reader.seek(SeekFrom::Start(off)).is_err() {
            continue;
        }
        let mut buf = vec![0u8; size as usize];
        if reader.read_exact(&mut buf).is_err() {
            continue;
        }
        let mut chunk_gyro = Vec::new();
        parse_gpmf_gyro(&buf, 0, buf.len(), &[1.0], &mut chunk_gyro);
        if chunk_gyro.is_empty() {
            continue;
        }
        // Slice sub-sample range cleanly if sample straddles window edges.
        let span = (t1 - t0).max(1e-4);
        let n = chunk_gyro.len();
        for (i, sample) in chunk_gyro.into_iter().enumerate() {
            let ts = t0 + (i as f64 / n as f64) * span;
            if ts >= win_start && ts <= win_end {
                all_gyro.push(sample);
            }
        }
    }
    if all_gyro.is_empty() {
        None
    } else {
        Some(all_gyro)
    }
}

fn find_gpmd_track<R: Read + Seek>(r: &mut R, start: u64, end: u64) -> Option<GpmdTrackMeta> {
    let mut pos = start;
    while pos + 8 <= end {
        r.seek(SeekFrom::Start(pos)).ok()?;
        let mut hdr = [0u8; 8];
        r.read_exact(&mut hdr).ok()?;
        let size32 = u32::from_be_bytes([hdr[0], hdr[1], hdr[2], hdr[3]]) as u64;
        let kind: [u8; 4] = [hdr[4], hdr[5], hdr[6], hdr[7]];
        let (box_size, hdr_len) = if size32 == 1 {
            let mut ext = [0u8; 8];
            r.read_exact(&mut ext).ok()?;
            (u64::from_be_bytes(ext), 16u64)
        } else if size32 == 0 {
            (end - pos, 8u64)
        } else {
            (size32, 8u64)
        };
        if box_size < hdr_len || pos + box_size > end {
            break;
        }
        let body_start = pos + hdr_len;
        let box_end = pos + box_size;

        if &kind == b"moov" {
            if let Some(found) = find_gpmd_track(r, body_start, box_end) {
                return Some(found);
            }
        } else if &kind == b"trak" {
            let mut meta = GpmdTrackMeta::default();
            let _ = parse_trak_boxes(r, body_start, box_end, &mut meta);
            if meta.is_gpmd {
                return Some(meta);
            }
        }
        pos = box_end;
    }
    None
}

fn parse_trak_boxes<R: Read + Seek>(
    r: &mut R,
    start: u64,
    end: u64,
    meta: &mut GpmdTrackMeta,
) -> std::io::Result<()> {
    let mut pos = start;
    while pos + 8 <= end {
        r.seek(SeekFrom::Start(pos))?;
        let mut hdr = [0u8; 8];
        if r.read_exact(&mut hdr).is_err() {
            break;
        }
        let size32 = u32::from_be_bytes([hdr[0], hdr[1], hdr[2], hdr[3]]) as u64;
        let kind: [u8; 4] = [hdr[4], hdr[5], hdr[6], hdr[7]];
        let (box_size, hdr_len) = if size32 == 1 {
            let mut ext = [0u8; 8];
            if r.read_exact(&mut ext).is_err() {
                break;
            }
            (u64::from_be_bytes(ext), 16u64)
        } else if size32 == 0 {
            (end - pos, 8u64)
        } else {
            (size32, 8u64)
        };
        if box_size < hdr_len || pos + box_size > end {
            break;
        }
        let body_start = pos + hdr_len;
        let box_end = pos + box_size;
        let body_len = (box_end - body_start) as usize;

        if matches!(&kind, b"mdia" | b"minf" | b"stbl") {
            let _ = parse_trak_boxes(r, body_start, box_end, meta);
        } else if &kind == b"mdhd" && body_len >= 20 {
            let mut b = [0u8; 24];
            let take = body_len.min(24);
            if r.read_exact(&mut b[..take]).is_ok() {
                if b[0] == 0 && take >= 16 {
                    meta.timescale = u32::from_be_bytes([b[12], b[13], b[14], b[15]]);
                } else if b[0] == 1 && take >= 24 {
                    meta.timescale = u32::from_be_bytes([b[20], b[21], b[22], b[23]]);
                }
            }
        } else if &kind == b"stsd" && body_len >= 16 && body_len <= 4096 {
            let mut b = vec![0u8; body_len];
            if r.read_exact(&mut b).is_ok() && b.windows(4).any(|w| w == b"gpmd") {
                meta.is_gpmd = true;
            }
        } else if &kind == b"stsz" && body_len >= 12 && body_len <= 2 * 1024 * 1024 {
            let mut b = vec![0u8; body_len];
            if r.read_exact(&mut b).is_ok() {
                let uniform = u32::from_be_bytes([b[4], b[5], b[6], b[7]]);
                let count = u32::from_be_bytes([b[8], b[9], b[10], b[11]]) as usize;
                if uniform > 0 {
                    meta.sample_sizes = vec![uniform; count.min(200_000)];
                } else {
                    let avail = ((b.len() - 12) / 4).min(count);
                    meta.sample_sizes = (0..avail)
                        .map(|i| {
                            let o = 12 + i * 4;
                            u32::from_be_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]])
                        })
                        .collect();
                }
            }
        } else if &kind == b"stco" && body_len >= 8 && body_len <= 2 * 1024 * 1024 {
            let mut b = vec![0u8; body_len];
            if r.read_exact(&mut b).is_ok() {
                let count = u32::from_be_bytes([b[4], b[5], b[6], b[7]]) as usize;
                let avail = ((b.len() - 8) / 4).min(count);
                meta.chunk_offsets = (0..avail)
                    .map(|i| {
                        let o = 8 + i * 4;
                        u32::from_be_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]]) as u64
                    })
                    .collect();
            }
        } else if &kind == b"co64" && body_len >= 8 && body_len <= 2 * 1024 * 1024 {
            let mut b = vec![0u8; body_len];
            if r.read_exact(&mut b).is_ok() {
                let count = u32::from_be_bytes([b[4], b[5], b[6], b[7]]) as usize;
                let avail = ((b.len() - 8) / 8).min(count);
                meta.chunk_offsets = (0..avail)
                    .map(|i| {
                        let o = 8 + i * 8;
                        u64::from_be_bytes([
                            b[o], b[o + 1], b[o + 2], b[o + 3], b[o + 4], b[o + 5], b[o + 6],
                            b[o + 7],
                        ])
                    })
                    .collect();
            }
        } else if &kind == b"stsc" && body_len >= 8 && body_len <= 2 * 1024 * 1024 {
            let mut b = vec![0u8; body_len];
            if r.read_exact(&mut b).is_ok() {
                let count = u32::from_be_bytes([b[4], b[5], b[6], b[7]]) as usize;
                let avail = ((b.len() - 8) / 12).min(count);
                meta.stsc_entries = (0..avail)
                    .map(|i| {
                        let o = 8 + i * 12;
                        let first = u32::from_be_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]]);
                        let spc = u32::from_be_bytes([b[o + 4], b[o + 5], b[o + 6], b[o + 7]]);
                        (first, spc)
                    })
                    .collect();
            }
        } else if &kind == b"stts" && body_len >= 8 && body_len <= 2 * 1024 * 1024 {
            let mut b = vec![0u8; body_len];
            if r.read_exact(&mut b).is_ok() {
                let count = u32::from_be_bytes([b[4], b[5], b[6], b[7]]) as usize;
                let avail = ((b.len() - 8) / 8).min(count);
                meta.stts_entries = (0..avail)
                    .map(|i| {
                        let o = 8 + i * 8;
                        let sc = u32::from_be_bytes([b[o], b[o + 1], b[o + 2], b[o + 3]]);
                        let sd = u32::from_be_bytes([b[o + 4], b[o + 5], b[o + 6], b[o + 7]]);
                        (sc, sd)
                    })
                    .collect();
            }
        }
        pos = box_end;
    }
    Ok(())
}

fn compute_sample_offsets(track: &GpmdTrackMeta) -> Vec<(u64, u32)> {
    let mut out = Vec::with_capacity(track.sample_sizes.len());
    let n_chunks = track.chunk_offsets.len();
    let mut sample_idx = 0usize;
    let stsc = if track.stsc_entries.is_empty() {
        vec![(1u32, 1u32)]
    } else {
        track.stsc_entries.clone()
    };

    for chunk_idx in 0..n_chunks {
        let chunk_num = (chunk_idx + 1) as u32;
        let mut spc = 1u32;
        for &(first, count) in &stsc {
            if first <= chunk_num {
                spc = count;
            } else {
                break;
            }
        }
        let mut offset = track.chunk_offsets[chunk_idx];
        for _ in 0..spc {
            if sample_idx >= track.sample_sizes.len() {
                return out;
            }
            let sz = track.sample_sizes[sample_idx];
            out.push((offset, sz));
            offset += sz as u64;
            sample_idx += 1;
        }
    }
    out
}

fn compute_sample_times(track: &GpmdTrackMeta, n_samples: usize) -> Vec<(f64, f64)> {
    let ts = track.timescale.max(1) as f64;
    let mut out = Vec::with_capacity(n_samples);
    let mut cur_ticks = 0u64;
    for &(count, delta) in &track.stts_entries {
        for _ in 0..count {
            if out.len() >= n_samples {
                return out;
            }
            let t0 = cur_ticks as f64 / ts;
            cur_ticks += delta as u64;
            let t1 = cur_ticks as f64 / ts;
            out.push((t0, t1));
        }
    }
    while out.len() < n_samples {
        let t0 = cur_ticks as f64 / ts;
        cur_ticks += track.timescale as u64;
        out.push((t0, cur_ticks as f64 / ts));
    }
    out
}

/// Recursively parse GoPro GPMF KLV atoms and collect scaled 3-axis `GYRO` samples (rad/s).
pub fn parse_gpmf_gyro(
    blob: &[u8],
    start: usize,
    end: usize,
    inherited_scales: &[f64],
    out: &mut Vec<[f64; 3]>,
) {
    let mut pos = start;
    let mut scales: Vec<f64> = inherited_scales.to_vec();
    while pos + 8 <= end {
        let key = &blob[pos..pos + 4];
        let type_byte = blob[pos + 4];
        let struct_size = blob[pos + 5] as usize;
        let repeat = u16::from_be_bytes([blob[pos + 6], blob[pos + 7]]) as usize;
        let payload_size = struct_size.saturating_mul(repeat);
        let aligned = (payload_size + 3) & !3;
        let payload_start = pos + 8;
        let payload_end = (payload_start + payload_size).min(end);
        let next_pos = pos + 8 + aligned;
        if next_pos <= pos {
            break;
        }
        pos = next_pos;

        if type_byte == 0 {
            let child_scales = if key == b"STRM" { &[1.0][..] } else { &scales };
            parse_gpmf_gyro(blob, payload_start, payload_end, child_scales, out);
            continue;
        }

        let payload = &blob[payload_start..payload_end];
        if key == b"SCAL" {
            let parsed = parse_scal(type_byte, payload);
            if !parsed.is_empty() {
                scales = parsed;
            }
            continue;
        }

        if key == b"GYRO" && type_byte == b's' && struct_size >= 6 {
            let sx = scales.first().copied().unwrap_or(1.0);
            let sy = scales.get(1).copied().unwrap_or(sx);
            let sz = scales.get(2).copied().unwrap_or(sx);
            for &chunk in payload.as_chunks::<6>().0 {
                let x = i16::from_be_bytes([chunk[0], chunk[1]]) as f64 / sx;
                let y = i16::from_be_bytes([chunk[2], chunk[3]]) as f64 / sy;
                let z = i16::from_be_bytes([chunk[4], chunk[5]]) as f64 / sz;
                out.push([x, y, z]);
            }
        }
    }
}

fn parse_scal(type_byte: u8, payload: &[u8]) -> Vec<f64> {
    let nonzero = |v: f64| if v.abs() > 1e-9 { v } else { 1.0 };
    match type_byte {
        b's' => payload
            .as_chunks::<2>()
            .0
            .iter()
            .map(|&c| nonzero(i16::from_be_bytes(c) as f64))
            .collect(),
        b'S' => payload
            .as_chunks::<2>()
            .0
            .iter()
            .map(|&c| nonzero(u16::from_be_bytes(c) as f64))
            .collect(),
        b'l' => payload
            .as_chunks::<4>()
            .0
            .iter()
            .map(|&c| nonzero(i32::from_be_bytes(c) as f64))
            .collect(),
        b'L' => payload
            .as_chunks::<4>()
            .0
            .iter()
            .map(|&c| nonzero(u32::from_be_bytes(c) as f64))
            .collect(),
        b'f' => payload
            .as_chunks::<4>()
            .0
            .iter()
            .map(|&c| nonzero(f32::from_be_bytes(c) as f64))
            .collect(),
        _ => Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_box(kind: &[u8; 4], body: &[u8]) -> Vec<u8> {
        let mut out = Vec::with_capacity(8 + body.len());
        out.extend_from_slice(&((8 + body.len()) as u32).to_be_bytes());
        out.extend_from_slice(kind);
        out.extend_from_slice(body);
        out
    }

    fn mk_klv(key: &[u8; 4], typ: u8, struct_sz: u8, repeat: u16, payload: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        out.extend_from_slice(key);
        out.push(typ);
        out.push(struct_sz);
        out.extend_from_slice(&repeat.to_be_bytes());
        out.extend_from_slice(payload);
        while out.len() % 4 != 0 {
            out.push(0);
        }
        out
    }

    #[test]
    fn parses_synthetic_gopro_gpmd_gyro_and_builds_curve() {
        // Build 100 synthetic GYRO samples (50 Hz over 2s) with sinusoidal roll & yaw shake.
        let mut gyro_payload = Vec::new();
        for i in 0..100 {
            let t = i as f64 / 50.0;
            let gx = ((t * 14.0).sin() * 0.6 * 1000.0) as i16;
            let gy = ((t * 18.0).cos() * 0.9 * 1000.0) as i16;
            let gz = ((t * 12.0).sin() * 0.8 * 1000.0) as i16;
            gyro_payload.extend_from_slice(&gx.to_be_bytes());
            gyro_payload.extend_from_slice(&gy.to_be_bytes());
            gyro_payload.extend_from_slice(&gz.to_be_bytes());
        }
        let scal = mk_klv(b"SCAL", b's', 2, 1, &(1000i16).to_be_bytes());
        let gyro = mk_klv(b"GYRO", b's', 6, 100, &gyro_payload);
        let mut strm_body = Vec::new();
        strm_body.extend_from_slice(&scal);
        strm_body.extend_from_slice(&gyro);
        let strm = mk_klv(b"STRM", 0, 1, strm_body.len() as u16, &strm_body);
        let devc = mk_klv(b"DEVC", 0, 1, strm.len() as u16, &strm);

        // Place gpmd sample inside mdat at known offset 8.
        let mdat = mk_box(b"mdat", &devc);
        let sample_offset = 8u32;

        // Build minimal moov -> trak(mdia(mdhd, minf(stbl(stsd(gpmd), stsz, stco, stsc, stts))))
        let mut mdhd = vec![0u8; 24];
        mdhd[12..16].copy_from_slice(&1000u32.to_be_bytes()); // timescale = 1000
        mdhd[16..20].copy_from_slice(&2000u32.to_be_bytes()); // duration = 2.0s

        let mut stsd = vec![0u8; 16];
        stsd[12..16].copy_from_slice(b"gpmd");

        let mut stsz = vec![0u8; 12];
        stsz[4..8].copy_from_slice(&(devc.len() as u32).to_be_bytes());
        stsz[8..12].copy_from_slice(&1u32.to_be_bytes());

        let mut stco = vec![0u8; 12];
        stco[4..8].copy_from_slice(&1u32.to_be_bytes());
        stco[8..12].copy_from_slice(&sample_offset.to_be_bytes());

        let mut stsc = vec![0u8; 20];
        stsc[4..8].copy_from_slice(&1u32.to_be_bytes());
        stsc[8..12].copy_from_slice(&1u32.to_be_bytes());
        stsc[12..16].copy_from_slice(&1u32.to_be_bytes());
        stsc[16..20].copy_from_slice(&1u32.to_be_bytes());

        let mut stts = vec![0u8; 16];
        stts[4..8].copy_from_slice(&1u32.to_be_bytes());
        stts[8..12].copy_from_slice(&1u32.to_be_bytes());
        stts[12..16].copy_from_slice(&2000u32.to_be_bytes());

        let mut stbl_body = Vec::new();
        stbl_body.extend_from_slice(&mk_box(b"stsd", &stsd));
        stbl_body.extend_from_slice(&mk_box(b"stsz", &stsz));
        stbl_body.extend_from_slice(&mk_box(b"stco", &stco));
        stbl_body.extend_from_slice(&mk_box(b"stsc", &stsc));
        stbl_body.extend_from_slice(&mk_box(b"stts", &stts));

        let minf = mk_box(b"minf", &mk_box(b"stbl", &stbl_body));
        let mut mdia_body = mk_box(b"mdhd", &mdhd);
        mdia_body.extend_from_slice(&minf);
        let trak = mk_box(b"trak", &mk_box(b"mdia", &mdia_body));
        let moov = mk_box(b"moov", &trak);

        let tmp = std::env::temp_dir().join("aftermovie_gpmf_gyro_test.mp4");
        let mut full = mdat;
        full.extend_from_slice(&moov);
        std::fs::write(&tmp, &full).unwrap();

        let curve = compute_gyro_stabilize_curve(&tmp, 0.0, 2.0, 25.0, "quik").unwrap();
        assert_eq!(curve.source.as_deref(), Some("gpmf_gyro"));
        assert_eq!(curve.frames.len(), 50);
        assert!(curve.zoom > 1.04);
        assert!(curve.frames.iter().any(|f| f[2].abs() > 0.005));
        let _ = std::fs::remove_file(&tmp);
    }
}
