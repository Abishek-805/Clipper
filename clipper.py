"""Local video analysis and Shorts rendering pipeline."""
from __future__ import annotations

import json
import hashlib
import shutil
import math
import os
import re
import subprocess
import threading
import tempfile
import time
from bisect import bisect_left, bisect_right
from itertools import accumulate
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable
from diagnostics import ffmpeg_path, ffprobe_path, verify_encoder
from captions import PRESETS, anchor_override, ass_style, caption_line_break, caption_lines, cue_times, group_words, join_word_tokens, shot_placements
from glossary import apply_replacements, load_glossary
from clipper_runtime.cuda_dlls import register_cuda_dll_directories
from reframing import PLAN_VERSION, build_reframe_plan, crop_x_expression, write_reframe_debug
from storyboard import STORYBOARD_VERSION, write_candidate_storyboard
from editorial import (QUALITY_FLOOR, apply_assessment, assess_candidate, local_endpoint,
                       transcript_windows)
from model_manager import ModelManager
from vision import (VisionModelManager, extract_candidate_frames, read_semantic_cache,
                    semantic_cache_key, write_semantic_cache)
from gpu_analysis import UnsupportedGpuDecode, visual_signals as _gpu_visual_signals
from structure import VERSION as STRUCTURE_VERSION, prepare_structure, zone_check
from dialogue import choose_dialogue, release_cues, clipped_cues, build_units, save_units

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v"}
ANALYSIS_ENGINE_VERSION = "nvdec-shared-visual-pass-v2"
CANDIDATE_SCORE_WEIGHTS = {
    "average_motion": 0.20, "peak_motion": 0.10, "motion_consistency": 0.08,
    "average_audio_energy": 0.18, "audio_energy_variation": 0.08,
    "speech_density": 0.08, "dialogue_completeness": 0.08,
    "scene_transition_quality": 0.08, "boundary_confidence": 0.06,
    "opening_hook_quality": 0.04, "duration_quality": 0.03,
}
CANDIDATE_SCORE_PENALTIES = {"excessive_silence": 0.12, "static_interval": 0.04}


@dataclass
class VideoInfo:
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    subtitle_tracks: int
    streams: list[dict] = None


@dataclass
class Word:
    start: float
    end: float
    text: str


@dataclass
class TranscriptionResult:
    language: str | None
    words: list[Word]
    status: str
    device: str
    precision: str
    message: str = ""
    outcome: str = "SUCCESS"
    model: str = ""
    initialization_seconds: float | None = None
    transcription_seconds: float | None = None
    audio_seconds: float | None = None
    real_time_factor: float | None = None
    vram_before: dict | None = None
    vram_after: dict | None = None
    peak_vram: dict | None = None


_DEFAULT_MODEL_MANAGER: ModelManager | None = None
_DEFAULT_MANAGER_LOCK = threading.Lock()


def _default_model_manager(model_size: str) -> ModelManager:
    global _DEFAULT_MODEL_MANAGER
    with _DEFAULT_MANAGER_LOCK:
        if _DEFAULT_MODEL_MANAGER is None or _DEFAULT_MODEL_MANAGER.model_size != model_size:
            if _DEFAULT_MODEL_MANAGER is not None:
                _DEFAULT_MODEL_MANAGER.release_whisper()
            _DEFAULT_MODEL_MANAGER = ModelManager(model_size)
        return _DEFAULT_MODEL_MANAGER


def scan_videos(folder: Path, exclude: Path | None = None) -> list[Path]:
    excluded = exclude.resolve() if exclude else None
    return sorted((p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS and (not excluded or excluded not in p.resolve().parents)), key=lambda p: str(p).casefold())


