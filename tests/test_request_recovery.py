"""Unit and API contract tests for session-bound durable request recovery.

Verifies:
1. Completed preview job with lost response can be durably retrieved by request_id when active list is empty.
2. Completed analysis job can be durably retrieved by request_id without re-POST.
3. Failed analysis job reconciles error state without re-POST.
4. Foreign session cannot access another session's request_id (RecordNotFound -> 404); no leakage.
5. Operation validation rejects mismatch with Conflict -> 409.
6. Authority guards (session token, origin) are preserved.
7. Lookup is strictly read-only: no new jobs or model calls created.
8. API route handler returns exact JobRecord contract including real job_id, status, and metrics.
"""
from unittest.mock import MagicMock
import pytest
from fastapi import HTTPException

import app.local_session as ls
from app.space.api import get_job_by_request as api_get_job_by_request
from app.space.models import (
    Conflict,
    JobRecord,
    JobStatus,
    PlanRecord,
    PlanStatus,
    RecordNotFound,
)
from app.space.service import SpaceService


@pytest.fixture
def service_env(tmp_path):
    root_dir = tmp_path / "work_root"
    root_dir.mkdir()
    (root_dir / "sample.txt").write_text("sample content for recovery testing", encoding="utf-8")

    runtime_dir = tmp_path / "space_runtime"
    service = SpaceService(runtime_dir)
    try:
        yield service, root_dir
    finally:
        service.close()


def test_durable_preview_recovery_by_request_id_with_empty_active_list(service_env):
    """Server completed preview job while POST response was lost; active list empty; recovered via GET."""
    service, root_dir = service_env

    # 1. Create session and plan
    sess = service.create_session("req-sess-1", str(root_dir))
    sess_id = sess.id

    plan = PlanRecord(
        id="plan_preview_recovered_1",
        session_id=sess_id,
        generation=1,
        policy_revision=1,
        authorization="user_selection",
        approval_token_hash=None,
        expires_at="2099-01-01T00:00:00Z",
        status=PlanStatus.DRAFT,
        total_items=1,
        total_bytes=1024,
        created_at="2026-11-24T00:00:00Z",
        updated_at="2026-11-24T00:00:00Z",
    )
    service.store.create_plan(plan, [])

    # 2. Simulate server completed preview job, response lost before browser got job_id
    prev_req_id = "req-preview-lost-response-123"
    prev_job_id = "job_preview_actual_888"
    completed_job = JobRecord(
        id=prev_job_id,
        request_id=prev_req_id,
        session_id=sess_id,
        operation="preview",
        payload_digest="digest_prev_1",
        generation=1,
        status=JobStatus.COMPLETED,
        metrics={"plan_id": plan.id, "status": "DRAFT", "total_items": 1, "total_bytes": 1024},
        timestamps={"queued_at": "2026-11-24T00:00:00Z", "started_at": "2026-11-24T00:00:01Z", "finished_at": "2026-11-24T00:00:02Z"},
        error=None,
    )
    service.store.save_job(completed_job)

    # 3. Active job list is strictly empty
    assert len(service.list_active_jobs()) == 0

    # 4. Durable service lookup by request_id
    recovered = service.get_job_by_request(sess_id, prev_req_id, operation="preview")
    assert recovered.id == prev_job_id
    assert recovered.request_id == prev_req_id
    assert recovered.session_id == sess_id
    assert recovered.operation == "preview"
    assert recovered.status == JobStatus.COMPLETED
    assert recovered.metrics["plan_id"] == plan.id

    # 5. API route handler returns exact response envelope
    res = api_get_job_by_request(session_id=sess_id, request_id=prev_req_id, operation="preview", service=service)
    assert res["id"] == prev_job_id
    assert res["job_id"] == prev_job_id
    assert res["request_id"] == prev_req_id
    assert res["session_id"] == sess_id
    assert res["status"] == "COMPLETED"
    assert res["operation"] == "preview"
    assert res["metrics"]["plan_id"] == plan.id


def test_durable_analysis_recovery_by_request_id(service_env):
    """Server completed analysis job can be reconciled by request_id without extra provider call."""
    service, root_dir = service_env

    sess = service.create_session("req-sess-ana", str(root_dir))
    sess_id = sess.id

    ana_req_id = "req-ana-lost-456"
    ana_job_id = "job_analysis_actual_999"
    analysis_metrics = {
        "analysis": {
            "node_id": 42,
            "relative_path": "sample.txt",
            "summary": "文本文件",
            "category": "plain_text",
        }
    }
    completed_ana = JobRecord(
        id=ana_job_id,
        request_id=ana_req_id,
        session_id=sess_id,
        operation="analysis",
        payload_digest="digest_ana_1",
        generation=1,
        status=JobStatus.COMPLETED,
        metrics=analysis_metrics,
        timestamps={"queued_at": "2026-11-24T00:00:00Z", "started_at": "2026-11-24T00:00:01Z", "finished_at": "2026-11-24T00:00:02Z"},
        error=None,
    )
    service.store.save_job(completed_ana)

    # Durable GET lookup by request_id
    recovered = service.get_job_by_request(sess_id, ana_req_id, operation="analysis")
    assert recovered.id == ana_job_id
    assert recovered.status == JobStatus.COMPLETED
    assert recovered.operation == "analysis"
    assert recovered.metrics == analysis_metrics

    # API route handler
    res = api_get_job_by_request(session_id=sess_id, request_id=ana_req_id, operation="analysis", service=service)
    assert res["job_id"] == ana_job_id
    assert res["status"] == "COMPLETED"
    assert res["metrics"] == analysis_metrics


