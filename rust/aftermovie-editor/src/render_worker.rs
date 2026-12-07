//! Pure-Rust Parallel Final Render Orchestrator (`aftermovie-editor render-plan`).
//!
//! Renders all timeline cuts in parallel across CPU cores (`tokio::task::JoinSet` +
//! `Semaphore`), invoking pure-Rust GPMF `CORI` Horizon Lock / `GYRO` / optical
//! HyperSmooth stabilization directly, assembling transitions (`concat` fast-path or
//! `xfade`/`acrossfade`), and muxing the soundtrack with NaN-safe spotlight ducking
//! + macOS VideoToolbox (`h264_videotoolbox`) / `libx264` hardware encoding.
//!
//! Emits machine-readable `PROGRESS {...}` JSON lines to stdout so the Python
//! `SelectionService` progress bar & Studio UI stay live throughout the render.

use crate::preview::normalize_stabilize;
use crate::stabilize;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use tokio::process::Command;
use tokio::sync::Semaphore;
use tokio::task::JoinSet;

#[derive(Clone, Debug)]
pub struct RenderPlanOpts {
    pub plan_path: PathBuf,
    pub output_path: PathBuf,
    pub width: u32,
    pub height: u32,
    pub fps: u32,
    pub bitrate: String,
    pub lut_path: Option<PathBuf>,
    pub song_path: Option<PathBuf>,
    pub song_start_s: f64,
    pub audio_mix: String,
    pub workers: usize,
    pub use_videotoolbox: bool,
}

#[derive(Clone, Debug)]
struct CutJob {
    index: usize,
    source: PathBuf,
    is_still: bool,
    start_s: f64,
    end_s: f64,
    out_duration_s: f64,
    speed: f64,
    stabilize_mode: String,
    transition_kind: String,
    transition_dur_s: f64,
    transition_dir: String,
    fade_in_s: f64,
    fade_out_s: f64,
    audio_spotlight: bool,
    beat_time_s: f64,
}

struct TempDirGuard(PathBuf);

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn emit_progress(stage: &str, index: usize, total: usize, fraction: f64) {
    println!(
        "PROGRESS {}",
        json!({
            "stage": stage,
            "index": index,
            "total": total.max(1),
            "fraction": fraction.clamp(0.0, 1.0),
        })
    );
}

