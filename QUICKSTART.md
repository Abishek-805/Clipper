# Clipper for Windows · internal release candidate

Extract the entire ZIP to a writable folder in your Windows account. Use Windows x64 with 64-bit CPython 3.14, its Python launcher and Tk support. Install FFmpeg and FFprobe from the same distribution. The FFmpeg build needs the subtitles filter and an H.264 encoder. Setup tests those capabilities locally.

1. Double-click **setup.bat**. Internet access is needed to install Python dependencies. Choose **N** at the Whisper prompt for a first export without captions. Choose **Y** for local speech recognition.
2. Double-click **run.bat**. Keep the console open while using the browser editor.
3. Choose the recording, or paste its local path to avoid copying a multi-gigabyte file. Confirm the audio track if prompted. Click **Generate automatic clips**.
4. Open the clips folder to review the finished MP4s and subtitles. Automatic mode can select up to 36 clips from three hours or 60 from five hours. Quality and overlap checks can return fewer. To set your own ceiling, enter **Maximum clips** before generating.
5. To choose a specific moment yourself, open **Find a moment and mark my own clip**, enter the interval and click **Create my draft**.

If a new automatic job stops before it finishes, open the saved job and choose **Resume** when available. Clipper checks the source and saved settings, keeps validated drafts and saved edits, and continues the original render plan. A **Possible replay** warning names an earlier interval with near-identical sampled motion. Both clips remain available to review.

To finish, close the local server console. For a new version extract it into a new folder. Keep your earlier installation until you have backed up its `Shorts_Output` folder, which contains jobs, imports and exports. Preferences and analysis caches are stored under `%LOCALAPPDATA%\Clipper`. Moving an installation or its source recordings can affect reopening jobs with saved absolute paths.

This build is for internal evaluation. Its Python dependencies install separately. A captionless clip works without model weights or an NVIDIA GPU. To install unattended for evaluation, use `setup.bat --no-model`. To check the installed runtime against the release inventory, run:

```powershell
.\.venv\Scripts\python.exe tools\runtime_inventory.py requirements-win-amd64-py314.lock runtime-notices.zip
```
