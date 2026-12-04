"""Package the daily app from the current commit. Run from a Git checkout."""
from pathlib import Path
import hashlib
import os
import subprocess
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parents[1]
FILES = """
browser_preview.py captions.py clipper.py daily_workflow.py diagnostics.py dialogue.py
editorial.py glossary.py gpu_analysis.py known_moments.py main.py model_manager.py
nightly_queue.py queue_runner.py reframing.py replay_detection.py source_import.py source_profiles.py
storyboard.py structure.py vision.py clipper_runtime/__init__.py clipper_runtime/cuda_dlls.py
evaluation/anime_review.py evaluation/build_review_board.py web/index.html
setup.bat run.bat run-browser-preview.bat requirements.txt requirements-win-amd64-py314.lock
THIRD_PARTY_NOTICES.md QUICKSTART.md tools/runtime_inventory.py
""".split()


def build():
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    folder = ROOT / ".runtime" / "releases"
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / f"Clipper-Windows-RC-{revision[:12]}.zip"
    with tempfile.TemporaryDirectory(dir=folder) as temporary:
        staged = Path(temporary) / archive.name
        subprocess.run(["git", "archive", "--format=zip", "-o", str(staged), revision,
                        "--", *FILES], cwd=ROOT, check=True)
        with zipfile.ZipFile(staged) as candidate:
            actual = {name for name in candidate.namelist() if not name.endswith("/")}
            if actual != set(FILES) or candidate.testzip():
                raise ValueError("Archive contents failed release manifest verification")
        with staged.open("rb") as payload:
            digest = hashlib.file_digest(payload, "sha256").hexdigest()
        os.replace(staged, archive)
        checksum = staged.with_suffix(".sha256")
        checksum.write_text(f"{digest}  {archive.name}\n", encoding="ascii")
        os.replace(checksum, archive.with_suffix(".sha256"))
    print(f"{archive}\nSHA-256 {digest}")


if __name__ == "__main__":
    build()
