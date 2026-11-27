"""Background job manager, state transitions, pause leases, and cancellation."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Callable, Optional
from uuid import uuid4

from app.space.models import (
    Conflict,
    JobRecord,
    JobStatus,
    RecordNotFound,
)
from app.space.store import SpaceStore


class SpaceJobManager:
    """Manages asynchronous background jobs for space scanning, recognition, and execution."""

    def __init__(self, store: SpaceStore, max_concurrent_scans: int = 1):
        self.store = store
        self.max_concurrent_scans = max_concurrent_scans
        self._lock = threading.Lock()
        self._active_threads: dict[str, threading.Thread] = {}
        self._cancel_flags: dict[str, threading.Event] = {}
        self._pause_events: dict[str, threading.Event] = {}  # Set = running, Clear = paused
        self._pause_leases: dict[str, set[str]] = {}  # session_id -> set of lease owner IDs
        self._user_paused: dict[str, bool] = {}       # session_id -> bool

    def start_job(
        self,
        session_id: str,
        request_id: str,
        operation: str,
        payload: dict,
        target_fn: Callable[..., dict],
        generation: Optional[int] = None,
    ) -> JobRecord:
        payload_digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

        with self._lock:
            # 1. Deduplication check
            existing = self.store.find_job_by_request(session_id, request_id)
            if existing:
                if existing.payload_digest != payload_digest:
                    raise Conflict(f"相同的 request_id '{request_id}' 携带了不同参数，拒绝冲突操作")
                return existing

            # 2. Concurrency limit for scan
            if operation == "scan":
                running_scans = [
                    t for j_id, t in self._active_threads.items()
                    if t.is_alive() and j_id.startswith("job_scan_")
                ]
                if len(running_scans) >= self.max_concurrent_scans:
                    raise Conflict("全局并发扫描任务数已达上限，请等待现有任务完成")

            gen = generation if generation is not None else (self.store.get_latest_generation(session_id) + 1)
            job_id = f"job_{operation}_{uuid4().hex[:12]}"
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

            job = JobRecord(
                id=job_id,
                request_id=request_id,
                session_id=session_id,
                operation=operation,
                payload_digest=payload_digest,
                generation=gen,
                status=JobStatus.QUEUED,
                metrics={},
                timestamps={"queued_at": now_iso, "started_at": None, "finished_at": None},
                error=None,
            )
            self.store.save_job(job)

            cancel_evt = threading.Event()
            pause_evt = threading.Event()
            pause_evt.set()  # Not paused by default

            self._cancel_flags[job_id] = cancel_evt
            self._pause_events[job_id] = pause_evt

            def thread_runner():
                job.status = JobStatus.RUNNING
                job.timestamps["started_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self.store.save_job(job)

                last_progress_save = [0.0]

                def on_progress(metrics: dict):
                    job.metrics = metrics.copy()
                    now = time.monotonic()
                    if now - last_progress_save[0] >= 0.25:
                        last_progress_save[0] = now
                        try:
                            self.store.save_job(job)
                        except Exception:
                            pass

                try:
                    import inspect
                    sig = inspect.signature(target_fn)
                    kwargs = {
                        "is_cancelled": cancel_evt.is_set,
                        "is_paused": lambda: not pause_evt.is_set(),
                    }
                    if "on_progress" in sig.parameters:
                        kwargs["on_progress"] = on_progress
                    result_metrics = target_fn(**kwargs)
                    job.metrics = result_metrics or {}
                    if cancel_evt.is_set():
                        job.status = JobStatus.CANCELLED
                        job.error = {"code": "CANCELLED", "message": "任务已取消"}
                    else:
                        job.status = JobStatus.COMPLETED
                except Exception as exc:
                    if cancel_evt.is_set():
                        job.status = JobStatus.CANCELLED
                        job.error = {"code": "CANCELLED", "message": "任务已取消"}
                    else:
                        job.status = JobStatus.FAILED
                        job.error = {"code": "INTERNAL_ERROR", "message": str(exc)}
                finally:
                    job.timestamps["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    self.store.save_job(job)
                    with self._lock:
                        self._active_threads.pop(job_id, None)
                        self._cancel_flags.pop(job_id, None)
                        self._pause_events.pop(job_id, None)

            thread = threading.Thread(target=thread_runner, name=f"SpaceJob-{job_id}", daemon=True)
            self._active_threads[job_id] = thread
            thread.start()
            return job

    def list_active_jobs(self) -> list[JobRecord]:
        with self._lock:
            active_ids = [j_id for j_id, t in self._active_threads.items() if t.is_alive()]
            jobs = []
            for j_id in active_ids:
                try:
                    jobs.append(self.store.get_job(j_id))
                except Exception:
                    pass
            return jobs

    def cancel_all_jobs(self) -> list[JobRecord]:
        with self._lock:
            active_ids = [j_id for j_id, t in self._active_threads.items() if t.is_alive()]
        cancelled = []
        for j_id in active_ids:
            try:
                cancelled.append(self.cancel_job(j_id))
            except Exception:
                pass
        return cancelled

    def cancel_job(self, job_id: str) -> JobRecord:
        with self._lock:
            job = self.store.get_job(job_id)
            if job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.INTERRUPTED):
                return job  # Idempotent cancel

            job.status = JobStatus.CANCELLING
            self.store.save_job(job)

            evt = self._cancel_flags.get(job_id)
            if evt:
                evt.set()
            # If paused, unpause so it can exit
            pevt = self._pause_events.get(job_id)
            if pevt:
                pevt.set()

            return job

    def pause_job(self, job_id: str, is_user: bool = True) -> JobRecord:
        with self._lock:
            job = self.store.get_job(job_id)
            if job.operation != "scan":
                raise Conflict("仅扫描发现任务支持暂停操作")
            if job.status != JobStatus.RUNNING:
                return job

            pevt = self._pause_events.get(job_id)
            if pevt:
                pevt.clear()
            job.status = JobStatus.PAUSED
            self.store.save_job(job)

            if is_user:
                self._user_paused[job.session_id] = True
            return job

    def resume_job(self, job_id: str, is_user: bool = True) -> JobRecord:
        with self._lock:
            job = self.store.get_job(job_id)
            if job.status != JobStatus.PAUSED:
                return job

            if is_user:
                self._user_paused.pop(job.session_id, None)

            # If internal lease still holds pause, do not unpause
            leases = self._pause_leases.get(job.session_id, set())
            if leases:
                return job

            pevt = self._pause_events.get(job_id)
            if pevt:
                pevt.set()
            job.status = JobStatus.RUNNING
            self.store.save_job(job)
            return job

    def acquire_pause_lease(self, session_id: str, lease_holder: str) -> None:
        """Internal pause lease (e.g. for preview or execution)."""
        with self._lock:
            leases = self._pause_leases.setdefault(session_id, set())
            leases.add(lease_holder)
            # Find running scan in session and pause it
            for j_id, pevt in self._pause_events.items():
                if j_id.startswith("job_scan_"):
                    try:
                        j = self.store.get_job(j_id)
                        if j.session_id == session_id and j.status == JobStatus.RUNNING:
                            pevt.clear()
                            j.status = JobStatus.PAUSED
                            self.store.save_job(j)
                    except RecordNotFound:
                        pass

    def release_pause_lease(self, session_id: str, lease_holder: str) -> None:
        """Release pause lease; resumes scan if user didn't explicitly pause."""
        with self._lock:
            leases = self._pause_leases.get(session_id, set())
            leases.discard(lease_holder)
            if not leases and not self._user_paused.get(session_id):
                for j_id, pevt in self._pause_events.items():
                    if j_id.startswith("job_scan_"):
                        try:
                            j = self.store.get_job(j_id)
                            if j.session_id == session_id and j.status == JobStatus.PAUSED:
                                pevt.set()
                                j.status = JobStatus.RUNNING
                                self.store.save_job(j)
                        except RecordNotFound:
                            pass

    def shutdown(self, timeout: float = 5.0) -> None:
        """Gracefully interrupt all running jobs on process exit."""
        with self._lock:
            for j_id, evt in self._cancel_flags.items():
                evt.set()
            for pevt in self._pause_events.values():
                pevt.set()

        start = time.monotonic()
        for t in list(self._active_threads.values()):
            remaining = max(0.1, timeout - (time.monotonic() - start))
            t.join(timeout=remaining)