pub async fn run_render_plan(opts: RenderPlanOpts) -> Result<(), String> {
    let raw = tokio::fs::read_to_string(&opts.plan_path)
        .await
        .map_err(|e| format!("failed to read plan {}: {e}", opts.plan_path.display()))?;
    let plan: Value = serde_json::from_str(&raw)
        .map_err(|e| format!("invalid plan JSON: {e}"))?;

    let entries = plan
        .get("entries")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "plan has no 'entries' array".to_string())?;
    if entries.is_empty() {
        return Err("plan has zero entries".to_string());
    }

    let plan_stab = plan
        .get("stabilize_mode")
        .and_then(|v| v.as_str())
        .unwrap_or("off");
    let song_path = opts.song_path.clone().or_else(|| {
        plan.get("song")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
    });
    let song_start_s = if opts.song_start_s > 0.0 {
        opts.song_start_s
    } else {
        plan.get("song_start_s")
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0)
            .max(0.0)
    };
    let audio_mix = if !opts.audio_mix.is_empty() {
        opts.audio_mix.clone()
    } else {
        plan.get("audio_mix")
            .and_then(|v| v.as_str())
            .unwrap_or("ducked")
            .to_string()
    };

    let mut cuts = Vec::with_capacity(entries.len());
    let mut cursor = 0.0_f64;
    for (idx, e) in entries.iter().enumerate() {
        let src_str = e
            .get("source")
            .or_else(|| e.get("origin_still"))
            .and_then(|v| v.as_str())
            .ok_or_else(|| format!("entry {idx} missing source"))?;
        let source = PathBuf::from(src_str);
        let ext = source
            .extension()
            .and_then(|s| s.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();
        let is_still = e.get("is_still").and_then(|v| v.as_bool()).unwrap_or(false)
            || matches!(ext.as_str(), "jpg" | "jpeg" | "png" | "heic" | "heif");
        let start_s = e.get("start_s").and_then(|v| v.as_f64()).unwrap_or(0.0).max(0.0);
        let speed = e
            .get("speed_start")
            .or_else(|| e.get("speed"))
            .and_then(|v| v.as_f64())
            .unwrap_or(1.0)
            .clamp(0.25, 4.0);
        let end_s = e
            .get("end_s")
            .and_then(|v| v.as_f64())
            .unwrap_or(start_s + 2.0)
            .max(start_s + 0.15);
        let out_duration_s = e
            .get("out_duration_s")
            .and_then(|v| v.as_f64())
            .unwrap_or(((end_s - start_s) / speed).max(0.3))
            .clamp(0.3, 30.0);
        let stab_raw = e
            .get("stabilize_mode")
            .and_then(|v| v.as_str())
            .or_else(|| {
                if e.get("stabilize").and_then(|v| v.as_bool()).unwrap_or(false) {
                    Some("quik")
                } else {
                    Some(plan_stab)
                }
            });
        let stabilize_mode = if is_still {
            "off".to_string()
        } else {
            normalize_stabilize(stab_raw)
        };
        let tr = e.get("transition_in");
        let transition_kind = tr
            .and_then(|t| t.get("kind"))
            .and_then(|v| v.as_str())
            .unwrap_or("cut")
            .to_string();
        let transition_dur_s = tr
            .and_then(|t| t.get("duration_s"))
            .and_then(|v| v.as_f64())
            .unwrap_or(if transition_kind == "cut" { 0.0 } else { 0.35 })
            .clamp(0.0, 0.9);
        let transition_dir = tr
            .and_then(|t| t.get("direction"))
            .and_then(|v| v.as_str())
            .unwrap_or("wipeleft")
            .to_string();
        let fade_in_s = e.get("fade_in_s").and_then(|v| v.as_f64()).unwrap_or(0.0).max(0.0);
        let fade_out_s = e.get("fade_out_s").and_then(|v| v.as_f64()).unwrap_or(0.0).max(0.0);
        let audio_spotlight = e
            .get("audio_spotlight")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let beat_time_s = e
            .get("beat_time_s")
            .and_then(|v| v.as_f64())
            .unwrap_or(cursor);
        cursor += out_duration_s;
        cuts.push(CutJob {
            index: idx,
            source,
            is_still,
            start_s,
            end_s,
            out_duration_s,
            speed,
            stabilize_mode,
            transition_kind,
            transition_dur_s,
            transition_dir,
            fade_in_s,
            fade_out_s,
            audio_spotlight,
            beat_time_s,
        });
    }

    if let Some(parent) = opts.output_path.parent() {
        tokio::fs::create_dir_all(parent)
            .await
            .map_err(|e| format!("create output dir failed: {e}"))?;
    }

    let work_dir = opts
        .output_path
        .parent()
        .unwrap_or_else(|| Path::new("."))
        .join(format!(".aftermovie-rust-render-{}", std::process::id()));
    tokio::fs::create_dir_all(&work_dir)
        .await
        .map_err(|e| format!("create temp dir failed: {e}"))?;
    let _guard = TempDirGuard(work_dir.clone());

    let total_cuts = cuts.len();
    let concurrency = opts.workers.clamp(1, 8);
    let sem = Arc::new(Semaphore::new(concurrency));
    let completed = Arc::new(AtomicUsize::new(0));
    let opts_arc = Arc::new(opts);

    emit_progress("prerender", 0, total_cuts, 0.0);
    let mut join_set: JoinSet<Result<(usize, PathBuf), String>> = JoinSet::new();
    for cut in cuts.iter().cloned() {
        let sem_c = sem.clone();
        let done_c = completed.clone();
        let opts_c = opts_arc.clone();
        let dir_c = work_dir.clone();
        join_set.spawn(async move {
            let _permit = sem_c
                .acquire()
                .await
                .map_err(|_| "render semaphore closed".to_string())?;
            let out_cut = dir_c.join(format!("cut_{:04}.mp4", cut.index));
            render_single_cut(&cut, &out_cut, &dir_c, &opts_c).await?;
            let n_done = done_c.fetch_add(1, Ordering::SeqCst) + 1;
            emit_progress("prerender", n_done, total_cuts, n_done as f64 / total_cuts as f64);
            Ok((cut.index, out_cut))
        });
    }

    let mut cut_paths: Vec<Option<PathBuf>> = vec![None; total_cuts];
    while let Some(res) = join_set.join_next().await {
        let (idx, path) = res.map_err(|e| format!("cut worker panicked: {e}"))??;
        cut_paths[idx] = Some(path);
    }
    let ordered_paths: Vec<PathBuf> = cut_paths
        .into_iter()
        .enumerate()
        .map(|(i, p)| p.ok_or_else(|| format!("missing cut output {i}")))
        .collect::<Result<Vec<_>, _>>()?;

    // Stage 2: Assemble cuts (concat demuxer fast-path or xfade/acrossfade transition chain).
    emit_progress("assemble", 1, 1, 0.1);
    let assembled = work_dir.join("assembled.mp4");
    let has_transitions = cuts
        .iter()
        .skip(1)
        .any(|c| c.transition_kind != "cut" && c.transition_dur_s > 0.02);

    if !has_transitions || ordered_paths.len() == 1 {
        assemble_concat(&ordered_paths, &work_dir, &assembled).await?;
    } else {
        assemble_with_xfade(&cuts, &ordered_paths, &assembled, &opts_arc).await?;
    }
    emit_progress("assemble", 1, 1, 1.0);

    // Stage 3: Mix soundtrack + spotlight ducking & finalize +faststart MP4.
    emit_progress("mux", 1, 1, 0.1);
    let tmp_final = work_dir.join("final.mp4");
    if let Some(ref song) = song_path {
        if song.is_file() && audio_mix != "clip_only" {
            let total_dur: f64 = cuts.iter().map(|c| c.out_duration_s).sum();
            mux_soundtrack(
                &assembled,
                song,
                song_start_s,
                total_dur,
                &audio_mix,
                &cuts,
                &tmp_final,
            )
            .await?;
        } else {
            tokio::fs::copy(&assembled, &tmp_final)
                .await
                .map_err(|e| format!("copy assembled failed: {e}"))?;
        }
    } else {
        tokio::fs::copy(&assembled, &tmp_final)
            .await
            .map_err(|e| format!("copy assembled failed: {e}"))?;
    }

    if tokio::fs::rename(&tmp_final, &opts_arc.output_path).await.is_err() {
        tokio::fs::copy(&tmp_final, &opts_arc.output_path)
            .await
            .map_err(|e| format!("write final output failed: {e}"))?;
    }
    emit_progress("mux", 1, 1, 1.0);
    Ok(())
}

