"""Read-only HTTP scan smoke plus cancellation of a disposable local fixture."""
import json
from pathlib import Path
import tempfile
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8000/api/v1/workspace"


def main():
    session = json.load(urlopen(BASE + "/session", timeout=5))
    assert session["capabilities"].get("scan_jobs"), "Restart the updated backend first"
    headers = {"Content-Type": "application/json", "X-Workspace-Session": session["session_token"]}

    def request(path, method="GET", body=None):
        data = None if body is None else json.dumps(body).encode()
        with urlopen(Request(BASE + path, method=method, data=data, headers=headers), timeout=10) as response:
            return response.status, json.load(response)

    def wait(job_id):
        deadline = time.monotonic() + 30
        statuses, measured = [], []
        while time.monotonic() < deadline:
            _, job = request("/scans/" + job_id)
            if not statuses or statuses[-1] != job["status"]:
                statuses.append(job["status"])
            measured.append(job["progress"]["entries_checked"])
            if job["status"] not in {"QUEUED", "RUNNING", "CANCELLING"}:
                return job, statuses, measured
            time.sleep(0.05)
        raise RuntimeError("Scan did not reach a terminal state")

    body = {"root_path": str(ROOT), "request_id": str(uuid4())}
    accepted, started = request("/scans", "POST", body)
    assert accepted == 202
    duplicate_status, duplicate = request("/scans", "POST", body)
    assert duplicate_status == 202 and duplicate["id"] == started["id"]
    done, statuses, measured = wait(started["id"])
    assert done["status"] == "COMPLETED", done
    _, result = request("/scans/" + done["id"] + "/result")
    assert measured == sorted(measured)
    assert done["progress"]["entries_checked"] == result["scanned_entries"]
    report = {"tested_at": datetime.now(timezone.utc).isoformat(),
              "mode": "read-only; no cleanup execution", "submission_status": accepted,
              "request_deduplicated": True,
              "workspace": {"candidates": len(result["candidates"]), "latency_ms": result["latency_ms"],
                            "entries_checked": result["scanned_entries"],
                            "progress_samples": len(measured), "statuses": statuses}}

    runtime = ROOT / ".runtime"
    with tempfile.TemporaryDirectory(prefix="scan-smoke-", dir=runtime) as raw:
        fixture = Path(raw).resolve()
        assert fixture.is_relative_to(runtime.resolve()), "Fixture must remain inside workspace runtime"
        (fixture / "pyproject.toml").write_text("[project]\nname='disposable-scan-fixture'")
        target = fixture / "target"
        target.mkdir()
        for index in range(8000):
            (target / f"{index}.txt").write_bytes(b"synthetic fixture")
        _, started = request("/scans", "POST", {"root_path": str(fixture), "request_id": str(uuid4())})
        _, acknowledged = request("/scans/" + started["id"] + "/cancel", "POST")
        cancelled, statuses, measured = wait(started["id"])
        assert cancelled["status"] == "CANCELLED", cancelled
        assert not cancelled["result_id"]
        assert (target / "0.txt").exists(), "Cancellation must not mutate files"
        report["cancellation"] = {"acknowledged_status": acknowledged["status"],
                                  "terminal_status": cancelled["status"],
                                  "result_published": False, "fixture_files_preserved": True,
                                  "statuses": statuses}
    path = ROOT / "reports/async_scan_smoke.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
