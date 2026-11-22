from pathlib import Path
import threading
from unittest.mock import patch

import clipper


def test_whisper_windows_bound_memory_and_remove_temporary_pcm():
    paths = []
    def decode(command, cancel):
        path = Path(command[-1])
        paths.append(path)
        with path.open("wb") as pcm:
            pcm.truncate(605 * 16000 * 4)

    with patch.object(clipper, "_run", side_effect=decode):
        windows = [(len(samples) / 16000, offset, start, end)
                   for samples, offset, start, end in
                   clipper._whisper_windows(["ffmpeg", "-"], 605, threading.Event())]
    assert windows == [(302, 0, 0, 300), (304, 298, 300, 600), (7, 598, 600, 605)]
    assert not paths[0].exists()
