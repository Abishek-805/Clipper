# Clipper for Windows · internal release candidate

Extract the entire ZIP to a writable folder in your Windows account. Use Windows x64 with 64-bit CPython 3.14, its Python launcher and Tk support. Install FFmpeg and FFprobe from the same distribution. The FFmpeg build needs the subtitles filter and an H.264 encoder. Setup tests those capabilities locally.

1. Double-click **setup.bat**. Internet access is needed to install Python dependencies. Choose **N** at the Whisper prompt for a first export without captions. Choose **Y** for local speech recognition.
2. Double-click **run.bat**. Keep the console open while using the browser editor.
3. Choose one local recording. Select its audio track and caption mode. For a first test choose **None**, open **Find a moment and mark my own clip**, enter start and end times and preview the interval.
4. Click **Create my draft**. Play it with sound. Correct the trim or captions if needed, then select **Export delivery files**. Find your delivery in the folder shown by the editor.

To finish, close the local server console. For a new version extract it into a new folder. Keep your earlier installation until you have backed up its `Shorts_Output` folder, which contains jobs, imports and exports. Preferences and analysis caches are stored under `%LOCALAPPDATA%\Clipper`. Moving an installation or its source recordings can affect reopening jobs with saved absolute paths.

This build is for internal evaluation. Its Python dependencies install separately. A captionless clip works without model weights or an NVIDIA GPU. To install unattended for evaluation, use `setup.bat --no-model`. To check the installed runtime against the release inventory, run:

```powershell
.\.venv\Scripts\python.exe tools\runtime_inventory.py requirements-win-amd64-py314.lock runtime-notices.zip
```
