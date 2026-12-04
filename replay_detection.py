"""Look for repeated motion in completed clips using ordered source frames."""
from __future__ import annotations

from pathlib import Path


_SAMPLES = 7


def _sample(capture, start: float, end: float, cancel, cv2):
    frames = []
    for index in range(_SAMPLES):
        if cancel.is_set():
            raise InterruptedError("Replay review cancelled")
        timestamp = start + (end - start) * (index + 1) / (_SAMPLES + 1)
        if not capture.set(cv2.CAP_PROP_POS_MSEC, timestamp * 1000):
            return []
        ok, frame = capture.read()
        if not ok:
            return []
        frames.append(cv2.resize(frame, (32, 18), interpolation=cv2.INTER_AREA))
    return frames


def _matches(left, right, cv2) -> bool:
    differences = [cv2.absdiff(a, b).mean() for a, b in zip(left, right)]
    return max(differences) <= 4 and sum(differences) / _SAMPLES <= 2.5


def mark_possible_replays(source: Path, clips: list[dict], cancel) -> int:
    """Annotate near-identical motion. Static views and overlapping intervals are ineligible."""
    if len(clips) < 2:
        return 0
    import cv2

    count, known = 0, []
    capture = cv2.VideoCapture(str(source))
    try:
        if not capture.isOpened():
            return 0
        for clip in sorted(clips, key=lambda item: item["start"]):
            clip.pop("possible_replay", None)
            start, end = clip["start"], clip["end"]
            frames = _sample(capture, start, end, cancel, cv2)
            if not frames or sum(cv2.absdiff(a, b).mean() >= 2 for a, b in zip(frames, frames[1:])) < 3:
                continue
            for earlier, comparison in known:
                if earlier["end"] > start or abs((earlier["end"] - earlier["start"]) - (end - start)) > 1:
                    continue
                if _matches(comparison, frames, cv2):
                    clip["possible_replay"] = {key: earlier[key] for key in ("filename", "start", "end")}
                    clip["possible_replay"]["samples"] = _SAMPLES
                    count += 1
                    break
            else:
                known.append((clip, frames))
    finally:
        capture.release()
    return count
