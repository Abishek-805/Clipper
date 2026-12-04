"""Loopback browser console for the Personal Preview single-episode workflow."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import math
import os
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from clipper import _manifest_clip_path, process_video, probe, rerender_single_clip
from main import ANALYSIS_CACHE, APP_STATE, OUTPUT, PREFERENCES, _read_json, _whisper_model_cached, _write_json
from model_manager import ModelManager
from diagnostics import gpu_activity
from source_import import import_source
from source_profiles import validate_profile, profile_zones
from daily_workflow import available_versions, manual_clip, restore_version, byte_range, export_delivery, transcript_rows, whisper_transcript
from dialogue import release_cues
from glossary import load_glossary, glossary_path, source_fingerprint
from structure import prepare_structure, apply_overrides, write_json as write_structure_json
from known_moments import interval_preview, load_review as load_known_review, save_decision as save_known_decision, preview as known_preview

_LOCK = threading.RLock()
_CANCEL: threading.Event | None = None
_STATE = {"state": "idle", "status": "Choose one local video file.", "logs": [], "job_folder": None,
          "report": None, "rendering": False, "rerender_result": None}
_MANIFEST_CACHE: dict[str, tuple[int, dict]] = {}
_GPU_SAMPLE = {"sampling": False, "time": 0.0, "value": {"available": False}}
_GPU_LOCK = threading.Lock()
_ALLOWED_CAPTIONS = {"Whisper transcription", "Whisper translation to English", "Release subtitles", "None"}
_WHISPER_SETUP_MESSAGE = ('Whisper small is missing. Run setup.bat and choose Y for Whisper, or run '
                          '.venv\\Scripts\\python.exe browser_preview.py --setup-whisper. '
                          'Choose None to keep clipping without captions.')
_STATUS_REPORT_FIELDS = ("schema", "job_id", "source", "source_profile", "source_path", "source_size", "source_mtime_ns",
    "source_fingerprint", "selected_audio_stream_index", "selected_audio_stream", "caption_mode",
    "visual_analysis", "transcription_executed", "transcription_device", "transcription_compute_type", "transcription_fallback_reason", "cache",
    "candidate_count", "selected_draft_count", "selection_status", "job_output_directory", "failure", "render_failures", "drafts")

PAGE = (Path(__file__).parent / "web" / "index.html").read_text(encoding="utf-8-sig")


def _operation_active():
    return _STATE.get("state") == "running" or any(_STATE.get(k) for k in ("rendering", "importing", "reviewing"))


def _sample_gpu_activity():
    value = gpu_activity()
    with _GPU_LOCK:
        _GPU_SAMPLE.update(time=time.monotonic(), value=value, sampling=False)


def _publish(**changes):
    with _LOCK:
        _STATE.update(changes)
        snapshot = dict(_STATE)
        try:
            if isinstance(snapshot.get("report"), dict):
                snapshot["report"] = {key: snapshot["report"].get(key) for key in _STATUS_REPORT_FIELDS}
            _write_json(APP_STATE / "browser_preview_status.json", snapshot)
        except OSError:
            pass


def setup_whisper():
    from faster_whisper.utils import download_model

    print("Preparing Whisper small for offline captions. This one-time download contacts Hugging Face.", flush=True)
    try:
        path = Path(download_model("small"))
        if not (path / "model.bin").is_file():
            raise RuntimeError("The downloaded model is incomplete")
    except Exception as exc:
        raise SystemExit(f"Whisper setup failed: {exc}") from exc
    print("Whisper small is ready. Local transcription can now run offline.")


def _probe_source(raw: str):
    source = Path(raw).expanduser().resolve(strict=True)
    if not source.is_file() or source.suffix.lower() not in {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}:
        raise ValueError("Choose a supported local video file.")
    info = probe(source)
    return source, info


def _job_path(job_id: str) -> Path:
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job_id):
        raise ValueError("Invalid job identifier")
    path = (OUTPUT / "jobs" / job_id).resolve()
    if path.parent != (OUTPUT / "jobs").resolve():
        raise ValueError("Invalid job path")
    return path


def _finish_job(**changes):
    global _CANCEL
    with _LOCK:
        _CANCEL = None
        _publish(**changes)


def _resume_request(folder: Path):
    request = _read_json(folder / "job-request.json")
    if (isinstance(request, dict) and request.get("schema") == 1
            and all(isinstance(request.get(key), str) for key in
                    ("source", "source_fingerprint", "caption_mode", "source_profile", "started_at"))
            and isinstance(request.get("preferences"), dict)):
        return request
    return None


def _read_job(folder: Path):
    manifest = folder / "analysis.json"
    if manifest.is_file():
        report = json.loads(manifest.read_text(encoding="utf-8"))
    else:
        request = _resume_request(folder)
        if request is None:
            raise ValueError("Saved job has no analysis or request")
        report = {"source": Path(request["source"]).name, "source_path": request["source"],
                  "clips": [], "job_outcome": "interrupted"}
    if not isinstance(report, dict) or not isinstance(report.get("clips"), list):
        raise ValueError("Saved job has no valid clip manifest")
    report["drafts"] = [{"filename": c["filename"], "srt": Path(c["filename"]).with_suffix(".srt").name,
        "start": c.get("start"), "end": c.get("end"), "edit_version": len(c.get("edit_history", [])),
        "media_revision": str(artifact.stat().st_mtime_ns), "available_versions": available_versions(artifact),
        "technical_validation": c.get("validation", "PROVISIONAL"), "caption_position": c.get("caption_position"),
        "overlays": c.get("overlays", {}), "render_preset": (c.get("render") or {}).get("render_preset", "fast"),
        "encoder": (c.get("render") or {}).get("encoder"), "encoder_note": (c.get("render") or {}).get("encoder_note"),
        "zone_warnings": c.get("zone_warnings", []), "selection_reason": c.get("reason", ""),
        "possible_replay": c.get("possible_replay"), "glossary_replacements": (c.get("render") or {}).get("glossary_replacements", [])}
        for c in report["clips"] if isinstance(c, dict) and (artifact := _manifest_clip_path(folder, c.get("filename"))) is not None
        and artifact.is_file()]
    report["selected_draft_count"] = len(report["drafts"])
    return report


def _saved_outcome(report):
    if report.get("job_outcome") in {"failed", "interrupted", "completed", "partial"}:
        return report["job_outcome"]
    if report.get("queue_stage") == "COMPLETED_WITH_ERRORS":
        return "partial" if report["drafts"] else "failed"
    if report.get("queue_stage") in {"RENDERING", "READY_TO_RENDER", "ANALYZED"}:
        return "interrupted"
    return "completed"


def _open_job(job_id: str, *, finished=False, status=None, rerender_result=None):
    folder = _job_path(job_id)
    report = _read_job(folder)
    outcome = _saved_outcome(report)
    publish = _finish_job if finished else _publish
    publish(state=outcome, report=report, job_id=job_id, job_folder=str(folder),
            rendering=False, rerender_result=rerender_result,
            status=status or f"Opened {outcome} job · {len(report['drafts'])} saved draft(s)")


def _restore_session(saved):
    if not isinstance(saved, dict):
        return
    _STATE.update(saved, reviewing=False, rendering=False, importing=False)
    if saved.get("state") == "running" or saved.get("rendering"):
        try:
            folder = _job_path(saved.get("job_id"))
            report = _read_job(folder)
        except (OSError, ValueError, TypeError):
            report = None
        count = len(report["drafts"]) if report else 0
        _STATE.update(state="interrupted", status=f"Previous operation interrupted · {count} saved draft(s)",
                      report=report, model_status=None, rerender_result=None)


_restore_session(_read_json(APP_STATE / "browser_preview_status.json"))


def _run_job(source: Path, audio_index: int | None, caption_mode: str, job_id: str, source_profile="general", clip_count=None, *, resume=False):
    global _CANCEL
    try:
        _execute_job(source, audio_index, caption_mode, job_id, source_profile, clip_count, resume=resume)
    except Exception as exc:
        _finish_job(state="failed", rendering=False, status=f"Could not run job: {exc}")


def _execute_job(source: Path, audio_index: int | None, caption_mode: str, job_id: str, source_profile="general", clip_count=None, *, resume=False):
    validate_profile(source_profile)
    global _CANCEL
    job_dir = _job_path(job_id)
    cache_key = hashlib.sha256(str(source.resolve()).casefold().encode("utf-8")).hexdigest()[:20]
    cache_dir = ANALYSIS_CACHE / cache_key
    stat = source.stat()
    source_fp = source_fingerprint(source)
    if resume:
        request = _resume_request(job_dir)
        if request is None or request["source_fingerprint"] != source_fp:
            raise ValueError("The original recording changed. Generate a new job with this source.")
        settings = request["preferences"]
    else:
        settings = _read_json(PREFERENCES) or {}
        job_dir.mkdir(parents=True, exist_ok=False)
        request = {"schema": 1, "source": str(source.resolve()), "source_fingerprint": source_fp,
                   "audio_index": audio_index, "caption_mode": caption_mode, "source_profile": source_profile,
                   "clip_count": clip_count, "preferences": settings, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        _write_json(job_dir / "job-request.json", request)
    _publish(state="running", status=f"{'Resuming' if resume else 'Analyzing'} {source.name}", logs=[], job_id=job_id,
             job_folder=str(job_dir), report=_STATE.get("report") if resume else None, model_status=None, rerender_result=None)
    os.environ["CLIPPER_RENDER_PRESET"] = "fast"
    model_size = "small"
    min_length = int(settings.get("minimum", 20))
    max_length = int(settings.get("maximum", 60))
    length_profile = settings.get("length_profile", "Auto")
    if length_profile == "Short": min_length, max_length = 12, 30
    elif length_profile == "Standard": min_length, max_length = 20, 60
    elif length_profile == "Story": min_length, max_length = 40, 90
    min_length, max_length = max(1, min_length), min(180, max_length)
    if max_length < min_length: max_length = min_length
    for key, default in (("caption_style", "bold_pop"), ("content_type", "Auto"),
                         ("highlight_preference", "Auto"), ("clip_length_profile", "Auto")):
        os.environ["CLIPPER_" + key.upper()] = str(settings.get(key, default))
    placement = settings.get("caption_placement", "auto")
    os.environ["CLIPPER_CAPTION_PLACEMENT"] = {"top": "upper", "bottom": "lower"}.get(placement, "auto")
    os.environ["CLIPPER_CONTEXT_MARGIN"] = str(settings.get("context_margin", 4.0))
    os.environ["CLIPPER_INCLUDE_RANGES"] = str(settings.get("include_ranges", ""))
    os.environ["CLIPPER_EXCLUDE_RANGES"] = str(settings.get("exclude_ranges", ""))
    audio_stream = next((s for s in (probe(source).streams or []) if s.get("type") == "audio" and s.get("index") == audio_index), None)
    with _LOCK:
        cancel = _CANCEL or threading.Event()
        _CANCEL = cancel
    manager = ModelManager(model_size, local_files_only=True,
                           status_callback=lambda info: _publish(model_status=info))
    outcome, failure, count = "failed", None, 0
    try:
        def progress(message):
            with _LOCK: logs = list(_STATE.get("logs", [])) + [str(message)]
            _publish(status=str(message), logs=logs[-100:])
        task = "translate" if caption_mode == "Whisper translation to English" else "transcribe"
        count = process_video(source, job_dir, model_size, clip_count, min_length, max_length, cancel,
            progress, str(settings.get("encoder", "auto")), manager, False, None,
            transcription_enabled=caption_mode.startswith("Whisper"), audio_index=audio_index,
            caption_source=caption_mode, transcription_task=task, cache_root=cache_dir,
            job_output_folder=job_dir, structure_filter_enabled=settings.get("structure_filter_enabled", True),
            source_profile=source_profile, editorial_enabled=False, strict_captions=True, continue_on_render_failure=True,
            preserve_render_plan=True)
        outcome = "interrupted" if cancel.is_set() else "completed"
    except Exception as exc:
        outcome = "interrupted" if cancel.is_set() or isinstance(exc, InterruptedError) else "failed"
        failure = f"{type(exc).__name__}: {exc}"
    finally:
        try: manager.release_whisper()
        except Exception as exc: failure = (failure + "; " if failure else "") + f"Whisper cleanup: {exc}"
        manifest_path = job_dir / "analysis.json"
        try: analysis = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        except (OSError, json.JSONDecodeError): analysis = {}
        clips = analysis.get("clips", []) if isinstance(analysis, dict) else []
        render_failures = analysis.get("render_failures", [])
        if outcome == "completed" and render_failures:
            outcome = "partial" if clips else "failed"
            failure = f"{len(render_failures)} clip(s) could not render. See Processing details for the errors."
        transcription_cache = _read_json(cache_dir / "transcription.json") or {}
        transcription_message = analysis.get("transcription_message")
        fallback_reason = (transcription_message if transcription_message != "transcription cache hit"
                           else transcription_cache.get("fallback_reason"))
        report = {**analysis, "schema": "clipper-personal-preview-job-v1", "job_id": job_id,
            "job_started_at": request["started_at"], "job_finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "job_outcome": outcome, "source": source.name, "source_path": str(source),
            "source_size": stat.st_size, "source_mtime_ns": stat.st_mtime_ns,
            "source_fingerprint": source_fp, "source_fingerprint_method": "SHA-256(resolved path, size, modification time)",
            "selected_audio_stream_index": audio_index, "selected_audio_stream": audio_stream,
            "caption_mode": caption_mode, "source_profile": source_profile,
            "transcription_task": "translate" if caption_mode == "Whisper translation to English" else "transcribe",
            "transcription_device": analysis.get("transcription_device", "not run"),
            "transcription_compute_type": analysis.get("transcription_precision", "not run"),
            "transcription_fallback_reason": fallback_reason if analysis.get("transcription_outcome") == "CPU_FALLBACK" else None,
            "cache": {"analysis_signals": analysis.get("analysis_cache_status", "not run"),
                      "transcription": analysis.get("transcription_cache_status", "not run"),
                      "editorial": analysis.get("editorial_analysis", {}).get("cache_hits", 0),
                      "semantic": analysis.get("semantic_analysis", {}).get("cache_hits", 0)},
            "candidate_count": analysis.get("candidate_selection", {}).get("candidate_count", 0),
            "selected_draft_count": len(clips), "selection_status": "PROVISIONAL", "requested_clip_limit": clip_count,
            "job_output_directory": str(job_dir), "failure": failure,
            "drafts": [{"filename": c.get("filename"), "srt": Path(c.get("filename", "")).with_suffix(".srt").name,
                        "start": c.get("start"), "end": c.get("end"),
                        "encoder": (c.get("render") or {}).get("encoder"), "encoder_note": (c.get("render") or {}).get("encoder_note"),
                        "zone_warnings": c.get("zone_warnings", []), "selection_reason": c.get("reason", ""),
                        "possible_replay": c.get("possible_replay"),
                        "technical_validation": c.get("validation", "not validated"),
                        "glossary_replacements": (c.get("render") or {}).get("glossary_replacements", []),
                        "mp4_exists": (job_dir / c.get("filename", "")).is_file(),
                        "srt_exists": (job_dir / Path(c.get("filename", "")).with_suffix(".srt").name).is_file()}
                       for c in clips]}
        _write_json(manifest_path, report)
        if failure:
            summary = failure
        elif report["drafts"]:
            summary = "review local outputs"
        else:
            summary = analysis.get("candidate_selection", {}).get("short_source_reason") or "No candidates passed. Mark your own interval."
        _finish_job(state=outcome, status=f"{outcome.title()} · {len(report['drafts'])} draft(s) · {summary}",
                    report=report, job_id=job_id, job_folder=str(job_dir))


def _run_rerender(job_id: str, clip_id: str, start: float, end: float, captions: str, position: str,
                  cancel: threading.Event, preset: str = "standard", overlays=None, allow_long=False):
    _publish(rendering=True, rerender_result=None, status=f"Re-rendering {clip_id}")
    try:
        result = rerender_single_clip(OUTPUT / "jobs" / job_id, clip_id, start, end,
                                      captions, position, cancel=cancel, render_preset=preset, overlays=overlays,
                                      allow_long_duration=allow_long, analysis_cache_root=ANALYSIS_CACHE)
        _open_job(job_id, finished=True, rerender_result={**result, "clip_id": clip_id},
                  status=f"Re-rendered {clip_id} · {result['rerender_seconds']:.1f}s")
    except Exception as exc:
        _finish_job(rendering=False, rerender_result={"clip_id": clip_id, "error": f"{type(exc).__name__}: {exc}"},
                    status=f"Re-render failed · {type(exc).__name__}: {exc}")


class Handler(BaseHTTPRequestHandler):
    server_version = "ClipperLocal/1"

    def log_message(self, *_args): pass

    def _json(self, value, code=200):
        data = json.dumps(value).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def _local_host(self):
        port = self.server.server_address[1]
        return self.headers.get("Host") in {f"127.0.0.1:{port}", f"localhost:{port}"} or (
            port == 80 and self.headers.get("Host") in {"localhost", "127.0.0.1"})

    def _browse_source(self, body, cancel):
        source, info = _probe_source(body.get("source", ""))
        audio = body.get("audio_index")
        tracks = {s["index"] for s in info.streams if s["type"] == "audio"}
        if (tracks and (type(audio) is not int or audio not in tracks)) or (not tracks and audio is not None):
            raise ValueError("Choose an audio track from the inspected source")
        if self.path == "/api/source-preview":
            stat = source.stat()
            key = hashlib.sha256(f"preview|{source}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()
            target = interval_preview(source, OUTPUT / "Review" / key, key, body.get("start"), body.get("end"), info, audio, cancel)
            return {"url": f"/review-files/{key}/{target.name}", "source_start": float(body["start"])}
        mode = body.get("caption_mode")
        if mode == "Release subtitles":
            key = hashlib.sha256(str(source).casefold().encode()).hexdigest()[:20]
            profile = validate_profile(body.get("source_profile", "general"))
            cues = release_cues(prepare_structure(source, ANALYSIS_CACHE / key, source_profile=profile))["cues"]
            return {"rows": [{k: cue[k] for k in ("start", "end", "text")} for cue in cues]}
        if mode not in ("Whisper transcription", "Whisper translation to English"):
            raise ValueError("Choose Whisper or release subtitles to browse the transcript")
        allow_inference = body.get("allow_transcription") is True
        if info.has_audio and allow_inference and not _whisper_model_cached("small"):
            raise ValueError(_WHISPER_SETUP_MESSAGE)
        result = whisper_transcript(source, info, ANALYSIS_CACHE, audio, mode, allow_inference, cancel)
        if result.status not in {"transcribed", "no_speech", "no_audio_track"}:
            raise ValueError("Transcript unavailable. " + result.message)
        return {"rows": transcript_rows(result.words)}

    def do_GET(self):
        if not self._local_host():
            return self._json({"error": "Open Clipper using its local URL."}, 403)
        parsed = urlparse(self.path)
        if parsed.path == "/":
            data = PAGE.encode(); self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
        if parsed.path == "/api/status":
            with _LOCK: snapshot = dict(_STATE)
            job_id = snapshot.get("job_id")
            report = snapshot.get("report") or {}
            snapshot["can_resume"] = (
                snapshot.get("state") in {"interrupted", "failed", "partial"}
                and report.get("job_outcome") != "completed"
                and isinstance(job_id, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job_id))
                and _resume_request(OUTPUT / "jobs" / job_id) is not None
            )
            if isinstance(snapshot.get("report"), dict):
                report = dict(snapshot["report"])
                job_id = snapshot.get("job_id")
                if isinstance(job_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job_id):
                    manifest_path = OUTPUT / "jobs" / job_id / "analysis.json"
                    try:
                        modified = manifest_path.stat().st_mtime_ns
                        cached = _MANIFEST_CACHE.get(job_id)
                        if cached and cached[0] == modified:
                            manifest = cached[1]
                        else:
                            manifest = _read_json(manifest_path)
                            if not isinstance(manifest, dict) or not isinstance(manifest.get("clips"), list):
                                manifest = {}
                            with _LOCK:
                                _MANIFEST_CACHE.clear()
                                _MANIFEST_CACHE[job_id] = (modified, manifest)
                    except (OSError, json.JSONDecodeError): manifest = {}
                    by_name = {item.get("filename"): item for item in manifest.get("clips", []) if isinstance(item, dict)}
                    for draft in report.get("drafts", []):
                        clip = by_name.get(draft.get("filename"), {})
                        draft.setdefault("start", clip.get("start"))
                        draft.setdefault("end", clip.get("end"))
                        draft.setdefault("glossary_replacements", (clip.get("render") or {}).get("glossary_replacements", []))
                        draft.setdefault("edit_version", len(clip.get("edit_history", [])))
                snapshot["report"] = {key: report.get(key) for key in _STATUS_REPORT_FIELDS}
            with _GPU_LOCK:
                if time.monotonic() - _GPU_SAMPLE["time"] > 2 and not _GPU_SAMPLE["sampling"]:
                    _GPU_SAMPLE["sampling"] = True
                    try:
                        threading.Thread(target=_sample_gpu_activity, daemon=True).start()
                    except RuntimeError:
                        _GPU_SAMPLE["sampling"] = False
                snapshot["gpu_activity"] = {**_GPU_SAMPLE["value"], "sampling": _GPU_SAMPLE["sampling"]}
            return self._json(snapshot)
        if parsed.path == "/api/glossary":
            return self._json({"replacements": load_glossary(include_scoped=True)})
        if parsed.path == "/api/zones":
            try:
                query = parse_qs(parsed.query)
                job_id = query.get("job_id", [""])[0]
                if job_id:
                    value = json.loads((_job_path(job_id) / "structure.json").read_text(encoding="utf-8"))
                else:
                    source, _ = _probe_source(query.get("source", [""])[0])
                    key = hashlib.sha256(str(source.resolve()).casefold().encode()).hexdigest()[:20]
                    value = prepare_structure(source, ANALYSIS_CACHE / key,
                                              source_profile=query.get("source_profile", ["general"])[0])
                from dialogue import assess_tracks
                return self._json({**value, "tracks": [{k: v for k, v in t.items() if k != "cues"} for t in assess_tracks(value)],
                                   "filter_enabled": value.get("filter_enabled", (_read_json(PREFERENCES) or {}).get("structure_filter_enabled", True))})
            except Exception as exc: return self._json({"error": str(exc)}, 400)
        if parsed.path == "/api/jobs":
            jobs = []
            for folder in sorted((OUTPUT / "jobs").glob("*"), reverse=True):
                try:
                    path = folder / "analysis.json"
                    if not path.is_file():
                        request = _resume_request(folder)
                        if request is not None:
                            jobs.append({"id": folder.name, "source": Path(request["source"]).name})
                        continue
                    value = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(value, dict) and isinstance(value.get("clips"), list):
                        jobs.append({"id": folder.name, "source": value.get("source", folder.name)})
                except (OSError, ValueError):
                    continue
            return self._json(jobs)
        if parsed.path == "/api/probe":
            try:
                source, info = _probe_source(parse_qs(parsed.query).get("source", [""])[0])
                audio = [s for s in (info.streams or []) if s.get("type") == "audio"]
                video = next((s for s in (info.streams or []) if s.get("type") == "video"), {})
                return self._json({"name": source.name, "duration": info.duration, "width": info.width,
                    "height": info.height, "video_codec": video.get("codec"), "audio": audio,
                    "whisper_available": bool(audio) and _whisper_model_cached("small")})
            except Exception as exc: return self._json({"error": str(exc)}, 400)
        if parsed.path.startswith(("/files/", "/review-files/")):
            review = parsed.path.startswith("/review-files/")
            prefix = "/review-files/" if review else "/files/"
            parts = [unquote(p) for p in parsed.path.removeprefix(prefix).split("/")]
            if len(parts) != 2: return self._json({"error": "Invalid artifact path"}, 404)
            root_pattern = r"[a-f0-9]{64}" if review else r"[A-Za-z0-9_-]{1,80}"
            if not re.fullmatch(root_pattern, parts[0]) or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[1]):
                return self._json({"error": "Invalid artifact path"}, 404)
            base = (OUTPUT / ("Review" if review else "jobs")).resolve()
            root = (base / parts[0]).resolve()
            target = (root / parts[1]).resolve()
            if target.parent != root or root.parent != base or not target.is_file():
                return self._json({"error": "Artifact not found"}, 404)
            size = target.stat().st_size
            try:
                start, end, status = byte_range(self.headers.get("Range"), size)
            except ValueError:
                self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.end_headers(); return
            self.send_response(status); self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes"); self.send_header("Content-Length", str(end - start + 1))
            if status == 206: self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with target.open("rb") as f:
                f.seek(start); remaining = end - start + 1
                try:
                    while remaining:
                        chunk = f.read(min(1024 * 1024, remaining))
                        if not chunk: break
                        self.wfile.write(chunk); remaining -= len(chunk)
                except ConnectionError:
                    return
            return
        self._json({"error": "Not found"}, 404)

    def do_POST(self):
        global _CANCEL
        origin = self.headers.get("Origin")
        if not self._local_host() or (origin and origin != f"http://{self.headers.get('Host', '')}"):
            return self._json({"error": "Requests must originate from the local browser console."}, 403)
        if self.path in {"/api/transcript", "/api/source-preview"}:
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16_384:
                    raise ValueError("Invalid request size")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("Expected a source selection")
            except (ValueError, TypeError) as exc:
                return self._json({"error": str(exc)}, 400)
            with _LOCK:
                if _operation_active():
                    return self._json({"error": "An operation is already running"}, 409)
                _STATE["reviewing"] = True
                _CANCEL = cancel = threading.Event()
            try:
                result = self._browse_source(body, cancel)
                status = 200
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                result, status = {"error": str(exc)}, 400
            finally:
                with _LOCK:
                    _STATE["reviewing"] = False
                    _CANCEL = None
            return self._json(result, status)
        if self.path == "/api/known-moments":
            reserved = False
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                action = body.get("action", "load")
                if action not in ("load", "preview", "confirm", "reject", "edit"):
                    raise ValueError("Unknown reference action")
                with _LOCK:
                    if _operation_active():
                        return self._json({"error": "An operation is already running"}, 409)
                    _STATE["reviewing"] = True
                    reserved = True
                    cancel = threading.Event()
                    _CANCEL = cancel
                source, info = _probe_source(body.get("source", ""))
                audio = body.get("audio_index")
                if type(audio) is not int:
                    raise ValueError("Choose an audio track for reference playback")
                key = hashlib.sha256(str(source.resolve()).casefold().encode()).hexdigest()[:20]
                data = load_known_review(source, ANALYSIS_CACHE / key, OUTPUT, audio,
                                         Path(__file__).parent / "evaluation" / "known_moments")
                if action != "load" and data["source_hash"] != body.get("source_hash"):
                    raise ValueError("Source changed since proposals were displayed")
                folder = Path(data["folder"])
                if action == "preview":
                    proposal = next((p for p in data["proposals"] if p["id"] == body.get("proposal_id")), None)
                    if proposal is None:
                        raise ValueError("Unknown proposal")
                    target = known_preview(source, folder, proposal, body.get("start"), body.get("end"), info, audio, cancel)
                    return self._json({"url": f"/review-files/{data['source_hash']}/{target.name}",
                                       "source_start": float(body["start"]), "proxy": True})
                if action != "load":
                    data["decisions"] = save_known_decision(folder / "known-moments.json", data["source_hash"],
                        data["proposals"], body.get("proposal_id"), action, body.get("start"), body.get("end"), info.duration)
                    data["confirmed_count"] = sum(d["status"] == "CONFIRMED" for d in data["decisions"].values())
                return self._json(data)
            except Exception as exc:
                return self._json({"error": str(exc)}, 400)
            finally:
                if reserved:
                    with _LOCK:
                        _STATE["reviewing"] = False
                        _CANCEL = None
        if self.path == "/api/import":
            with _LOCK:
                if _operation_active():
                    return self._json({"error": "An operation is already running"}, 409)
                _STATE["importing"] = True
            try:
                known = []
                for manifest in (OUTPUT / "jobs").glob("*/analysis.json"):
                    try:
                        value = json.loads(manifest.read_text(encoding="utf-8"))
                        if isinstance(value, dict) and isinstance(value.get("source_path"), str):
                            known.append(value["source_path"])
                    except (OSError, ValueError):
                        continue
                result = import_source(self.rfile, int(self.headers.get("Content-Length", "0")),
                    unquote(self.headers.get("X-Filename", "")), OUTPUT / "Imports", known)
            except (OSError, ValueError, RuntimeError) as exc:
                result, status = {"error": str(exc)}, 400
            else:
                status = 200
            finally:
                with _LOCK: _STATE["importing"] = False
            return self._json(result, status)
        if self.path == "/api/pick-file":
            # Drain the small retired request so Windows does not reset the response socket.
            self.rfile.read(min(1024, int(self.headers.get("Content-Length", "0"))))
            return self._json({"error": "Use the browser Choose file button or paste a local path"}, 410)
        if self.path in {"/api/manual", "/api/restore", "/api/glossary", "/api/export", "/api/zones", "/api/subtitle-confirmation"}:
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                with _LOCK:
                    if _operation_active():
                        return self._json({"error": "An operation is already running"}, 409)
                    if self.path == "/api/subtitle-confirmation":
                        from dialogue import confirm_track
                        source, _ = _probe_source(body.get("source", ""))
                        key = hashlib.sha256(str(source.resolve()).casefold().encode()).hexdigest()[:20]
                        value = prepare_structure(source, ANALYSIS_CACHE / key)
                        if body.get("source_hash") != value["source_hash"]:
                            raise ValueError("Source changed since samples were displayed; inspect it again")
                        confirm_track(value, body.get("stream_index"), body.get("decision"))
                        return self._json({"ok": True})
                    if self.path == "/api/zones":
                        source, _ = _probe_source(body.get("source", ""))
                        key = hashlib.sha256(str(source.resolve()).casefold().encode()).hexdigest()[:20]
                        value = prepare_structure(source, ANALYSIS_CACHE / key)
                        overrides = body.get("overrides")
                        if not isinstance(overrides, list) or len(overrides) > 500:
                            raise ValueError("Expected at most 500 overrides")
                        value["active"] = apply_overrides(value["detected"], overrides, value["duration"])
                        value["active"] = profile_zones(value["active"], body.get("source_profile", "general"))
                        enabled = body.get("filter_enabled", True)
                        if type(enabled) is not bool:
                            raise ValueError("filter_enabled must be a boolean")
                        folder = None
                        if body.get("job_id"):
                            folder = _job_path(body["job_id"])
                            saved = json.loads((folder / "analysis.json").read_text(encoding="utf-8"))
                            if Path(saved["source_path"]).resolve() != source:
                                raise ValueError("Job source differs from selected episode")
                        write_structure_json(value["override_file"], overrides)
                        preferences = _read_json(PREFERENCES) or {}
                        preferences["structure_filter_enabled"] = enabled
                        _write_json(PREFERENCES, preferences)
                        if folder is not None:
                            value["overrides"] = overrides
                            write_structure_json(folder / "structure-overrides-pending.json", value)
                        return self._json({"ok": True, "active": value["active"]})
                    if self.path == "/api/glossary":
                        value = body.get("replacements")
                        if not isinstance(value, list) or len(value) > 500:
                            raise ValueError("Expected at most 500 replacements")
                        # Validate before replacing the user-owned glossary.
                        import tempfile
                        with tempfile.TemporaryDirectory() as tmp:
                            test = Path(tmp) / "glossary.json"
                            _write_json(test, {"replacements": value})
                            load_glossary(test)
                        _write_json(glossary_path(), {"replacements": value})
                        return self._json({"ok": True})
                    if self.path == "/api/export":
                        return self._json(export_delivery(_job_path(body.get("job_id")), body.get("clip_id"), OUTPUT))
                    if self.path == "/api/restore":
                        folder = _job_path(body.get("job_id"))
                        result = restore_version(folder, body.get("clip_id"), body.get("version"))
                        _open_job(folder.name)
                        return self._json(result)
                    source, info = _probe_source(body.get("source", ""))
                    audio = body.get("audio_index")
                    if info.has_audio and audio not in {x["index"] for x in info.streams if x.get("type") == "audio"}:
                        raise ValueError("Select the source audio track first")
                    from daily_workflow import interval
                    left, right = interval(body.get("start"), body.get("end"), info.duration)
                    mode = body.get("caption_mode", "Whisper transcription")
                    source_profile = validate_profile(body.get("source_profile", "general"))
                    if mode not in _ALLOWED_CAPTIONS:
                        raise ValueError("Invalid caption mode")
                    if info.has_audio and mode.startswith("Whisper") and body.get("allow_transcription") is True and not _whisper_model_cached("small"):
                        raise ValueError(_WHISPER_SETUP_MESSAGE)
                    job_id = "manual-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
                    cancel = threading.Event()
                    _publish(state="running", rendering=False, status="Creating manual interval",
                                  job_id=job_id, report=None, job_folder=None, rerender_result=None, logs=[], model_status=None)
                    _CANCEL = cancel
                    def worker():
                        try:
                            manual_clip(source, _job_path(job_id), ANALYSIS_CACHE, audio, left, right, mode,
                                body.get("allow_transcription") is True, cancel, body.get("render_preset", "fast"), body.get("overlays"), source_profile)
                            _open_job(job_id, finished=True, status="Manual draft ready")
                        except Exception as exc:
                            _finish_job(state="interrupted" if cancel.is_set() else "failed", status=str(exc))
                    thread = threading.Thread(target=worker, daemon=True)
                    try:
                        thread.start()
                    except RuntimeError:
                        _finish_job(state="failed", status="Could not start manual render")
                        raise
                    return self._json({"job_id": job_id}, 202)
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                return self._json({"error": str(exc)}, 400)
        if self.path in {"/api/open-job", "/api/open-job-folder"}:
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                if self.path == "/api/open-job-folder":
                    folder = _job_path(body.get("job_id"))
                    if not (folder / "analysis.json").is_file():
                        raise ValueError("The saved job folder is unavailable.")
                    if os.name != "nt":
                        raise ValueError(f"Open the job folder at {folder}")
                    os.startfile(folder)
                    return self._json({"ok": True})
                with _LOCK:
                    if _operation_active():
                        return self._json({"error": "An operation is already running"}, 409)
                    _open_job(body.get("job_id"))
                return self._json({"ok": True})
            except (OSError, ValueError, TypeError) as exc:
                return self._json({"error": str(exc)}, 400)
        if self.path == "/api/cancel":
            with _LOCK: cancel = _CANCEL
            if cancel: cancel.set(); return self._json({"ok": True})
            return self._json({"error": "No active job"}, 409)
        if self.path not in {"/api/start", "/api/rerender", "/api/resume"}: return self._json({"error": "Not found"}, 404)
        try: body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        except (ValueError, json.JSONDecodeError): return self._json({"error": "Invalid JSON"}, 400)
        if not isinstance(body, dict):
            return self._json({"error": "Expected a JSON object"}, 400)
        with _LOCK:
            if _operation_active():
                return self._json({"error": "A job or clip render is already running"}, 409)
        if self.path == "/api/resume":
            try:
                job_id = body.get("job_id")
                folder = _job_path(job_id)
                request = _resume_request(folder)
                if request is None:
                    raise ValueError("This job does not have saved resume settings.")
                source = Path(request["source"])
                if source_fingerprint(source) != request["source_fingerprint"]:
                    raise ValueError("The original recording changed. Generate a new job with this source.")
            except (OSError, ValueError, TypeError) as exc:
                return self._json({"error": str(exc)}, 400)
            with _LOCK:
                if _operation_active():
                    return self._json({"error": "An operation is already running"}, 409)
                # Recheck after validating the source in case another worker just finished this job.
                try:
                    report = _read_job(folder)
                except (OSError, ValueError, TypeError) as exc:
                    return self._json({"error": str(exc)}, 400)
                if _saved_outcome(report) not in {"interrupted", "failed", "partial"}:
                    return self._json({"error": "This job is already complete."}, 400)
                _CANCEL = threading.Event()
                _publish(state="running", job_id=job_id, job_folder=str(folder), report=report, status="Resuming job")
            thread = threading.Thread(target=_run_job,
                args=(source, request.get("audio_index"), request["caption_mode"], job_id,
                      request["source_profile"], request.get("clip_count")), kwargs={"resume": True}, daemon=True)
            try:
                thread.start()
            except RuntimeError as exc:
                _finish_job(state="failed", status=f"Could not resume job: {exc}")
                return self._json({"error": str(exc)}, 500)
            return self._json({"job_id": job_id, "state": "running"}, 202)
        if self.path == "/api/rerender":
            try:
                job_id, clip_id = body.get("job_id"), body.get("clip_id")
                start, end = float(body.get("start")), float(body.get("end"))
                position, captions = body.get("caption_position"), body.get("captions", "")
                overlays = body.get("overlays")
                if overlays is not None and not isinstance(overlays, dict):
                    raise ValueError("Invalid hook/context settings")
                preset = body.get("render_preset", "standard")
                if preset not in {"standard", "fast"}:
                    raise ValueError("Choose a valid render preset")
                if not isinstance(job_id, str) or job_id != _STATE.get("job_id") or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job_id):
                    raise ValueError("Choose a clip from the current local job")
                if not isinstance(clip_id, str) or Path(clip_id).name != clip_id or not clip_id.endswith(".mp4"):
                    raise ValueError("Invalid clip filename")
                if captions is not None and (not isinstance(captions, str) or len(captions) > 1_000_000):
                    raise ValueError("Caption text is invalid or too large")
                if position not in {"bottom-safe", "center-lower"}:
                    raise ValueError("Choose a supported caption position")
                if not math.isfinite(start) or not math.isfinite(end):
                    raise ValueError("Clip times must be finite numbers")
                job_dir = (OUTPUT / "jobs" / job_id).resolve()
                if job_dir.parent != (OUTPUT / "jobs").resolve() or not (job_dir / "analysis.json").is_file():
                    raise ValueError("The local job folder is unavailable")
            except (TypeError, ValueError, OSError) as exc:
                return self._json({"error": str(exc)}, 400)
            cancel = threading.Event()
            with _LOCK:
                if _operation_active():
                    return self._json({"error": "An operation is already running"}, 409)
                _write_json(job_dir / "pending-edits.json", body)
                _CANCEL = cancel
                _STATE.update(rendering=True, rerender_result=None, status=f"Re-rendering {clip_id}")
            thread = threading.Thread(target=_run_rerender,
                args=(job_id, clip_id, start, end, captions, position, cancel, preset, overlays, body.get("allow_long_duration") is True), daemon=True)
            try:
                thread.start()
            except RuntimeError as exc:
                with _LOCK: _CANCEL = None; _STATE.update(rendering=False, status=f"Could not start clip render: {exc}")
                return self._json({"error": str(exc)}, 500)
            return self._json({"job_id": job_id, "clip_id": clip_id, "state": "rendering"}, 202)
        try:
            source, info = _probe_source(body.get("source", ""))
            audio_index = body.get("audio_index")
            audio = [s for s in (info.streams or []) if s.get("type") == "audio"]
            if audio and (not isinstance(audio_index, int) or audio_index not in {s["index"] for s in audio}):
                raise ValueError("Select a valid audio track from the inspected source.")
            caption_mode = body.get("caption_mode")
            source_profile = validate_profile(body.get("source_profile", "general"))
            clip_count = body.get("clip_count")
            if clip_count is not None and (type(clip_count) is not int or not 1 <= clip_count <= 200):
                raise ValueError("Maximum clips must be a whole number from 1 to 200, or blank for automatic.")
            if caption_mode not in _ALLOWED_CAPTIONS: raise ValueError("Unsupported caption mode.")
            if audio and caption_mode.startswith("Whisper") and not _whisper_model_cached("small"):
                raise ValueError(_WHISPER_SETUP_MESSAGE)
            job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        except Exception as exc: return self._json({"error": str(exc)}, 400)
        thread = threading.Thread(target=_run_job, args=(source, audio_index, caption_mode, job_id, source_profile, clip_count), daemon=True)
        with _LOCK:
            if _operation_active():
                return self._json({"error": "An operation is already running"}, 409)
            _STATE.update(state="running", status="Starting job")
            _CANCEL = threading.Event()
        try:
            thread.start()
        except RuntimeError as exc:
            with _LOCK:
                _CANCEL = None
                _STATE.update(state="failed", status=str(exc))
            return self._json({"error": str(exc)}, 500)
        return self._json({"job_id": job_id, "state": "running"}, 202)


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True


def serve(host="127.0.0.1", port=8765, open_browser=False):
    if host != "127.0.0.1": raise ValueError("The browser preview server must bind to loopback only.")
    server = LocalServer((host, port), Handler)
    url = f"http://{host}:{server.server_address[1]}/"
    print(f"Clipper browser console: {url}", flush=True)
    try:
        if open_browser:
            import webbrowser
            webbrowser.open(url)
        server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--setup-whisper", action="store_true", help="Download the small model once for offline captions")
    args = parser.parse_args()
    if args.setup_whisper:
        setup_whisper()
        raise SystemExit(0)
    try:
        serve(args.host, args.port, args.open_browser)
    except OSError as exc:
        raise SystemExit(f"Could not start Clipper on port {args.port}. {exc}") from exc
