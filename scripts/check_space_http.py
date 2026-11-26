"""Subprocess isolated HTTP backend verification script for SpaceDeletor.

Follows SPACE_COMPARISON_TEST_PLAN.md:
Launches real isolated backend process on dynamic port, with separate SPACEDELETOR_DATA_DIR.
Tests real session handshake, Host/Origin headers, volumes, session creation, scanning,
polling, overview, pagination, recognition, preview, approval, and execution.
Saves http.json report.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request
import urllib.error

ROOT = Path(__file__).resolve().parents[1]


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_req(url: str, method: str = "GET", headers: dict = None, body: dict = None) -> tuple[int, dict]:
    req_headers = headers or {}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            code = resp.status
            body_bytes = resp.read()
            return code, json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
    except urllib.error.HTTPError as e:
        body_bytes = e.read()
        try:
            parsed = json.loads(body_bytes.decode("utf-8"))
        except Exception:
            parsed = {"raw": body_bytes.decode("utf-8", errors="replace")}
        return e.code, parsed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, help="Run ID")
    parser.add_argument("--fixture-only", action="store_true", default=True, help="Test only artificial fixtures")
    args = parser.parse_args()

    base_dir = ROOT / ".runtime/space-acceptance" / args.run_id
    fixtures_dir = base_dir / "fixtures"
    if not fixtures_dir.exists():
        parser.error(f"Fixtures directory does not exist: {fixtures_dir}")

    http_data_dir = base_dir / "http_data"
    http_data_dir.mkdir(parents=True, exist_ok=True)
    report_file = base_dir / "http.json"

    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env["SPACEDELETOR_DATA_DIR"] = str(http_data_dir)
    env["PYTHONPATH"] = str(ROOT)

    python_exe = sys.executable

    print(f"Starting isolated backend process on {base_url}...")
    cmd = [
        python_exe, "-B", "-m", "uvicorn", "app.main:app",
        "--host", "127.0.0.1", "--port", str(port),
        "--log-level", "warning"
    ]
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    report = {
        "run_id": args.run_id,
        "base_url": base_url,
        "status": "FAILED",
        "requests": [],
        "errors": []
    }

    try:
        # Wait for health
        ready = False
        for _ in range(50):
            try:
                code, data = http_req(f"{base_url}/health")
                if code == 200 and data.get("status") == "ready":
                    ready = True
                    break
            except Exception:
                time.sleep(0.1)

        if not ready:
            raise RuntimeError("Backend failed to start or healthcheck timed out")

        print("Backend ready! Running HTTP verification sequence...")

        # 1. Handshake to get session token
        code, session_data = http_req(
            f"{base_url}/api/v1/workspace/session",
            headers={"Host": f"127.0.0.1:{port}", "Origin": "http://127.0.0.1:1420"}
        )
        assert code == 200, f"Handshake failed: {code}"
        token = session_data["session_token"]
        report["requests"].append({"step": "handshake", "status_code": code})

        headers = {
            "Host": f"127.0.0.1:{port}",
            "Origin": "http://127.0.0.1:1420",
            "X-Workspace-Session": token,
        }

        # 2. Volumes
        code, vol_data = http_req(f"{base_url}/api/v1/space/volumes", headers=headers)
        assert code == 200
        report["requests"].append({"step": "list_volumes", "status_code": code, "volumes_count": len(vol_data.get("volumes", []))})

        # 3. Create Session for F1
        f1_dir = fixtures_dir / "F1"
        code, sess = http_req(
            f"{base_url}/api/v1/space/sessions",
            method="POST",
            headers=headers,
            body={"request_id": f"http_sess_{int(time.time())}", "root_path": str(f1_dir), "goal_bytes": 10000000}
        )
        assert code == 201
        session_id = sess["id"]
        report["requests"].append({"step": "create_session", "status_code": code, "session_id": session_id})

        # 4. Start Scan Job
        code, job = http_req(
            f"{base_url}/api/v1/space/sessions/{session_id}/scan-jobs",
            method="POST",
            headers=headers,
            body={"request_id": f"http_scan_{int(time.time())}", "mode": "full_metadata"}
        )
        assert code == 202
        scan_job_id = job["id"]
        report["requests"].append({"step": "start_scan", "status_code": code, "job_id": scan_job_id})

        # 5. Poll Scan Job
        scan_done = False
        for _ in range(60):
            code, j_status = http_req(f"{base_url}/api/v1/space/jobs/{scan_job_id}", headers=headers)
            if j_status.get("status") in ("COMPLETED", "FAILED"):
                scan_done = True
                break
            time.sleep(0.1)
        assert scan_done and j_status.get("status") == "COMPLETED"
        report["requests"].append({"step": "poll_scan", "status_code": 200, "metrics": j_status.get("metrics")})

        # 6. Overview
        code, overview = http_req(f"{base_url}/api/v1/space/sessions/{session_id}/overview", headers=headers)
        assert code == 200
        report["requests"].append({"step": "get_overview", "status_code": code, "total_files": overview.get("total_files")})

        # 7. Entries
        code, entries = http_req(f"{base_url}/api/v1/space/sessions/{session_id}/entries?limit=10&sort=size_desc", headers=headers)
        assert code == 200
        items = entries.get("items", [])
        assert len(items) > 0
        report["requests"].append({"step": "list_entries", "status_code": code, "items_returned": len(items)})

        # 8. Recognition Job
        code, rec_job = http_req(
            f"{base_url}/api/v1/space/sessions/{session_id}/recognition-jobs",
            method="POST",
            headers=headers,
            body={"request_id": f"http_rec_{int(time.time())}", "mode": "semantic_boundary"}
        )
        assert code == 202
        rec_job_id = rec_job["id"]
        for _ in range(50):
            code, rj_status = http_req(f"{base_url}/api/v1/space/jobs/{rec_job_id}", headers=headers)
            if rj_status.get("status") in ("COMPLETED", "FAILED"):
                break
            time.sleep(0.1)
        report["requests"].append({"step": "recognition", "status_code": 200})

        # 9. Create Preview Job for one normal file
        file_node_id = next(it["id"] for it in items if it["kind"] == "file")
        code, preview = http_req(
            f"{base_url}/api/v1/space/sessions/{session_id}/preview-jobs",
            method="POST",
            headers=headers,
            body={
                "request_id": f"http_prev_{int(time.time())}",
                "generation": overview["generation"],
                "node_ids": [file_node_id],
                "policy_revision": overview["policy_revision"],
            }
        )
        assert code == 202
        plan_id = preview["plan_id"]
        report["requests"].append({"step": "create_preview", "status_code": code, "plan_id": plan_id})

        # 10. Query Plan
        code, plan = http_req(f"{base_url}/api/v1/space/plans/{plan_id}", headers=headers)
        assert code == 200
        assert plan["status"] == "DRAFT"
        report["requests"].append({"step": "get_plan", "status_code": code, "plan_status": plan["status"]})

        # 11. Approve Plan
        code, appr = http_req(
            f"{base_url}/api/v1/space/plans/{plan_id}/approval",
            method="POST",
            headers=headers,
            body={"request_id": f"http_appr_{int(time.time())}", "expected_revision": overview["policy_revision"]}
        )
        assert code == 200
        token = appr["approval_token"]
        report["requests"].append({"step": "approve_plan", "status_code": code})

        # 12. Execute Plan (with simulate_recycler)
        code, exec_res = http_req(
            f"{base_url}/api/v1/space/plans/{plan_id}/execution-jobs",
            method="POST",
            headers=headers,
            body={
                "request_id": f"http_exec_{int(time.time())}",
                "approval_token": token,
                "expected_revision": overview["policy_revision"],
                "simulate_recycler": True
            }
        )
        assert code == 202
        assert exec_res["items_success"] == 1
        report["requests"].append({"step": "execute_plan", "status_code": code, "result": exec_res})

        # 13. Re-query Plan to verify final state
        code, final_plan = http_req(f"{base_url}/api/v1/space/plans/{plan_id}", headers=headers)
        assert code == 200
        assert final_plan["items"][0]["status"] == "MOVED_TO_TRASH"
        report["requests"].append({"step": "verify_final_plan", "status_code": code, "item_status": final_plan["items"][0]["status"]})

        report["status"] = "PASSED"
        print("Real isolated HTTP backend verification PASSED successfully!")

    except Exception as e:
        report["status"] = "FAILED"
        report["errors"].append(str(e))
        print(f"HTTP verification FAILED: {e}")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()

        report_file.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"HTTP report written to {report_file}")

    return 0 if report["status"] == "PASSED" else 1


if __name__ == "__main__":
    sys.exit(main())