def _run(args: list[str], cancel: threading.Event | None = None, **kwargs) -> subprocess.CompletedProcess:
    if cancel and cancel.is_set():
        raise InterruptedError("Processing cancelled")
    if args and args[0] == "ffmpeg":
        args = [ffmpeg_path() or _missing_tool("FFmpeg"), *args[1:]]
    elif args and args[0] == "ffprobe":
        args = [ffprobe_path() or _missing_tool("FFprobe"), *args[1:]]
    if os.name == "nt":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    text_mode = kwargs.pop("text", True)
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text_mode, **kwargs)
    while True:
        try:
            stdout, stderr = proc.communicate(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if cancel and cancel.is_set():
                proc.terminate()
                try:
                    proc.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                raise InterruptedError("Processing cancelled")
    result = subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
    if result.returncode:
        raise RuntimeError(result.stderr[-2500:] or f"Command failed: {args[0]}")
    return result


def _missing_tool(name: str) -> str:
    raise FileNotFoundError(f"{name} is required but was not found. Install it or set CLIPPER_FFMPEG_DIR.")


def probe(path: Path) -> VideoInfo:
    result = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=index,codec_type,codec_name,width,height,avg_frame_rate,channels:stream_tags=language,title:stream_disposition=default", "-of", "json", str(path)])
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise ValueError("No video stream found")
    try:
        numerator, denominator = video.get("avg_frame_rate", "0/1").split("/")
        fps = float(numerator) / float(denominator) if float(denominator) else 0
    except (ValueError, ZeroDivisionError):
        fps = 0
    details = [{"index": s.get("index"), "type": s.get("codec_type"), "codec": s.get("codec_name"),
                "language": s.get("tags", {}).get("language"), "title": s.get("tags", {}).get("title"),
                "channels": s.get("channels"), "default": bool(s.get("disposition", {}).get("default"))}
               for s in streams]
    return VideoInfo(float(data.get("format", {}).get("duration", 0)), int(video["width"]), int(video["height"]), fps, any(s.get("codec_type") == "audio" for s in streams), sum(s.get("codec_type") == "subtitle" for s in streams), details)


def _audio_decode_command(path: Path, audio_index: int, rate: int, sample_format: str) -> list[str]:
    # Raw PCM has no timestamps. Preserve a late track or discontinuity as silence.
    return [ffmpeg_path() or _missing_tool("FFmpeg"), "-v", "error", "-i", str(path),
            "-map", f"0:{audio_index}", "-ac", "1", "-af", f"aresample={rate}:async=1:first_pts=0",
            "-f", sample_format, "-"]


def _audio_energy(path: Path, duration: float, cancel: threading.Event, audio_index: int | None = None) -> list[float]:
    import numpy as np
    if audio_index is None:
        audio_index = next((s["index"] for s in probe(path).streams if s["type"] == "audio" and s["default"]), None)
        if audio_index is None:
            audio_index = next((s["index"] for s in probe(path).streams if s["type"] == "audio"), 0)
    proc = subprocess.Popen(_audio_decode_command(path, audio_index, 8000, "s16le"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    bins = max(1, math.ceil(duration))
    totals = np.zeros(bins, dtype=np.float64)
    counts = np.zeros(bins, dtype=np.int64)
    sample_offset = 0
    try:
        while True:
            if cancel.is_set():
                proc.terminate()
                raise InterruptedError("Processing cancelled")
            chunk = proc.stdout.read(16000)
            if not chunk:
                break
            samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
            first = sample_offset // 8000
            for idx in range(first, min(bins, (sample_offset + len(samples) + 7999) // 8000)):
                lo, hi = max(0, idx * 8000 - sample_offset), min(len(samples), (idx + 1) * 8000 - sample_offset)
                if hi > lo:
                    totals[idx] += float(np.dot(samples[lo:hi], samples[lo:hi]))
                    counts[idx] += hi - lo
            sample_offset += len(samples)
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait():
            raise RuntimeError(err[-1000:] or "Could not decode audio")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
    return [math.sqrt(totals[i] / counts[i]) if counts[i] else 0.0 for i in range(bins)]


def _motion(path: Path, duration: float, cancel: threading.Event, stats: dict | None = None) -> list[float]:
    import cv2
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"OpenCV could not decode video: {path.name}")
    values = [0.0] * max(1, math.ceil(duration))
    previous = None
    previous_time = 0.0
    frame_index = 0
    frames_read = sampled = 0
    fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    frame_step = max(1, round(fps / 2))
    try:
        while True:
            if cancel.is_set():
                raise InterruptedError("Processing cancelled")
            ok = cap.grab()
            if not ok:
                break
            frames_read += 1
            if frame_index % frame_step == 0:
                ok, frame = cap.retrieve()
                if ok:
                    timestamp = frame_index / fps
                    gray = cv2.cvtColor(cv2.resize(frame, (160, 90)), cv2.COLOR_BGR2GRAY)
                    if previous is not None:
                        second = min(len(values) - 1, max(0, int((previous_time + timestamp) / 2)))
                        values[second] = max(values[second], float(cv2.absdiff(previous, gray).mean()))
                    previous, previous_time = gray, timestamp
                    sampled += 1
            frame_index += 1
    finally:
        cap.release()
    if not frames_read:
        raise RuntimeError(f"OpenCV decoded no frames: {path.name}")
    if stats is not None:
        stats.update(frames_decoded=frames_read, frames_sampled=sampled, sample_rate_fps=round(fps / frame_step, 2))
    return values


def _scene_cuts(path: Path) -> tuple[list[float], str]:
    try:
        from scenedetect import ContentDetector, SceneManager, open_video
        video = open_video(str(path))
        try:
            manager = SceneManager()
            manager.add_detector(ContentDetector(threshold=27.0))
            manager.detect_scenes(video=video, frame_skip=2, show_progress=False)
            scenes = manager.get_scene_list()
        finally:
            video.close()
        cuts = [float(a.get_seconds()) for a, _ in scenes[1:]]
        return cuts, f"{len(cuts)} cut(s) found · sampled at approximately 8 fps"
    except ImportError as exc:
        return [], f"scene detection unavailable: {exc}"
    except Exception as exc:
        return [], f"scene detection failed: {type(exc).__name__}: {exc}"


def _visual_analysis(path: Path, info: VideoInfo, cancel: threading.Event, progress):
    reason = "CPU visual analysis requested"
    if os.getenv("CLIPPER_VISUAL_DEVICE", "auto") != "cpu":
        try:
            try:
                return _gpu_visual_signals(path, info.duration, info.fps, cancel, progress)
            except UnsupportedGpuDecode as exc:
                progress(f"NVDEC cannot decode this stream · {exc}")
                return _gpu_visual_signals(path, info.duration, info.fps, cancel, progress, software_decode=True)
        except InterruptedError:
            raise
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            progress(f"GPU visual analysis unavailable · CPU fallback: {reason}")
    stats = {"device": "cpu", "fallback_reason": reason}
    progress("Visual analysis · CPU motion decode")
    started = time.perf_counter()
    motion = _motion(path, info.duration, cancel, stats)
    stats["motion_seconds"] = round(time.perf_counter()-started, 3)
    if cancel.is_set():
        raise InterruptedError("Processing cancelled")
    progress("Visual analysis · CPU scene detection")
    started = time.perf_counter()
    cuts, status = _scene_cuts(path)
    stats["scene_seconds"] = round(time.perf_counter()-started, 3)
    return motion, cuts, status, stats


def _analysis_fingerprint(path: Path, stat, audio_index: int | None = None) -> str:
    values = {"path": str(path.resolve()), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
              "audio_stream_index": audio_index, "analysis_schema": 2,
              "analysis_engine_version": ANALYSIS_ENGINE_VERSION}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()


def _read_analysis_cache(path: Path, fingerprint: str) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (data.get("schema") == 2 and data.get("fingerprint") == fingerprint and
                isinstance(data.get("motion"), list) and isinstance(data.get("audio_energy"), list) and
                isinstance(data.get("scene_cuts"), list)):
            motion = [float(value) for value in data["motion"]]
            energy = [float(value) for value in data["audio_energy"]]
            cuts = [float(value) for value in data["scene_cuts"]]
            if all(math.isfinite(value) for value in motion + energy + cuts):
                data.update(motion=motion, audio_energy=energy, scene_cuts=cuts)
                return data
    except (OSError, json.JSONDecodeError, AttributeError, TypeError, ValueError, OverflowError):
        pass
    return None


def _write_analysis_cache(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _write_manifest(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, ensure_ascii=False)
    temporary.replace(path)


def _transcription_fingerprint(path: Path, settings: dict) -> str:
    stat = path.stat()
    values = {"source_path": str(path.resolve()), "source_size": stat.st_size,
              "source_mtime_ns": stat.st_mtime_ns, "settings": settings}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()


def _manifest_clip_path(folder: Path, filename: object) -> Path | None:
    if not isinstance(filename, str) or re.search(r"[/\\:]", filename) or Path(filename).suffix.lower() != ".mp4":
        return None
    candidate = folder / filename
    return candidate if candidate.resolve().parent == folder.resolve() else None


def _write_contact_sheet(folder: Path, clips: list[dict]) -> Path | None:
    """Create a local review thumbnail grid; failure never invalidates rendered clips."""
    import shutil
    import tempfile
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    temporary = Path(tempfile.mkdtemp(prefix="clipper-contact-", dir=folder))
    try:
        cards = []
        for index, item in enumerate(clips, 1):
            source = _manifest_clip_path(folder, item.get("filename"))
            if source is None or not source.is_file():
                continue
            image_path = temporary / f"{index:03}.jpg"
            try:
                timestamp = min(1.0, max(0.0, float(item.get("duration", 1)) * .25))
                _run(["ffmpeg", "-v", "error", "-ss", f"{timestamp:.3f}", "-i", str(source), "-frames:v", "1",
                      "-vf", "scale=320:568:force_original_aspect_ratio=decrease,pad=320:568:(ow-iw)/2:(oh-ih)/2",
                      "-q:v", "4", str(image_path)])
                image = cv2.imread(str(image_path))
                if image is not None:
                    cv2.imwrite(str(folder / f"{source.stem}_thumb.png"), cv2.resize(image, (320, 568)))
                    cards.append((image, f"{index:03} · {item.get('category', 'clip')} · {item.get('duration', 0):.0f}s"))
            except Exception:
                continue
        if not cards:
            return None
        columns, cell_w, cell_h = 3, 360, 640
        sheet = np.full((((len(cards) + columns - 1) // columns) * cell_h, columns * cell_w, 3), 24, dtype=np.uint8)
        for index, (image, label) in enumerate(cards):
            image = cv2.resize(image, (320, 568))
            x, y = (index % columns) * cell_w + 20, (index // columns) * cell_h + 18
            sheet[y:y + 568, x:x + 320] = image
            cv2.putText(sheet, label, (x, y + 600), cv2.FONT_HERSHEY_SIMPLEX, .55, (255, 255, 255), 1, cv2.LINE_AA)
        target = folder / "clip_contact_sheet.png"
        return target if cv2.imwrite(str(target), sheet) else None
    except Exception:
        return None
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _whisper_windows(command, duration, cancel):
    """Yield PCM and source bounds; context overlaps but word ownership does not."""
    import numpy as np
    rate = 16000
    window = 300 * rate
    if duration is None or duration <= 300:
        data = _run(command, cancel, text=False).stdout
        yield np.frombuffer(data, dtype="<f4"), 0, 0, len(data) / (4 * rate)
        return
    # Keep only the previous and next two seconds around each inference window.
    context = 2 * rate * 4
    window_bytes = window * 4
    with tempfile.TemporaryFile() as errors:
        decoder = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            history, pending = b"", bytearray()
            start = 0
            while True:
                while len(pending) < window_bytes + context:
                    if cancel.is_set():
                        raise InterruptedError("Transcription cancelled")
                    chunk = decoder.stdout.read(min(rate * 4, window_bytes + context - len(pending)))
                    if not chunk:
                        if decoder.wait():
                            errors.seek(0)
                            raise RuntimeError(errors.read(2000).decode(errors="replace") or "Audio decode failed")
                        break
                    pending.extend(chunk)
                if not pending:
                    break
                owned = min(window_bytes, len(pending))
                if len(pending) % 4:
                    raise RuntimeError("Incomplete float32 audio sample")
                audio = np.frombuffer(history + pending, dtype="<f4")
                end = start + owned // 4
                yield audio, (start - len(history) // 4) / rate, start / rate, end / rate
                history = bytes(pending[max(0, owned - context):owned])
                del pending[:owned]
                start = end
        finally:
            if decoder.poll() is None:
                decoder.kill()
            decoder.stdout.close()
            decoder.wait()


def transcribe(path: Path, has_audio: bool, model_size: str, cache: Path, cancel: threading.Event,
               progress: Callable[[str], None] | None = None, model_manager: ModelManager | None = None,
               audio_seconds: float | None = None, language: str | None = None,
               allow_inference: bool = True, audio_index: int | None = None,
               task: str = "transcribe") -> TranscriptionResult:
    if not has_audio:
        return TranscriptionResult(None, [], "no_audio_track", "none", "none", outcome="NO_AUDIO", model=model_size)
    if cancel.is_set():
        return TranscriptionResult(None, [], "cancelled", "none", "none", "Processing cancelled",
                                   "CANCELLED", model=model_size)
    try:
        register_cuda_dll_directories()
        import faster_whisper  # noqa: F401
    except ImportError as exc:
        return TranscriptionResult(None, [], "unavailable", "none", "none", str(exc),
                                   "DEPENDENCY_UNAVAILABLE", model=model_size)
    manager = model_manager or _default_model_manager(model_size)
    settings = {"model": manager.model_identity(model_size), "language": language, "task": task,
                "audio_stream_index": audio_index, "beam_size": 5,
                "word_timestamps": True, "vad_filter": True, "audio_timebase": "source-v1"}
    fingerprint = _transcription_fingerprint(path, settings)
    if cache.exists():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("schema") == 2 and data.get("fingerprint") == fingerprint:
                words = [Word(**w) for w in data.get("words", [])]
                status = "transcribed" if words else "no_speech"
                return TranscriptionResult(
                    data.get("language"), words, status, data.get("device", "cache"), data.get("precision", "cache"),
                    "transcription cache hit", data.get("outcome", "SUCCESS"), settings["model"],
                    data.get("initialization_seconds"), data.get("transcription_seconds"), data.get("audio_seconds"),
                    data.get("real_time_factor"), data.get("vram_before"), data.get("vram_after"), data.get("peak_vram"),
                )
        except (OSError, ValueError, TypeError, KeyError):
            pass
    if not allow_inference:
        return TranscriptionResult(None, [], "unavailable", "not_run", "not_run",
                                   "Whisper inference was disabled for this heuristic-only session",
                                   "INFERENCE_DISABLED", settings["model"])
    try:
        selected = audio_index
        if selected is None:
            tracks = [item for item in (probe(path).streams or []) if item["type"] == "audio"]
            selected = next((item["index"] for item in tracks if item["default"]), tracks[0]["index"] if tracks else None)
        if selected is None:
            return TranscriptionResult(None, [], "no_audio_track", "none", "none", outcome="NO_AUDIO", model=settings["model"])
        cmd = _audio_decode_command(path, selected, 16000, "f32le")
        if progress:
            progress(f"Decoding audio stream {selected} · mono 16 kHz float32")
        words = []
        decoded_seconds = transcription_seconds = 0
        peak_vram = None
        for waveform, offset, left, right in _whisper_windows(cmd, audio_seconds, cancel):
            if not len(waveform):
                continue
            if progress:
                progress(f"Transcribing source audio · {left:.0f}–{right:.0f}s")
            segments, info, elapsed, peak = manager.transcribe(
                waveform, cancelled=cancel.is_set, language=language, task=task, beam_size=5,
                word_timestamps=True, vad_filter=True)
            transcription_seconds += elapsed
            decoded_seconds = right
            if peak and (not peak_vram or peak["used_mib"] > peak_vram["used_mib"]):
                peak_vram = peak
            for segment in segments:
                for word in segment.words or []:
                    if word.start is not None and word.end is not None and left <= offset + (word.start + word.end) / 2 < right:
                        words.append(Word(offset + float(word.start), offset + float(word.end), word.word))
            if words and not language:
                language = info.language
        if not decoded_seconds:
            raise RuntimeError("Selected audio stream decoded to no samples")
    except InterruptedError as exc:
        state = manager.get_status()
        return TranscriptionResult(None, [], "cancelled", state["device"], state["compute_type"], str(exc),
                                   "CANCELLED", settings["model"])
    except ImportError as exc:
        return TranscriptionResult(None, [], "unavailable", "none", "none", str(exc),
                                   "DEPENDENCY_UNAVAILABLE", settings["model"])
    except Exception as exc:
        state = manager.get_status()
        return TranscriptionResult(None, [], "failed", state["device"], state["compute_type"],
                                   f"{type(exc).__name__}: {exc}", "TRANSCRIPTION_FAILED", settings["model"])
    cache.parent.mkdir(parents=True, exist_ok=True)
    status = "transcribed" if words else "no_speech"
    manager_status = manager.get_status()
    outcome = "NO_SPEECH" if not words else "CPU_FALLBACK" if manager_status["device"] == "cpu" else "SUCCESS"
    if manager_status.get("fallback_reason"):
        if progress:
            progress(manager_status["fallback_reason"])
    elapsed_audio = decoded_seconds if decoded_seconds > 0 else audio_seconds
    result = TranscriptionResult(
        info.language, words, status, manager_status["device"], manager_status["compute_type"],
        manager_status.get("fallback_reason", ""), outcome, settings["model"], manager_status.get("init_seconds"),
        round(transcription_seconds, 3), elapsed_audio,
        round(transcription_seconds / elapsed_audio, 4) if elapsed_audio else None,
        manager_status.get("vram_before"), manager.get_memory_usage(), peak_vram,
    )
    cache_data = {"schema": 2, "fingerprint": fingerprint, "settings": settings, "language": info.language,
                  "device": result.device, "precision": result.precision, "outcome": result.outcome,
                  "fallback_reason": result.message if result.outcome == "CPU_FALLBACK" else None,
                  "initialization_seconds": result.initialization_seconds,
                  "transcription_seconds": result.transcription_seconds, "audio_seconds": result.audio_seconds,
                  "real_time_factor": result.real_time_factor, "vram_before": result.vram_before,
                  "vram_after": result.vram_after, "peak_vram": result.peak_vram,
                  "words": [asdict(w) for w in words]}
    temporary = cache.with_suffix(cache.suffix + ".tmp")
    temporary.write_text(json.dumps(cache_data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(cache)
    return result


def _robust_normalize(values: list[float]) -> list[float]:
    numeric = []
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 0.0
        numeric.append(number if math.isfinite(number) else 0.0)
    clean = sorted(numeric)
    if not clean:
        return [0.0] * len(values)
    low = clean[int((len(clean) - 1) * 0.1)]
    high = clean[int((len(clean) - 1) * 0.9)]
    if high <= low:
        high = clean[-1]
    if high <= low:
        return [0.0] * len(values)
    return [max(0.0, min(1.0, (value - low) / (high - low))) for value in numeric]


def _valid_words(words: list[Word], duration: float | None = None) -> list[Word]:
    valid = []
    for word in words:
        try:
            start, end, text = float(word.start), float(word.end), str(word.text)
        except (AttributeError, TypeError, ValueError):
            continue
        if not math.isfinite(start) or not math.isfinite(end) or end <= start or start < 0 or (duration is not None and end > duration):
            continue
        valid.append(Word(start, end, text))
    return sorted(valid, key=lambda word: word.start)


def detect_activity_regions(duration: float, motion: list[float], audio: list[float], words: list[Word],
                           gap_tolerance: int = 2) -> list[dict]:
    """Find sustained activity using normalized visual, audio, and speech signals."""
    bins = max(1, math.ceil(duration))
    visual = _robust_normalize((motion + [0.0] * bins)[:bins])
    sound = _robust_normalize((audio + [0.0] * bins)[:bins])
    speech = [0.0] * bins
    for word in words:
        index = int(word.start)
        if 0 <= index < bins:
            speech[index] += 1.0
    speech = _robust_normalize(speech)
    activity = [max(0.48 * visual[i], 0.65 * sound[i], 0.25 * speech[i]) for i in range(bins)]
    active = [i for i, value in enumerate(activity) if value >= 0.34]
    if not active:
        return []
    groups, group = [], [active[0]]
    for index in active[1:]:
        if index - group[-1] <= gap_tolerance + 1:
            group.append(index)
        else:
            groups.append(group)
            group = [index]
    groups.append(group)
    return [{"start": float(group[0]), "end": min(duration, float(group[-1] + 1)),
             "peak_activity": round(max(activity[i] for i in group), 3),
             "motion": round(max(visual[i] for i in group), 3),
             "audio": round(max(sound[i] for i in group), 3)}
            for group in groups if group[-1] - group[0] >= 1 or max(activity[i] for i in group) >= 0.6]


def extract_speech_regions(words: list[Word], max_pause: float = 1.15) -> list[dict]:
    """Group timestamped words into sentence/pause-delimited dialogue units."""
    def sentence_end(word):
        return word.text.rstrip().rstrip('"\'”’»」』）)').endswith((".", "?", "!", "。", "？", "！", "।", "؟"))

    valid = _valid_words(words)
    units, current = [], []
    for word in valid:
        boundary = current and (word.start - current[-1].end > max_pause or sentence_end(current[-1]))
        if boundary:
            units.append(current)
            current = []
        current.append(word)
    if current:
        units.append(current)
    return [{"start": float(unit[0].start), "end": float(unit[-1].end),
             "word_count": len(unit), "complete_sentence": sentence_end(unit[-1])}
            for unit in units]


def _interval_iou(first: dict, second: dict) -> float:
    intersection = max(0.0, min(first["end"], second["end"]) - max(first["start"], second["start"]))
    union = max(first["end"], second["end"]) - min(first["start"], second["start"])
    return intersection / union if union else 0.0


def _duplicate_interval(first: dict, second: dict, iou_threshold: float = .35) -> bool:
    overlap = max(0., min(first["end"], second["end"]) - max(first["start"], second["start"]))
    shorter = min(first["end"] - first["start"], second["end"] - second["start"])
    # IoU alone misses a short replay nested inside a longer selected event.
    return _interval_iou(first, second) > iou_threshold or (shorter > 0 and overlap / shorter > .8)


def generate_candidates(duration: float, motion: list[float], audio: list[float], cuts: list[float], words: list[Word],
                        min_length: int = 20, max_length: int = 55,
                        cancel: threading.Event | None = None, context_margin: float = 4.0) -> dict:
    """Propose scene, sustained-activity, and dialogue intervals independently of scoring."""
    minimum, maximum = max(1.0, float(min_length)), max(float(min_length), float(max_length))
    result = {"candidates": [], "rejections": [], "activity_regions": [], "speech_regions": [],
              "short_source_policy": "none"}
    if duration <= 0:
        result["short_source_policy"] = "skip_invalid_duration"
        return result
    if duration < minimum:
        result["short_source_policy"] = "skip_below_minimum"
        result["rejections"].append({"reason": "source shorter than configured minimum", "duration": duration})
        return result
    words = _valid_words(words, duration)

    proposals: dict[tuple[int, int], dict] = {}
    def add(start: float, end: float, source: str, scene_edges: tuple[bool, bool] = (False, False)):
        start, end = max(0.0, float(start)), min(duration, float(end))
        if end <= start or end - start < minimum - 0.01 or end - start > maximum + 0.01:
            result["rejections"].append({"start": round(start, 3), "end": round(end, 3), "source": source,
                                         "reason": "outside configured duration"})
            return
        key = (round(start * 4), round(end * 4))
        candidate = proposals.setdefault(key, {"start": start, "end": end, "original_start": start,
                                                "original_end": end, "sources": [], "scene_edges": [False, False]})
        if source not in candidate["sources"]:
            candidate["sources"].append(source)
        candidate["scene_edges"] = [a or b for a, b in zip(candidate["scene_edges"], scene_edges)]

    target_durations = sorted({minimum, min(maximum, minimum + 5), min(maximum, 30.0),
                               min(maximum, 40.0), min(maximum, 45.0), maximum})
    # Snap a small set of requested window sizes to scene ends instead of enumerating every cut pair.
    boundaries = [0.0] + sorted({float(c) for c in cuts if 0 < c < duration}) + [float(duration)]
    previous_anchor = -math.inf
    for left in range(len(boundaries) - 1):
        if cancel and cancel.is_set():
            raise InterruptedError("Processing cancelled")
        if duration >= 3600 and boundaries[left] - previous_anchor < min(4, minimum / 5):
            continue
        previous_anchor = boundaries[left]
        for target in target_durations:
            target_time = boundaries[left] + target
            position = bisect_left(boundaries, target_time, left + 1)
            options = [index for index in (position - 1, position) if left < index < len(boundaries)
                       and minimum <= boundaries[index] - boundaries[left] <= maximum]
            if options:
                right = min(options, key=lambda index: abs((boundaries[index] - boundaries[left]) - target))
                add(boundaries[left], boundaries[right], "scene", (left > 0, right < len(boundaries) - 1))

    activity = detect_activity_regions(duration, motion, audio, words)
    result["activity_regions"] = activity
    visual = sound = None
    for region in activity:
        if cancel and cancel.is_set():
            raise InterruptedError("Processing cancelled")
        left, right = int(region["start"]), math.ceil(region["end"])
        centers = []
        if right - left > 2 * maximum:
            # A sustained bed can merge distant events into a single region. Look for
            # local contrast in either signal rather than only the louder signal.
            if visual is None:
                bins = math.ceil(duration)
                visual = _robust_normalize((motion + [0.] * bins)[:bins])
                sound = _robust_normalize((audio + [0.] * bins)[:bins])
            backgrounds = [sorted(signal[left:right])[(right - left) // 2] for signal in (visual, sound)]
            elevated = [index for index in range(left, right)
                        if max(visual[index] - backgrounds[0], sound[index] - backgrounds[1]) >= .20]
            peaks = {}
            if elevated:
                first = last = elevated[0]
                for index in [*elevated[1:], right + 3]:
                    if index - last > 2:
                        if last - first >= 1:
                            length = last - first + 1
                            center = (first + last + 1) / 2
                            region_id = int((center - left) / maximum)
                            if region_id not in peaks or length > peaks[region_id][0]:
                                peaks[region_id] = (length, center)
                        first = index
                    last = index
            centers = [center for _, center in peaks.values()]
        if not centers:
            centers = [(region["start"] + region["end"]) / 2]
        for center in centers:
            for length in target_durations:
                start = max(0.0, min(duration - length, center - length / 2))
                add(start, start + length, "activity")

    dialogue = extract_speech_regions(words)
    result["speech_regions"] = dialogue
    questions = {word.end for word in words if word.text.rstrip('"\'”’»」』）) ').endswith(("?", "？", "؟"))}
    # Accumulate adjacent speech units into complete, context-preserving dialogue candidates.
    for index, unit in enumerate(dialogue):
        if cancel and cancel.is_set():
            raise InterruptedError("Processing cancelled")
        end_index = index
        while end_index < len(dialogue):
            if end_index > index and dialogue[end_index]["start"] - dialogue[end_index - 1]["end"] > max(1.15, context_margin):
                break
            phrase_end = dialogue[end_index]["end"]
            raw_start = max(0.0, unit["start"] - min(2.5, context_margin))
            raw_end = min(duration, phrase_end + 2.5)
            if index:
                previous = dialogue[index - 1]
                if unit["start"] - previous["end"] <= context_margin and raw_end - previous["start"] <= maximum:
                    raw_start = min(raw_start, previous["start"])
                else:
                    raw_start = max(raw_start, previous["end"])
            if raw_end - raw_start > maximum:
                break
            if raw_end - raw_start >= minimum:
                add(raw_start, raw_end, "speech")
                if (unit["end"] in questions and end_index > index and
                        dialogue[end_index]["complete_sentence"] and dialogue[end_index]["end"] not in questions):
                    add(raw_start, raw_end, "question_followup")
                if unit["end"] not in questions or end_index > index:
                    break
            end_index += 1

    result["candidates"] = list(proposals.values())
    result["candidate_count"] = len(result["candidates"])
    return result


def refine_clip_boundaries(candidate: dict, duration: float, words: list[Word], cuts: list[float],
                           min_length: int, max_length: int, context_margin: float = 2.5,
                           speech_regions: list[dict] | None = None) -> dict:
    """Snap near sentence, word, or scene edges without crossing clip-duration limits."""
    start, end = candidate["start"], candidate["end"]
    original = (start, end)
    units = speech_regions if speech_regions is not None else extract_speech_regions(words)
    start_unit = next((u for u in units if u["start"] < start < u["end"]), None)
    end_unit = next((u for u in units if u["start"] < end < u["end"]), None)
    if not start_unit:
        start_unit = next((u for u in reversed(units) if u["end"] <= start and start - u["end"] <= context_margin
                           and end - u["start"] <= max_length), None)
    if not end_unit:
        end_unit = next((u for u in units if end <= u["end"] and u["end"] - end <= context_margin), None)
    if start_unit:
        start = start_unit["start"]
    if end_unit:
        end = end_unit["end"]
    if not start_unit:
        nearest = min((c for c in cuts if abs(c - start) <= 1.25), key=lambda c: abs(c - start), default=None)
        if nearest is not None and not any(w.start < nearest < w.end for w in words):
            start = nearest
    if not end_unit:
        nearest = min((c for c in cuts if abs(c - end) <= 1.25), key=lambda c: abs(c - end), default=None)
        if nearest is not None and not any(w.start < nearest < w.end for w in words):
            end = nearest
    def snap_to_words(left: float, right: float) -> tuple[float, float]:
        for word in words:
            if word.start < left < word.end:
                left = word.start
            if word.start < right < word.end:
                right = word.end
        return left, right
    start, end = snap_to_words(start, end)
    start, end = max(0.0, start), min(duration, end)
    boundary_valid = min_length <= end - start <= max_length and end > start
    if not boundary_valid and start_unit is None and end_unit is None:
        start, end = snap_to_words(*original)
        start, end = max(0.0, start), min(duration, end)
        boundary_valid = min_length <= end - start <= max_length and end > start
    updated = dict(candidate)
    updated.update(start=round(start, 3), end=round(end, 3), duration=round(end - start, 3),
                   boundary_refinement={"original_start": round(original[0], 3), "original_end": round(original[1], 3),
                                        "start_changed": round(start, 3) != round(original[0], 3),
                                        "end_changed": round(end, 3) != round(original[1], 3),
                                        "context_margin_seconds": context_margin},
                   boundary_valid=boundary_valid)
    aligned_start = any(abs(start - unit["start"]) < 0.01 for unit in units) or any(abs(start - c) < 0.01 for c in cuts)
    aligned_end = any(abs(end - unit["end"]) < 0.01 for unit in units) or any(abs(end - c) < 0.01 for c in cuts)
    updated["boundary_confidence"] = round((0.5 + 0.25 * aligned_start + 0.25 * aligned_end), 2)
    return updated


def _candidate_features(candidate: dict, visual: list[float], sound: list[float],
                        words: list[Word], cuts: list[float], units: list[dict]) -> dict:
    start, end = candidate["start"], candidate["end"]
    bins = len(visual)
    left, right = max(0, int(start)), min(bins, math.ceil(end))
    count = max(1, right - left)
    m, a = visual[left:right], sound[left:right]
    average_motion = sum(m) / count if m else 0.0
    average_audio = sum(a) / count if a else 0.0
    speech_count = sum(start <= word.start < end for word in words)
    speech_density = min(1.0, speech_count / max(1.0, (end - start) * 0.7))
    speech_seconds = {int(word.start) for word in words if start <= word.start < end}
    complete_units = [u for u in units if u["start"] < end and u["end"] > start]
    complete_ratio = (sum(u["start"] >= start and u["end"] <= end for u in complete_units) / len(complete_units)) if complete_units else 0.0
    opening = next((u for u in units if u["start"] < end and u["end"] > start), None)
    if not opening:
        hook_quality = 0.5
    elif start > opening["start"] + 0.05:
        hook_quality = 0.0
    else:
        lead_in = opening["start"] - start
        hook_quality = 1.0 if lead_in <= 4.0 else max(0.5, 1.0 - (lead_in - 4.0) / 20.0)
    duration_quality = (1.0 if end - start >= 45 and complete_ratio >= 0.8 else
                        0.5 if complete_ratio >= 0.8 else 0.0)
    internal = [c for c in cuts if start < c < end]
    edge_quality = min(1.0, sum(min(abs(start-c), abs(end-c)) <= 1.5 for c in cuts) / 2.0)
    if "scene" in candidate["sources"]:
        edge_quality = max(edge_quality, 0.55)
    motion_consistency = sum(value >= 0.3 for value in m) / count if m else 0.0
    audio_variation = min(1.0, (max(a) - min(a)) if len(a) > 1 else 0.0)
    still_silence = sum(visual[i] < 0.12 and sound[i] < 0.12 and i not in speech_seconds
                        for i in range(left, min(right, len(visual)))) / count
    static_interval = sum(value < 0.12 and left + index not in speech_seconds for index, value in enumerate(m)) / count if m else 1.0
    return {"average_motion": round(average_motion, 3), "peak_motion": round(max(m, default=0.0), 3),
            "motion_consistency": round(motion_consistency, 3), "average_audio_energy": round(average_audio, 3),
            "audio_energy_variation": round(audio_variation, 3), "speech_density": round(speech_density, 3),
            "dialogue_completeness": round(complete_ratio, 3), "scene_transition_quality": round(edge_quality, 3),
            "opening_hook_quality": round(hook_quality, 3), "duration_quality": round(duration_quality, 3),
            "excessive_silence": round(still_silence, 3), "static_interval": round(static_interval, 3),
            "scene_changes": len(internal)}


def _question_explanation(words, start, end):
    """English cue for a question followed by a sustained explanation in this interval."""
    spoken = [word for word in words if start <= word.start and word.end <= end]
    if len(spoken) < 10 or end - spoken[-1].end > 4:
        return False
    question = next((i for i, word in enumerate(spoken)
                     if word.end - start <= 8 and word.text.rstrip().endswith("?")), None)
    if question is None or len(spoken) - question - 1 < 8:
        return False
    answer = spoken[question + 1:]
    if answer[0].start - spoken[question].end > 4:
        return False
    clauses = [word for word in answer[:-4]
               if word.text.strip(" .,!?:;").casefold() in {"because", "if", "when", "therefore"}]
    return (len(clauses) >= 2 and clauses[0].start - answer[0].start <= 12 and
            clauses[-1].start - clauses[0].start >= 3)


def rank_candidates(candidates: list[dict], duration: float, motion: list[float], audio: list[float],
                    cuts: list[float], words: list[Word], min_length: int, max_length: int,
                    context_margin: float = 2.5, weights: dict | None = None,
                    cancel: threading.Event | None = None) -> list[dict]:
    ranked = []
    weights = weights or CANDIDATE_SCORE_WEIGHTS
    words = _valid_words(words, duration)
    bins = max(1, math.ceil(duration))
    visual = _robust_normalize((motion + [0.0] * bins)[:bins])
    sound = _robust_normalize((audio + [0.0] * bins)[:bins])
    units = extract_speech_regions(words)
    cuts = sorted(cuts)
    word_starts = [word.start for word in words]
    unit_starts = [unit["start"] for unit in units]
    # Prefix maxima retain overlapping subtitle cues, including unusually long ones.
    word_ends = list(accumulate((word.end for word in words), max))
    unit_ends = list(accumulate((unit["end"] for unit in units), max))
    for candidate in candidates:
        if cancel and cancel.is_set():
            raise InterruptedError("Processing cancelled")
        margin = max_length + max(context_margin, 2)
        lo, hi = candidate["start"] - margin, candidate["end"] + margin
        local_words = words[bisect_left(word_ends, lo):bisect_right(word_starts, hi)]
        local_units = units[bisect_left(unit_ends, lo):bisect_right(unit_starts, hi)]
        local_cuts = cuts[bisect_left(cuts, lo):bisect_right(cuts, hi)]
        refined = refine_clip_boundaries(candidate, duration, local_words, local_cuts, min_length, max_length,
                                         context_margin=context_margin, speech_regions=local_units)
        features = _candidate_features(refined, visual, sound, local_words, local_cuts, local_units)
        positive = sum(weights[name] * (refined["boundary_confidence"] if name == "boundary_confidence" else features[name])
                       for name in weights)
        score = max(0.0, min(1.0, positive - sum(CANDIDATE_SCORE_PENALTIES[name] * features[name]
                                                 for name in CANDIDATE_SCORE_PENALTIES)))
        if features["dialogue_completeness"] == 1:
            if _question_explanation(local_words, refined["start"], refined["end"]):
                refined["sources"] = [*refined["sources"], "question_explanation"]
                score = min(1., score + .12)
            elif "question_followup" in refined["sources"]:
                score = min(1., score + .06)
        ranked.append({**refined, "feature_scores": features, "score": round(score, 4)})
    return ranked


def deduplicate_candidates(candidates: list[dict], iou_threshold: float = 0.35,
                           cancel: threading.Event | None = None) -> tuple[list[dict], list[dict]]:
    kept, rejected = [], []
    buckets = {}
    for candidate in sorted(candidates, key=lambda item: item["score"], reverse=True):
        if cancel and cancel.is_set():
            raise InterruptedError("Processing cancelled")
        spans = range(math.floor(candidate["start"] / 60), math.floor(candidate["end"] / 60) + 1)
        neighbors = sorted({i for span in spans for i in buckets.get(span, ())})
        duplicate = next((kept[i] for i in neighbors if _duplicate_interval(candidate, kept[i], iou_threshold)), None)
        if duplicate:
            rejected.append({"start": candidate["start"], "end": candidate["end"], "reason": "overlap duplicate",
                             "duplicate_of": [duplicate["start"], duplicate["end"]], "iou": round(_interval_iou(candidate, duplicate), 3)})
        else:
            for span in spans:
                buckets.setdefault(span, []).append(len(kept))
            kept.append(candidate)
    return kept, rejected


SEMANTIC_CATEGORY_DIVERSITY_WEIGHT = 0.05


def _has_evidence_warning(candidate):
    return any(not isinstance(warning, dict) or warning.get("source") != "position"
               for warning in candidate.get("zone_warnings", ()))


def select_diverse_candidates(candidates: list[dict], count: int, duration: float,
                              minimum_distance: float = 5.0, minimum_score: float = 0.075,
                              cancel: threading.Event | None = None,
                              category_weight: float = SEMANTIC_CATEGORY_DIVERSITY_WEIGHT) -> tuple[list[dict], list[dict]]:
    if not math.isfinite(category_weight) or category_weight < 0:
        raise ValueError("category_weight must be a finite nonnegative value")
    selected, rejected = [], []
    remaining = [c for c in candidates if c.get("boundary_valid", True) and c["score"] >= minimum_score]
    unflagged = [c for c in remaining if not _has_evidence_warning(c)]
    if unflagged:
        remaining = unflagged
    categories = {c.get("semantic_category") for c in remaining
                  if c.get("semantic_category") not in (None, "UNCERTAIN")}
    use_category_diversity = len(categories) > 1 and category_weight > 0
    region_count = max(2, min(60, count))
    best_score = max((item["score"] for item in remaining), default=0)
    for candidate in candidates:
        candidate.pop("selection_diversity", None)
    rejected.extend({"start": c["start"], "end": c["end"], "reason": "invalid refined boundary"}
                    for c in candidates if not c.get("boundary_valid", True))
    rejected.extend({"start": c["start"], "end": c["end"], "reason": "below minimum quality score", "score": c["score"]}
                    for c in candidates if c.get("boundary_valid", True) and c["score"] < minimum_score)
    while remaining and len(selected) < count:
        if cancel and cancel.is_set():
            raise InterruptedError("Processing cancelled")
        represented = {clip["selection_diversity"]["temporal_region"] for clip in selected}
        selected_categories = {clip.get("semantic_category") for clip in selected}
        centers = sorted((clip["start"] + clip["end"]) / 2 for clip in selected)
        def diversity_score(item):
            center = (item["start"] + item["end"]) / 2
            insertion = bisect_left(centers, center)
            distance = min((abs(center - c) for c in centers[max(0, insertion-1):insertion+1]), default=duration)
            temporal = 0.7 + 0.3 * min(1.0, distance / max(1.0, duration / 4))
            region = min(region_count - 1, int(center / max(1.0, duration) * region_count))
            coverage_bonus = (0.08 if item["score"] >= best_score * 0.85 and region not in represented
                              and len(represented) < region_count else 0.0)
            category = item.get("semantic_category")
            category_bonus = category_weight if use_category_diversity and category not in selected_categories | {None, "UNCERTAIN"} else 0.0
            item["_selection_diversity"] = {"temporal_factor": round(temporal, 4),
                                            "category_bonus": round(category_bonus, 4),
                                            "temporal_region": region,
                                            "coverage_bonus": coverage_bonus,
                                            "category_weight": category_weight if use_category_diversity else 0.0}
            return item["score"] * temporal + category_bonus + coverage_bonus
        remaining.sort(key=diversity_score, reverse=True)
        candidate = remaining.pop(0)
        conflict = next((prior for prior in selected if _duplicate_interval(candidate, prior) or
                         (candidate["start"] >= prior["end"] and candidate["start"] - prior["end"] < minimum_distance) or
                         (prior["start"] >= candidate["end"] and prior["start"] - candidate["end"] < minimum_distance)), None)
        if conflict:
            candidate.pop("_selection_diversity", None)
            rejected.append({"start": candidate["start"], "end": candidate["end"], "reason": "duplicate or too close",
                             "duplicate_of": [conflict["start"], conflict["end"]]})
        else:
            candidate["selection_diversity"] = candidate.pop("_selection_diversity")
            selected.append(candidate)
        for item in remaining:
            item.pop("_selection_diversity", None)
    for candidate in remaining:
        rejected.append({"start": candidate["start"], "end": candidate["end"], "reason": "clip count reached"})
    for candidate in selected:
        features = candidate["feature_scores"]
        signals = [(features["average_motion"], "high visual motion with sustained activity"),
                   (features["average_audio_energy"], "strong audio event with scene continuity"
                    if features.get("scene_transition_quality", 0.0) >= 0.5 else "sustained audio energy"),
                   (features["speech_density"] * features["dialogue_completeness"], "dialogue segment with complete speech units")]
        reason_score, reason = max(signals, key=lambda item: item[0])
        candidate["reason"] = reason if reason_score >= 0.15 else "activity-only evidence; story meaning was not assessed"
        if "question_followup" in candidate.get("sources", []) and features["dialogue_completeness"] == 1:
            candidate["reason"] = "question and subsequent complete dialogue inside the selected interval"
        if "question_explanation" in candidate.get("sources", []):
            candidate["reason"] = "opening question followed by conditional or causal language within complete speech units"
        candidate["selected"] = True
    return sorted(selected, key=lambda item: item["start"]), rejected


def parse_time_ranges(value: str) -> list[tuple[float, float]]:
    """Parse semicolon-separated source-time ranges in seconds or HH:MM:SS form."""
    def seconds(text: str) -> float:
        text = text.strip()
        if re.fullmatch(r"\d+(?:\.\d+)?", text):
            result = float(text)
        elif re.fullmatch(r"\d{1,2}:\d{2}:\d{2}(?:\.\d+)?", text):
            hours, minutes, secs = text.split(":")
            result = int(hours) * 3600 + int(minutes) * 60 + float(secs)
            if int(minutes) >= 60 or float(secs) >= 60:
                raise ValueError(f"Invalid timecode: {text}")
        else:
            raise ValueError(f"Invalid time value: {text}")
        if not math.isfinite(result) or result < 0:
            raise ValueError(f"Time must be finite and nonnegative: {text}")
        return result

    ranges = []
    for item in filter(str.strip, value.split(";")):
        parts = item.split("-", 1)
        if len(parts) != 2:
            raise ValueError(f"Use start-end ranges separated by semicolons: {item}")
        start, end = seconds(parts[0]), seconds(parts[1])
        if end <= start:
            raise ValueError(f"Range end must be after its start: {item}")
        ranges.append((start, end))
    return ranges


def automatic_clip_limit(duration: float) -> int:
    """Render budget; eligible moments may be fewer, including zero."""
    return max(1, min(200, math.ceil(duration / 300)))


def select_clips(duration: float, motion: list[float], audio: list[float], cuts: list[float], words: list[Word],
                 count: int | None = 5, min_length: int = 20, max_length: int = 55,
                 minimum_distance: float = 5.0, context_margin: float = 2.5,
                 scoring_weights: dict | None = None, cancel: threading.Event | None = None,
                 include_ranges: list[tuple[float, float]] | None = None,
                 exclude_ranges: list[tuple[float, float]] | None = None,
                 zones: list[dict] | None = None, zone_filter_enabled: bool = True) -> dict:
    generated = generate_candidates(duration, motion, audio, cuts, words, min_length, max_length, cancel, context_margin)
    zone_rejections = []
    pool = []
    for candidate in generated["candidates"]:
        blocked, _ = zone_check(candidate, zones or []) if zone_filter_enabled else ([], [])
        if blocked:
            zone_rejections.append({"start": candidate["start"], "end": candidate["end"],
                                    "reason": "structure zone exclusion before ranking", "zones": blocked})
        else:
            pool.append(candidate)
    candidates = rank_candidates(pool, duration, motion, audio, cuts, words,
                                 min_length, max_length, context_margin, scoring_weights, cancel)
    include_ranges, exclude_ranges = include_ranges or [], exclude_ranges or []
    range_rejections = []
    in_range = []
    for candidate in candidates:
        interval = (candidate["start"], candidate["end"])
        blocked, warnings = zone_check(candidate, zones or []) if zone_filter_enabled else ([], [])
        candidate["zone_warnings"] = warnings
        if blocked:
            zone_rejections.append({"start": interval[0], "end": interval[1], "reason": "structure zone exclusion after boundary refinement", "zones": blocked})
            continue
        if warnings:
            candidate["score_before_zone_penalty"] = candidate["score"]
            penalty = .30
            if not _has_evidence_warning(candidate):
                # Position alone is weak evidence, particularly during a sustained exchange.
                position_weight = .03 if "question_explanation" in candidate.get("sources", ()) else .12
                penalty = position_weight * max(w["overlap_fraction"] for w in warnings)
            candidate["score"] = round(max(.075 if candidate["score"] >= .075 else 0,
                                           candidate["score"] * (1 - penalty)), 4)
        if include_ranges and not any(left <= interval[0] and interval[1] <= right for left, right in include_ranges):
            range_rejections.append({"start": interval[0], "end": interval[1], "reason": "outside manual include ranges"})
        elif any(interval[0] < right and interval[1] > left for left, right in exclude_ranges):
            range_rejections.append({"start": interval[0], "end": interval[1], "reason": "overlaps manual exclude range"})
        else:
            in_range.append(candidate)
    candidates = in_range
    credit_rejections, boundary_rejections, eligible = [], [], []
    valid_words = _valid_words(words, duration)
    word_starts = [word.start for word in valid_words]
    word_ends = list(accumulate((word.end for word in valid_words), max))
    for candidate in candidates:
        features = candidate["feature_scores"]
        has_dialogue = bisect_right(word_ends, candidate["start"]) < bisect_left(word_starts, candidate["end"])
        quiet_static = (not has_dialogue and features.get("average_motion", 0) < .16 and
                        features.get("average_audio_energy", 0) < .08)
        likely_credits = quiet_static and (candidate["start"] >= duration * .84 or candidate["start"] <= duration * .08)
        if likely_credits and (zones is None or not zone_filter_enabled):
            candidate["selected"] = False
            credit_rejections.append({"start": candidate["start"], "end": candidate["end"],
                                      "reason": "likely intro/title/credit material: low motion/audio and no dialogue evidence"})
        elif not candidate.get("boundary_valid", True):
            candidate["selected"] = False
            boundary_rejections.append({"start": candidate["start"], "end": candidate["end"],
                                        "reason": "invalid refined boundary"})
        else:
            eligible.append(candidate)
    unflagged = [c for c in eligible if not _has_evidence_warning(c) and c.get("score", 0) >= .075]
    selection_pool = unflagged or eligible
    unique, duplicate_rejections = deduplicate_candidates(selection_pool, cancel=cancel)
    score_floor = .075
    if count is None:
        count = automatic_clip_limit(duration)
        # Avoid padding a long stream with weak variants when stronger evidence is available.
        if duration >= 3600:
            score_floor = max(.18, .55 * max((item["score"] for item in unique), default=0))
    selected, selection_rejections = select_diverse_candidates(unique, count, duration, minimum_distance,
                                                              minimum_score=score_floor, cancel=cancel)
    generated["score_floor"] = score_floor
    selected_ids = {id(candidate) for candidate in selected}
    for candidate in candidates:
        candidate["selected"] = id(candidate) in selected_ids
    generated["candidate_count"] = len(generated["candidates"])
    generated["candidates"] = candidates
    generated["selected"] = selected
    generated["rejections"].extend(range_rejections)
    generated["rejections"].extend(zone_rejections)
    generated["rejections"].extend({"start": c["start"], "end": c["end"], "reason": "soft zone warning; unflagged candidates available"}
                                  for c in eligible if unflagged and _has_evidence_warning(c))
    generated["rejections"].extend(credit_rejections)
    generated["rejections"].extend(boundary_rejections)
    generated["rejections"].extend(duplicate_rejections)
    generated["rejections"].extend(selection_rejections)
    generated["rejected_count"] = len(generated["rejections"])
    return generated


def rank_clips(duration: float, motion: list[float], audio: list[float], cuts: list[float], words: list[Word],
               count: int = 5, min_length: int = 20, max_length: int = 55,
               minimum_distance: float = 5.0, context_margin: float = 2.5,
               scoring_weights: dict | None = None) -> list[dict]:
    """Compatibility wrapper: return selected variable-duration clips only."""
    return select_clips(duration, motion, audio, cuts, words, count, min_length, max_length,
                        minimum_distance, context_margin, scoring_weights)["selected"]


def _ass_text(words: list[Word], start: float, end: float, style: str | None = None,
              placement: str | None = None, placements: list[dict] | None = None,
              glossary: list[dict] | None = None, caption_cues: list[dict] | None = None,
              caption_position: str | None = None) -> str:
    style = style or os.getenv("CLIPPER_CAPTION_STYLE", "bold_pop")
    placement = placement or os.getenv("CLIPPER_CAPTION_PLACEMENT", "auto")
    if style not in PRESETS:
        style = "bold_pop"
    if placement not in {"auto", "lower", "middle", "upper"}:
        placement = "lower"
    if placement == "auto":
        placement = "lower"
    events = []
    groups = _caption_groups(words, start, end, style, glossary) if caption_cues is None else []
    cues = ([{"start": start + cue_start, "end": start + cue_end,
              "text": "\\N".join(caption_lines(line)), "words": line}
             for line, (cue_start, cue_end) in zip(groups, cue_times(groups, start, end))]
            if caption_cues is None else caption_cues)
    for cue in cues:
        cue_start, cue_end = cue["start"] - start, cue["end"] - start
        if caption_cues is not None:
            text, _ = apply_replacements(cue["text"], glossary or [], len(events) + 1)
            text = r"\N".join(_ass_escape(line) for line in text.splitlines())
            events.append(f"Dialogue: 0,{_ass_time(cue_start)},{_ass_time(cue_end)},Default,,0,0,0,,{anchor_override(caption_position or placement)}{text}")
            continue
        line = cue["words"]
        karaoke = style != "cinematic_minimal"
        def ass_line(items):
            prefixes = [f"{{\\kf{max(1, round((word.end - word.start) * 100))}}}" if karaoke else ""
                        for word in items]
            tokens = [_ass_escape(word.text) for word in items]
            return join_word_tokens(tokens, prefixes)
        midpoint = (line[0].start + line[-1].end) / 2
        anchor = next((item["anchor"] for item in placements or [] if item["start"] <= midpoint < item["end"]), None)
        override = anchor_override(anchor) if anchor else ""
        split = caption_line_break(line)
        text = ass_line(line) if split is None else ass_line(line[:split]) + "\\N" + ass_line(line[split:])
        visible = "\n".join(caption_lines(line))
        corrected, replacements = apply_replacements(visible, glossary or [], len(events) + 1)
        if replacements:
            # Keep exact word timing only when the correction preserves token alignment.
            tokens = iter(line)
            aligned = karaoke and len(corrected.split()) == len(line) and len(visible.split()) == len(line)
            def corrected_token(match):
                prefix = ""
                if aligned:
                    word = next(tokens)
                    prefix = f"{{\\kf{max(1, round((word.end - word.start) * 100))}}}"
                return prefix + _ass_escape(match.group())
            text = r"\N".join(re.sub(r"\S+", corrected_token, row) for row in corrected.splitlines())
        events.append(f"Dialogue: 0,{_ass_time(cue_start)},{_ass_time(cue_end)},Default,,0,0,0,,{override}{text.strip()}")
    return "\n".join(["[Script Info]", "ScriptType: v4.00+", "WrapStyle: 2", "ScaledBorderAndShadow: yes", "PlayResX: 1080", "PlayResY: 1920", "[V4+ Styles]", "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding", ass_style(style, placement), "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text", *events])


def _ass_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", " ").replace("\r", " ")


def _ass_time(seconds: float) -> str:
    centiseconds = max(0, int(seconds * 100))
    hours, centiseconds = divmod(centiseconds, 360000)
    minutes, centiseconds = divmod(centiseconds, 6000)
    secs, centiseconds = divmod(centiseconds, 100)
    return f"{hours}:{minutes:02}:{secs:02}.{centiseconds:02}"


def _caption_groups(words: list[Word], start: float, end: float, style: str,
                    glossary: list[dict] | None = None) -> list[list[Word]]:
    groups = group_words(words, start, end, style)
    index = 0
    while glossary and index + 1 < len(groups):
        left, right = groups[index:index + 2]
        combined = left + right
        if (right[0].start - left[-1].end <= .3 and len(combined) <= 7 and
                apply_replacements(join_word_tokens([word.text for word in combined]), glossary, 1)[1]):
            groups[index:index + 2] = [combined]
        else:
            index += 1
    return groups


def _srt(words: list[Word], start: float, end: float, style: str | None = None,
         glossary: list[dict] | None = None, applied: list[dict] | None = None,
         caption_cues: list[dict] | None = None) -> str:
    style = style or os.getenv("CLIPPER_CAPTION_STYLE", "bold_pop")
    if style not in PRESETS:
        style = "bold_pop"
    chunks = _caption_groups(words, start, end, style, glossary) if caption_cues is None else []
    def stamp(s: float) -> str:
        ms = max(0, int(s * 1000)); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); sec, ms = divmod(ms, 1000)
        return f"{h:02}:{m:02}:{sec:02},{ms:03}"
    entries = []
    cues = ([{"start": start + cue_start, "end": start + cue_end, "text": "\n".join(caption_lines(chunk))}
             for chunk, (cue_start, cue_end) in zip(chunks, cue_times(chunks, start, end))]
            if caption_cues is None else caption_cues)
    for i, cue in enumerate(cues, 1):
        cue_start, cue_end = cue["start"] - start, cue["end"] - start
        caption = cue["text"]
        caption, replacements = apply_replacements(caption, glossary or [], i)
        if applied is not None:
            applied.extend(replacements)
        entries.append(f"{i}\n{stamp(cue_start)} --> {stamp(cue_end)}\n{caption}")
    return "\n\n".join(entries)


def parse_embedded_srt(text: str) -> list[Word]:
    pattern = re.compile(r"(?m)^\d+\s*\n(\d{2,}:\d{2}:\d{2},\d{3}) --> (\d{2,}:\d{2}:\d{2},\d{3})\s*\n(.+?)(?=\n\s*\n|\Z)", re.S)
    def seconds(value):
        hours, minutes, rest = value.split(":")
        secs, millis = rest.split(",")
        return int(hours) * 3600 + int(minutes) * 60 + int(secs) + int(millis) / 1000
    words, seen = [], set()
    for match in pattern.finditer(text.strip()):
        start, end = seconds(match.group(1)), seconds(match.group(2))
        clean = " ".join(re.sub(r"<[^>]*>|\{[^}]*\}", "", match.group(3)).split())
        if (round(start, 3), round(end, 3), clean) in seen:
            continue
        seen.add((round(start, 3), round(end, 3), clean))
        tokens = re.findall(r"\S+", clean)
        if not tokens or end <= start:
            continue
        step = (end - start) / len(tokens)
        words.extend(Word(start + i * step, start + (i + 1) * step, (" " if i else "") + token)
                     for i, token in enumerate(tokens))
    return words


def release_subtitle_transcription(structure: dict, folder: Path) -> TranscriptionResult:
    selected = release_cues(structure)
    _write_manifest(folder / "release-caption-cues.json", {"source_hash": structure["source_hash"], **selected})
    return TranscriptionResult("en", [Word(**c) for c in selected["cues"]], "transcribed",
                               "release_subtitles", "cue timing", "Release subtitle cues; no word alignment", model="none")


def _embedded_subtitles(path: Path, stream_index: int, cancel: threading.Event) -> list[Word]:
    raw = _run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{stream_index}",
                "-c:s", "srt", "-f", "srt", "-"], cancel, text=False).stdout
    return parse_embedded_srt(raw.decode("utf-8", errors="replace"))


def _escape_filter(path: Path) -> str:
    return path.as_posix().replace(":", r"\:").replace("'", r"\'")


def validate_srt(path: Path, duration: float, allow_empty: bool = True) -> int:
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        if allow_empty:
            return 0
        raise ValueError("Subtitle file is empty")
    pattern = re.compile(r"(?m)^\d+\s*\n(\d{2,}:\d{2}:\d{2},\d{3}) --> (\d{2,}:\d{2}:\d{2},\d{3})\s*\n(.+?)(?=\n\s*\n|\Z)", re.S)
    cues = list(pattern.finditer(text))
    if not cues or len(cues) != len(re.findall(r"(?m)^\d+\s*$", text)):
        raise ValueError("Subtitle file contains invalid SRT cues")

    def seconds(value: str) -> float:
        hms, millis = value.split(",")
        hours, minutes, secs = map(int, hms.split(":"))
        return hours * 3600 + minutes * 60 + secs + int(millis) / 1000

    previous_end = 0.0
    for cue in cues:
        start, end = map(seconds, cue.group(1, 2))
        if start < previous_end or end <= start or end > duration + 0.25:
            raise ValueError("Subtitle timestamps are invalid or outside the clip")
        previous_end = end
    return len(cues)


def _probe_output(path: Path) -> dict:
    result = _run(["ffprobe", "-v", "error", "-show_entries",
                   "stream=codec_type,codec_name,width,height,pix_fmt,avg_frame_rate,r_frame_rate,start_time,duration:format=duration,format_name",
                   "-of", "json", str(path)])
    return json.loads(result.stdout)


def validate_output(path: Path, expected_duration: float, has_audio: bool, srt_path: Path,
                    deep_verify: bool = True, cancel: threading.Event | None = None,
                    captions_required: bool = True) -> dict:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("Rendered output is missing or empty")
    data = _probe_output(path)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format", {})
    duration = float(fmt.get("duration", 0))
    if not video or (video.get("width"), video.get("height")) != (1080, 1920):
        raise RuntimeError("Output resolution/aspect ratio is not 1080x1920 (9:16)")
    if video.get("codec_name") != "h264":
        raise RuntimeError("Output video codec is not H.264")
    if video.get("pix_fmt") != "yuv420p":
        raise RuntimeError(f"Output pixel format is {video.get('pix_fmt')}, expected yuv420p")
    fps = video.get("avg_frame_rate") or video.get("r_frame_rate")
    try:
        num, den = map(int, fps.split("/"))
        actual_fps = num / den
    except (AttributeError, ValueError, ZeroDivisionError):
        actual_fps = 0
    if abs(actual_fps - 30) > 0.01:
        raise RuntimeError(f"Output frame rate is {actual_fps:g}, expected 30 FPS")
    if "mp4" not in fmt.get("format_name", ""):
        raise RuntimeError("Output container is not MP4")
    if duration <= 0 or abs(duration - expected_duration) > 0.25:
        raise RuntimeError(f"Output duration {duration:.3f}s does not match requested {expected_duration:.3f}s")
    if has_audio != (audio is not None):
        raise RuntimeError("Output audio presence does not match the source")
    if audio:
        if audio.get("codec_name") != "aac":
            raise RuntimeError("Output audio codec is not AAC")
        start_delta = abs(float(audio.get("start_time", 0) or 0) - float(video.get("start_time", 0) or 0))
        audio_duration = float(audio.get("duration", duration) or duration)
        video_duration = float(video.get("duration", duration) or duration)
        if start_delta > 0.1 or abs(audio_duration - video_duration) > 0.25:
            raise RuntimeError(f"Audio/video timing differs (start {start_delta:.3f}s, duration {abs(audio_duration-video_duration):.3f}s)")
    cues = validate_srt(srt_path, duration, allow_empty=not captions_required)
    if captions_required and cues == 0:
        raise RuntimeError("Caption source was requested but produced zero subtitle cues")
    if deep_verify:
        _run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"], cancel)
    return {"container": "mp4", "video_codec": "h264", "audio_codec": "aac" if audio else None,
            "width": 1080, "height": 1920, "fps": actual_fps, "pixel_format": video.get("pix_fmt"),
            "duration": duration, "subtitle_cues": cues, "audio_video_sync_checked": bool(audio)}


def select_encoder(requested: str = "auto") -> tuple[str, str]:
    if requested not in {"auto", "libx264", "h264_nvenc"}:
        raise ValueError(f"Unsupported encoder setting: {requested}")
    if requested in {"auto", "h264_nvenc"}:
        usable, message = verify_encoder("h264_nvenc")
        if usable:
            return "h264_nvenc", "NVENC self-test passed"
        fallback = f"NVENC unavailable ({message or 'self-test failed'}); using libx264"
    else:
        fallback = "libx264 requested"
    usable, message = verify_encoder("libx264")
    if not usable:
        raise RuntimeError(f"No verified H.264 encoder is available: {message}")
    return "libx264", fallback


def _render_filter(info: VideoInfo, clip: dict, ass_path: Path, reframe_plan: dict | None = None,
                   render_preset: str = "standard") -> str:
    if render_preset not in {"standard", "fast"}:
        raise ValueError("Render preset must be standard or fast")
    shots = []
    for original in (reframe_plan or {}).get("shots", []):
        shot = dict(original)
        contain = shot.get("composition") not in {"subject_crop", "saliency_crop"} or not shot.get("crop")
        if shots and contain and shots[-1].get("_contain") and abs(float(shots[-1]["end"]) - float(shot["start"])) <= .002:
            shots[-1]["end"] = shot["end"]
        else:
            shots.append({**shot, "_contain": contain})
    if not shots:
        shots = [{"start": clip["start"], "end": clip["end"], "composition": "full_frame_contain"}]
    pieces = []
    labels = []
    clip_start = float(clip["start"])
    for index, shot in enumerate(shots):
        shot_start = max(0.0, float(shot["start"]) - clip_start)
        shot_end = min(float(clip["end"] - clip_start), float(shot["end"]) - clip_start)
        if shot_end <= shot_start:
            continue
        label = f"shot{index}"
        crop = shot.get("crop") if shot.get("composition") in {"subject_crop", "saliency_crop"} else None
        if crop and crop["width"] / crop["height"] > 0:
            expression = crop_x_expression(shot.get("focus_path", []), crop["width"], info.width,
                                           shot_end - shot_start).replace(",", r"\,")
            pieces.append(f"[0:v]trim=start={shot_start:.3f}:end={shot_end:.3f},setpts=PTS-STARTPTS,"
                          f"crop={crop['width']}:{crop['height']}:'{expression}':{crop['y']},"
                          f"scale=1080:1920,setsar=1[{label}]")
        else:
            pieces.append(f"[0:v]trim=start={shot_start:.3f}:end={shot_end:.3f},setpts=PTS-STARTPTS,split=2[bg{index}][fg{index}];"
                          f"[bg{index}]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:10[bg{index}x];"
                          f"[fg{index}]scale=1080:1920:force_original_aspect_ratio=decrease[fg{index}x];"
                          f"[bg{index}x][fg{index}x]overlay=(W-w)/2:(H-h)/2,setsar=1[{label}]")
        labels.append(f"[{label}]")
    if not labels:
        raise ValueError("Reframing plan contains no renderable shot intervals")
    if len(labels) == 1:
        base = labels[0]
    else:
        base = "[joined]"
        pieces.append("".join(labels) + f"concat=n={len(labels)}:v=1:a=0{base}")
    pieces.append(f"{base}fps=30:start_time=0,subtitles='{_escape_filter(ass_path)}',format=yuv420p[v]")
    graph = ";".join(pieces)
    if render_preset == "fast":
        graph = graph.replace("scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:10",
                              "scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=8:3,scale=1080:1920")
    return graph


def render(path: Path, output: Path, info: VideoInfo, clip: dict, words: list[Word], has_audio: bool,
           cancel: threading.Event, encoder: str = "auto", reframe_plan: dict | None = None,
           caption_shots: list[dict] | None = None, audio_index: int | None = None,
           captions_required: bool | None = True, caption_cues: list[dict] | None = None,
           caption_position: str | None = None, render_preset: str | None = None, overlays: dict | None = None) -> dict:
    render_preset = render_preset or os.getenv("CLIPPER_RENDER_PRESET", "standard")
    output.parent.mkdir(parents=True, exist_ok=True)
    srt_path = output.with_suffix(".srt")
    temp_video = output.with_name(output.stem + ".partial" + output.suffix)
    temp_srt = temp_video.with_suffix(".srt")
    ass_path = temp_video.with_suffix(".ass")
    duration = clip["end"] - clip["start"]
    if captions_required is None:
        captions_required = (bool(caption_cues) if caption_cues is not None else
                             any(word.end > clip["start"] and word.start < clip["end"] for word in words))
    selected_encoder, encoder_note = select_encoder(encoder)
    glossary = load_glossary(source=path)
    applied_replacements = []
    temp_srt.write_text(_srt(words, clip["start"], clip["end"], glossary=glossary,
                             applied=applied_replacements, caption_cues=caption_cues), encoding="utf-8")
    placement = caption_position or os.getenv("CLIPPER_CAPTION_PLACEMENT", "auto")
    position = placement
    placement = {"bottom-safe": "lower", "center-lower": "middle"}.get(placement, placement)
    try:
        ass = _ass_text(words, clip["start"], clip["end"], placement=placement,
                        placements=caption_shots, glossary=glossary, caption_cues=caption_cues,
                        caption_position={"bottom-safe": "lower", "center-lower": "center-lower"}.get(position))
        if overlays:
            margin = int(overlays.get("margin", 120))
            if not 60 <= margin <= 400:
                raise ValueError("Text margin must be 60–400 pixels")
            for key, left, right in (("hook", 0, 2), ("context", 2, 6)):
                text = overlays.get(key, "")
                if not isinstance(text, str) or len(text) > 160:
                    raise ValueError("Hook and context must be text of at most 160 characters")
                if text.strip() and duration > left:
                    ass += f"\nDialogue: 1,{_ass_time(left)},{_ass_time(min(right, duration))},Default,,{margin},{margin},{margin},,{{\\an8\\fs48}}{_ass_escape(text)}"
        ass_path.write_text(ass, encoding="utf-8-sig")
        filt = _render_filter(info, clip, Path(ass_path.name), reframe_plan, render_preset)
        cmd = ["ffmpeg", "-y", "-ss", f"{clip['start']:.3f}", "-i", str(path.resolve()), "-t", f"{duration:.3f}", "-filter_complex", filt, "-map", "[v]", "-map_metadata", "-1", "-map_chapters", "-1"]
        if has_audio:
            if audio_index is None:
                audio_index = next((s["index"] for s in (info.streams or []) if s["type"] == "audio" and s["default"]),
                                   next((s["index"] for s in (info.streams or []) if s["type"] == "audio"), 0))
            track = next((s for s in (info.streams or []) if s["index"] == audio_index), {})
            # Keep the requested picture interval when the selected audio track ends early.
            cmd += ["-map", f"0:{audio_index}", "-af", "aresample=first_pts=0,loudnorm=I=-16:TP=-1.5:LRA=11,apad", "-c:a", "aac", "-b:a", "192k"]
            if track.get("language"):
                cmd += ["-metadata:s:a:0", f"language={track['language']}"]
        else:
            cmd += ["-an"]
        cmd += ["-c:v", selected_encoder]
        cmd += ["-preset", "p4", "-cq", "22", "-b:v", "0"] if selected_encoder == "h264_nvenc" else ["-preset", "veryfast", "-crf", "20"]
        cmd += ["-pix_fmt", "yuv420p", "-movflags", "+faststart", "-shortest", str(temp_video.resolve())]
        encode_started = time.perf_counter()
        _run(cmd, cancel, cwd=output.parent.resolve())
        encode_seconds = time.perf_counter() - encode_started
        validation_started = time.perf_counter()
        checked = validate_output(temp_video, duration, has_audio, temp_srt, cancel=cancel,
                                  captions_required=captions_required)
        validation_seconds = time.perf_counter() - validation_started
        if cancel.is_set():
            raise InterruptedError("Processing cancelled")
        os.replace(temp_srt, srt_path)
        os.replace(temp_video, output)
        return {**checked, "encoder": selected_encoder, "encoder_note": encoder_note, "render_preset": render_preset,
                "glossary_replacements": applied_replacements,
                "composition_modes": [shot.get("composition", "full_frame_contain") for shot in (reframe_plan or {}).get("shots", [])],
                "reframe_plan": reframe_plan,
                "encode_seconds": round(encode_seconds, 3), "validation_seconds": round(validation_seconds, 3)}
    finally:
        temp_video.unlink(missing_ok=True)
        temp_srt.unlink(missing_ok=True)
        ass_path.unlink(missing_ok=True)


def _srt_seconds(value: str) -> float:
    hours, minutes, rest = value.split(":")
    seconds, millis = rest.split(",")
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis) / 1000


def _rerender_cues(value, start: float, end: float) -> list[dict] | None:
    if value is None:
        return None
    if isinstance(value, list):
        cues = value
    elif isinstance(value, str):
        matches = list(re.finditer(r"(?m)^\d+\s*\n(\d{2,}:\d{2}:\d{2},\d{3}) --> (\d{2,}:\d{2}:\d{2},\d{3})\s*\n(.+?)(?=\n\s*\n|\Z)", value.strip(), re.S))
        cues = ([{"start": start + _srt_seconds(match.group(1)), "end": start + _srt_seconds(match.group(2)),
                  "text": match.group(3).strip()} for match in matches]
                if matches else [{"start": start, "end": end, "text": value.strip()}] if value.strip() else [])
    else:
        raise ValueError("Edited captions must be SRT text or a list of cue objects")
    result = []
    for cue in cues:
        if not isinstance(cue, dict) or not isinstance(cue.get("text"), str):
            raise ValueError("Each edited caption cue needs start, end and text")
        cue_start, cue_end = float(cue["start"]), float(cue["end"])
        text = cue["text"].strip()
        if not math.isfinite(cue_start) or not math.isfinite(cue_end) or cue_start < start or cue_end > end or cue_start >= cue_end or not text:
            raise ValueError("Edited caption cues must be non-empty and inside the selected clip")
        result.append({"start": cue_start, "end": cue_end, "text": text})
    if any(left["end"] > right["start"] for left, right in zip(result, result[1:])):
        raise ValueError("Edited caption cue times must be ordered and non-overlapping")
    return result


def rerender_single_clip(job_dir: Path, clip_id: str, start_s: float, end_s: float,
                         caption_cues_or_text=None, caption_position: str = "bottom-safe",
                         allow_long_duration: bool = False, cancel: threading.Event | None = None,
                         render_preset: str = "standard", overlays: dict | None = None,
                         analysis_cache_root: Path | None = None) -> dict:
    """Render one edited draft using only saved episode analysis and transcription data."""
    job_dir = Path(job_dir).resolve(strict=True)
    manifest_path = job_dir / "analysis.json"
    if not manifest_path.is_file():
        raise ValueError("Job manifest is missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    clips = manifest.get("clips")
    clip_record = next((item for item in clips or [] if item.get("filename") == clip_id or item.get("id") == clip_id), None)
    if not isinstance(clip_record, dict):
        raise ValueError(f"Clip not found in job manifest: {clip_id}")
    output = _manifest_clip_path(job_dir, clip_record.get("filename"))
    if output is None or not output.is_file():
        raise ValueError("Clip output is missing or has an unsafe filename")
    source = Path(manifest.get("source_path", "")).resolve(strict=True)
    info = probe(source)
    start_s, end_s = float(start_s), float(end_s)
    duration = end_s - start_s
    source_stat = source.stat()
    if (manifest.get("source_size") is not None and manifest.get("source_size") != source_stat.st_size) or \
            (manifest.get("source_mtime_ns") is not None and manifest.get("source_mtime_ns") != source_stat.st_mtime_ns):
        raise ValueError("Source media changed since this job was created")
    if not math.isfinite(start_s) or not math.isfinite(end_s) or start_s < 0 or end_s > info.duration or start_s >= end_s:
        raise ValueError("Clip boundaries must be ordered and within the source duration")
    maximum = 180 if allow_long_duration else 58
    if duration > maximum:
        raise ValueError(f"Clip duration exceeds the {maximum}s limit")
    warnings = ["Shorts over 60 seconds with a Content ID claim can be blocked globally."] if duration > 60 else []
    if caption_position not in {"bottom-safe", "center-lower"}:
        raise ValueError("Caption position must be bottom-safe or center-lower")
    caption_cues = _rerender_cues(caption_cues_or_text, start_s, end_s)
    edited_cues = caption_cues if caption_cues_or_text is not None else clip_record.get("edited_caption_cues")
    if caption_cues is None and edited_cues is not None:
        # Saved corrections use source times, so moving the trim preserves their alignment.
        caption_cues = clipped_cues(edited_cues, start_s, end_s)
    if caption_cues is None and (not info.has_audio or manifest.get("caption_source") == "None" or
                                  (manifest.get("settings") or {}).get("caption_mode") == "None"):
        words = []
    elif caption_cues is None and (manifest.get("caption_source") == "Release subtitles" or
                                  (manifest.get("settings") or {}).get("caption_mode") == "Release subtitles"):
        saved_cues = json.loads((job_dir / "release-caption-cues.json").read_text(encoding="utf-8"))
        caption_cues = clipped_cues(saved_cues["cues"], start_s, end_s)
        words = []
    elif caption_cues is None:
        cache_key = hashlib.sha256(str(source).casefold().encode("utf-8")).hexdigest()[:20]
        cache_root = analysis_cache_root or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Clipper" / "analysis_cache"
        cache_path = cache_root / cache_key / "transcription.json"
        try:
            cached_data = json.loads(cache_path.read_text(encoding="utf-8"))
            cached_words = cached_data["words"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ValueError("Cached transcription words are unavailable; rerender will not start transcription") from exc
        cached_settings = cached_data.get("settings")
        settings = manifest.get("settings") or {}
        expected_task = settings.get("transcription_task", "translate" if settings.get("caption_mode") == "Whisper translation to English" else "transcribe")
        if cached_settings and (cached_settings.get("audio_stream_index") != settings.get("audio_stream_index") or
                                cached_settings.get("task", "transcribe") != expected_task or
                                cached_data.get("fingerprint") != _transcription_fingerprint(source, cached_settings)):
            raise ValueError("Cached captions do not match this source/audio/task. Recreate matching captions explicitly or edit the saved SRT.")
        words = [Word(float(item["start"]), float(item["end"]), str(item["text"])) for item in cached_words]
    else:
        words = []
    stored_plan = clip_record.get("reframing") or (clip_record.get("render") or {}).get("reframe_plan") or {}
    shots = []
    for shot in stored_plan.get("shots", []):
        left, right = max(start_s, float(shot["start"])), min(end_s, float(shot["end"]))
        if right > left:
            shots.append({**shot, "start": left, "end": right})
    if shots:
        shots[0]["start"], shots[-1]["end"] = start_s, end_s
    else:
        shots = [{"shot_id": 0, "start": start_s, "end": end_s, "composition": "full_frame_contain",
                  "crop": None, "focus_path": [], "obstructions": []}]
    reframe_plan = {**stored_plan, "shots": shots, "status": stored_plan.get("status", "saved_plan_reused")}
    render_info = (clip_record.get("render") or {})
    settings = manifest.get("settings") or {}
    audio_index = settings.get("audio_stream_index")
    temp_file = tempfile.NamedTemporaryFile(prefix="clipper-rerender-", suffix=".mp4", dir=job_dir, delete=False)
    temporary = Path(temp_file.name)
    temp_file.close()
    try:
        started = time.perf_counter()
        result = render(source, temporary, info, {"start": start_s, "end": end_s}, words, info.has_audio,
                        cancel or threading.Event(), settings.get("encoder", "auto"), reframe_plan,
                        clip_record.get("caption_placements"), audio_index, None, caption_cues,
                        caption_position, render_preset, overlays)
        if cancel and cancel.is_set():
            raise InterruptedError("Rerender cancelled")
        temporary_srt = temporary.with_suffix(".srt")
        old_srt = output.with_suffix(".srt")
        if not old_srt.is_file():
            raise ValueError("Existing clip subtitle file is missing")
        versions = [int(match.group(1)) for path in job_dir.glob(f"{output.stem}.v*.mp4")
                    if (match := re.fullmatch(re.escape(output.stem) + r"\.v(\d+)\.mp4", path.name))]
        version = max(versions, default=0) + 1
        backup_mp4 = output.with_name(f"{output.stem}.v{version}.mp4")
        backup_srt = old_srt.with_name(f"{output.stem}.v{version}.srt")
        shutil.copy2(output, backup_mp4)
        try:
            shutil.copy2(old_srt, backup_srt)
            _write_manifest(backup_mp4.with_suffix(".json"), manifest)
            os.replace(temporary, output)
            os.replace(temporary_srt, old_srt)
        except Exception:
            if backup_mp4.exists():
                shutil.copy2(backup_mp4, output)
            if backup_srt.exists():
                shutil.copy2(backup_srt, old_srt)
            raise
        history = clip_record.setdefault("edit_history", [])
        history.append({"version": version, "edited_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                        "previous_start": clip_record.get("start"), "previous_end": clip_record.get("end"),
                        "start": start_s, "end": end_s, "caption_position": caption_position,
                        "caption_text_edited": caption_cues_or_text is not None,
                        "glossary_replacements": result.get("glossary_replacements", [])})
        clip_record.update(start=start_s, end=end_s, duration=duration,
                           caption_position=caption_position, overlays=overlays or {}, render=result)
        if caption_cues_or_text is not None:
            clip_record["edited_caption_cues"] = edited_cues
        try:
            _write_manifest(manifest_path, manifest)
        except Exception:
            shutil.copy2(backup_mp4, output)
            shutil.copy2(backup_srt, old_srt)
            raise
        return {**result, "rerender_seconds": round(time.perf_counter() - started, 3),
                "version": version, "versioned_mp4": backup_mp4.name, "versioned_srt": backup_srt.name,
                "warnings": warnings}
    finally:
        temporary.unlink(missing_ok=True)
        temporary.with_suffix(".srt").unlink(missing_ok=True)


def process_video(path: Path, output_root: Path, model_size: str, clip_count: int | None, min_length: int, max_length: int,
                  cancel: threading.Event, progress: Callable[[str], None], encoder: str = "auto",
                  model_manager: ModelManager | None = None, semantic_enabled: bool = False,
                  vision_manager: VisionModelManager | None = None, analysis_only: bool = False,
                  release_vision_on_exit: bool = True,
                  clip_validated: Callable[[dict, Path, Path, dict], None] | None = None,
                  should_continue: Callable[[], bool] | None = None,
                  transcription_enabled: bool = True, semantic_only: bool = False,
                  audio_index: int | None = None, caption_source: str = "whisper",
                  transcription_task: str = "transcribe", subtitle_index: int | None = None,
                  cache_root: Path | None = None, job_output_folder: Path | None = None,
                  structure_filter_enabled: bool = True, source_profile: str | None = None,
                  editorial_enabled: bool = True, strict_captions: bool = False,
                  continue_on_render_failure: bool = False, preserve_render_plan: bool = False) -> int:
    from source_profiles import validate_profile, FULL_FRAME
    if source_profile is not None:
        validate_profile(source_profile)
    total_started = time.perf_counter()
    stage_timings = {}
    stage_started = time.perf_counter()
    info = probe(path)
    requested_count = clip_count
    if clip_count is None:
        clip_count = automatic_clip_limit(info.duration)
    audio_tracks = [item for item in (info.streams or []) if item["type"] == "audio"]
    if audio_index is None and audio_tracks:
        audio_index = next((item["index"] for item in audio_tracks if item["default"]), audio_tracks[0]["index"])
    if audio_index is not None and audio_index not in {item["index"] for item in audio_tracks}:
        raise ValueError(f"Selected audio stream {audio_index} is not an audio stream in {path.name}")
    stage_timings["metadata_probe_seconds"] = round(time.perf_counter() - stage_started, 3)
    suffix = hashlib.sha1(str(path.resolve()).casefold().encode()).hexdigest()[:8]
    folder = Path(job_output_folder) if job_output_folder is not None else output_root / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', path.stem)}_{suffix}"
    folder.mkdir(parents=True, exist_ok=True)
    manifest_path = folder / "analysis.json"
    cache_folder = Path(cache_root) if cache_root is not None else folder
    cache_folder.mkdir(parents=True, exist_ok=True)
    cache = cache_folder / "transcription.json"
    analysis_cache_path = cache_folder / "analysis_cache.json"
    progress(f"Analyzing {path.name}: {info.width}×{info.height}, {info.duration:.0f}s")
    source_stat = path.stat()
    context_margin = float(os.getenv("CLIPPER_CONTEXT_MARGIN", "4"))
    include_ranges = parse_time_ranges(os.getenv("CLIPPER_INCLUDE_RANGES", ""))
    exclude_ranges = parse_time_ranges(os.getenv("CLIPPER_EXCLUDE_RANGES", ""))
    settings = {"model": model_size, "clip_count": clip_count, "min_length": min_length, "max_length": max_length,
                "context_margin": context_margin, "source_profile": source_profile,
                "include_ranges": [list(item) for item in include_ranges],
                "exclude_ranges": [list(item) for item in exclude_ranges],
                "encoder": encoder, "candidate_engine": "scene-aware-variable-v4",
                "duplicate_engine": "iou-or-containment-v2",
                "semantic_enabled": semantic_enabled, "transcription_enabled": transcription_enabled,
                "editorial_engine": "editorial-v1", "local_editorial_model": os.getenv("CLIPPER_LOCAL_LLM_MODEL", ""),
                "local_editorial_endpoint": os.getenv("CLIPPER_LOCAL_LLM_ENDPOINT", ""),
                "reframing_engine": PLAN_VERSION, "storyboard_engine": STORYBOARD_VERSION,
                "content_type": os.getenv("CLIPPER_CONTENT_TYPE", "Auto"),
                "highlight_preference": os.getenv("CLIPPER_HIGHLIGHT_PREFERENCE", "Auto"),
                "clip_length_profile": os.getenv("CLIPPER_CLIP_LENGTH_PROFILE", "Auto"),
                "caption_style": os.getenv("CLIPPER_CAPTION_STYLE", "bold_pop"),
                "caption_placement": os.getenv("CLIPPER_CAPTION_PLACEMENT", "auto"),
                "audio_stream_index": audio_index, "caption_source": caption_source,
                "transcription_task": transcription_task, "subtitle_stream_index": subtitle_index,
                "structure_filter_enabled": structure_filter_enabled, "structure_version": STRUCTURE_VERSION}
    progress("Structure inspection · chapters and embedded subtitle evidence; no AI")
    try:
        structure = prepare_structure(path, cache_folder, source_profile=source_profile)
    except (subprocess.SubprocessError, OSError) as exc:
        structure = {"active": [], "detected": [], "status": "unavailable", "reason": str(exc)}
        progress(f"Structure inspection unavailable; unknown regions stay eligible: {exc}")
    settings["zone_overrides"] = structure.get("overrides", [])
    settings["subtitle_confirmations"] = structure.get("subtitle_confirmations", [])
    structure["filter_enabled"] = structure_filter_enabled
    if caption_source == "Release subtitles":
        release_cues(structure)  # Fail before decoding if no trustworthy caption track exists.
    if requested_count is None:
        settings["clip_count_mode"] = "automatic"
    existing_manifest = {}
    source_valid = False
    saved_plan = None
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing_manifest = {}
        if not isinstance(existing_manifest, dict):
            existing_manifest = {}
        existing_clips = existing_manifest.get("clips", [])
        files_valid = isinstance(existing_clips, list) and bool(existing_clips) and all(
            isinstance(c, dict) and (candidate := _manifest_clip_path(folder, c.get("filename"))) is not None and
            candidate.is_file() and candidate.with_suffix(".srt").is_file() for c in existing_clips)
        source_valid = existing_manifest.get("source_size") == source_stat.st_size and existing_manifest.get("source_mtime_ns") == source_stat.st_mtime_ns
        if preserve_render_plan and "render_plan" in existing_manifest:
            if not source_valid or existing_manifest.get("settings") != settings:
                raise ValueError("Source or clipping settings changed since the render plan was saved. Generate a new job.")
            saved_plan = existing_manifest["render_plan"]
            if not isinstance(saved_plan, list) or any(
                not isinstance(item, dict) or not all(type(item.get(k)) in (int, float) for k in ("start", "end", "duration"))
                or not 0 <= item["start"] < item["end"] <= info.duration for item in saved_plan
            ):
                raise ValueError("The saved render plan is invalid.")
        selection_report = existing_manifest.get("candidate_selection")
        complete_empty = isinstance(selection_report, dict) and selection_report.get("selected_count") == 0
        resumable_partial = existing_manifest.get("queue_stage") in {"READY_TO_RENDER", "RENDERING", "COMPLETED_WITH_ERRORS"}
        if (files_valid or complete_empty) and not resumable_partial and source_valid and existing_manifest.get("settings") == settings:
            progress(f"Already completed; skipping {path.name}")
            return 0
    _write_manifest(folder / "structure.json", structure)
    if info.duration < min_length:
        manifest = {"source": path.name, "source_path": str(path), "source_size": source_stat.st_size,
                    "source_mtime_ns": source_stat.st_mtime_ns, "settings": settings, "source_duration": info.duration,
                    "metadata": asdict(info), "clips": [], "output_resolution": "1080x1920", "queue_stage": "SKIPPED",
                    "candidate_selection": {"candidate_count": 0, "rejected_count": 1, "selected_count": 0,
                                            "short_source_policy": "skip_below_minimum",
                                            "short_source_reason": f"Source duration {info.duration:.3f}s is below the configured minimum of {min_length}s.",
                                            "candidates": [], "rejections": [{"reason": "source shorter than configured minimum"}]}}
        _write_manifest(manifest_path, manifest)
        progress(f"Skipped {path.name}: {info.duration:.1f}s is shorter than the {min_length}s minimum")
        return 0
    stage_started = time.perf_counter()
    fingerprint = _analysis_fingerprint(path, source_stat, audio_index)
    cached_analysis = _read_analysis_cache(analysis_cache_path, fingerprint)
    stage_timings["cache_check_seconds"] = round(time.perf_counter() - stage_started, 3)
    if cached_analysis:
        motion = cached_analysis["motion"]
        energy = cached_analysis["audio_energy"]
        cuts = cached_analysis["scene_cuts"]
        scene_status = cached_analysis["scene_detection_status"]
        analysis_cache_status = "reused"
        stage_timings["motion_frames_decoded"] = cached_analysis.get("motion_frames_decoded")
        visual_analysis = {"device": "cache", "cached_origin": cached_analysis.get("visual_analysis", {}).get("device", "unknown")}
        progress("Visual analysis · cached signals reused; no decoding performed")
    else:
        progress("Audio energy · CPU FFmpeg/NumPy · selected audio track" if audio_index is not None else "Audio energy · no audio track; skipped")
        stage_started = time.perf_counter()
        try:
            energy = _audio_energy(path, info.duration, cancel, audio_index) if audio_index is not None else [0.0] * max(1, math.ceil(info.duration))
            audio_analysis_valid = True
        except InterruptedError:
            raise
        except Exception as exc:
            progress(f"Audio analysis skipped for {path.name}: {exc}")
            energy = [0.0] * max(1, math.ceil(info.duration))
            audio_analysis_valid = False
        stage_timings["audio_analysis_seconds"] = round(time.perf_counter() - stage_started, 3)
        stage_started = time.perf_counter()
        motion, cuts, scene_status, motion_stats = _visual_analysis(path, info, cancel, progress)
        visual_analysis = motion_stats
        stage_timings["visual_analysis_seconds"] = round(time.perf_counter() - stage_started, 3)
        stage_timings["motion_analysis_seconds"] = motion_stats.get("motion_seconds")
        stage_timings["scene_analysis_seconds"] = motion_stats.get("scene_seconds")
        stage_timings["motion_frames_decoded"] = motion_stats.get("frames_decoded")
        if cancel.is_set():
            raise InterruptedError("Processing cancelled")
        analysis_cache_status = "created"
        if audio_analysis_valid and "failed" not in scene_status and "unavailable" not in scene_status:
            _write_analysis_cache(analysis_cache_path, {"schema": 2, "fingerprint": fingerprint, "motion": motion,
                                                        "motion_frames_decoded": motion_stats.get("frames_decoded"),
                                                        "audio_energy": energy, "scene_cuts": cuts,
                                                        "scene_detection_status": scene_status, "visual_analysis": visual_analysis})
        else:
            analysis_cache_status = "not cached because an analysis stage reported a failure"
    progress(f"Analysis signals · {analysis_cache_status}")
    progress(f"Scene detection: {scene_status}")
    progress(f"Transcribing {path.name}" if info.has_audio else f"No audio track in {path.name}")
    stage_started = time.perf_counter()
    try:
        transcription_cache_mtime = cache.stat().st_mtime_ns
    except OSError:
        transcription_cache_mtime = None
    if caption_source == "Release subtitles":
        transcript = release_subtitle_transcription(structure, folder)
    elif caption_source == "None":
        transcript = TranscriptionResult(None, [], "disabled", "not_run", "not_run", "Caption mode is None", "DISABLED")
    else:
        transcript = transcribe(path, info.has_audio, model_size, cache, cancel, progress, model_manager, info.duration,
                                allow_inference=transcription_enabled and caption_source.lower().startswith("whisper"),
                                audio_index=audio_index, task=transcription_task)
    if caption_source.startswith("Embedded"):
        subtitle_tracks = [item for item in (info.streams or []) if item["type"] == "subtitle"]
        selected_sub = subtitle_index if subtitle_index is not None else next((s["index"] for s in subtitle_tracks if s["default"]), None)
        if selected_sub not in {item["index"] for item in subtitle_tracks}:
            raise ValueError(f"Selected subtitle stream {selected_sub} is not a subtitle stream in {path.name}")
        embedded_words = _embedded_subtitles(path, selected_sub, cancel)
        selected_info = next(item for item in subtitle_tracks if item["index"] == selected_sub)
        transcript = TranscriptionResult(selected_info.get("language"), embedded_words,
                                         "transcribed" if embedded_words else "no_speech", "embedded_subtitle", "n/a",
                                         "Embedded subtitle cue timings distributed across cue words",
                                         "SUCCESS" if embedded_words else "NO_SPEECH", "embedded subtitles",
                                         audio_seconds=info.duration)
    stage_timings["transcription_seconds"] = round(time.perf_counter() - stage_started, 3)
    if transcript.outcome == "CANCELLED":
        raise InterruptedError(transcript.message or "Processing cancelled")
    if strict_captions and caption_source.lower().startswith("whisper") and transcript.status in {"failed", "unavailable"}:
        raise RuntimeError(f"Whisper could not transcribe the selected audio: {transcript.message}")
    words = transcript.words
    plot_dialogue = choose_dialogue(structure, words)
    dialogue_summary = {**{k: v for k, v in plot_dialogue.items() if k != "cues"},
                        "tracks": [{k: v for k, v in t.items() if k != "cues"} for t in plot_dialogue["tracks"]]}
    unit_summary = {"status": "unavailable", "reason": "Structure/source hash unavailable"}
    if structure.get("source_hash"):
        units = build_units(info.duration, cuts, plot_dialogue, structure["active"], structure["source_hash"], audio_index)
        unit_path = save_units(cache_folder, units)
        _write_manifest(folder / "episode-units.json", units)
        unit_summary = {"status": "created", "cache_artifact": str(unit_path),
                        "scenes": len(units["scenes"]), "shots": len(units["shots"]), "utterances": len(units["utterances"])}
        progress(f"Dialogue source · {plot_dialogue['source']} · {unit_summary['scenes']} structural scenes (not semantic summaries)")
    if transcript.status == "failed":
        progress(f"Transcription failed ({transcript.device}/{transcript.precision}): {transcript.message}")
    elif transcript.status == "unavailable":
        progress(f"Transcription unavailable: {transcript.message}")
    elif transcript.message == "transcription cache hit":
        progress(f"Transcription cache reused · no inference performed (saved {transcript.device}/{transcript.precision})")
    else:
        progress(f"Transcription {transcript.status} · {transcript.device}/{transcript.precision} · {len(words)} words")
    stage_started = time.perf_counter()
    progress("Candidate ranking · CPU · cached visual/audio/dialogue signals")
    selection = select_clips(info.duration, motion, energy, cuts, words, requested_count, min_length, max_length,
                             context_margin=context_margin, cancel=cancel,
                             include_ranges=include_ranges, exclude_ranges=exclude_ranges,
                             zones=structure["active"], zone_filter_enabled=structure_filter_enabled)
    stage_timings["candidate_selection_seconds"] = round(time.perf_counter() - stage_started, 3)
    editorial_summary = {"status": "unavailable", "provider": None, "prompt_version": "editorial-v1",
                         "quality_floor": QUALITY_FLOOR, "assessed": 0,
                         "reason": "Local narrative endpoint not configured"}
    try:
        endpoint = local_endpoint() if editorial_enabled else None
    except ValueError as exc:
        endpoint = None
        editorial_summary["reason"] = str(exc)
    if endpoint and words:
        provider_model = os.getenv("CLIPPER_LOCAL_LLM_MODEL", "").strip()
        if not provider_model:
            editorial_summary["status"] = "unavailable"
            editorial_summary["reason"] = "CLIPPER_LOCAL_LLM_MODEL is not configured"
        else:
            editorial_summary.update(status="local_model", provider="OpenAI-compatible loopback",
                                     model=provider_model, endpoint=endpoint)
            ranked = sorted(selection["candidates"], key=lambda item: item.get("score", 0), reverse=True)[:12]
            cache_path = cache_folder / "editorial_cache.json"
            try:
                editorial_cache = json.loads(cache_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                editorial_cache = {"version": "editorial-v1", "entries": {}}
            if editorial_cache.get("version") != "editorial-v1" or not isinstance(editorial_cache.get("entries"), dict):
                editorial_cache = {"version": "editorial-v1", "entries": {}}
            editorial_cache_hits = 0
            editorial_cache_misses = 0
            for candidate in ranked:
                if cancel.is_set():
                    raise InterruptedError("Processing cancelled")
                transcript_key = " ".join(word.text for word in words if word.end > candidate["start"] and word.start < candidate["end"])
                key = hashlib.sha256(json.dumps([fingerprint, endpoint, provider_model, candidate["start"], candidate["end"],
                                                  hashlib.sha256(transcript_key.encode()).hexdigest(),
                                                  editorial_summary["prompt_version"]]).encode()).hexdigest()
                try:
                    assessment = editorial_cache["entries"].get(key)
                    if assessment is None:
                        editorial_cache_misses += 1
                        progress(f"Local editorial assessment · {candidate['start']:.1f}–{candidate['end']:.1f}s")
                        assessment = assess_candidate(endpoint, provider_model, words, candidate["start"],
                                                      candidate["end"], transcript.language)
                        editorial_cache["entries"][key] = assessment
                        _write_manifest(cache_path, editorial_cache)
                    else:
                        editorial_cache_hits += 1
                    apply_assessment(candidate, assessment)
                    candidate["editorial_category"] = assessment["category"]
                    candidate["score"] = round(.4 * candidate["score"] + .6 * assessment["editorial_score"], 4)
                    editorial_summary["assessed"] += 1
                except Exception as exc:
                    editorial_summary.update(status="partial_fallback", reason=f"{type(exc).__name__}: {exc}")
                    progress(f"Narrative AI unavailable for candidate; retaining activity score: {exc}")
            if editorial_summary["assessed"]:
                eligible = [item for item in selection["candidates"] if not item.get("editorial_assessed") or item.get("editorial_selected")]
                unique, rejected_editorial = deduplicate_candidates(eligible, cancel=cancel)
                selected, rejected_diversity = select_diverse_candidates(unique, clip_count, info.duration, cancel=cancel)
                for item in selection["candidates"]:
                    item["selected"] = item in selected
                selection["selected"] = selected
                selection["selected_count"] = len(selected)
                selection["rejections"].extend({"start": item.get("start"), "end": item.get("end"),
                                                "reason": "editorial quality floor"} for item in selection["candidates"]
                                               if item.get("editorial_assessed") and not item.get("editorial_selected"))
                selection["rejections"].extend(rejected_editorial)
                selection["rejections"].extend(rejected_diversity)
                selection["rejected_count"] = len(selection["rejections"])
            editorial_summary["cache_hits"] = editorial_cache_hits
            editorial_summary["cache_misses"] = editorial_cache_misses
    semantic_summary = {"enabled": semantic_enabled,
                        "status": "deferred" if analysis_only and semantic_enabled else "disabled",
                        "model": None, "analyzed": 0}
    if semantic_enabled:
        vision = vision_manager or VisionModelManager()
        semantic_cache_path = cache_folder / "semantic_cache.json"
        semantic_cache = read_semantic_cache(semantic_cache_path)
        ranked = [candidate for candidate in selection["candidates"] if candidate.get("boundary_valid", True) and candidate.get("score", 0) >= 0.075]
        ranked = sorted(ranked, key=lambda item: item["score"], reverse=True)[:min(12, max(8, clip_count * 2))]
        semantic_summary.update(status="heuristic_fallback", model="HuggingFaceTB/SmolVLM2-500M-Video-Instruct",
                                category_diversity_weight=SEMANTIC_CATEGORY_DIVERSITY_WEIGHT,
                                model_lifecycle=("Whisper released before vision; vision reused through the current microbatch"
                                                 if not release_vision_on_exit else
                                                 "Whisper released before vision; vision released after this source"))
        missing_ranked = []
        for candidate in ranked:
            transcript_text = " ".join(word.text for word in words if candidate["start"] <= word.start < candidate["end"])
            transcript_for_model = transcript_text if transcript.language == "en" else ""
            key = semantic_cache_key(path, candidate, transcript_for_model, transcript.language)
            if semantic_cache["entries"].get(key) is None:
                missing_ranked.append((candidate, transcript_for_model, key))
        semantic_summary.update(cache_hits=len(ranked) - len(missing_ranked), cache_misses=len(missing_ranked))
        semantic_started = time.perf_counter()
        try:
            if analysis_only and not semantic_only:
                pass
            else:
                if missing_ranked:
                    # Never keep the Whisper model resident while loading a vision model on the same GPU.
                    (model_manager or _default_model_manager(model_size)).release_whisper()
                    vision_state = vision.status()
                    if vision.model is None or not isinstance(vision_state, dict):
                        vision_started = time.perf_counter()
                        semantic_summary["device"] = vision.initialize().get("device")
                        semantic_summary["vision_initialization_seconds"] = round(time.perf_counter() - vision_started, 3)
                    else:
                        semantic_summary["device"] = vision_state.get("device")
                        semantic_summary["vision_reused"] = True
                else:
                    semantic_summary["device"] = "cache"
                for index, candidate in enumerate(ranked, 1):
                    if cancel.is_set():
                        raise InterruptedError("Processing cancelled")
                    transcript_text = " ".join(word.text for word in words if candidate["start"] <= word.start < candidate["end"])
                    transcript_for_model = transcript_text if transcript.language == "en" else ""
                    key = semantic_cache_key(path, candidate, transcript_for_model, transcript.language)
                    result = semantic_cache["entries"].get(key)
                    if result is None:
                        progress(f"Semantic analysis · candidate {index}/{len(ranked)}")
                        interval_peaks = []
                        for signal in (motion, energy):
                            lo = max(0, int(candidate["start"]))
                            hi = min(len(signal), math.ceil(candidate["end"]))
                            if hi > lo:
                                interval_peaks.extend(sorted(range(lo, hi), key=lambda i: signal[i], reverse=True)[:2])
                        event_times = [float(value) for value in cuts if candidate["start"] <= value < candidate["end"]]
                        event_times.extend(float(value) + .5 for value in interval_peaks)
                        frames, temp_dir = extract_candidate_frames(path, candidate["start"], candidate["end"],
                                                                    cancel, event_times, 12)
                        try:
                            candidate["sampled_frame_timestamps"] = [frame["timestamp"] for frame in frames]
                            semantic_summary["frames_sampled"] = semantic_summary.get("frames_sampled", 0) + len(frames)
                            if len(frames) < 2:
                                raise ValueError("Fewer than two valid distinct frames were extracted")
                            inference_started = time.perf_counter()
                            result = vision.analyze(frames, transcript_for_model, transcript.language)
                            semantic_summary["inference_seconds"] = round(semantic_summary.get("inference_seconds", 0) + time.perf_counter() - inference_started, 3)
                        finally:
                            import shutil
                            shutil.rmtree(temp_dir, ignore_errors=True)
                        semantic_cache["entries"][key] = result
                        write_semantic_cache(semantic_cache_path, semantic_cache)
                    candidate["heuristic_score"] = candidate["score"]
                    candidate["semantic_score"] = result["score"]
                    candidate["semantic_category"] = result["category"]
                    candidate["semantic_reason"] = result["reason"]
                    candidate["semantic_evidence"] = result["evidence"]
                    candidate["score"] = round(0.65 * candidate["heuristic_score"] + 0.35 * result["score"], 4)
                    semantic_summary["analyzed"] += 1
                    progress(f"Semantic result · {result['category']} · model {result['score']:.2f} · combined {candidate['score']:.2f}")
                if semantic_summary["analyzed"]:
                    unique, _ = deduplicate_candidates(selection["candidates"])
                    semantic_selected, _ = select_diverse_candidates(
                        unique, clip_count, info.duration, category_weight=SEMANTIC_CATEGORY_DIVERSITY_WEIGHT)
                    for candidate in selection["candidates"]:
                        candidate["selected"] = candidate in semantic_selected
                    selection["selected"] = semantic_selected
                    selection["selected_count"] = len(semantic_selected)
                    selection["category_diversity_weight"] = SEMANTIC_CATEGORY_DIVERSITY_WEIGHT
                    semantic_summary["status"] = "completed"
        except InterruptedError:
            raise
        except Exception as exc:
            for candidate in selection["candidates"]:
                if "heuristic_score" in candidate:
                    candidate["score"] = candidate.pop("heuristic_score")
                    for field in ("semantic_score", "semantic_category", "semantic_reason", "semantic_evidence"):
                        candidate.pop(field, None)
            semantic_summary.update(status="heuristic_fallback", reason=f"{type(exc).__name__}: {exc}")
            progress(f"Semantic analysis unavailable; using heuristic ranking: {exc}")
        finally:
            if release_vision_on_exit:
                vision.release()
        stage_timings["semantic_analysis_seconds"] = round(time.perf_counter() - semantic_started, 3)
    clips = saved_plan if saved_plan is not None else selection["selected"]
    for candidate_id, candidate in enumerate(selection["candidates"], 1):
        candidate["candidate_id"] = f"candidate_{candidate_id:03}"
    storyboard_summary = {"status": "unavailable", "path": None, "candidate_count": 0}
    try:
        storyboard_path = write_candidate_storyboard(path, folder / "candidate_storyboard", selection, words, cuts)
        if storyboard_path:
            storyboard_summary = {"status": "created", "path": str(storyboard_path.relative_to(folder)),
                                  "candidate_count": min(8, len(selection["candidates"]))}
    except InterruptedError:
        raise
    except Exception as exc:
        storyboard_summary["reason"] = f"{type(exc).__name__}: {exc}"
        progress(f"Candidate storyboard unavailable: {exc}")
    durations = ", ".join(f"{clip['duration']:.0f}s" for clip in clips) or "none"
    progress(f"Candidates · {selection['candidate_count']} generated, {len(clips)} selected · {durations}")
    candidate_report = {"candidate_count": selection["candidate_count"], "rejected_count": selection["rejected_count"],
                        "selected_count": len(clips), "short_source_policy": selection["short_source_policy"],
                        "category_diversity_weight": selection.get("category_diversity_weight", 0),
                        "activity_regions": selection["activity_regions"], "speech_regions": selection["speech_regions"],
                        "candidates": selection["candidates"], "rejections": selection["rejections"]}
    candidate_report["minimum_score"] = selection.get("score_floor", .075)
    if saved_plan is not None:
        candidate_report = existing_manifest["candidate_selection"]
    elif info.duration >= 3600 and not editorial_enabled and len(selection["candidates"]) > 500:
        # Keep the full audit once, instead of rewriting it after each rendered clip.
        audit_file = "candidate-analysis.json"
        _write_manifest(folder / audit_file, candidate_report)
        candidate_report = {**candidate_report, "candidates": clips, "rejections": [],
                            "activity_regions": [], "speech_regions": [], "full_analysis_file": audit_file}
    existing_by_interval = ({(round(item.get("start", -1), 3), round(item.get("end", -1), 3)): item
                             for item in existing_manifest.get("clips", []) if isinstance(item, dict)}
                            if source_valid and existing_manifest.get("settings") == settings else {})
    report_clips = []
    retained = set()
    if saved_plan is not None:
        expected = {f"clip_{index:03}.mp4" for index in range(1, len(saved_plan) + 1)}
        for previous in existing_clips:
            filename = previous.get("filename")
            previous_mp4 = _manifest_clip_path(folder, filename)
            if filename not in expected or filename in retained or previous_mp4 is None:
                raise ValueError("The saved clip manifest does not match its render plan.")
            validate_output(previous_mp4, previous["end"] - previous["start"], audio_index is not None,
                            previous_mp4.with_suffix(".srt"), cancel=cancel,
                            captions_required=bool((previous.get("render") or {}).get("subtitle_cues", True)))
            retained.add(filename)
            report_clips.append(previous)
    render_failures = []
    review_artifacts = {"clip_review": "clip_review.md", "contact_sheet": None}
    processing_phase = "semantic" if semantic_only else "analysis" if analysis_only else "render"
    def persist(queue_stage: str):
        if preserve_render_plan:
            report_clips.sort(key=lambda item: item["filename"])
        stage_timings["episode_total_seconds"] = round(time.perf_counter() - total_started, 3)
        stage_history = existing_manifest.get("stage_timings_by_pass", {})
        if not isinstance(stage_history, dict):
            stage_history = {}
        stage_history[processing_phase] = dict(stage_timings)
        manifest = {"source": path.name, "source_path": str(path), "source_size": source_stat.st_size,
                    "source_mtime_ns": source_stat.st_mtime_ns, "settings": settings, "source_duration": info.duration,
                    "metadata": asdict(info), "language": transcript.language, "output_resolution": "1080x1920",
                    "selected_audio_stream_index": audio_index, "caption_source": caption_source,
                    "transcription_task": transcription_task,
                    "clips": report_clips, "render_failures": render_failures,
                    "candidate_selection": candidate_report, "editorial_analysis": editorial_summary,
                    "structure": {k: v for k, v in structure.items() if k != "tracks"},
                    "dialogue_source": dialogue_summary, "episode_units": unit_summary,
                    "semantic_analysis": semantic_summary, "candidate_storyboard": dict(storyboard_summary),
                    "review_artifacts": dict(review_artifacts),
                    "queue_stage": queue_stage, "stage_timings": dict(stage_timings),
                    "stage_timings_by_pass": stage_history,
                    "analysis_cache_status": analysis_cache_status,
                    "transcription_cache_status": "reused" if transcript.message == "transcription cache hit" else
                        "created" if cache.is_file() and cache.stat().st_mtime_ns != transcription_cache_mtime else "not used",
                    "visual_analysis": dict(visual_analysis),
                    "transcription_executed": transcript.device in {"cuda", "cpu"} and transcript.message != "transcription cache hit",
                    "scene_cuts": cuts,
                    "scene_detection_status": scene_status, "transcription_words": len(words),
                    "transcription_available": bool(words), "transcription_status": transcript.status,
                    "transcription_outcome": transcript.outcome, "transcription_model": transcript.model,
                    "transcription_device": transcript.device, "transcription_precision": transcript.precision,
                    "transcription_message": transcript.message,
                    "transcription_initialization_seconds": transcript.initialization_seconds,
                    "transcription_seconds": transcript.transcription_seconds,
                    "transcription_audio_seconds": transcript.audio_seconds, "transcription_rtf": transcript.real_time_factor,
                    "transcription_vram_before": transcript.vram_before, "transcription_vram_after": transcript.vram_after,
                    "transcription_peak_vram": transcript.peak_vram}
        if preserve_render_plan:
            manifest["render_plan"] = clips
        _write_manifest(manifest_path, manifest)
        review = [f"# Clip review · {path.name}", "", f"Source duration: {info.duration:.3f}s",
                  f"Narrative analysis: {editorial_summary['status']}", ""]
        if (folder / "clip_contact_sheet.png").is_file():
            review.append("Contact sheet: [clip_contact_sheet.png](clip_contact_sheet.png)")
            review.append("")
        for index, item in enumerate(report_clips, 1):
            editorial = item.get("editorial", {})
            review.extend([f"## Clip {index:03} · {item.get('category', 'unclassified')}", "",
                           f"- Source time: {item.get('start', 0):.3f}–{item.get('end', 0):.3f}s",
                           f"- Duration: {item.get('duration', 0):.3f}s",
                           f"- Status: {item.get('validation', item.get('status', 'pending'))}",
                           f"- Editorial score: {editorial.get('editorial_score', 'not assessed')}",
                           f"- Reason: {item.get('reason', 'activity-only evidence; story meaning was not assessed')}",
                           f"- File: {item.get('filename', 'not rendered')}", ""])
        (folder / "clip_review.md").write_text("\n".join(review), encoding="utf-8")
    if analysis_only:
        persist("READY_TO_RENDER" if semantic_only and semantic_summary.get("status") in {"completed", "heuristic_fallback"} else "ANALYZED")
        return 0

    render_started = time.perf_counter()
    if preserve_render_plan:
        persist("RENDERING")
    for index, clip in enumerate(clips, 1):
        if cancel.is_set():
            raise InterruptedError("Processing cancelled")
        if should_continue and not should_continue():
            break
        filename = f"clip_{index:03}.mp4"
        if filename in retained:
            progress(f"Kept validated output {filename}, including any saved edits")
            continue
        if preserve_render_plan and any(os.path.lexists((folder / filename).with_suffix(ext)) for ext in (".mp4", ".srt")):
            error = "This output slot already contains a file outside the saved manifest. Existing files were retained."
            render_failures.append({"filename": filename, "start": clip["start"], "end": clip["end"], "error": error})
            progress(f"{filename} skipped · {error}")
            persist("RENDERING")
            continue
        previous = existing_by_interval.get((round(clip["start"], 3), round(clip["end"], 3)))
        if previous:
            previous_mp4 = _manifest_clip_path(folder, previous.get("filename"))
            if previous_mp4 is None:
                previous_mp4 = folder / filename
                previous = None
        if previous:
            previous_filename = previous_mp4.name
            previous_srt = previous_mp4.with_suffix(".srt")
            try:
                checked = validate_output(previous_mp4, clip["end"] - clip["start"], audio_index is not None,
                                          previous_srt, cancel=cancel,
                                          captions_required=bool((previous.get("render") or {}).get("subtitle_cues", True)))
            except InterruptedError:
                raise
            except (RuntimeError, ValueError, OSError):
                pass
            else:
                report_clips.append({**previous, **clip, "filename": previous_filename,
                                     "duration": round(clip["end"] - clip["start"], 3),
                                     "category": clip.get("editorial_category", clip.get("semantic_category", "activity-only")),
                                     "status": "completed", "validation": "VALIDATED",
                                     "render": previous.get("render", checked)})
                progress(f"Reusing validated output {previous_filename} for {path.name}")
                persist("RENDERING")
                continue
        if should_continue and not should_continue():
            break
        progress(f"Rendering clip {index}/{len(clips)} from {path.name}")
        clip_started = time.perf_counter()
        try:
            if source_profile in FULL_FRAME:
                reframe_plan = build_reframe_plan(path, clip["start"], clip["end"], cuts, cancel, preserve_source=True)
            else:
                reframe_plan = build_reframe_plan(path, clip["start"], clip["end"], cuts, cancel)
        except InterruptedError:
            raise
        except Exception as exc:
            progress(f"Smart framing fallback · {type(exc).__name__}: {exc}")
            from reframing import shot_intervals
            reframe_plan = {"version": PLAN_VERSION, "status": "fallback", "source_width": info.width,
                            "source_height": info.height,
                            "shots": [{"shot_id": shot_id, "start": shot_start, "end": shot_end,
                                       "composition": "full_frame_contain", "crop": None, "focus_path": [],
                                       "obstructions": [], "evidence": str(exc)}
                                      for shot_id, (shot_start, shot_end) in enumerate(
                                          shot_intervals(clip["start"], clip["end"], cuts))]}
        debug_image = None
        try:
            debug_image = write_reframe_debug(path, reframe_plan, folder / "reframe_debug" / f"clip_{index:03}.png")
        except (OSError, RuntimeError, ValueError) as exc:
            progress(f"Framing preview unavailable · {exc}")
        reframe_plan["debug_image"] = str(debug_image.relative_to(folder)) if debug_image else None
        caption_plan = shot_placements(reframe_plan.get("shots", []), os.getenv("CLIPPER_CAPTION_PLACEMENT", "auto"))
        for shot, placement in zip(reframe_plan.get("shots", []), caption_plan):
            shot["caption_placement"] = placement
        try:
            render_info = render(path, folder / filename, info, clip, words, audio_index is not None, cancel, encoder,
                                 reframe_plan, caption_plan, audio_index, None if caption_source != "None" else False,
                                 caption_cues=clipped_cues(plot_dialogue["cues"], clip["start"], clip["end"])
                                 if caption_source == "Release subtitles" else None)
        except (RuntimeError, ValueError) as exc:
            if not continue_on_render_failure:
                raise
            render_failures.append({"filename": filename, "start": clip["start"], "end": clip["end"], "error": str(exc)})
            progress(f"{filename} skipped · {exc}")
            persist("RENDERING")
            continue
        stage_timings[f"clip_{index:03}_render_call_seconds"] = round(time.perf_counter() - clip_started, 3)
        stage_timings[f"clip_{index:03}_encoding_seconds"] = render_info.get("encode_seconds", 0)
        stage_timings[f"clip_{index:03}_validation_seconds"] = render_info.get("validation_seconds", 0)
        progress(f"Validated clip_{index:03}.mp4 · {render_info['encoder']} · {render_info['encoder_note']}")
        report_clip = {"filename": filename, **clip, "duration": round(clip["end"] - clip["start"], 3),
                       "category": clip.get("editorial_category", clip.get("semantic_category", "activity-only")), "status": "completed",
                       "validation": "VALIDATED", "reframing": reframe_plan,
                       "caption_placements": caption_plan, "caption_style": settings["caption_style"],
                       "caption_placement": settings["caption_placement"], "render": render_info}
        report_clips.append(report_clip)
        persist("RENDERING")
        if clip_validated:
            clip_validated(report_clip, folder / filename, (folder / filename).with_suffix(".srt"), render_info)
    stage_timings["rendering_seconds"] = round(time.perf_counter() - render_started, 3)
    complete = len(report_clips) + len(render_failures) == len(clips)
    if complete and report_clips:
        from replay_detection import mark_possible_replays
        try:
            replays = mark_possible_replays(path, report_clips, cancel)
            if replays:
                progress(f"Review · {replays} possible replay(s) · retained all validated clips")
        except InterruptedError:
            pass  # Cancelling the optional review does not cancel finished exports.
        except Exception as exc:
            progress(f"Replay review unavailable · {exc}")
        try:
            contact_sheet = _write_contact_sheet(folder, report_clips)
        except (OSError, RuntimeError, ValueError) as exc:
            contact_sheet = None
            progress(f"Review contact sheet unavailable · {exc}")
        if contact_sheet:
            review_artifacts["contact_sheet"] = contact_sheet.name
            progress(f"Review contact sheet · {contact_sheet.name}")
    persist("COMPLETED_WITH_ERRORS" if complete and render_failures else "COMPLETED" if complete else "READY_TO_RENDER")
    return len(report_clips)
