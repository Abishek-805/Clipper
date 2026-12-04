from pathlib import Path
import subprocess
import threading

import numpy as np

from diagnostics import ffmpeg_path
from replay_detection import mark_possible_replays


def test_replay_warning_compares_motion_in_order_and_ignores_static_shots(tmp_path: Path):
    forward = list(range(6, 101, 6))
    offsets = forward + forward + forward[::-1] + [6] * 32
    frames = bytearray()
    for x in offsets:
        frame = np.full((72, 128, 3), 24, dtype=np.uint8)
        frame[20:50, x:x + 18] = 236
        frames.extend(frame.tobytes())
    source = tmp_path / "replay-fixture.mkv"
    subprocess.run([ffmpeg_path(), "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
                    "-s", "128x72", "-r", "8", "-i", "-", "-c:v", "libx264", "-pix_fmt",
                    "yuv420p", str(source)], input=bytes(frames), check=True)
    clips = [{"start": index * 2, "end": index * 2 + 2, "filename": f"clip_{index + 1}.mp4"}
             for index in range(5)]
    count = mark_possible_replays(source, clips, threading.Event())
    assert count == 1
    assert clips[1]["possible_replay"] == {"filename": "clip_1.mp4", "start": 0, "end": 2, "samples": 7}
    assert all("possible_replay" not in clips[index] for index in (0, 2, 3, 4))
