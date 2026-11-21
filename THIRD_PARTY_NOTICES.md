# Third-party notices

## Windows runtime audit

For a Windows x64 CPython 3.14 release candidate, run the following from the installed checkout, with a new output filename:

```powershell
.\.venv\Scripts\python.exe tools\runtime_inventory.py requirements-win-amd64-py314.lock runtime-notices.zip
```

The ZIP contains original notice files and an inventory of the locked packages, including available license metadata, project URLs, and SHA-256 digests of installed native files and bundled model files. Each listed file with an installed RECORD SHA-256 is checked against it. The wheel digests in the inventory come from the lock; the installer verifies the downloaded wheels. A missing notice or an empty license field needs separate review. External FFmpeg, GPU runtimes outside the environment, separately downloaded model weights and customer media require their own inventory when distributed.

The November 21, 2026 install contained 27 locked packages, 125 native files, four ONNX models and 51 notice files. All 180 inventoried files matched their installed RECORD. CTranslate2 4.9.0, flatbuffers 25.12.19 and tokenizers 0.23.3 provided license metadata but no recognized standalone notice files. CTranslate2 included `cudnn64_9.dll` and `libiomp5md.dll`, which need their own redistribution review. Faster-Whisper included the Silero VAD model inside its wheel.

Task 05 did not copy or vendor third-party code, models, fonts, images, or media. The references below were inspected for architectural concepts and their license status; no copyright notice from those projects needs to be bundled for this change.

| Project | Source / version considered | License checked | Use in Clipper |
| --- | --- | --- | --- |
| AutoClip | `artbyjazi/autoclip`, main branch as inspected 2026-11-12 | MIT | Architecture reference only; no code/assets copied |
| Cutawan | `JeremySNR/cutawan`, main branch as inspected 2026-11-12 | MIT | Architecture reference only; no code/assets copied |
| OpenClipper | `GrepCut/OpenClipper`, master branch as inspected 2026-11-12 | MIT | Architecture reference only; no code/assets copied |
| MediaPipe AutoFlip | `google-ai-edge/mediapipe`, documentation | Apache-2.0 project license | Design reference only; no source integrated |
| SmolVLM2-500M-Video-Instruct | pinned revision in `vision.py` | Apache-2.0, per model card | Existing optional local model integration; weights are not included |

Links: [AutoClip license](https://github.com/artbyjazi/autoclip/blob/main/LICENSE), [Cutawan license](https://github.com/JeremySNR/cutawan/blob/main/LICENSE), [OpenClipper license](https://github.com/GrepCut/OpenClipper/blob/master/LICENSE), [MediaPipe license](https://github.com/google-ai-edge/mediapipe/blob/master/LICENSE), [SmolVLM2 model card/license](https://huggingface.co/HuggingFaceTB/SmolVLM2-500M-Video-Instruct).

## Existing runtime dependencies

This change did not add or upgrade a package. The repository's existing dependency ranges are in [requirements.txt](requirements.txt) and [requirements-vision.txt](requirements-vision.txt). Each dependency and the FFmpeg build used at runtime retains its own license and distribution terms; Clipper does not bundle FFmpeg or font files. The local machine's FFmpeg build/license and exact installed package inventory were not re-audited for this change.
