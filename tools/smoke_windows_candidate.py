"""Exercise a freshly extracted release with the supplied Python environment."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import zipfile


def smoke(archive, python=None):
    with tempfile.TemporaryDirectory(prefix="Clipper RC ") as temporary:
        folder = Path(temporary)
        with zipfile.ZipFile(archive) as release:
            release.extractall(folder)
        env = {**os.environ, "PYTHONPATH": "", "LOCALAPPDATA": str(folder / "profile"),
               "HF_HUB_OFFLINE": "1", "PYTHONNOUSERSITE": "1"}
        if python is None:
            subprocess.run(["cmd.exe", "/d", "/c", "setup.bat", "--no-model"],
                           cwd=folder, env=env, timeout=900, check=True)
            python = folder / ".venv" / "Scripts" / "python.exe"
        python = str(Path(python).resolve())
        tools = subprocess.check_output([python, "-c",
            "from diagnostics import ffmpeg_path,ffprobe_path; print(ffmpeg_path()); print(ffprobe_path())"],
            cwd=folder, env=env, text=True).splitlines()
        ffmpeg, ffprobe = tools
        src = folder / "interview test.mp4"
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=40",
                        "-f", "lavfi", "-i", "sine=d=40", "-c:v", "libx264", "-c:a", "aac", str(src)], check=True)
        server = subprocess.Popen([python, "browser_preview.py", "--port", "0"], cwd=folder,
                                  env=env, stdout=subprocess.PIPE, text=True)
        try:
            line = server.stdout.readline().strip()
            base = line.removeprefix("Clipper browser console: ")
            if not base.startswith("http://127.0.0.1:"):
                raise RuntimeError(f"Packaged server failed to start: {line}")

            def api(path, body=None):
                request = Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=15) as response:
                    return json.load(response)

            assert api("api/status")["state"] == "idle"
            api("api/probe?" + urlencode({"source": str(src)}))
            assert api("api/status")["state"] == "idle"
            job = api("api/manual", {"source": str(src), "audio_index": 1, "start": 0, "end": 2,
                                     "caption_mode": "None", "source_profile": "broadcast"})["job_id"]
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                state = api("api/status")
                if state["state"] in {"completed", "failed", "interrupted"}:
                    break
                time.sleep(.25)
            assert state["state"] == "completed", state["status"]
            api("api/open-job", {"job_id": job})
            clip = state["report"]["drafts"][0]["filename"]
            delivery = api("api/export", {"job_id": job, "clip_id": clip})
            output = Path(delivery["folder"]) / delivery["filename"]
            assert output.with_suffix(".srt").is_file()
            streams = json.loads(subprocess.check_output([ffprobe, "-v", "error", "-show_streams",
                                 "-of", "json", str(output)]))["streams"]
            assert any(s["codec_name"] == "h264" and (s["width"], s["height"]) == (1080, 1920) for s in streams)
            assert any(s["codec_name"] == "aac" for s in streams)
            job = api("api/start", {"source": str(src), "audio_index": 1,
                                    "caption_mode": "None", "source_profile": "broadcast"})["job_id"]
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                state = api("api/status")
                if state.get("job_id") == job and state["state"] in {"completed", "failed", "interrupted"}:
                    break
                time.sleep(.25)
            assert state.get("job_id") == job and state["state"] == "completed", state["status"]
            drafts = state["report"]["drafts"]
            assert drafts and all(d["technical_validation"] == "VALIDATED" for d in drafts), drafts
            print(f"Packaged app passed idle launch, inspect, manual draft, reopen, export, FFprobe and automatic clipping ({len(drafts)} drafts).")
        finally:
            server.terminate()
            server.wait(timeout=15)
            server.stdout.close()


if __name__ == "__main__":
    smoke(*sys.argv[1:])
