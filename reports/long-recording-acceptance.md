# Automatic clipping of long recordings

The Windows browser workflow scans one source after the user clicks Generate automatic clips. Default selection allows one draft per five minutes of source, rounded up, with a ceiling of 200. Nearby and overlapping proposals compete for a place. Weak evidence can yield zero. A user can specify a maximum between 1 and 200.

| Test | Observed result |
| --- | --- |
| Three-hour synthetic broadcast | The actual backend processed 10,800 seconds of 320×180, 2 FPS H.264 video with AAC. It rendered six validated 45-second clips, starting at seconds 1500, 3300, 5100, 6900, 8700 and 10500. Each covered one of the six planted events. The cold run took 91.26 seconds. This sparse, captionless fixture is much cheaper to process than an HD stream. |
| Five-hour selector stress test | The selector ranked 31,334 candidates on simulated signals with 36,000 words and 5,999 cuts. It selected 60 in 3.49 seconds. This measures selection alone. |
| Caption boundary | CUDA Whisper processed a 315-second audio fixture with a 19-word line crossing the five-minute boundary. All 19 words appeared in order with source-relative times on both sides. Five-hour audio uses about 1.15 GB of temporary disk space for PCM. |
| Real episode | S01-E01 with English audio stream 2 produced five NVENC drafts. The third was 735.62–759.34 seconds and included part of the owner-marked game-master explanation. The training conversation at 207.59–249.02 seconds was missed. Clip 1 started at 254.25 seconds. |

The low-frame-rate test exposed an audio/video start-time mismatch on fractional seeks. The renderer now aligns the first output video frame and preserves leading audio delay. Check this behavior on variable-frame-rate and multi-track customer recordings before claiming general coverage.

## Editorial targets

YouTube's published interview with Jenny Hoyos emphasizes an immediately understandable opening. TikTok's creative guide emphasizes a hook, body and close, vertical framing and clear space for interface controls. Instagram's creator resources cover attention and Reel length. For Clipper, the practical checks are whether the opening sets up the event, the ending includes its payoff, and significant action and captions remain visible. These are review criteria. No comparative viewing-panel or engagement test was conducted. [YouTube creator interview](https://blog.youtube/creator-and-artist-stories/youtube-shorts-deep-dive/) · [TikTok Creative Codes](https://ads.tiktok.com/business/en-US/creative-codes) · [Instagram Best Practices](https://about.fb.com/news/2024/10/best-practices-education-hub-creators-instagram/)
