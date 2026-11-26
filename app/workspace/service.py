from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
import threading
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from app.workspace.scanner import EvidenceError, inspect_candidate, refine_scan, scan_workspace, validate_root
from app.workspace.plan_content import ContentBudget, bind_directory, managed_binding, valid_binding, CARGO_FORMAT
from app.workspace.evidence_io import EvidenceReadBudget


class Conflict(EvidenceError):
    pass


class RecordNotFound(EvidenceError):
    pass


class WorkspaceService:
    def __init__(self, db_path: str | Path, recycler=None):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.recycler = recycler or self._recycle
        self._scan_slots = threading.BoundedSemaphore(2)
        self._plan_slot = threading.Lock()
        from app.workspace.builds import BuildRegistry
        self.build_registry = BuildRegistry(self.db_path)
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS documents (id TEXT PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL)")
            # A previous process may have stopped between OS mutation and its receipt.
            for row in conn.execute("SELECT id, data FROM documents WHERE kind='plan'").fetchall():
                plan = json.loads(row[1])
                if plan["status"] == "EXECUTING":
                    for item in plan["items"]:
                        if item["status"] == "MOVING":
                            item.update(status="UNKNOWN", error="上次执行中断，需手动核验回收站；不会自动重试")
                    plan.update(status="PAUSED", pause_requested=False)
                    self._save(conn, plan)
            self.build_registry.recover_cleanup(conn)
        from app.workspace.jobs import ScanJobs
        self.scan_jobs = ScanJobs(self)
        from app.workspace.review_sessions import ReviewSessions
        self.review_sessions = ReviewSessions(self)
        from app.workspace.assistant_jobs import AssistantJobs
        self.assistant_jobs = AssistantJobs(self)
        from app.workspace.package_analysis import PackageJobs
        self.package_jobs = PackageJobs(self)

    def close(self):
        self.assistant_jobs.close()
        self.package_jobs.close()
        self.scan_jobs.close()

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.db_path, timeout=20)
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _recycle(path: str):
        from app.workspace.recycle import recycle
        return recycle(path)

    @staticmethod
    def _save(conn, doc):
        doc["updated_at"] = time.time()
        conn.execute("INSERT INTO documents VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                     (doc["id"], doc["kind"], json.dumps(doc, ensure_ascii=False)))

    @staticmethod
    def _load(conn, doc_id, kind):
        row = conn.execute("SELECT data FROM documents WHERE id=? AND kind=?", (doc_id, kind)).fetchone()
        if not row:
            raise RecordNotFound("记录不存在，可能已更换数据目录或清除了历史记录")
        return json.loads(row[0])

    def get(self, doc_id, kind="plan"):
        with self.connection() as conn:
            return self._load(conn, doc_id, kind)

    def recent_plans(self, limit=20):
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT data FROM documents WHERE kind='plan' "
                "ORDER BY json_extract(data, '$.updated_at') DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self.public(json.loads(row[0])) for row in rows]

    @staticmethod
    def public(doc):
        return {key: value for key, value in doc.items() if key != "approval_hash"}

    def scan_document(self, root, control=None, *, source_scan_id=None, candidate_id=None):
        start = time.perf_counter()
        while not self._scan_slots.acquire(timeout=0.1):
            if control:
                control.checkpoint()
        try:
            if source_scan_id:
                from app.workspace.progress import ScanControl
                source = self.get(source_scan_id, 'scan')
                if validate_root(root) != Path(source['root']):
                    raise EvidenceError('继续检查不能更换工作区')
                control = control or ScanControl()
                result = (refine_scan(source, candidate_id, control, registry=self.build_registry) if candidate_id
                          else scan_workspace(root, control, registry=self.build_registry, seed=source))
                for field in ('id', 'kind', 'updated_at', 'latency_ms'):
                    result.pop(field, None)
            else:
                result = scan_workspace(root, control, registry=self.build_registry)
            doc = {"id": uuid4().hex, "kind": "scan", **result}
        finally:
            self._scan_slots.release()
        doc["latency_ms"] = round((time.perf_counter() - start) * 1000, 2)
        return doc

    def scan(self, root):
        doc = self.scan_document(root)
        with self.connection() as conn:
            self._save(conn, doc)
        return doc

    def create_plan(self, scan_id, candidate_ids):
        with self._plan_slot:
            return self._create_plan(scan_id, candidate_ids)

    def _create_plan(self, scan_id, candidate_ids):
        if not candidate_ids or len(candidate_ids) > 500 or len(candidate_ids) != len(set(candidate_ids)):
            raise EvidenceError("请选择不重复的候选项")
        scan = self.get(scan_id, "scan")
        by_id = {c["candidate_id"]: c for c in scan["candidates"]}
        selected = []
        for candidate_id in candidate_ids:
            candidate = by_id.get(candidate_id)
            if not candidate or not candidate["eligible"] or not candidate.get('size_exact', True):
                raise EvidenceError("该候选项证据不足，不能进入执行计划")
            selected.append(candidate)
        budget = ContentBudget()
        root = validate_root(scan['root'])
        items = []
        for candidate in selected:
            binding = (managed_binding(candidate['owned_build_digest']) if candidate.get('owned_build_digest')
                       else bind_directory(root, Path(candidate['path']), candidate['fingerprint'], budget))
            items.append({**candidate, 'content_binding': binding, "status": "PENDING"})
        doc = {"id": uuid4().hex, "kind": "plan", "scan_id": scan_id,
               "root": scan["root"], "status": "DRAFT", "items": items,
               "pause_requested": False, "created_at": time.time(),
               "expires_at": time.time() + 1800}
        with self.connection() as conn:
            self._save(conn, doc)
        return doc

    @staticmethod
    def _require_content_bindings(plan):
        if any(item['status'] == 'PENDING' and not valid_binding(item.get('content_binding')) for item in plan['items']):
            raise Conflict('旧计划缺少有效的内容核验，请重新生成计划预览后确认')

    def approve(self, plan_id, approved):
        token = secrets.token_urlsafe(32)
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan = self._load(conn, plan_id, "plan")
            if plan["status"] not in {"DRAFT", "APPROVED", "PAUSED"}:
                raise Conflict("该计划不能再次审批")
            if plan["expires_at"] < time.time():
                raise Conflict("计划已过期，请重新扫描")
            if approved:
                self._require_content_bindings(plan)
            plan["status"] = "APPROVED" if approved else "REJECTED"
            plan["approval_hash"] = hashlib.sha256(token.encode()).hexdigest() if approved else ""
            plan["pause_requested"] = False
            self._save(conn, plan)
        return {"plan": self.public(plan), "approval_token": token if approved else None}

    def control(self, plan_id, action):
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan = self._load(conn, plan_id, "plan")
            if action == "pause" and plan["status"] == "EXECUTING":
                plan["pause_requested"] = True
            elif action == "cancel" and plan["status"] in {"DRAFT", "APPROVED", "PAUSED"}:
                plan["status"] = "CANCELLED"
                plan["approval_hash"] = ""
            else:
                raise Conflict("当前状态不支持该操作；执行中可请求暂停")
            self._save(conn, plan)
        return self.public(plan)

    def _update_item(self, plan_id, index, *, owned_status=None, **changes):
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan = self._load(conn, plan_id, "plan")
            plan["items"][index].update(changes)
            if owned_status:
                self.build_registry.finish_in(conn, plan['items'][index]['path'], owned_status)
            self._save(conn, plan)

    def execute(self, plan_id, token):
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan = self._load(conn, plan_id, "plan")
            if not token or not secrets.compare_digest(plan.get("approval_hash", ""), hashlib.sha256(token.encode()).hexdigest()):
                raise Conflict("执行凭证不匹配，请重新确认计划")
            if plan["status"] in {"COMPLETED", "COMPLETED_WITH_ISSUES"}:
                return self.public(plan)  # Lost response / duplicate confirmation: no second side effect.
            if plan["status"] != "APPROVED" or plan["expires_at"] < time.time():
                raise Conflict("计划未确认、正在执行或已经过期")
            self._require_content_bindings(plan)
            plan["status"] = "EXECUTING"
            self._save(conn, plan)
        try:
            root = validate_root(plan["root"])
            content_budget = ContentBudget()
            evidence_budget = EvidenceReadBudget()
            for index, item in enumerate(plan["items"]):
                current = self.get(plan_id)
                if current["pause_requested"]:
                    with self.connection() as conn:
                        current["status"] = "PAUSED"
                        self._save(conn, current)
                    return self.public(current)
                if item["status"] != "PENDING":
                    continue
                try:
                    live = inspect_candidate(root, Path(item["path"]), registry=self.build_registry, evidence_budget=evidence_budget)
                    if not live["eligible"] or live["fingerprint"] != item["fingerprint"] or live["context"] != item["context"]:
                        raise EvidenceError("文件或项目证据已变化，请重新扫描")
                    binding = item['content_binding']
                    if binding['format'] == CARGO_FORMAT:
                        if not live.get('owned_build_digest') or managed_binding(live['owned_build_digest']) != binding:
                            raise EvidenceError('受管理产物内容记录已变化，请重新检查')
                    elif bind_directory(root, Path(item['path']), live['fingerprint'], content_budget) != binding:
                        raise EvidenceError('文件内容与计划预览不一致，请重新检查')
                    with self.connection() as conn:
                        conn.execute('BEGIN IMMEDIATE')
                        latest = self._load(conn, plan_id, 'plan')
                        if latest['pause_requested']:
                            latest['status'] = 'PAUSED'
                            self._save(conn, latest)
                            return self.public(latest)
                        if item.get('owned_build_digest'):
                            self.build_registry.claim_cleanup(conn, item['path'], item['owned_build_digest'])
                        latest['items'][index]['status'] = 'MOVING'
                        self._save(conn, latest)
                except (OSError, ValueError) as exc:
                    limited=getattr(exc,'reason_code','') in {'EVIDENCE_FILE_LIMIT','EVIDENCE_TOTAL_LIMIT'}
                    self._update_item(plan_id, index, status="RETAINED_LIMIT" if limited else "STALE", error=str(exc))
                    continue
                try:
                    receipt = self.recycler(item["path"])
                    # A successful OS receipt plus an absent source is required.
                    if Path(item["path"]).exists():
                        raise EvidenceError("操作返回后源路径仍存在，需手动核验")
                except Exception as exc:
                    self._update_item(plan_id, index, owned_status='UNKNOWN' if item.get('owned_build_digest') else None,
                                      status="UNKNOWN", error=f"执行未取得完整回执，不自动重试：{exc}")
                else:
                    self._update_item(plan_id, index, owned_status='MOVED' if item.get('owned_build_digest') else None,
                                      status="MOVED_TO_TRASH", moved_at=time.time(), recycle_receipt=receipt)
        except Exception as exc:
            with self.connection() as conn:
                current = self._load(conn, plan_id, "plan")
                current.update(status="PAUSED", error=str(exc))
                self._save(conn, current)
            raise
        with self.connection() as conn:
            current = self._load(conn, plan_id, "plan")
            current["status"] = "COMPLETED" if all(i["status"] == "MOVED_TO_TRASH" for i in current["items"]) else "COMPLETED_WITH_ISSUES"
            self._save(conn, current)
        return self.public(current)