async fn render_single_cut(
    cut: &CutJob,
    out_path: &Path,
    work_dir: &Path,
    opts: &RenderPlanOpts,
) -> Result<(), String> {
    let w = opts.width;
    let h = opts.height;
    let fps = opts.fps;

    if cut.is_still {
        let frames = ((cut.out_duration_s * fps as f64).round() as usize).max(10);
        let mut vf = format!(
            "scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},\
             zoompan=z='min(zoom+0.0012,1.10)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps},format=yuv420p"
        );
        append_lut_and_fades(&mut vf, opts.lut_path.as_deref(), cut);
        let mut cmd = Command::new("ffmpeg");
        cmd.args(["-y", "-v", "error", "-loop", "1", "-t"])
            .arg(format!("{:.3}", cut.out_duration_s))
            .arg("-i")
            .arg(&cut.source)
            .args(["-f", "lavfi", "-t"])
            .arg(format!("{:.3}", cut.out_duration_s))
            .args(["-i", "anullsrc=r=48000:cl=stereo", "-vf", &vf, "-r", &fps.to_string()]);
        push_video_encoder_args(&mut cmd, opts);
        cmd.args([
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
            "-shortest", "-movflags", "+faststart",
        ])
        .arg(out_path);
        let out = cmd
            .output()
            .await
            .map_err(|e| format!("ffmpeg still cut {} spawn failed: {e}", cut.index))?;
        if !out.status.success() {
            return Err(format!(
                "ffmpeg still cut {} failed: {}",
                cut.index,
                String::from_utf8_lossy(&out.stderr)
            ));
        }
        return Ok(());
    }

    let raw_span = (cut.end_s - cut.start_s).max(cut.out_duration_s * cut.speed).max(0.2);
    let mut input_src = cut.source.clone();
    let mut seek_start = cut.start_s;
    let mut trim_dur = raw_span;

    // Optional Pure-Rust HyperSmooth / GoPro CORI Horizon Lock pre-pass!
    if cut.stabilize_mode != "off" {
        let stab_tmp = work_dir.join(format!("stab_{:04}.mp4", cut.index));
        let ok = stabilize::stabilize_segment_with_opts(
            &cut.source,
            &stab_tmp,
            cut.start_s,
            raw_span,
            &cut.stabilize_mode,
            w,
            h,
            fps,
            &opts.bitrate,
            opts.use_videotoolbox,
        )
        .await;
        if ok {
            input_src = stab_tmp;
            seek_start = 0.0;
            trim_dur = raw_span;
        }
    }

    let has_audio = source_has_audio(&input_src).await;
    let mut vf_parts = vec![
        format!("scale={w}:{h}:force_original_aspect_ratio=increase"),
        format!("crop={w}:{h}"),
    ];
    if (cut.speed - 1.0).abs() > 0.01 {
        vf_parts.push(format!("setpts=PTS/{:.4}", cut.speed));
    }
    vf_parts.push("format=yuv420p".to_string());
    let mut vf = vf_parts.join(",");
    append_lut_and_fades(&mut vf, opts.lut_path.as_deref(), cut);

    let mut cmd = Command::new("ffmpeg");
    cmd.args(["-y", "-v", "error", "-ss"])
        .arg(format!("{seek_start:.3}"))
        .arg("-t")
        .arg(format!("{trim_dur:.3}"))
        .arg("-i")
        .arg(&input_src);

    if !has_audio {
        cmd.args(["-f", "lavfi", "-t"])
            .arg(format!("{:.3}", cut.out_duration_s))
            .args(["-i", "anullsrc=r=48000:cl=stereo"]);
    }

    cmd.args(["-vf", &vf, "-t"])
        .arg(format!("{:.3}", cut.out_duration_s))
        .args(["-r", &fps.to_string()]);
    push_video_encoder_args(&mut cmd, opts);

    if has_audio {
        let af = build_atempo_chain(cut.speed);
        if !af.is_empty() {
            cmd.args(["-af", &af]);
        }
    } else {
        cmd.args(["-map", "0:v:0", "-map", "1:a:0"]);
    }
    cmd.args([
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart",
    ])
    .arg(out_path);

    let out = cmd
        .output()
        .await
        .map_err(|e| format!("ffmpeg cut {} spawn failed: {e}", cut.index))?;
    if !out.status.success() {
        return Err(format!(
            "ffmpeg cut {} failed: {}",
            cut.index,
            String::from_utf8_lossy(&out.stderr)
        ));
    }
    Ok(())
}

