//! Pure-Rust streaming MP4 box scanner for GoPro HiLight tags (`HMMT`) and HDR (`colr` PQ/HLG).
//!
//! Skips `mdat` payload boxes via `SeekFrom::Current` so scanning a 4 GB GoPro 4K MP4
//! takes microseconds and reads only a few kilobytes of container metadata.

use std::fs::File;
use std::io::{BufReader, Read, Seek, SeekFrom};
use std::path::Path;

#[derive(Debug, Default, Clone, Copy, PartialEq)]
pub struct Mp4QuickMeta {
    pub has_hilight: bool,
    pub is_hdr: bool,
    pub duration_s: Option<f64>,
}

const MAX_DEPTH: usize = 10;
const CONTAINER_BOXES: &[[u8; 4]] = &[
    *b"moov", *b"trak", *b"mdia", *b"minf", *b"stbl", *b"udta", *b"meta", *b"edts", *b"dinf",
];

fn is_container(kind: &[u8; 4]) -> bool {
    CONTAINER_BOXES.iter().any(|b| b == kind)
}

/// Fast, non-allocating streaming scan of MP4/MOV atoms for GoPro HiLight (`HMMT`)
/// and HDR color transfer (`colr` with BT.2020/PQ=16 or HLG=18).
pub fn quick_probe_mp4(path: &Path) -> Mp4QuickMeta {
    let file = match File::open(path) {
        Ok(f) => f,
        Err(_) => return Mp4QuickMeta::default(),
    };
    let file_len = match file.metadata() {
        Ok(m) => m.len(),
        Err(_) => return Mp4QuickMeta::default(),
    };
    let mut reader = BufReader::with_capacity(16 * 1024, file);
    let mut meta = Mp4QuickMeta::default();
    let _ = scan_range(&mut reader, 0, file_len, 0, &mut meta);
    meta
}

