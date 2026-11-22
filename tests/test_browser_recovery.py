import json
import threading
from unittest.mock import patch
from urllib.request import urlopen

import pytest

import browser_preview as browser


@pytest.mark.parametrize("saved", [{"state": "running"}, {"state": "completed", "rendering": True}])
def test_restart_recovers_only_manifested_outputs_without_running_workers(tmp_path, saved):
    job = tmp_path / "jobs" / "test"
    job.mkdir(parents=True)
    (job / "clip_001.mp4").write_bytes(b"completed")
    (job / "clip_002.partial.mp4").write_bytes(b"in progress")
    manifest = {"clips": [{"filename": "clip_001.mp4", "validation": "VALIDATED"},
                          {"filename": "clip_002.mp4"}], "queue_stage": "RENDERING"}
    (job / "analysis.json").write_text(json.dumps(manifest))
    with patch.object(browser, "OUTPUT", tmp_path), patch.object(browser, "_STATE", {}), \
            patch.object(browser.threading, "Thread", side_effect=AssertionError("Worker started on launch")):
        browser._restore_session({**saved, "job_id": "test", "report": None})
        assert browser._STATE["state"] == "interrupted"
        assert not browser._operation_active()
        assert [d["filename"] for d in browser._STATE["report"]["drafts"]] == ["clip_001.mp4"]


@pytest.mark.parametrize(("fields", "outcome"), [
    ({"job_outcome": "failed"}, "failed"), ({"job_outcome": "interrupted"}, "interrupted"),
    ({"queue_stage": "RENDERING"}, "interrupted"), ({"job_outcome": "completed"}, "completed"),
])
def test_opening_job_preserves_outcome(tmp_path, fields, outcome):
    job = tmp_path / "jobs" / "test"
    job.mkdir(parents=True)
    (job / "analysis.json").write_text(json.dumps({"clips": [], **fields}))
    with patch.object(browser, "OUTPUT", tmp_path), patch.object(browser, "_publish") as publish:
        browser._open_job("test")
    assert publish.call_args.kwargs["state"] == outcome
    assert outcome in publish.call_args.kwargs["status"]


def test_malformed_manifest_does_not_hide_healthy_job_history(tmp_path):
    for name, data in (("broken", []), ("good", {"clips": [], "source": "capture.mkv"})):
        folder = tmp_path / "jobs" / name
        folder.mkdir(parents=True)
        (folder / "analysis.json").write_text(json.dumps(data))
    with patch.object(browser, "OUTPUT", tmp_path), browser.LocalServer(("127.0.0.1", 0), browser.Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with urlopen(f"http://127.0.0.1:{server.server_port}/api/jobs", timeout=3) as response:
                assert json.load(response) == [{"id": "good", "source": "capture.mkv"}]
        finally:
            server.shutdown()
            worker.join(3)
