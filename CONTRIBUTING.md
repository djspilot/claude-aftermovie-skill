# Contributing to aftermovie

Thanks for helping improve `aftermovie`! Before making large changes, read [CONTEXT.md](CONTEXT.md) for the project's scope boundaries and design philosophy.

## Local setup

Requires Python 3.10+ and `ffmpeg`/`ffprobe` on your `PATH`.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,mcp]"
aftermovie doctor
```

Optional extras:
- `.[mcp]` — MCP server dependencies (`mcp>=1.0`)
- `.[all]` — adds `opencv-python-headless`, `mediapipe`, `pillow-heif`, `pymupdf` (plus macOS-only `osxphotos` and `pyobjc-framework-ImageCaptureCore`)

## Running checks

```bash
# Lint
ruff check src tests

# Full test suite
pytest

# Frontend JS syntax check (if touching src/aftermovie/select/static/)
node --check src/aftermovie/select/static/app.js
```

Synthetic media fixtures live in `tests/fixtures/` and can be regenerated with `python tests/fixtures/build.py`.

## Architecture map

- `src/aftermovie/telemetry/` — GoPro GPMF recursive KLV parser (`ACCL`/`GYRO`/`GPS5`/`GPS9`) and streaming ISO BMFF `HMMT` HiLight reader.
- `src/aftermovie/analyze/` — Parallel clip analysis (motion, audio, faces, quality, perceptual & semantic embeddings, orientation, Live Photo extraction) + disk cache + per-folder `.aftermovie.json` sidecar store.
- `src/aftermovie/score/` — Cached librosa song analysis + 11-component window scorer (`components.py`, `scorer.py`).
- `src/aftermovie/render/` — Hardware/software encoder profiles, parallel per-cut rendering, prerender cache, speed ramps, smooth face reframing, transitions, titles, and audio ducking.
- `src/aftermovie/select/` — Local HTTP web GUI (`server.py`, `service.py`) and zero-build static frontend (`static/`).
- `src/aftermovie/mcp_server/` — MCP v1/v2 compatible server (`server.py`) and background job registry (`jobs.py`).
- `src/aftermovie/effective_config.py` & `themes.py` — Single source of truth for config precedence (`CLI > env > theme > defaults`).

## Pull request checklist

- Keep changes scoped and focused (avoid unrelated formatting churn).
- Add regression tests in `tests/` for bug fixes and new behaviors.
- Verify `ruff check src tests` and `pytest` pass cleanly.
- Update `README.md`, `SKILL.md`, or `references/*.md` if user-facing behavior or defaults change.
