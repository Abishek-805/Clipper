import sys
import threading

import pytest

import clipper


def test_whisper_windows_bound_memory_and_preserve_offsets():
    command = [clipper.ffmpeg_path(), "-v", "error", "-f", "lavfi", "-i",
               "sine=sample_rate=16000:duration=605", "-f", "f32le", "-"]
    windows = []
    overlap = None
    for samples, offset, start, end in clipper._whisper_windows(command, 605, threading.Event()):
        if overlap is not None:
            assert (overlap == samples[:64000]).all()
        overlap = samples[-64000:].copy()
        windows.append((len(samples) / 16000, offset, start, end))
    assert windows == [(302, 0, 0, 300), (304, 298, 300, 600), (7, 598, 600, 605)]


def test_whisper_stream_reports_decode_failure():
    command = [sys.executable, "-c", "import sys;sys.stderr.write('decode error');sys.exit(2)"]
    with pytest.raises(RuntimeError, match="decode error"):
        list(clipper._whisper_windows(command, 600, threading.Event()))


def test_cancellation_between_windows_stops_decoder():
    command = [clipper.ffmpeg_path(), "-v", "error", "-f", "lavfi", "-i",
               "anullsrc=r=16000:cl=mono", "-f", "f32le", "-"]
    cancel = threading.Event()
    windows = clipper._whisper_windows(command, 18000, cancel)
    assert next(windows)[3] == 300
    cancel.set()
    with pytest.raises(InterruptedError):
        next(windows)