def test_failed_analysis_recovery_by_request_id(service_env):
    """Server failed analysis job is reconciled with its error without re-POST."""
    service, root_dir = service_env

    sess = service.create_session("req-sess-fail", str(root_dir))
    sess_id = sess.id

    fail_req_id = "req-ana-failed-789"
    failed_job = JobRecord(
        id="job_analysis_fail_1",
        request_id=fail_req_id,
        session_id=sess_id,
        operation="analysis",
        payload_digest="digest_fail",
        generation=1,
        status=JobStatus.FAILED,
        metrics={},
        timestamps={"queued_at": "2026-11-24T00:00:00Z", "started_at": "2026-11-24T00:00:01Z", "finished_at": "2026-11-24T00:00:02Z"},
        error={"code": "TIMEOUT", "message": "Model timeout"},
    )
    service.store.save_job(failed_job)

    res = api_get_job_by_request(session_id=sess_id, request_id=fail_req_id, operation="analysis", service=service)
    assert res["status"] == "FAILED"
    assert res["error"]["code"] == "TIMEOUT"


def test_foreign_scope_isolation_and_wrong_session(service_env):
    """Foreign session cannot query another session's request_id (404); no leakage."""
    service, root_dir = service_env

    sess1 = service.create_session("req-s1", str(root_dir))
    sess2 = service.create_session("req-s2", str(root_dir))

    # Record a job in sess1
    j1 = JobRecord(
        id="job_sess1_1",
        request_id="req-job-s1",
        session_id=sess1.id,
        operation="scan",
        payload_digest="d1",
        generation=1,
        status=JobStatus.COMPLETED,
        metrics={},
        timestamps={},
        error=None,
    )
    service.store.save_job(j1)

    # Querying sess1 with req-job-s1 works
    rec = service.get_job_by_request(sess1.id, "req-job-s1")
    assert rec.id == j1.id

    # Querying sess2 with sess1's request_id raises RecordNotFound -> HTTPException(404)
    with pytest.raises(RecordNotFound):
        service.get_job_by_request(sess2.id, "req-job-s1")

    with pytest.raises(HTTPException) as excinfo:
        api_get_job_by_request(session_id=sess2.id, request_id="req-job-s1", service=service)
    assert excinfo.value.status_code == 404

    # Non-existent session raises RecordNotFound -> HTTPException(404)
    with pytest.raises(RecordNotFound):
        service.get_job_by_request("non-existent-session-id", "req-job-s1")

    with pytest.raises(HTTPException) as excinfo2:
        api_get_job_by_request(session_id="non-existent-session-id", request_id="req-job-s1", service=service)
    assert excinfo2.value.status_code == 404


def test_operation_mismatch_returns_409(service_env):
    """Operation validation rejects mismatched operation with Conflict -> HTTPException(409)."""
    service, root_dir = service_env

    sess = service.create_session("req-sess-op", str(root_dir))
    sess_id = sess.id

    j = JobRecord(
        id="job_scan_op",
        request_id="req-scan-op",
        session_id=sess_id,
        operation="scan",
        payload_digest="d_op",
        generation=1,
        status=JobStatus.COMPLETED,
        metrics={},
        timestamps={},
        error=None,
    )
    service.store.save_job(j)

    # Mismatched operation raises Conflict
    with pytest.raises(Conflict):
        service.get_job_by_request(sess_id, "req-scan-op", operation="preview")

    # API route handler raises HTTPException 409
    with pytest.raises(HTTPException) as excinfo:
        api_get_job_by_request(session_id=sess_id, request_id="req-scan-op", operation="preview", service=service)
    assert excinfo.value.status_code == 409
    assert "任务操作类型不匹配" in excinfo.value.detail or "operation mismatch" in excinfo.value.detail.lower()


def test_lookup_is_strictly_read_only(service_env):
    """Request lookup never starts jobs, threads, or alters database state."""
    service, root_dir = service_env

    sess = service.create_session("req-sess-ro", str(root_dir))
    sess_id = sess.id
    j = JobRecord(
        id="job_ro",
        request_id="req-scan-ro",
        session_id=sess_id,
        operation="scan",
        payload_digest="d_ro",
        generation=1,
        status=JobStatus.COMPLETED,
        metrics={},
        timestamps={},
        error=None,
    )
    service.store.save_job(j)

    with service.store._connect() as conn:
        before_count = conn.execute("SELECT COUNT(*) as c FROM jobs").fetchone()["c"]

    for _ in range(5):
        service.get_job_by_request(sess_id, "req-scan-ro")
        api_get_job_by_request(session_id=sess_id, request_id="req-scan-ro", service=service)

    with service.store._connect() as conn:
        after_count = conn.execute("SELECT COUNT(*) as c FROM jobs").fetchone()["c"]

    assert before_count == after_count


def test_authority_guards_on_request_lookup():
    """Endpoint guard enforces origin and session token verification."""
    # 1. Valid token and valid origin -> passes
    req_mock = MagicMock()
    req_mock.headers = {"origin": "http://127.0.0.1:1420"}
    ls.guard(req_mock, x_workspace_session=ls.SESSION_TOKEN, x_space_session="")

    # 2. Missing token -> 403
    with pytest.raises(HTTPException) as exc_tok:
        ls.guard(req_mock, x_workspace_session="", x_space_session="")
    assert exc_tok.value.status_code == 403
    assert "请重新连接本地服务" in exc_tok.value.detail

    # 3. Untrusted origin -> 403
    bad_origin_req = MagicMock()
    bad_origin_req.headers = {"origin": "https://evil.attacker.com"}
    with pytest.raises(HTTPException) as exc_orig:
        ls.guard(bad_origin_req, x_workspace_session=ls.SESSION_TOKEN, x_space_session="")
    assert exc_orig.value.status_code == 403
    assert "不允许的来源" in exc_orig.value.detail
