import threading

import numpy as np

import clipper


def test_both_audio_decoders_keep_late_track_on_the_source_timeline(tmp_path):
    source = tmp_path / "delayed-audio.mkv"
    cancel = threading.Event()
    clipper._run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:d=4",
                  "-itsoffset", "2", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                  "-c:v", "libx264", "-c:a", "flac", str(source)], cancel)

    energy = clipper._audio_energy(source, 4, cancel, 1)
    assert max(energy[0:2]) < .001
    assert energy[2] > .05
    assert energy[3] < .001

    pcm = clipper._run(clipper._audio_decode_command(source, 1, 16000, "f32le"), cancel, text=False)
    samples = np.frombuffer(pcm.stdout, dtype="<f4")
    onset = np.flatnonzero(np.abs(samples) > .02)[0] / 16000
    assert abs(onset - 2) < .02
