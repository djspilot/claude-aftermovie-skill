#!/usr/bin/env bash
# aftermovie/scripts/setup.sh — one-time setup, idempotent.
# Installs the `aftermovie` package into a local venv so the user's global
# Python stays clean.

set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="${HOME}/.skills-data/aftermovie"
VENV="${DATA_DIR}/venv"

echo "==> aftermovie setup"
echo "    Skill:    ${SKILL_DIR}"
echo "    Data:     ${DATA_DIR}"

# ---- ffmpeg ------------------------------------------------------------------
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo ""
  echo "  ! ffmpeg not found. Install it first:"
  echo "      brew install ffmpeg          (macOS)"
  echo "      apt-get install -y ffmpeg    (Debian/Ubuntu)"
  echo ""
  exit 1
fi
echo "    ffmpeg:   $(ffmpeg -version | head -n1)"

# ---- exiftool (optional — for single-file Live Photo extraction) -------------
if command -v exiftool >/dev/null 2>&1; then
  echo "    exiftool: $(exiftool -ver) (enables single-file Live Photo motion)"
else
  echo "    exiftool: not installed — install to extract motion from single-file"
  echo "              iPhone Live Photos / Pixel Motion Photos:"
  echo "                brew install exiftool          (macOS)"
  echo "                apt-get install -y libimage-exiftool-perl  (Debian/Ubuntu)"
fi

# ---- Python (3.10 - 3.12) ----------------------------------------------------
pick_python() {
  for cand in python3.12 python3.11 python3.10 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      local v
      v="$("$cand" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
      case "$v" in
        3.10|3.11|3.12) echo "$cand"; return 0 ;;
      esac
    fi
  done
  return 1
}

PY="$(pick_python || true)"
if [ -z "${PY}" ]; then
  echo "  ! Need Python 3.10-3.12. Install with: brew install python@3.12"
  exit 1
fi
echo "    python:   $("${PY}" --version) ($(command -v "${PY}"))"

# ---- venv --------------------------------------------------------------------
mkdir -p "${DATA_DIR}"
if [ ! -d "${VENV}" ]; then
  echo "    Creating venv at ${VENV}..."
  "${PY}" -m venv "${VENV}"
fi
"${VENV}/bin/pip" install --upgrade pip --quiet

# ---- install package ---------------------------------------------------------
echo "    Installing aftermovie..."
if ! "${VENV}/bin/pip" install -e "${SKILL_DIR}[all]" --quiet; then
  echo "    ! optional [all] extras failed (usually mediapipe) — falling back to [mcp]..."
  "${VENV}/bin/pip" install -e "${SKILL_DIR}[mcp]" --quiet
fi

# ---- MCP registration --------------------------------------------------------
# Write a stanza into ~/.claude/.mcp.json so Claude Code auto-spawns the server.
MCP_CONFIG="${HOME}/.claude/.mcp.json"
mkdir -p "$(dirname "${MCP_CONFIG}")"

MCP_CONFIG="${MCP_CONFIG}" VENV="${VENV}" SKILL_DIR="${SKILL_DIR}" DATA_DIR="${DATA_DIR}" \
"${VENV}/bin/python" - <<'PYEOF'
import json, os, tempfile
from pathlib import Path

mcp_path = Path(os.environ["MCP_CONFIG"])
venv = os.environ["VENV"]
skill_dir = os.environ["SKILL_DIR"]
data_dir = os.environ["DATA_DIR"]

try:
    with mcp_path.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        cfg = {}
except (FileNotFoundError, json.JSONDecodeError):
    cfg = {}

cfg.setdefault("mcpServers", {})["aftermovie"] = {
    "command": str(Path(venv) / "bin" / "aftermovie-mcp"),
    "args": [],
}
mcp_path.parent.mkdir(parents=True, exist_ok=True)
fd, tmp_name = tempfile.mkstemp(dir=str(mcp_path.parent), prefix=".mcp_", suffix=".tmp")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp_name, mcp_path)
except BaseException:
    Path(tmp_name).unlink(missing_ok=True)
    raise
print(f"    MCP:      registered 'aftermovie' in {mcp_path}")

cfg_out = Path(data_dir) / "config.json"
cfg_out.parent.mkdir(parents=True, exist_ok=True)
cfg_out.write_text(json.dumps({
    "venv": venv,
    "skill_dir": skill_dir,
    "data_dir": data_dir,
}, indent=2), encoding="utf-8")
PYEOF

# ---- Optional Rust editor server (prebuilt GitHub Release or local cargo) ---
RUST_MANIFEST="${SKILL_DIR}/rust/aftermovie-editor/Cargo.toml"
RUST_BIN="${DATA_DIR}/bin/aftermovie-editor"
mkdir -p "${DATA_DIR}/bin"

try_download_prebuilt_rust() {
  local os arch asset url
  os="$(uname -s)"
  arch="$(uname -m)"
  if [ "${os}" = "Darwin" ] && [ "${arch}" = "arm64" ]; then
    asset="aftermovie-editor-macos-arm64"
  elif [ "${os}" = "Linux" ] && [ "${arch}" = "x86_64" ]; then
    asset="aftermovie-editor-linux-x86_64"
  else
    return 1
  fi
  if ! command -v curl >/dev/null 2>&1; then
    return 1
  fi
  url="https://github.com/djspilot/claude-aftermovie-skill/releases/latest/download/${asset}"
  echo "    Rust UI:  downloading prebuilt ${asset}..."
  if curl -fsSL --connect-timeout 5 --max-time 60 "${url}" -o "${RUST_BIN}.tmp"; then
    chmod +x "${RUST_BIN}.tmp"
    if "${RUST_BIN}.tmp" --version >/dev/null 2>&1; then
      mv "${RUST_BIN}.tmp" "${RUST_BIN}"
      echo "    Rust UI:  ${RUST_BIN} (prebuilt ready)"
      return 0
    fi
    rm -f "${RUST_BIN}.tmp"
  fi
  return 1
}

if [ "${AFTERMOVIE_SKIP_PREBUILT:-0}" != "1" ] && try_download_prebuilt_rust; then
  true
elif [ -f "${RUST_MANIFEST}" ]; then
  if command -v cargo >/dev/null 2>&1; then
    echo "    Building native Rust editor server (aftermovie-editor)..."
    if cargo build --release --manifest-path "${RUST_MANIFEST}" --quiet; then
      cp "${SKILL_DIR}/rust/aftermovie-editor/target/release/aftermovie-editor" "${RUST_BIN}"
      chmod +x "${RUST_BIN}"
      echo "    Rust UI:  ${RUST_BIN} (compiled locally)"
    else
      echo "    ! Rust editor build failed — aftermovie select will use the Python server."
    fi
  else
    echo "    Rust UI:  no prebuilt binary or cargo found — aftermovie select will use Python server."
  fi
fi

# ---- self-check --------------------------------------------------------------
echo ""
"${VENV}/bin/aftermovie" doctor

echo ""
echo "Setup complete."
echo ""
echo "Try it from Claude Code:"
echo "  'make me an aftermovie from ~/Movies/MyTrip using ~/Music/song.mp3'"
echo ""
echo "Or from the shell:"
echo "  ${VENV}/bin/aftermovie auto \\"
echo "    --clips ~/Movies/MyTrip \\"
echo "    --song ~/Music/song.mp3 \\"
echo "    --output ~/Movies/aftermovie.mp4"
echo ""
echo "To uninstall the MCP entry, edit ${MCP_CONFIG} and remove the 'aftermovie' key."