fn append_lut_and_fades(vf: &mut String, lut_path: Option<&Path>, cut: &CutJob) {
    if let Some(lp) = lut_path {
        if lp.is_file() {
            let escaped = lp
                .to_string_lossy()
                .replace('\\', "\\\\")
                .replace(':', "\\:")
                .replace('\'', "\\'");
            vf.push_str(&format!(",lut3d='{escaped}'"));
        }
    }
    if cut.fade_in_s > 0.02 {
        vf.push_str(&format!(",fade=t=in:st=0:d={:.3}", cut.fade_in_s));
    }
    if cut.fade_out_s > 0.02 && cut.out_duration_s > cut.fade_out_s + 0.05 {
        let st = (cut.out_duration_s - cut.fade_out_s).max(0.0);
        vf.push_str(&format!(",fade=t=out:st={st:.3}:d={:.3}", cut.fade_out_s));
    }
}

fn push_video_encoder_args(cmd: &mut Command, opts: &RenderPlanOpts) {
    if opts.use_videotoolbox {
        cmd.args([
            "-c:v", "h264_videotoolbox", "-b:v", &opts.bitrate, "-allow_sw", "1",
        ]);
    } else {
        cmd.args([
            "-c:v", "libx264", "-preset", "fast", "-b:v", &opts.bitrate,
            "-maxrate", &opts.bitrate, "-bufsize", &opts.bitrate,
        ]);
    }
}

