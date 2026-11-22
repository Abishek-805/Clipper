# Clipper workflow and code audit

## Current workflow

The Windows launcher starts the loopback browser app idle. Source selection probes the recording or imports it through a bounded file copy. An explicit Generate action reserves a single worker. The worker uses the selected audio stream, builds or reuses audio, visual and transcript evidence, ranks time intervals and renders provisional clips. FFprobe and subtitle validation check outputs before the job records a completed clip. Saved jobs, edits, restores and delivery copies use the same source and artifact records. The Tkinter and nightly paths continue to call the shared engine.

The Graphify snapshot predates the current browser workflow. Its render and queue relationships helped orient the audit. The current Python and browser code supplied the findings.

## Findings implemented

| Failure | Correction |
| --- | --- |
| A source with a legitimate transcript could fail to export a silent interval. Manual clips and rerenders also used whole-source words to decide whether subtitles were mandatory. | Require cues only when timestamped words or selected release/manual cues intersect the clip. Keep track/inference validation at the source level. |
| A candidate-specific render failure could stop an entire automatic batch. | The browser workflow records the failed interval and continues. A job with both failures and validated outputs reopens as partial. Cancel stops work, and filesystem failures still stop the batch. |
| The shared engine could treat a render interrupted after its first clip as complete, or reject a previously valid captionless clip on reuse. | Treat in-progress and partial states as resumable when that same output directory is rerun. Confirm the source fingerprint and use the saved subtitle expectation when revalidating existing work. |
| A framing diagnostic or contact-sheet write could block usable output. | Render/export continues if those review artifacts fail. |

The browser **Generate** action creates a new job directory. Reuse of an existing partial directory is supported by the shared engine. A browser button to resume that exact directory is still absent.

## Reference designs

| Reference | Relevant design | Clipper decision |
| --- | --- | --- |
| [OpenShorts](https://github.com/mutonby/openshorts) | Asynchronous jobs, separate moment detection, tracking and encoding. | Keep one GPU job at a time. Record failure and validation per clip so one bad interval cannot invalidate completed work. |
| [AI YouTube Shorts Generator](https://github.com/Anil-matcha/AI-Youtube-Shorts-Generator) | Overlapping long-video chunks, ranked suggestions with reasons and overlap removal. | Keep overlapping transcription windows and source timestamps. Evaluate opening, completeness and payoff on held-out clips before adopting new ranking rules. |
| [Auto-Editor](https://github.com/WyattBlue/auto-editor) | Audio and motion can drive edits independently of transcript text. | Preserve silent visual action when a recording also contains speech. |
| [OpusClip ClipAnything](https://www.opus.pro/clipanything) | Visual, audio and prompt-based search for moments. | Keep transcript search and multimodal candidate generation. Validate real visual event detection independently from speech. |
| [Riverside](https://support.riverside.com/hc/en-us/articles/16175385028637-How-can-I-adjust-what-the-Magic-Clip-includes) | Transcript and timeline expose surrounding context when adjusting a clip. | Keep interval playback and editable caption timing. Locally measured opening and ending quality is a better target than vendor quality scores. |

The remaining design work is to add a durable attempt log and explicit per-job resume to the browser, then measure content repetition, opening context, payoff and framing across independent broadcast, gameplay, animation and dialogue sources. The five-hour benchmark tested temporal coverage and encoding on repeated synthetic motion. It does not establish editorial quality across those genres.
