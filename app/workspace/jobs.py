"""Durable, bounded scan jobs for the single-process local service."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import threading
import time
from uuid import UUID, uuid4

from app.workspace.progress import ScanCancelled, ScanControl
from app.workspace.scanner import MAX_ENTRIES, validate_root
from app.workspace.service import Conflict

ACTIVE = {"QUEUED", "RUNNING", "CANCELLING"}


class ScanJobs:
    def __init__(self, service):
        self.service = service
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="workspace-scan")
        self.lock = threading.Lock()
        self.events = {}
        self.closed = False
        with service.connection() as conn:
            for row in conn.execute("SELECT data FROM documents WHERE kind='scan_job'").fetchall():
                job = json.loads(row[0])
                if job["status"] in ACTIVE:
                    job.update(status="INTERRUPTED", finished_at=time.time(),
                               error="服务已重新启动，上次检查未完成，请重新检查")
                    service._save(conn, job)

    def start(self, raw_root, request_id=None, *, source_scan_id=None, candidate_id=None):
        root = Path(os.path.abspath(raw_root))
        job_id = "scanjob_" + (UUID(str(request_id)).hex if request_id else uuid4().hex)
        with self.lock, self.service.connection() as conn:
            if self.closed:
                raise Conflict("服务正在退出，请稍后重新连接")
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT data FROM documents WHERE id=? AND kind='scan_job'", (job_id,)).fetchone()
            if row:
                existing = json.loads(row[0])
                if Path(existing["root"]) != root:
                    raise Conflict("同一任务请求不能更换工作区")
                if (existing.get('source_scan_id'), existing.get('candidate_id')) != (source_scan_id, candidate_id):
                    raise Conflict('同一任务请求不能更换深入检查范围')
                return existing
            count = conn.execute(
                "SELECT count(*) FROM documents WHERE kind='scan_job' "
                "AND json_extract(data, '$.status') IN ('QUEUED','RUNNING','CANCELLING')"
            ).fetchone()[0]
            if count >= 8:
                raise Conflict("等待检查的任务过多，请取消已有任务或稍后重试")
            root = validate_root(root)
            if candidate_id and not source_scan_id:
                raise Conflict('深入检查必须指定已有扫描记录')
            if source_scan_id:
                source = self.service._load(conn, source_scan_id, 'scan')
                if Path(source['root']) != root:
                    raise Conflict('继续检查不能更换工作区')
                if candidate_id and not any(c['candidate_id'] == candidate_id for c in source['candidates']):
                    raise Conflict('候选项不属于该扫描记录')
            control = ScanControl(max_entries=MAX_ENTRIES)
            job = {"id": job_id, "kind": "scan_job", "root": str(root),
                   "status": "QUEUED", "created_at": time.time(),
                   "progress": dict(control.progress), "result_id": None}
            job.update(source_scan_id=source_scan_id, candidate_id=candidate_id)
            self.service._save(conn, job)
            self.events[job_id] = control.cancelled
        # The job is committed before any worker can read it.
        with self.lock:
            if self.closed:
                control.cancelled.set()
                self._finish(job_id, "CANCELLED")
                self.events.pop(job_id, None)
                job = self.get(job_id)
            else:
                try:
                    self.executor.submit(self._run, job_id, control)
                except RuntimeError as exc:
                    self.events.pop(job_id, None)
                    self._finish(job_id, "FAILED", "暂时无法启动检查任务，请重启本地服务")
                    raise Conflict("暂时无法启动检查任务，请重启本地服务") from exc
        return job

    def get(self, job_id):
        return self.service.get(job_id, "scan_job")

    def result(self, job_id):
        job = self.get(job_id)
        if job["status"] != "COMPLETED" or not job.get("result_id"):
            raise Conflict("检查尚未完成或已中断，不能使用部分结果生成计划")
        return self.service.get(job["result_id"], "scan")

    def cancel(self, job_id):
        with self.lock, self.service.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self.service._load(conn, job_id, "scan_job")
            if job["status"] in ACTIVE:
                job["status"] = "CANCELLING"
                event = self.events.get(job_id)
                if event:
                    event.set()
                self.service._save(conn, job)
            return job  # Terminal cancellation is idempotent and preserves completion.

    def _progress(self, job_id, progress):
        with self.service.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self.service._load(conn, job_id, "scan_job")
            if job["status"] != "RUNNING":
                raise ScanCancelled("检查已取消")
            job["progress"] = progress
            self.service._save(conn, job)

    def _finish(self, job_id, status, error=None):
        with self.service.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = self.service._load(conn, job_id, "scan_job")
            if job["status"] not in ACTIVE:
                return
            job.update(status="CANCELLED" if job["status"] == "CANCELLING" else status,
                       finished_at=time.time())
            if error:
                job["error"] = error
            self.service._save(conn, job)

    def _run(self, job_id, control):
        control.callback = lambda progress: self._progress(job_id, progress)
        try:
            with self.service.connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                job = self.service._load(conn, job_id, "scan_job")
                control.checkpoint()
                if job["status"] != "QUEUED":
                    raise ScanCancelled("检查任务已停止")
                job.update(status="RUNNING", started_at=time.time())
                self.service._save(conn, job)
            options = ({'source_scan_id': job['source_scan_id'], 'candidate_id': job.get('candidate_id')}
                       if job.get('source_scan_id') else {})
            result = self.service.scan_document(job["root"], control, **options)
            # Completion and cancellation contend on the same SQLite transaction.
            # Cancelled scans never publish a partial or orphaned scan result.
            with self.service.connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                job = self.service._load(conn, job_id, "scan_job")
                control.checkpoint()
                if job["status"] != "RUNNING":
                    raise ScanCancelled("检查已取消")
                self.service._save(conn, result)
                job.update(status="COMPLETED", result_id=result["id"], finished_at=time.time(),
                           progress={**control.progress, "phase": "completed"})
                self.service._save(conn, job)
        except ScanCancelled:
            self._finish(job_id, "CANCELLED")
        except Exception as exc:
            self._finish(job_id, "FAILED", str(exc))
        finally:
            with self.lock:
                self.events.pop(job_id, None)

    def close(self):
        with self.lock:
            self.closed = True
            for event in self.events.values():
                event.set()
        # Queued workers run just long enough to persist their cancelled state.
        self.executor.shutdown(wait=True)
