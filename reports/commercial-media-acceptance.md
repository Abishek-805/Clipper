# Commercial media acceptance · Windows RTX 3050 A · 2026-11-21

Four original ten-second recordings exercised manual creation and local delivery through the same Python operations used by the daily browser. FFmpeg generated the pictures and tones. Windows SAPI read an original interview script. The test used isolated jobs, caches, and application state. All four first deliveries validated at 1080×1920, 30 fps, H.264, 9.5 seconds, using NVENC. Recorded SHA-256 hashes verified that the inputs stayed intact.

| Source profile | Fixture and observed result |
| --- | --- |
| General / interview | The selected AAC track ended before the picture. Fresh Whisper small inference ran on CUDA. The five SRT cues reproduced all 19 reference words in order after case and punctuation normalization. |
| Sports / gameplay | A 60 fps moving test pattern with a tone produced a portrait clip with the expected AAC stream. The test covered motion handling and export format. |
| Animation | Alternating colored shapes with no audio stream produced a playable video-only MP4 and an empty SRT with captions disabled. |
| Broadcast | The first audio stream carried a continuous 330 Hz tone. The selected second stream carried an 880 Hz pulse corresponding to a white flash. The exported pulse measured 880 Hz. Audio onset was 1.98 s and flash onset was 2.00 s using 10 ms RMS windows and 30 fps video frames. |

For each recording, cancellation was requested after FFmpeg created its temporary encoding output. The previous validated MP4 and persistent cache files retained their SHA-256 hashes. A subsequent trim to 0.1–9.0 s rendered and exported a second delivery alongside the first. Restoring version one recovered the original MP4 byte-for-byte. A new server process then reopened each job through the HTTP interface and reported its restored 0–9.5 s interval.

Automatic analysis also ran on fresh caches with a 3–6 s draft range appropriate for these ten-second fixtures. All four jobs completed. It selected two validated interview drafts from five candidates, one moving-pattern draft from four, zero animation drafts from 29, and one broadcast draft from two. The broadcast draft included the sync pulse. The manual animation export succeeded even though the automatic selector abstained. These counts measure execution and abstention; editorial usefulness requires human review.

The interview exposed a defect in final rendering. FFmpeg stopped the picture at the end of the selected audio and produced an 8.746 s draft for a requested 9.5 s interval. Padding the selected audio with silence preserved the requested picture and the final 9.5 s delivery passed validation. A regression test exercises this with an actual short audio stream and software H.264 encoding. A separate 0.9 s export entirely past the original speech also produced a valid AAC track and retained its requested duration.

The synthetic interview reference was “What did the team learn? We tested the radio before the storm. A spare battery kept the signal clear.” Raw fixtures, expected text, comparison results, source and delivery hashes, jobs, and playable exports are stored locally under `.runtime/commercial-media-verified/`. The generated acceptance media is excluded from distribution.

Customer acceptance remains open for independent listening, lip sync, noisy or overlapping speech, faces, sports action, broadcast graphics legibility and highlight usefulness on representative rights-cleared footage. The speech score covers a single clean synthetic English voice. The broadcast timing measurement covers one synchronization event.