fn build_atempo_chain(speed: f64) -> String {
    let mut s = speed.clamp(0.25, 4.0);
    if (s - 1.0).abs() < 0.01 {
        return String::new();
    }
    let mut steps = Vec::new();
    while s < 0.5 {
        steps.push("atempo=0.5000".to_string());
        s /= 0.5;
    }
    while s > 2.0 {
        steps.push("atempo=2.0000".to_string());
        s /= 2.0;
    }
    if (s - 1.0).abs() > 0.01 {
        steps.push(format!("atempo={s:.4}"));
    }
    steps.join(",")
}

async fn source_has_audio(path: &Path) -> bool {
    let Ok(out) = Command::new("ffprobe")
        .args([
            "-v", "error", "-select_streams", "a",
            "-show_entries", "stream=index", "-of", "csv=p=0",
        ])
        .arg(path)
        .output()
        .await
    else {
        return false;
    };
    out.status.success() && !String::from_utf8_lossy(&out.stdout).trim().is_empty()
}

async fn assemble_concat(
    cut_paths: &[PathBuf],
    work_dir: &Path,
    out_path: &Path,
) -> Result<(), String> {
    if cut_paths.len() == 1 {
        tokio::fs::copy(&cut_paths[0], out_path)
            .await
            .map_err(|e| format!("copy single cut failed: {e}"))?;
        return Ok(());
    }
    let list_path = work_dir.join("concat.txt");
    let mut lines = String::new();
    for p in cut_paths {
        let esc = p.to_string_lossy().replace('\'', "'\\''");
        lines.push_str(&format!("file '{esc}'\n"));
    }
    tokio::fs::write(&list_path, lines)
        .await
        .map_err(|e| format!("write concat list failed: {e}"))?;

    let out = Command::new("ffmpeg")
        .args(["-y", "-v", "error", "-f", "concat", "-safe", "0", "-i"])
        .arg(&list_path)
        .args(["-c", "copy", "-movflags", "+faststart"])
        .arg(out_path)
        .output()
        .await
        .map_err(|e| format!("ffmpeg concat spawn failed: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "ffmpeg concat failed: {}",
            String::from_utf8_lossy(&out.stderr)
        ));
    }
    Ok(())
}

pub fn xfade_name_for(kind: &str, dir: &str) -> &'static str {
    match kind {
        "fadeblack" => "fadeblack",
        "whip" => match dir {
            "wiperight" => "wiperight",
            "wipeup" => "wipeup",
            "wipedown" => "wipedown",
            _ => "wipeleft",
        },
        _ => "fade",
    }
}

async fn assemble_with_xfade(
    cuts: &[CutJob],
    cut_paths: &[PathBuf],
    out_path: &Path,
    opts: &RenderPlanOpts,
) -> Result<(), String> {
    let mut cmd = Command::new("ffmpeg");
    cmd.args(["-y", "-v", "error"]);
    for p in cut_paths {
        cmd.arg("-i").arg(p);
    }

    let mut filters = Vec::new();
    let mut v_cur = "[0:v]".to_string();
    let mut a_cur = "[0:a]".to_string();
    let mut timeline_len = cuts[0].out_duration_s;

    for (i, tr) in cuts.iter().enumerate().skip(1) {
        let d = if tr.transition_kind == "cut" || tr.transition_dur_s <= 0.02 {
            0.02
        } else {
            tr.transition_dur_s
                .min(timeline_len * 0.45)
                .min(tr.out_duration_s * 0.45)
                .max(0.05)
        };
        let offset = (timeline_len - d).max(0.0);
        let xname = xfade_name_for(&tr.transition_kind, &tr.transition_dir);
        let v_next = format!("[v{i}]");
        let a_next = format!("[a{i}]");
        filters.push(format!(
            "{v_cur}[{i}:v]xfade=transition={xname}:duration={d:.3}:offset={offset:.3}{v_next}"
        ));
        filters.push(format!(
            "{a_cur}[{i}:a]acrossfade=d={d:.3}:c1=tri:c2=tri{a_next}"
        ));
        v_cur = v_next;
        a_cur = a_next;
        timeline_len = (timeline_len + tr.out_duration_s - d).max(0.2);
    }

    let graph = filters.join(";");
    cmd.args([
        "-filter_complex", &graph,
        "-map", &v_cur, "-map", &a_cur,
        "-r", &opts.fps.to_string(),
        "-pix_fmt", "yuv420p",
    ]);
    push_video_encoder_args(&mut cmd, opts);
    cmd.args([
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart",
    ])
    .arg(out_path);

    let out = cmd
        .output()
        .await
        .map_err(|e| format!("ffmpeg xfade assemble spawn failed: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "ffmpeg xfade assemble failed: {}",
            String::from_utf8_lossy(&out.stderr)
        ));
    }
    Ok(())
}

