//! Pure-Rust Adobe `.cube` 3D LUT loader for live WebGL GPU color preview in the Studio Monitor.

use serde::Serialize;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::RwLock;

#[derive(Clone, Debug, Serialize)]
pub struct Lut3dData {
    pub name: String,
    pub size: usize,
    /// Flat RGB floats `[r0, g0, b0, r1, g1, b1, ...]` in `[0.0, 1.0]` (length = `size^3 * 3`).
    pub data: Vec<f32>,
}

#[derive(Default)]
pub struct LutCache {
    entries: RwLock<HashMap<String, Lut3dData>>,
}

impl LutCache {
    pub fn get_or_load(&self, name: &str, search_dirs: &[PathBuf]) -> Option<Lut3dData> {
        let clean = sanitize_lut_name(name)?;
        if let Ok(guard) = self.entries.read() {
            if let Some(hit) = guard.get(&clean) {
                return Some(hit.clone());
            }
        }
        let path = find_lut_file(&clean, search_dirs)?;
        let raw = std::fs::read_to_string(&path).ok()?;
        let parsed = parse_cube(&clean, &raw)?;
        if let Ok(mut guard) = self.entries.write() {
            guard.insert(clean, parsed.clone());
        }
        Some(parsed)
    }
}

fn sanitize_lut_name(raw: &str) -> Option<String> {
    let stem = raw.trim().strip_suffix(".cube").unwrap_or(raw.trim());
    if stem.is_empty()
        || stem.contains('/')
        || stem.contains('\\')
        || stem.contains("..")
        || !stem
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
    {
        return None;
    }
    Some(stem.to_string())
}

fn find_lut_file(name: &str, dirs: &[PathBuf]) -> Option<PathBuf> {
    let fname = format!("{name}.cube");
    for d in dirs {
        let cand = d.join(&fname);
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

pub fn parse_cube(name: &str, text: &str) -> Option<Lut3dData> {
    let mut size: usize = 0;
    let mut data: Vec<f32> = Vec::new();
    for raw_line in text.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(rest) = line.strip_prefix("LUT_3D_SIZE") {
            size = rest.trim().parse::<usize>().ok()?;
            if !(2..=65).contains(&size) {
                return None;
            }
            data.reserve(size * size * size * 3);
            continue;
        }
        if line.starts_with("TITLE")
            || line.starts_with("DOMAIN_MIN")
            || line.starts_with("DOMAIN_MAX")
            || line.starts_with("LUT_1D_SIZE")
        {
            continue;
        }
        let mut parts = line.split_whitespace();
        let (Some(r_s), Some(g_s), Some(b_s)) = (parts.next(), parts.next(), parts.next()) else {
            continue;
        };
        if let (Ok(r), Ok(g), Ok(b)) = (r_s.parse::<f32>(), g_s.parse::<f32>(), b_s.parse::<f32>())
        {
            data.push(r.clamp(0.0, 1.0));
            data.push(g.clamp(0.0, 1.0));
            data.push(b.clamp(0.0, 1.0));
        }
    }
    if size >= 2 && data.len() == size * size * size * 3 {
        Some(Lut3dData {
            name: name.to_string(),
            size,
            data,
        })
    } else {
        None
    }
}

pub fn default_lut_search_dirs(static_dir: &Path, data_dir: &Path) -> Vec<PathBuf> {
    let mut dirs = vec![data_dir.join("luts")];
    // Package assets (installed wheel: aftermovie/_assets/luts)
    if let Some(pkg_dir) = static_dir.parent().and_then(|p| p.parent()) {
        dirs.push(pkg_dir.join("_assets").join("luts"));
    }
    // Editable repo root: <repo>/assets/luts
    if let Some(repo_root) = static_dir
        .parent()
        .and_then(|p| p.parent())
        .and_then(|p| p.parent())
        .and_then(|p| p.parent())
    {
        dirs.push(repo_root.join("assets").join("luts"));
    }
    dirs
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_identity_cube_lut() {
        let cube = r#"
TITLE "Identity 2"
LUT_3D_SIZE 2
0.0 0.0 0.0
1.0 0.0 0.0
0.0 1.0 0.0
1.0 1.0 0.0
0.0 0.0 1.0
1.0 0.0 1.0
0.0 1.0 1.0
1.0 1.0 1.0
"#;
        let parsed = parse_cube("identity", cube).unwrap();
        assert_eq!(parsed.size, 2);
        assert_eq!(parsed.data.len(), 24);
        assert_eq!(parsed.data[21..24], [1.0, 1.0, 1.0]);
    }
}
