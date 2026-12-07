"""Stdlib HTTP server backing the `aftermovie select` web GUI.

Endpoints (all JSON unless otherwise noted):

    GET  /                          → index.html (or a placeholder)
    GET  /api/sources               → [{path, name, kind, thumb_url, selected}, ...]
    GET  /api/options               → dropdown choices for theme/lut/etc.
    GET  /api/plan                  → latest Plan JSON for clips_root
    GET  /api/preferences           → favorited/banned/pinned dict
    GET  /thumbs/<sha1>.jpg         → cached 256x256 JPG (or 404)
    POST /api/selection             → save .aftermovie-selection.json
    POST /api/preferences           → save .aftermovie-preferences.json
    POST /api/render                → launch run_auto in a worker thread → {job_id}
    GET  /api/status/<job_id>       → {state, output_path, log_tail}
    GET  /api/import-sources        → [{name, label, available}, ...]
    POST /api/import                → launch import worker → {job_id, dest_folder}
    GET  /api/import-status/<job_id> → {state, copied, skipped, failed, total, ...}
    GET  /api/song                  → {path, name, duration_s?, tempo_bpm?} | {path: null}
    POST /api/upload-song           → multipart; copies into the song cache → {path, ...}
    POST /api/set-song-path         → {path} → validates + activates the song
    GET  /api/candidate-songs       → [{path, name, duration_s | null}, ...]
    GET  /api/song-info?path=…      → {duration_s, tempo_bpm, energy_curve_samples}
    GET  /api/recent-songs          → [{path, name, last_used_iso}, ...]

The server is intentionally synchronous and single-threaded except for the
render worker (one per render job). Stdlib HTTPServer is the only
dependency here — we don't want to pull Flask/FastAPI into the runtime.

`_Handler` is a thin Adapter: each route parses the request, calls a
`SelectionService` method, and serializes the response. The domain logic
(source discovery, sidecar I/O, plan lookup, render-job lifecycle) all
lives in `service.SelectionService` so a CLI / TUI / inline test can
exercise the same operations without HTTP.

The CLI side is `cli.py::cmd_select`; this module is import-free of argparse
so it can also be driven directly from tests.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from aftermovie.select.service import AUDIO_EXTS, SelectionService

_MAX_JSON_BYTES = 5 * 1024 * 1024        # 5 MB cap on JSON POST bodies
_MAX_UPLOAD_BYTES = 150 * 1024 * 1024    # 150 MB cap on uploaded song files
_LOCAL_ORIGIN_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


def _is_allowed_origin(origin: str | None) -> bool:
    """Reject cross-site POSTs from non-localhost origins (blocks CSRF)."""
    if not origin:
        return True  # non-browser clients (curl, tests) omit Origin
    try:
        parsed = urlparse(origin)
        host = (parsed.hostname or "").lower()
        return parsed.scheme in ("http", "https") and host in _LOCAL_ORIGIN_HOSTS
    except ValueError:
        return False


# ---- multipart helper -------------------------------------------------------

def _parse_multipart_one_file(body: bytes, boundary: str) -> tuple[str, bytes]:
    """Parse a single-file multipart/form-data body; return `(filename, payload)`.

    Minimal stdlib-only parser — handles the one shape the song upload uses
    (one file part). Raises `ValueError` on malformed input so the HTTP
    Adapter can map that to a 400. Filename comes from the part's
    `Content-Disposition` header; if missing, we default to "song".
    """
    delim = ("--" + boundary).encode()
    parts = body.split(delim)
    # parts[0] is the preamble (usually empty); parts[-1] is the closing "--\r\n".
    for part in parts[1:-1]:
        part = part.lstrip(b"\r\n")
        if not part:
            continue
        # Split headers from payload at the first blank line.
        header_blob, _, payload = part.partition(b"\r\n\r\n")
        if not payload:
            continue
        # Strip the trailing CRLF that precedes the next boundary delimiter.
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        header_text = header_blob.decode("utf-8", errors="replace")
        # Require a file part (`filename="..."`) so plain form fields aren't misread as audio.
        m = re.search(r'filename="([^"]*)"', header_text)
        if not m:
            continue
        filename = m.group(1) or "song"
        return filename, payload
    raise ValueError("no file part in multipart body")


# ---- HTTP handler -----------------------------------------------------------

# Class-level state. ThreadingHTTPServer instantiates a fresh handler per
# request, so we hang the per-server SelectionService off the class attrs
# the SelectServer wires up at boot.
class _Handler(BaseHTTPRequestHandler):
    service: SelectionService = None  # type: ignore[assignment]
    static_dir: Path | None = None

    # Stay quiet by default; the CLI prints its own startup banner.
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    # ---- routing helpers ----
    def _send_json(self, body: Any, status: int = 200) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0:
            raise ValueError("negative Content-Length")
        if length > _MAX_JSON_BYTES:
            raise OverflowError("request body too large")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("malformed JSON body") from exc
        if not isinstance(data, dict):
            raise ValueError("expected JSON object")
        return data

    def _serve_media_file(self, path: Path) -> None:
        """Stream a local audio/video file with HTTP Range (206) support."""
        import mimetypes

        if not path.is_file():
            self._send_json({"error": "not_found"}, status=404)
            return
        total_size = path.stat().st_size
        ctype, _ = mimetypes.guess_type(path.name)
        if not ctype:
            ext = path.suffix.lower()
            ctype = "video/mp4" if ext == ".mp4" else "application/octet-stream"

        range_hdr = self.headers.get("Range")
        start = 0
        end = total_size - 1
        status = 200
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",", 1)[0].strip()
            lo_s, _, hi_s = spec.partition("-")
            try:
                if lo_s == "":
                    suffix_len = int(hi_s)
                    start = max(0, total_size - suffix_len)
                else:
                    start = int(lo_s)
                    if hi_s:
                        end = min(total_size - 1, int(hi_s))
                if start < 0 or start > end or start >= total_size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.end_headers()
                    return
                status = 206
            except ValueError:
                start, end, status = 0, total_size - 1, 200

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        self.end_headers()
        with path.open("rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    # ---- GET ----
    def do_GET(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler API
        parsed = urlparse(self.path)
        route = parsed.path
        try:
            if route == "/" or route == "/index.html":
                self._serve_index()
                return
            if route == "/api/sources":
                self._serve_sources()
                return
            if route == "/api/options":
                self._send_json(self.service.available_options())
                return
            if route == "/api/plan":
                self._serve_plan()
                return
            if route == "/api/preferences":
                self._send_json(self.service.get_preferences())
                return
            m = re.match(r"^/thumbs/([A-Fa-f0-9]+)\.jpg$", route)
            if m:
                self._serve_thumb(m.group(1))
                return
            m = re.match(r"^/api/status/([A-Za-z0-9\-]+)$", route)
            if m:
                self._serve_status(m.group(1))
                return
            m = re.match(r"^/api/media/output/([A-Za-z0-9\-]+)$", route)
            if m:
                out_path = self.service.output_path_for_job(m.group(1))
                if out_path is None:
                    self._send_json({"error": "not_found"}, status=404)
                    return
                self._serve_media_file(out_path)
                return
            if route == "/api/engine":
                self._send_json(
                    {
                        "engine": "python",
                        "version": "0.13.2",
                        "live_lut": True,
                        "waveform": True,
                        "filmstrip": True,
                        "horizon_lock": True,
                    }
                )
                return
            m = re.match(r"^/api/lut/([A-Za-z0-9_\-]+)$", route)
            if m:
                self._serve_lut(m.group(1))
                return
            if route == "/api/media/waveform":
                self._serve_waveform(parsed.query)
                return
            if route == "/api/media/filmstrip":
                self._serve_filmstrip(parsed.query)
                return
            if route == "/api/media/clip":
                self._serve_clip_media(parsed.query)
                return
            if route == "/api/media/song":
                song = self.service.song_default
                if song is None or not Path(song).is_file():
                    self._send_json({"error": "not_found"}, status=404)
                    return
                self._serve_media_file(Path(song))
                return
            if route == "/api/import-sources":
                self._serve_import_sources()
                return
            m = re.match(r"^/api/import-status/([A-Za-z0-9\-]+)$", route)
            if m:
                self._serve_import_status(m.group(1))
                return
            if route == "/api/song":
                self._send_json(self.service.current_song())
                return
            if route == "/api/candidate-songs":
                self._send_json(self.service.list_candidate_songs())
                return
            if route == "/api/recent-songs":
                self._send_json(self.service.recent_songs())
                return
            if route == "/api/song-info":
                self._serve_song_info(parsed.query)
                return
            # Static sibling files (app.js, style.css, any future assets).
            # Restricted to `static_dir` so we can't escape via ../ traversal.
            if self.static_dir is not None and "/" not in route.lstrip("/")[1:]:
                name = route.lstrip("/")
                if name and "/" not in name and name not in (".", ".."):
                    candidate = (self.static_dir / name).resolve()
                    try:
                        candidate.relative_to(self.static_dir.resolve())
                    except ValueError:
                        candidate = None
                    if candidate and candidate.is_file():
                        self._serve_static(candidate)
                        return
            self._send_json({"error": "not_found", "path": route}, status=404)
        except Exception as e:
            self._send_json({"error": "server_error", "detail": str(e)}, status=500)

    # ---- POST ----
    def do_POST(self) -> None:  # noqa: N802
        if not _is_allowed_origin(self.headers.get("Origin")):
            self._send_json({"error": "forbidden", "detail": "disallowed Origin"}, status=403)
            return
        parsed = urlparse(self.path)
        route = parsed.path
        try:
            if route == "/api/upload-song":
                self._handle_upload_song()
                return
            m = re.match(r"^/api/cancel/([A-Za-z0-9\-]+)$", route)
            if m:
                ok = self.service.cancel_render(m.group(1))
                self._send_json({"cancelled": ok})
                return
            try:
                body = self._read_json()
            except OverflowError as e:
                self._send_json({"error": "payload_too_large", "detail": str(e)}, status=413)
                return
            except ValueError as e:
                self._send_json({"error": "bad_request", "detail": str(e)}, status=400)
                return
            if route == "/api/selection":
                self._handle_selection(body)
                return
            if route == "/api/preferences":
                self._handle_preferences(body)
                return
            if route == "/api/render":
                self._handle_render(body)
                return
            if route == "/api/render-plan":
                self._handle_render_plan(body)
                return
            if route == "/api/plan/generate":
                self._handle_plan_generate(body)
                return
            if route == "/api/plan/edit":
                self._handle_plan_edit(body)
                return
            if route == "/api/plan/undo":
                self._handle_plan_undo()
                return
            if route == "/api/plan/redo":
                self._handle_plan_redo()
                return
            if route == "/api/import":
                self._handle_import(body)
                return
            if route == "/api/set-song-path":
                self._handle_set_song_path(body)
                return
            self._send_json({"error": "not_found", "path": route}, status=404)
        except Exception as e:
            self._send_json({"error": "server_error", "detail": str(e)}, status=500)

    # ---- handlers ----
    def _serve_index(self) -> None:
        if self.static_dir is not None:
            idx = self.static_dir / "index.html"
            if idx.is_file():
                try:
                    body = idx.read_bytes()
                    self._send_bytes(body, "text/html; charset=utf-8")
                    return
                except OSError:
                    pass
        body = (
            b"<!doctype html><html><head><meta charset='utf-8'>"
            b"<title>aftermovie select</title></head><body>"
            b"<h1>aftermovie select</h1>"
            b"<p>The frontend hasn't been bundled yet. The JSON API is live at "
            b"<code>/api/sources</code>.</p></body></html>"
        )
        self._send_bytes(body, "text/html; charset=utf-8")

    def _serve_static(self, path: Path) -> None:
        import mimetypes

        try:
            body = path.read_bytes()
        except OSError:
            self._send_json({"error": "not_found", "path": str(path)}, status=404)
            return
        content_type, _ = mimetypes.guess_type(path.name)
        self._send_bytes(body, content_type or "application/octet-stream")

    def _serve_sources(self) -> None:
        rows = self.service.list_sources()
        payload = [{
            "path": r.path,
            "name": r.name,
            "kind": r.kind,
            "thumb_url": r.thumb_url,
            "selected": r.selected,
            "captured_at": r.captured_at,
            "size_bytes": r.size_bytes,
            "has_hilight": r.has_hilight,
            "has_face": r.has_face,
            "is_hdr": r.is_hdr,
            "duration_s": r.duration_s,
            "in_plan": r.in_plan,
        } for r in rows]
        self._send_json(payload)

    def _serve_plan(self) -> None:
        plan = self.service.latest_plan() or self.service._active_plan
        if plan is None:
            self._send_json({"error": "no_plan"}, status=404)
            return
        out = dict(plan)
        out["_history"] = self.service.history_state()
        self._send_json(out)

    def _serve_thumb(self, key: str) -> None:
        body = self.service.thumb_for_key(key)
        if body is None:
            self._send_json({"error": "not_found"}, status=404)
            return
        self._send_bytes(body, "image/jpeg")

    def _serve_lut(self, name: str) -> None:
        from aftermovie.config import resolve_lut

        lut_path = resolve_lut(name)
        if lut_path is None or not lut_path.is_file():
            self._send_json({"error": "lut_not_found", "name": name}, status=404)
            return
        size = 0
        data: list[float] = []
        for raw_line in lut_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("LUT_3D_SIZE"):
                try:
                    size = int(line.split()[1])
                except (IndexError, ValueError):
                    size = 0
                continue
            if line.startswith(("TITLE", "DOMAIN_MIN", "DOMAIN_MAX", "LUT_1D_SIZE")):
                continue
            parts = line.split()
            if len(parts) >= 3:
                try:
                    data.extend(
                        (
                            max(0.0, min(1.0, float(parts[0]))),
                            max(0.0, min(1.0, float(parts[1]))),
                            max(0.0, min(1.0, float(parts[2]))),
                        )
                    )
                except ValueError:
                    continue
        if size < 2 or len(data) != size * size * size * 3:
            self._send_json({"error": "invalid_lut", "name": name}, status=500)
            return
        self._send_json({"name": name, "size": size, "data": data})

    def _serve_waveform(self, query: str) -> None:
        import struct
        import subprocess
        from urllib.parse import parse_qs

        song = self.service.song_default
        if song is None or not Path(song).is_file():
            self._send_json({"error": "no_song"}, status=404)
            return
        qs = parse_qs(query or "")
        try:
            buckets = max(64, min(1200, int((qs.get("buckets") or ["360"])[0])))
        except ValueError:
            buckets = 360
        try:
            res = subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-i", str(song),
                    "-ac", "1", "-ar", "8000", "-f", "f32le", "pipe:1",
                ],
                capture_output=True,
                timeout=15,
                check=False,
            )
            raw = res.stdout
            n = len(raw) // 4
            if res.returncode != 0 or n < 4:
                self._send_json({"error": "waveform_failed"}, status=500)
                return
            samples = struct.unpack(f"<{n}f", raw[: n * 4])
            raw_peaks: list[float] = []
            max_v = 1e-6
            for i in range(buckets):
                lo = (i * n) // buckets
                hi = min(n, max(lo + 1, ((i + 1) * n) // buckets))
                pk = max((abs(s) for s in samples[lo:hi]), default=0.0)
                if pk > max_v:
                    max_v = pk
                raw_peaks.append(pk)
            peaks = [round(p / max_v, 3) for p in raw_peaks]
            self._send_json(
                {
                    "path": str(song),
                    "duration_s": round(n / 8000.0, 2),
                    "peaks": peaks,
                }
            )
        except Exception as exc:
            self._send_json({"error": "waveform_failed", "detail": str(exc)}, status=500)

    def _serve_filmstrip(self, query: str) -> None:
        import subprocess
        import tempfile
        from urllib.parse import parse_qs

        qs = parse_qs(query or "")
        raw_path = (qs.get("path") or [None])[0]
        if not raw_path:
            self._send_json({"error": "missing path"}, status=400)
            return
        target = Path(raw_path).expanduser().resolve()
        if not target.is_file() or not str(target).startswith(str(self.service.clips_root.resolve())):
            self._send_json({"error": "forbidden"}, status=403)
            return
        try:
            dur = float((qs.get("duration") or ["8.0"])[0])
        except ValueError:
            dur = 8.0
        fps = max(0.05, min(16.0, 8.0 / max(0.4, dur)))
        vf = f"fps={fps:.4f},scale=120:68:force_original_aspect_ratio=increase,crop=120:68,tile=8x1"
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tmp_path = Path(tf.name)
        try:
            res = subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error", "-i", str(target),
                    "-vf", vf, "-frames:v", "1", "-q:v", "6", "-update", "1",
                    str(tmp_path),
                ],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if res.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size >= 128:
                self._send_bytes(tmp_path.read_bytes(), "image/jpeg")
                return
            self._send_json({"error": "filmstrip_failed"}, status=404)
        finally:
            tmp_path.unlink(missing_ok=True)

    def _serve_status(self, job_id: str) -> None:
        body = self.service.status(job_id)
        if body is None:
            self._send_json({"error": "not_found", "job_id": job_id}, status=404)
            return
        self._send_json(body)

    def _handle_selection(self, body: dict[str, Any]) -> None:
        raw = body.get("excluded")
        if not isinstance(raw, list):
            self._send_json({"error": "bad_request",
                             "detail": "expected JSON body with 'excluded': []"},
                            status=400)
            return
        result = self.service.save_selection(raw)
        self._send_json({"ok": True, "sidecar": str(result.sidecar),
                         "filename": result.filename, "n_excluded": result.n_items})

    def _handle_preferences(self, body: dict[str, Any]) -> None:
        if not isinstance(body, dict):
            self._send_json({"error": "bad_request",
                             "detail": "expected JSON object"},
                            status=400)
            return
        self.service.save_preferences(body)
        self._send_json({"ok": True})

    def _handle_render(self, body: dict[str, Any]) -> None:
        job = self.service.start_render(body)
        self._send_json({"job_id": job.job_id})

    def _handle_render_plan(self, body: dict[str, Any]) -> None:
        try:
            job = self.service.start_render_plan(body)
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)}, status=400)
            return
        self._send_json({"job_id": job.job_id})

    def _handle_plan_generate(self, body: dict[str, Any]) -> None:
        try:
            res = self.service.generate_plan(body)
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)}, status=400)
            return
        self._send_json(res)

    def _handle_plan_edit(self, body: dict[str, Any]) -> None:
        ops = body.get("ops")
        if not isinstance(ops, list):
            self._send_json({"error": "bad_request",
                             "detail": "expected JSON body with 'ops': []"}, status=400)
            return
        try:
            plan = self.service.edit_plan(ops)
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)}, status=400)
            return
        plan["_history"] = self.service.history_state()
        self._send_json(plan)

    def _handle_plan_undo(self) -> None:
        try:
            plan = self.service.undo_plan()
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)}, status=400)
            return
        plan["_history"] = self.service.history_state()
        self._send_json(plan)

    def _handle_plan_redo(self) -> None:
        try:
            plan = self.service.redo_plan()
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)}, status=400)
            return
        plan["_history"] = self.service.history_state()
        self._send_json(plan)

    def _serve_clip_media(self, query: str) -> None:
        """Stream a clip file inside `clips_root` (or materialized still cache) with Range support."""
        qs = parse_qs(query)
        raw = (qs.get("path") or [""])[0]
        if not raw:
            self._send_json({"error": "bad_request", "detail": "missing path"}, status=400)
            return
        target = Path(raw).expanduser().resolve()
        allowed_roots = [self.service.clips_root.resolve()]
        try:
            from aftermovie.config import data_dir
            allowed_roots.append((data_dir() / "cache" / "stills").resolve())
        except Exception:
            pass
        in_allowed = False
        for root in allowed_roots:
            try:
                target.relative_to(root)
                in_allowed = True
                break
            except ValueError:
                continue
        if not in_allowed or not target.is_file():
            self._send_json({"error": "forbidden", "detail": "clip path outside allowed root"}, status=403)
            return
        self._serve_media_file(target)

    def _serve_import_sources(self) -> None:
        try:
            self._send_json(self.service.available_import_sources())
        except ModuleNotFoundError:
            self._send_json({"error": "import_module_missing"}, status=503)

    def _serve_import_status(self, job_id: str) -> None:
        body = self.service.import_status(job_id)
        if body is None:
            self._send_json({"error": "not_found", "job_id": job_id}, status=404)
            return
        self._send_json(body)

    # ---- song picker handlers (D1-D4) ----

    def _handle_set_song_path(self, body: dict[str, Any]) -> None:
        """Validate `path` exists + is audio; activate it on the service."""
        raw = body.get("path")
        if not isinstance(raw, str) or not raw:
            self._send_json({"error": "bad_request",
                             "detail": "expected JSON body with 'path'"},
                            status=400)
            return
        try:
            info = self.service.set_song(Path(raw))
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)},
                            status=400)
            return
        self._send_json({"ok": True, **info})

    def _handle_upload_song(self) -> None:
        """Copy a multipart-uploaded song into the server cache + activate it.

        We parse the multipart body ourselves (no Flask/FastAPI dep). The
        cache lives at `~/.skills-data/aftermovie/songs/<sha1>.<ext>` so
        re-uploading the same file is idempotent (the SHA1 of the content
        keys the destination).
        """
        ctype = self.headers.get("Content-Type") or ""
        if "multipart/form-data" not in ctype:
            self._send_json({"error": "bad_request",
                             "detail": "expected multipart/form-data"},
                            status=400)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json({"error": "bad_request",
                             "detail": "invalid Content-Length"}, status=400)
            return
        if length <= 0:
            self._send_json({"error": "bad_request",
                             "detail": "empty upload"},
                            status=400)
            return
        if length > _MAX_UPLOAD_BYTES:
            self._send_json({"error": "payload_too_large",
                             "detail": "song upload exceeds 150 MB limit"},
                            status=413)
            return
        # Extract boundary.
        m = re.search(r"boundary=(.+?)(?:;|$)", ctype)
        if not m:
            self._send_json({"error": "bad_request",
                             "detail": "missing multipart boundary"},
                            status=400)
            return
        boundary = m.group(1).strip().strip('"')
        try:
            filename, payload = _parse_multipart_one_file(
                self.rfile.read(length), boundary,
            )
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)},
                            status=400)
            return
        if not payload:
            self._send_json({"error": "bad_request",
                             "detail": "no file content"},
                            status=400)
            return

        # Validate audio extension BEFORE writing anything to disk.
        ext = Path(filename or "song").suffix.lower() or ".mp3"
        if ext not in AUDIO_EXTS:
            self._send_json({"error": "bad_request",
                             "detail": f"unsupported audio extension: {ext}"},
                            status=400)
            return

        import hashlib
        from aftermovie.config import data_dir

        sha = hashlib.sha1(payload).hexdigest()
        songs_dir = data_dir() / "songs"
        songs_dir.mkdir(parents=True, exist_ok=True)
        dest = songs_dir / f"{sha}{ext}"
        if not dest.is_file():
            try:
                dest.write_bytes(payload)
            except OSError as e:
                self._send_json({"error": "server_error", "detail": str(e)},
                                status=500)
                return

        try:
            info = self.service.set_song(dest)
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)},
                            status=400)
            return
        self._send_json({"ok": True, **info})

    def _serve_song_info(self, query: str) -> None:
        """Lazy-analyze the song at `?path=…` and return cached JSON."""
        params = parse_qs(query or "")
        raw = (params.get("path") or [""])[0]
        if not raw:
            self._send_json({"error": "bad_request",
                             "detail": "missing 'path' query"},
                            status=400)
            return
        try:
            info = self.service.song_info(Path(raw))
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)},
                            status=400)
            return
        self._send_json(info)

    def _handle_import(self, body: dict[str, Any]) -> None:
        try:
            job = self.service.start_import(
                since=str(body.get("since", "")),
                until=str(body.get("until", "")),
                source_names=list(body.get("sources") or []),
                dest_parent=body.get("dest_parent"),
                dry_run=bool(body.get("dry_run", False)),
            )
        except ValueError as e:
            self._send_json({"error": "bad_request", "detail": str(e)}, status=400)
            return
        except ModuleNotFoundError:
            self._send_json({"error": "import_module_missing"}, status=503)
            return
        self._send_json({"job_id": job.job_id, "dest_folder": job.dest_folder})


# ---- server boot ------------------------------------------------------------

class SelectServer:
    """Boot/teardown wrapper around `ThreadingHTTPServer` for the select GUI.

    Tests use this as a context manager; the CLI calls `serve_forever()`
    directly and lets Ctrl-C raise KeyboardInterrupt.
    """

    def __init__(self, clips: Path, *, port: int = 8765,
                 song: Path | None = None, static_dir: Path | None = None) -> None:
        clips_root = Path(clips).expanduser().resolve()
        if not clips_root.is_dir():
            raise NotADirectoryError(f"--clips path is not a directory: {clips_root}")
        if static_dir is None:
            static_dir = Path(__file__).resolve().parent / "static"

        self.service = SelectionService(clips_root, song_default=song)

        # Fresh per-server handler subclass so multiple SelectServers can
        # coexist (e.g. parallel tests) without sharing class-level state.
        class Handler(_Handler):
            pass
        Handler.service = self.service
        Handler.static_dir = static_dir
        self._handler_cls = Handler

        self.clips_root = clips_root
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- public surface ----
    @property
    def url(self) -> str:
        return f"http://localhost:{self.port}/"

    def __enter__(self) -> "SelectServer":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def start(self) -> None:
        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), self._handler_cls)
        # If port=0 was passed, capture the OS-assigned port.
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name=f"select-http-{self.port}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def serve_forever(self) -> None:
        """Blocking variant used by the CLI; calls SelectServer.stop() on Ctrl-C."""
        if self._httpd is None:
            self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), self._handler_cls)
            self.port = self._httpd.server_address[1]
        try:
            self._httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()


def find_rust_editor_binary() -> Path | None:
    """Locate the compiled native Rust `aftermovie-editor` binary if installed."""
    env_bin = os.environ.get("AFTERMOVIE_RUST_EDITOR")
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return p

    # Repo-local release/debug builds (editable install).
    repo_root = Path(__file__).resolve().parents[3]
    for profile in ("release", "debug"):
        cand = repo_root / "rust" / "aftermovie-editor" / "target" / profile / "aftermovie-editor"
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand

    # Installed into ~/.skills-data/aftermovie/bin/ by setup.sh.
    try:
        from aftermovie.config import data_dir

        installed = data_dir() / "bin" / "aftermovie-editor"
        if installed.is_file() and os.access(installed, os.X_OK):
            return installed
    except Exception:
        pass

    on_path = shutil.which("aftermovie-editor")
    if on_path:
        return Path(on_path)
    return None


class HybridRustSelectServer:
    """Co-launches the native Rust `aftermovie-editor` binary in front of Python `SelectServer`.

    Hot paths (static UI, parallel source scan + MP4 HiLight/HDR probe, parallel
    thumbnails, zero-blocking async HTTP Range 4K video/song streaming, atomic
    selection saves) run natively in Rust; ML/librosa/render/MTP endpoints proxy
    seamlessly over loopback to the internal Python worker.
    """

    def __init__(
        self,
        clips: Path,
        *,
        port: int = 8765,
        song: Path | None = None,
        static_dir: Path | None = None,
        rust_bin: Path | None = None,
    ) -> None:
        self.clips_root = Path(clips).expanduser().resolve()
        if not self.clips_root.is_dir():
            raise NotADirectoryError(f"--clips path is not a directory: {self.clips_root}")
        self.static_dir = (
            Path(static_dir).resolve()
            if static_dir is not None
            else Path(__file__).resolve().parent / "static"
        )
        self.rust_bin = rust_bin or find_rust_editor_binary()
        if self.rust_bin is None:
            raise FileNotFoundError(
                "Native Rust `aftermovie-editor` binary not found. "
                "Build it with: cargo build --release --manifest-path rust/aftermovie-editor/Cargo.toml"
            )
        self.requested_port = port
        self.port = port
        self.song = Path(song).expanduser().resolve() if song else None
        self._py_backend = SelectServer(
            self.clips_root, port=0, song=self.song, static_dir=self.static_dir
        )
        self._proc: subprocess.Popen[str] | None = None

    @property
    def service(self) -> SelectionService:
        return self._py_backend.service

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def __enter__(self) -> "HybridRustSelectServer":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def start(self) -> None:
        from aftermovie.config import data_dir

        import sys as _sys

        self._py_backend.start()
        backend_url = f"http://127.0.0.1:{self._py_backend.port}"
        cmd = [
            str(self.rust_bin),
            "--clips", str(self.clips_root),
            "--port", str(self.requested_port),
            "--static-dir", str(self.static_dir),
            "--python-backend", backend_url,
            "--python-bin", str(_sys.executable),
            "--data-dir", str(data_dir()),
        ]
        if self.song is not None:
            cmd.extend(["--song", str(self.song)])

        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        deadline = time.monotonic() + 10.0
        ready_line = ""
        assert self._proc.stdout is not None
        while time.monotonic() < deadline:
            line = self._proc.stdout.readline()
            if line:
                ready_line = line.strip()
                if ready_line.startswith("READY http://"):
                    bound = ready_line.split("READY http://", 1)[1]
                    self.port = int(bound.rsplit(":", 1)[1].rstrip("/"))
                    return
            if self._proc.poll() is not None:
                rc = self._proc.returncode
                err = self._proc.stderr.read() if self._proc.stderr else ""
                self.stop()
                raise RuntimeError(
                    f"aftermovie-editor exited early ({rc}): {err.strip()}"
                )
            time.sleep(0.02)
        self.stop()
        raise TimeoutError("Timed out waiting for Rust aftermovie-editor READY signal")

    def stop(self) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=2)
            self._proc = None
        self._py_backend.stop()


def run(clips: Path, *, port: int = 8765, song: Path | None = None,
        open_browser: bool = True, engine: str = "auto") -> None:
    """CLI entry point — print banner, optionally open browser, block on serve."""
    rust_bin = find_rust_editor_binary() if engine in ("auto", "rust") else None
    if engine == "rust" and rust_bin is None:
        raise RuntimeError(
            "Requested --engine rust, but `aftermovie-editor` binary was not found.\n"
            "Build it with: cargo build --release --manifest-path rust/aftermovie-editor/Cargo.toml"
        )

    srv: SelectServer | HybridRustSelectServer
    if rust_bin is not None:
        srv = HybridRustSelectServer(clips, port=port, song=song, rust_bin=rust_bin)
        engine_label = f"Rust ({rust_bin})"
    else:
        srv = SelectServer(clips, port=port, song=song)
        engine_label = "Python (stdlib)"

    srv.start()
    print(f"Engine: {engine_label}", flush=True)
    print(f"Server: {srv.url}", flush=True)
    print(f"Clips:  {srv.clips_root}", flush=True)
    print("Press Ctrl-C to stop.", flush=True)
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(srv.url)
        except Exception:
            pass
    try:
        # Block until interrupted. We use a sleep loop so the daemon HTTP
        # thread / Rust child process keeps running cleanly.
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
