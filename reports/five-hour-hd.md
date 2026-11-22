# Five-hour HD automatic clipping benchmark

The internal Windows candidate processed a synthetic 18,000-second local Matroska broadcast on the RTX 3050 A Laptop GPU. FFprobe identified 1280×720 H.264 Constrained Baseline at 24 FPS and one 8 kHz mono FLAC stream. FFmpeg generated both picture and sound. The benchmark concatenated 450 forty-second units. Eight of those units showed a moving test pattern with a tone. The others showed a still background with silence. The file occupied 73,962,071 bytes.

The harness called the same `browser_preview._execute_job` worker used by the Generate button with the broadcast profile, automatic clip count, audio stream 1 and captions disabled. The cold run used an empty, isolated analysis cache. The warm run used the same source, options and cache with a new job directory. The outputs belong to an ignored test directory.

The eight ground-truth source intervals began at seconds 120, 2600, 5120, 7600, 10040, 12600, 15200 and 17880. Each was 40 seconds long. They intentionally repeated the same test pattern. Matching a planted interval measures temporal localization. Distinguishing repeated story events and assessing whether the clips are compelling need different footage and independent human judgment.

| Measurement | Cold | Warm |
| --- | ---: | ---: |
| End-to-end wall time | 245.54 s | 44.91 s |
| Visual analysis | 187.20 s, NVDEC and CUDA resize, 144,000 samples | Signals reused |
| Rendering | 53.33 s | 42.03 s |
| Drafts with FFprobe verification | 8 | 8 |
| Planted intervals recovered with exact endpoints | 8 of 8 | 8 of 8 |

The final event ran from 4:58:00 to 4:58:40. All sixteen MP4s were 40 seconds long, 1080×1920, H.264, yuv420p, 30 FPS with AAC. All had equal audio and video stream start times. The renderer recorded NVENC. Each SRT was empty as requested by the caption mode. The cold audio analysis took 1.785 seconds and candidate selection took 0.038 seconds. The fixture has highly compressible footage, little movement and no dialogue. Dense action, translation, many more exports and more complex codecs can produce substantially different times.

The run used the automatic selector at commit `c2c23498529b`. Local fixture generator, harness, raw metrics, logs and outputs are under `.runtime/five-hour-hd-20261122-085254/` (`bench.py`, `fixture.json`, `run.log`, `check.py`, `verified.json`, `output/jobs/`).