/// Build NaN-safe ffmpeg `volume` expression dipping music to 0.32 on `audio_spotlight` cuts.
pub fn build_music_duck_expr(cuts: &[(f64, f64, bool)]) -> String {
    let spots: Vec<(f64, f64)> = cuts
        .iter()
        .filter(|&&(_, _, spot)| spot)
        .map(|&(t0, dur, _)| (t0.max(0.0), (t0 + dur).max(t0 + 0.1)))
        .collect();
    if spots.is_empty() {
        return String::new();
    }
    let conds: Vec<String> = spots
        .into_iter()
        .map(|(a, b)| format!("between(t,{a:.3},{b:.3})"))
        .collect();
    format!("volume='if(isnan(t),1,if({},0.32,0.92))':eval=frame", conds.join("+"))
}

async fn mux_soundtrack(
    video_path: &Path,
    song_path: &Path,
    song_start_s: f64,
    total_dur: f64,
    audio_mix: &str,
    cuts: &[CutJob],
    out_path: &Path,
) -> Result<(), String> {
    let fade_out_st = (total_dur - 1.2).max(0.0);
    let mut cmd = Command::new("ffmpeg");
    cmd.args(["-y", "-v", "error", "-i"])
        .arg(video_path)
        .args(["-ss", &format!("{song_start_s:.3}"), "-t", &format!("{total_dur:.3}"), "-i"])
        .arg(song_path);

    if audio_mix == "music_only" {
        let af = format!("afade=t=out:st={fade_out_st:.3}:d=1.200");
        cmd.args([
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-af", &af,
            "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
        ])
        .arg(out_path);
    } else {
        let spot_ranges: Vec<(f64, f64, bool)> = cuts
            .iter()
            .map(|c| (c.beat_time_s, c.out_duration_s, c.audio_spotlight))
            .collect();
        let duck = build_music_duck_expr(&spot_ranges);
        let music_chain = if duck.is_empty() {
            format!("[1:a]volume=0.88,afade=t=out:st={fade_out_st:.3}:d=1.200[m]")
        } else {
            format!("[1:a]{duck},afade=t=out:st={fade_out_st:.3}:d=1.200[m]")
        };
        let graph = format!(
            "{music_chain};[0:a]highpass=f=95,volume=0.45[c];[m][c]amix=inputs=2:duration=first:normalize=0[aout]"
        );
        cmd.args([
            "-filter_complex", &graph,
            "-map", "0:v:0", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-shortest", "-movflags", "+faststart",
        ])
        .arg(out_path);
    }

    let out = cmd
        .output()
        .await
        .map_err(|e| format!("ffmpeg mux spawn failed: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "ffmpeg mux failed: {}",
            String::from_utf8_lossy(&out.stderr)
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn builds_nan_safe_music_duck_expression() {
        let expr = build_music_duck_expr(&[(0.0, 2.0, false), (2.0, 2.5, true)]);
        assert!(expr.contains("if(isnan(t),1,"));
        assert!(expr.contains("between(t,2.000,4.500)"));
        assert!(expr.contains("eval=frame"));
        assert!(build_music_duck_expr(&[(0.0, 2.0, false)]).is_empty());
    }

    #[test]
    fn maps_transition_names_cleanly() {
        assert_eq!(xfade_name_for("fadeblack", ""), "fadeblack");
        assert_eq!(xfade_name_for("whip", "wiperight"), "wiperight");
        assert_eq!(xfade_name_for("crossfade", ""), "fade");
    }
}
