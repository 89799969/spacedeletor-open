"""Unit tests for SpaceJobManager (SC-11)."""
import time
import pytest
from app.space.jobs import SpaceJobManager
from app.space.models import Conflict, JobStatus, PolicyRecord, Session
from app.space.store import SpaceStore


@pytest.fixture
def store(tmp_path):
    s = SpaceStore(tmp_path / "space_jobs.sqlite")
    sess = Session("s_job", str(tmp_path), None, {}, None, 1, "2026-11-15T00:00:00Z", "2026-11-15T00:00:00Z")
    pol = PolicyRecord("s_job", 1, [], [], "2026-11-15T00:00:00Z")
    s.create_session(sess, pol)
    return s


def test_sc11_job_deduplication_and_conflict(store):
    mgr = SpaceJobManager(store)

    def dummy_task(is_cancelled, is_paused):
        return {"items": 10}

    # First submission
    j1 = mgr.start_job("s_job", "req-1", "scan", {"param": "val1"}, dummy_task)
    time.sleep(0.1)

    # Identical request returns existing job (idempotent)
    j2 = mgr.start_job("s_job", "req-1", "scan", {"param": "val1"}, dummy_task)
    assert j1.id == j2.id

    # Same request_id with different parameters raises 409 Conflict
    with pytest.raises(Conflict, match="携带了不同参数"):
        mgr.start_job("s_job", "req-1", "scan", {"param": "DIFFERENT"}, dummy_task)


def test_sc11_pause_and_resume_job(store):
    mgr = SpaceJobManager(store)
    step = 0

    def pausable_task(is_cancelled, is_paused):
        nonlocal step
        while step < 50:
            if is_cancelled():
                break
            while is_paused():
                time.sleep(0.02)
            step += 1
            time.sleep(0.01)
        return {"step": step}

    job = mgr.start_job("s_job", "req-pause", "scan", {}, pausable_task)
    time.sleep(0.05)

    # Pause
    mgr.pause_job(job.id)
    paused_job = mgr.store.get_job(job.id)
    assert paused_job.status == JobStatus.PAUSED
    val_at_pause = step

    time.sleep(0.08)
    # Value should not have advanced significantly while paused
    assert abs(step - val_at_pause) <= 1

    # Resume
    mgr.resume_job(job.id)
    time.sleep(0.15)
    assert step > val_at_pause


def test_sc11_cancel_job(store):
    mgr = SpaceJobManager(store)

    def long_task(is_cancelled, is_paused):
        for _ in range(100):
            if is_cancelled():
                return {"cancelled": True}
            time.sleep(0.02)
        return {"done": True}

    job = mgr.start_job("s_job", "req-cancel", "scan", {}, long_task)
    time.sleep(0.03)

    cancelled = mgr.cancel_job(job.id)
    assert cancelled.status in (JobStatus.CANCELLING, JobStatus.CANCELLED)
    time.sleep(0.1)
    final_job = mgr.store.get_job(job.id)
    assert final_job.status in (JobStatus.CANCELLED, JobStatus.COMPLETED)