fn scan_range<R: Read + Seek>(
    r: &mut R,
    start: u64,
    end: u64,
    depth: usize,
    meta: &mut Mp4QuickMeta,
) -> std::io::Result<()> {
    if depth > MAX_DEPTH || start >= end {
        return Ok(());
    }
    let mut pos = start;
    while pos + 8 <= end {
        if meta.has_hilight && meta.is_hdr && meta.duration_s.is_some() {
            return Ok(());
        }
        r.seek(SeekFrom::Start(pos))?;
        let mut hdr = [0u8; 8];
        if r.read_exact(&mut hdr).is_err() {
            break;
        }
        let size32 = u32::from_be_bytes([hdr[0], hdr[1], hdr[2], hdr[3]]) as u64;
        let kind: [u8; 4] = [hdr[4], hdr[5], hdr[6], hdr[7]];
        let (box_size, header_len) = if size32 == 1 {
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

        if box_size < header_len || pos + box_size > end {
            break;
        }
        let body_start = pos + header_len;
        let box_end = pos + box_size;

        if &kind == b"mvhd" && meta.duration_s.is_none() {
            // Movie Header Box: version 0 (20+ bytes) or version 1 (32+ bytes).
            let mut mvhd_buf = [0u8; 32];
            let avail = (box_end - body_start).min(32) as usize;
            if avail >= 20 && r.read_exact(&mut mvhd_buf[..avail]).is_ok() {
                let version = mvhd_buf[0];
                if version == 0 {
                    let timescale = u32::from_be_bytes([
                        mvhd_buf[12], mvhd_buf[13], mvhd_buf[14], mvhd_buf[15],
                    ]);
                    let duration = u32::from_be_bytes([
                        mvhd_buf[16], mvhd_buf[17], mvhd_buf[18], mvhd_buf[19],
                    ]);
                    if timescale > 0 && duration > 0 {
                        meta.duration_s = Some(duration as f64 / timescale as f64);
                    }
                } else if version == 1 && avail >= 32 {
                    let timescale = u32::from_be_bytes([
                        mvhd_buf[20], mvhd_buf[21], mvhd_buf[22], mvhd_buf[23],
                    ]);
                    let duration = u64::from_be_bytes([
                        mvhd_buf[24], mvhd_buf[25], mvhd_buf[26], mvhd_buf[27],
                        mvhd_buf[28], mvhd_buf[29], mvhd_buf[30], mvhd_buf[31],
                    ]);
                    if timescale > 0 && duration > 0 {
                        meta.duration_s = Some(duration as f64 / timescale as f64);
                    }
                }
            }
        } else if &kind == b"HMMT" {
            // GoPro HiLight table: first 4 bytes are tag count (big-endian u32).
            let mut count_buf = [0u8; 4];
            if body_start + 4 <= box_end
                && r.read_exact(&mut count_buf).is_ok()
                && u32::from_be_bytes(count_buf) > 0
            {
                meta.has_hilight = true;
            }
        } else if &kind == b"colr" {
            // ISO BMFF `colr` box: 4-byte color_type (`nclx`), then 3x u16 (primaries, transfer, matrix).
            // Transfer characteristics 16 = SMPTE ST 2084 (PQ), 18 = ARIB STD-B67 (HLG).
            let mut colr_buf = [0u8; 10];
            if body_start + 10 <= box_end
                && r.read_exact(&mut colr_buf).is_ok()
                && &colr_buf[0..4] == b"nclx"
            {
                let transfer = u16::from_be_bytes([colr_buf[6], colr_buf[7]]);
                if transfer == 16 || transfer == 18 {
                    meta.is_hdr = true;
                }
            }
        } else if &kind == b"stsd" {
            // Sample description box: 4-byte version/flags + 4-byte entry count, then sample entries.
            if body_start + 8 < box_end {
                let _ = scan_sample_entries(r, body_start + 8, box_end, depth + 1, meta);
            }
        } else if &kind == b"meta" {
            // FullBox (`meta`) has 4-byte version/flags before children on MP4 (skip if zeroed).
            let child_start = if body_start + 4 < box_end {
                let mut probe = [0u8; 4];
                if r.read_exact(&mut probe).is_ok() && probe == [0, 0, 0, 0] {
                    body_start + 4
                } else {
                    body_start
                }
            } else {
                body_start
            };
            let _ = scan_range(r, child_start, box_end, depth + 1, meta);
        } else if is_container(&kind) {
            let _ = scan_range(r, body_start, box_end, depth + 1, meta);
        }

        pos = box_end;
    }
    Ok(())
}

/// Visual sample entries (`hvc1`, `hev1`, `avc1`, `dvh1`, `dvhe`) have a 78-byte fixed
/// header before nested boxes like `colr` and `dvcC`.
fn scan_sample_entries<R: Read + Seek>(
    r: &mut R,
    start: u64,
    end: u64,
    depth: usize,
    meta: &mut Mp4QuickMeta,
) -> std::io::Result<()> {
    let mut pos = start;
    while pos + 8 <= end {
        r.seek(SeekFrom::Start(pos))?;
        let mut hdr = [0u8; 8];
        if r.read_exact(&mut hdr).is_err() {
            break;
        }
        let size = u32::from_be_bytes([hdr[0], hdr[1], hdr[2], hdr[3]]) as u64;
        let kind: [u8; 4] = [hdr[4], hdr[5], hdr[6], hdr[7]];
        if size < 8 || pos + size > end {
            break;
        }
        if &kind == b"dvh1" || &kind == b"dvhe" {
            meta.is_hdr = true;
        }
        if matches!(&kind, b"hvc1" | b"hev1" | b"avc1" | b"dvh1" | b"dvhe" | b"mp4v")
            && pos + 86 < pos + size
        {
            let _ = scan_range(r, pos + 86, pos + size, depth + 1, meta);
        }
        pos += size;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn detects_hmmt_and_hdr_colr_while_skipping_mdat() {
        let dir = std::env::temp_dir().join("aftermovie_mp4_probe_test");
        let _ = std::fs::create_dir_all(&dir);
        let mp4 = dir.join("sample.mp4");

        let mut buf: Vec<u8> = Vec::new();
        // Fake large mdat box (1024 bytes of zeros)
        buf.extend_from_slice(&(1032u32).to_be_bytes());
        buf.extend_from_slice(b"mdat");
        buf.extend_from_slice(&vec![0u8; 1024]);

        // Build HMMT box (1 hilight tag at 2500ms)
        let mut hmmt = Vec::new();
        hmmt.extend_from_slice(&(16u32).to_be_bytes());
        hmmt.extend_from_slice(b"HMMT");
        hmmt.extend_from_slice(&(1u32).to_be_bytes());
        hmmt.extend_from_slice(&(2500u32).to_be_bytes());

        // Build colr box (nclx, primaries=9 BT.2020, transfer=18 HLG, matrix=9)
        let mut colr = Vec::new();
        colr.extend_from_slice(&(18u32).to_be_bytes());
        colr.extend_from_slice(b"colr");
        colr.extend_from_slice(b"nclx");
        colr.extend_from_slice(&(9u16).to_be_bytes());
        colr.extend_from_slice(&(18u16).to_be_bytes());
        colr.extend_from_slice(&(9u16).to_be_bytes());

        // Build mvhd v0 box (timescale=1000, duration=12500 -> 12.5s)
        let mut mvhd = Vec::new();
        mvhd.extend_from_slice(&(28u32).to_be_bytes());
        mvhd.extend_from_slice(b"mvhd");
        mvhd.extend_from_slice(&[0u8; 12]); // version=0, flags, creation, mod
        mvhd.extend_from_slice(&(1000u32).to_be_bytes());
        mvhd.extend_from_slice(&(12500u32).to_be_bytes());

        // Wrap HMMT + colr inside udta, and mvhd + udta inside moov
        let mut udta = Vec::new();
        udta.extend_from_slice(&((8 + hmmt.len() + colr.len()) as u32).to_be_bytes());
        udta.extend_from_slice(b"udta");
        udta.extend_from_slice(&hmmt);
        udta.extend_from_slice(&colr);

        buf.extend_from_slice(&((8 + mvhd.len() + udta.len()) as u32).to_be_bytes());
        buf.extend_from_slice(b"moov");
        buf.extend_from_slice(&mvhd);
        buf.extend_from_slice(&udta);

        let mut f = File::create(&mp4).unwrap();
        f.write_all(&buf).unwrap();

        let meta = quick_probe_mp4(&mp4);
        assert!(meta.has_hilight);
        assert!(meta.is_hdr);
        assert_eq!(meta.duration_s, Some(12.5));
        let _ = std::fs::remove_file(&mp4);
    }
}
