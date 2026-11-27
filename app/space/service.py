"""Central SpaceService managing sessions, scanning, policies, and queries."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import string
import threading
import time
from typing import Optional
from uuid import uuid4

from app.space.jobs import SpaceJobManager
from app.space.models import (
    Conflict,
    CoverageStatus,
    JobRecord,
    NodeKind,
    PolicyRecord,
    RecordNotFound,
    Session,
    ValidationError,
)
from app.space.paths import (
    get_file_or_root_identity,
    get_volume_identity,
    get_volume_info,
    normalize_root_path,
)
from app.space.plans import SpacePlanManager
from app.space.scanner import SpaceScanner
from app.space.recognizers import PurposeRecognizer
from app.space.sources import NativeDirectorySource
from app.space.store import SpaceStore


class SpaceService:
    """Core domain service for general space management."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "space.sqlite"
        self.store = SpaceStore(self.db_path)
        self.job_manager = SpaceJobManager(self.store)
        self.scanner = SpaceScanner(self.store, NativeDirectorySource(), runtime_dirs=[self.data_dir])
        self.recognizer = PurposeRecognizer(self.store)
        self.plan_manager = SpacePlanManager(self.store, runtime_dirs=[self.data_dir])
        from app.analysis.service import AnalysisService
        self.analysis_service = AnalysisService(self.store, runtime_dirs=[self.data_dir])
        self._purge_stop = threading.Event()
        self._purge_wake = threading.Event()
        self._purge_thread = threading.Thread(
            target=self._purge_worker_loop, name="SpacePurgeWorker", daemon=True
        )
        self._purge_thread.start()
        if self.store.has_pending_deleted_sessions():
            self._purge_wake.set()

    def _purge_worker_loop(self) -> None:
        while not self._purge_stop.is_set():
            self._purge_wake.wait(timeout=5.0)
            if self._purge_stop.is_set():
                break
            self._purge_wake.clear()
            while not self._purge_stop.is_set():
                try:
                    more = self.store.purge_deleted_session_chunk(batch_size=15000)
                except Exception:
                    break
                if not more:
                    break
                # Brief yield between chunks so foreground reads/scans stay snappy
                self._purge_stop.wait(0.02)

    def close(self) -> None:
        """Shutdown service, interrupt running jobs and background purge worker."""
        self._purge_stop.set()
        self._purge_wake.set()
        self.job_manager.shutdown(timeout=3.0)
        if self._purge_thread.is_alive():
            self._purge_thread.join(timeout=1.0)
        self.store.close()

    # 1. Volume enumeration
    @staticmethod
    def list_volumes() -> list[dict]:
        volumes = []
        if os.name == "nt":
            is_admin = False
            try:
                is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
            except Exception:
                pass

            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            for letter in string.ascii_uppercase:
                if bitmask & 1:
                    drive = f"{letter}:\\"
                    try:
                        usage = shutil.disk_usage(drive)
                        vol_info = get_volume_info(Path(drive))
                        vol_type = ctypes.windll.kernel32.GetDriveTypeW(drive)
                        # DRIVE_FIXED = 3, DRIVE_REMOVABLE = 2, DRIVE_REMOTE = 4
                        is_fixed = (vol_type == 3)
                        fs_name = vol_info.get("fs_name", "UNKNOWN")
                        volumes.append({
                            "drive": drive,
                            "label": f"本地磁盘 ({letter}:)",
                            "is_fixed": is_fixed,
                            "total_bytes": usage.total,
                            "free_bytes": usage.free,
                            "used_bytes": usage.used,
                            "volume_identity": vol_info.get("identity") or f"dev_{letter}",
                            "file_system": fs_name,
                            "is_admin": is_admin,
                            "usn_supported": (fs_name == "NTFS" and is_admin),
                            "supported": is_fixed,
                        })
                    except Exception:
                        pass
                bitmask >>= 1
        else:
            try:
                usage = shutil.disk_usage("/")
                volumes.append({
                    "drive": "/",
                    "label": "Root Filesystem",
                    "is_fixed": True,
                    "total_bytes": usage.total,
                    "free_bytes": usage.free,
                    "used_bytes": usage.used,
                    "volume_identity": "root_posix",
                    "supported": True,
                })
            except Exception:
                pass
        return volumes

    # 2. Session creation & retrieval
    def create_session(
        self,
        request_id: str,
        root_path: str,
        goal_bytes: Optional[int] = None
    ) -> Session:
        norm_path = normalize_root_path(root_path)
        vol_id = get_volume_identity(norm_path)
        root_id = get_file_or_root_identity(norm_path)

        session_id = f"sess_{uuid4().hex[:12]}"
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # Default exclusions: app data dir, WAL, runtime temp
        default_excludes = [
            ".runtime",
            "space.sqlite",
            "space.sqlite-wal",
            "space.sqlite-shm",
            "workspace.sqlite",
        ]
        # Inherit persistent keep rules from the most recent session of the same root_path
        default_keep = self.store.get_latest_keep_paths_for_root(str(norm_path))

        session = Session(
            id=session_id,
            root_path=str(norm_path),
            volume_identity=vol_id,
            root_identity=root_id,
            goal_bytes=goal_bytes,
            policy_revision=1,
            created_at=now_iso,
            updated_at=now_iso,
        )
        policy = PolicyRecord(
            session_id=session_id,
            revision=1,
            exclude_scan=default_excludes,
            keep=default_keep,
            updated_at=now_iso,
        )
        self.store.create_session(session, policy)
        return session

    def get_session(self, session_id: str) -> Session:
        return self.store.get_session(session_id)

    def list_sessions(self) -> list[Session]:
        return self.store.list_sessions()

    def list_sessions_summary(self) -> list[dict]:
        sessions = self.store.list_sessions()
        plan_counts = self.store.count_executed_plans_by_session()
        results = []
        for s in sessions:
            gen = self.store.get_latest_generation(s.id)
            ov = self.store.get_overview(s.id, gen) if gen > 0 else {}
            results.append({
                "id": s.id,
                "root_path": s.root_path,
                "volume_identity": s.volume_identity,
                "created_at": s.created_at,
                "updated_at": s.updated_at,
                "latest_generation": gen,
                "logical_bytes": ov.get("logical_bytes", 0),
                "allocated_bytes": ov.get("allocated_bytes"),
                "total_files": ov.get("total_files", 0),
                "total_dirs": ov.get("total_dirs", 0),
                "units_count": ov.get("units_count", 0),
                "coverage_status": ov.get("coverage_status", "PARTIAL"),
                "plans_count": plan_counts.get(s.id, 0),
            })
        return results

    def delete_session(self, session_id: str) -> None:
        self.store.get_session(session_id)
        active = [j for j in self.job_manager.list_active_jobs() if j.session_id == session_id]
        if active:
            raise Conflict("该会话尚有后台任务正在运行，请先终止任务")
        self.store.mark_session_deleted(session_id)
        self._purge_wake.set()

    def _estimate_scan_scope(self, root_path: str, exclude_session_id: Optional[str] = None) -> Optional[dict]:
        """Fast pre-scan estimate without extra disk traversal: history baseline -> drive used bytes."""
        baseline = self.store.get_scan_baseline(root_path, exclude_session_id=exclude_session_id)
        if baseline:
            return baseline
        try:
            resolved = Path(root_path).resolve()
            if resolved.parent == resolved:
                usage = shutil.disk_usage(resolved)
                if usage.used > 0:
                    return {
                        "basis": "volume_used",
                        "estimated_entries": None,
                        "estimated_logical_bytes": None,
                        "estimated_allocated_bytes": int(usage.used),
                    }
        except Exception:
            pass
        return None

    # 3. Scanning Jobs
    def start_scan_job(
        self,
        session_id: str,
        request_id: str,
        mode: str = "full_metadata",
    ) -> JobRecord:
        session = self.store.get_session(session_id)
        policy = self.store.get_policy(session_id)
        latest_gen = self.store.get_latest_generation(session_id)
        new_gen = latest_gen + 1

        # Stable client payload for idempotency: exclude server-assigned generation
        # so identical retries with the same request_id return the original job instead of 409.
        payload = {"mode": mode, "root_path": session.root_path}
        estimate = self._estimate_scan_scope(session.root_path, exclude_session_id=session_id)

        def run_scan(is_cancelled, is_paused, on_progress=None):
            return self.scanner.scan(
                session_id=session_id,
                generation=new_gen,
                root_path=Path(session.root_path),
                mode=mode,
                exclude_scan=policy.exclude_scan,
                keep_paths=policy.keep,
                is_cancelled=is_cancelled,
                is_paused=is_paused,
                on_progress=on_progress,
                estimate=estimate,
            )

        return self.job_manager.start_job(
            session_id=session_id,
            request_id=request_id,
            operation="scan",
            payload=payload,
            target_fn=run_scan,
            generation=new_gen,
        )

    def get_job(self, job_id: str) -> JobRecord:
        return self.store.get_job(job_id)

    def get_job_by_request(
        self,
        session_id: str,
        request_id: str,
        operation: Optional[str] = None,
    ) -> JobRecord:
        # Validate that session exists; raises RecordNotFound if not found
        self.store.get_session(session_id)
        job = self.store.find_job_by_request(session_id, request_id)
        if not job:
            raise RecordNotFound(f"任务不存在: session_id={session_id}, request_id={request_id}")
        if operation and job.operation != operation:
            raise Conflict(f"任务操作类型不匹配: 期望 '{operation}', 实际为 '{job.operation}'")
        return job

    def list_active_jobs(self) -> list[JobRecord]:
        return self.job_manager.list_active_jobs()

    def cancel_all_jobs(self) -> list[JobRecord]:
        return self.job_manager.cancel_all_jobs()

    def start_recognition_job(
        self,
        session_id: str,
        request_id: str,
        mode: str = "semantic_boundary",
        generation: Optional[int] = None,
    ) -> JobRecord:
        gen = generation if generation is not None else self.store.get_latest_generation(session_id)
        payload = {"mode": mode, "generation": gen}

        def run_rec(is_cancelled, is_paused, on_progress=None):
            return self.recognizer.run_recognition(
                session_id=session_id,
                generation=gen,
                mode=mode,
                is_cancelled=is_cancelled,
                on_progress=on_progress,
            )

        return self.job_manager.start_job(
            session_id=session_id,
            request_id=request_id,
            operation="recognition",
            payload=payload,
            target_fn=run_rec,
            generation=gen,
        )

    def query_units(
        self,
        session_id: str,
        generation: Optional[int] = None,
        offset: int = 0,
        limit: int = 50,
        category: Optional[str] = None,
        query: Optional[str] = None,
        converge_projects: bool = False,
    ) -> dict:
        self.store.get_session(session_id)
        gen = generation if generation is not None else self.store.get_latest_generation(session_id)

        clean_cat = category.strip().lower() if category else None
        if clean_cat in ("", "all"):
            clean_cat = None
        clean_q = query.strip().lower() if query else ""

        # Fast SQL-pushed path for flat queries (converge_projects=False)
        if not converge_projects:
            flat = self.store.query_flat_units(
                session_id,
                gen,
                offset=offset,
                limit=limit,
                category=clean_cat,
                query_text=clean_q or None,
            )
            return {
                "units": flat["units"],
                "total_count": flat["total_count"],
                "top_level_count": flat["raw_units_count"],
                "raw_units_count": flat["raw_units_count"],
                "category_counts": flat["category_counts"],
                "converged": False,
            }

        all_units = self.store.list_enriched_units(session_id, gen)

        # Build project convergence hierarchy in O(N * path_depth) using hash prefix lookups
        project_units = [u for u in all_units if u["category"] == "project" and u["norm_path_key"]]
        project_units_by_depth = sorted(
            project_units,
            key=lambda u: (u["norm_path_key"].count("/"), u["id"]),
        )
        top_projects: list[dict] = []
        top_project_by_key: dict[str, dict] = {}
        top_project_by_node_id: dict[int, dict] = {}

        def _find_ancestor_dict(norm_key: str, lookup: dict[str, dict]) -> Optional[dict]:
            if not norm_key or not lookup:
                return None
            idx = norm_key.find("/")
            while idx != -1:
                owner = lookup.get(norm_key[:idx])
                if owner is not None:
                    return owner
                idx = norm_key.find("/", idx + 1)
            return None

        for pu in project_units_by_depth:
            pkey = pu["norm_path_key"]
            if _find_ancestor_dict(pkey, top_project_by_key) is not None:
                continue
            cloned = {
                **pu,
                "derived_units": [],
                "derived_count": 0,
                "derived_logical_bytes": 0,
                "derived_allocated_bytes": None,
            }
            top_projects.append(cloned)
            top_project_by_key[pkey] = cloned
            top_project_by_node_id[pu["node_id"]] = cloned

        standalone_non_projects: list[dict] = []
        derived_candidates_by_proj: dict[int, list[dict]] = {p["node_id"]: [] for p in top_projects}

        for u in all_units:
            if u["category"] == "project":
                continue
            ev_parent_nid = (u.get("evidence") or {}).get("parent_project_node_id")
            owner = top_project_by_node_id.get(ev_parent_nid) if ev_parent_nid else None
            if owner is None:
                owner = _find_ancestor_dict(u["norm_path_key"], top_project_by_key)
            if owner is not None:
                derived_candidates_by_proj[owner["node_id"]].append(u)
            else:
                standalone_non_projects.append(u)

        for proj in top_projects:
            cands = derived_candidates_by_proj.get(proj["node_id"], [])
            if not cands:
                continue
            by_depth = sorted(cands, key=lambda d: (d["norm_path_key"].count("/"), d["id"]))
            kept: list[dict] = []
            kept_keys: dict[str, dict] = {}
            for d in by_depth:
                dkey = d["norm_path_key"]
                if _find_ancestor_dict(dkey, kept_keys) is not None:
                    continue
                kept.append({k: v for k, v in d.items() if k != "norm_path_key"})
                if dkey:
                    kept_keys[dkey] = d
            kept.sort(key=lambda d: (-int(d["logical_bytes"] or 0), int(d["id"])))
            proj["derived_units"] = kept
            proj["derived_count"] = len(kept)
            proj["derived_logical_bytes"] = sum(int(d["logical_bytes"] or 0) for d in kept)
            if kept and all(d.get("allocated_bytes") is not None for d in kept):
                proj["derived_allocated_bytes"] = sum(int(d["allocated_bytes"] or 0) for d in kept)

        converged_top = top_projects + standalone_non_projects
        converged_top.sort(key=lambda u: (-int(u["logical_bytes"] or 0), int(u["id"])))

        category_counts: dict[str, int] = {}
        if top_projects:
            category_counts["project"] = len(top_projects)
        for u in all_units:
            cat = u["category"]
            if cat == "project":
                continue
            category_counts[cat] = category_counts.get(cat, 0) + 1

        def _matches_query(item: dict) -> bool:
            if not clean_q:
                return True
            if clean_q in (item.get("relative_path") or "").lower():
                return True
            if clean_q in (item.get("name") or "").lower():
                return True
            if clean_q in (item.get("rule_id") or "").lower():
                return True
            for du in item.get("derived_units") or []:
                if clean_q in (du.get("relative_path") or "").lower() or clean_q in (du.get("name") or "").lower():
                    return True
            return False

        is_converged_view = False
        if clean_cat in (None, "project") and not clean_q:
            pool = [u for u in converged_top if clean_cat is None or u["category"] == clean_cat]
            is_converged_view = True
        elif clean_cat == "project":
            pool = [u for u in top_projects if _matches_query(u)]
            pool.sort(key=lambda u: (-int(u["logical_bytes"] or 0), int(u["id"])))
            is_converged_view = True
        else:
            pool = [
                u for u in all_units
                if (clean_cat is None or u["category"] == clean_cat) and _matches_query(u)
            ]

        total_count = len(pool)
        sliced = [
            {k: v for k, v in u.items() if k != "norm_path_key"}
            for u in pool[offset : offset + limit]
        ]

        return {
            "units": sliced,
            "total_count": total_count,
            "top_level_count": len(converged_top),
            "raw_units_count": len(all_units),
            "category_counts": category_counts,
            "converged": is_converged_view,
        }

    def list_units(
        self,
        session_id: str,
        generation: Optional[int] = None,
        offset: int = 0,
        limit: int = 50,
        category: Optional[str] = None,
        query: Optional[str] = None,
        converge_projects: bool = False,
    ) -> list[dict]:
        res = self.query_units(
            session_id=session_id,
            generation=generation,
            offset=offset,
            limit=limit,
            category=category,
            query=query,
            converge_projects=converge_projects,
        )
        return res["units"]

    def cancel_job(self, job_id: str) -> JobRecord:
        return self.job_manager.cancel_job(job_id)

    def pause_job(self, job_id: str) -> JobRecord:
        return self.job_manager.pause_job(job_id)

    def resume_job(self, job_id: str) -> JobRecord:
        return self.job_manager.resume_job(job_id)

    # 4. Overview & Entry Queries
    def get_overview(self, session_id: str, generation: Optional[int] = None) -> dict:
        session = self.store.get_session(session_id)
        gen = generation if generation is not None else self.store.get_latest_generation(session_id)
        overview = self.store.get_overview(session_id, gen)
        overview["session_id"] = session.id
        overview["root_path"] = session.root_path
        overview["volume_identity"] = session.volume_identity
        overview["policy_revision"] = session.policy_revision
        overview["goal_bytes"] = session.goal_bytes
        return overview

    def list_entries(
        self,
        session_id: str,
        generation: Optional[int] = None,
        parent_id: Optional[int] = None,
        kind_filter: Optional[str] = None,
        sort_by: str = "size_desc",
        cursor: Optional[str] = None,
        limit: int = 50,
        query: Optional[str] = None,
    ) -> tuple[list[dict], Optional[str]]:
        gen = generation if generation is not None else self.store.get_latest_generation(session_id)
        return self.store.list_entries_page(
            session_id=session_id,
            generation=gen,
            parent_id=parent_id,
            kind_filter=kind_filter,
            sort_by=sort_by,
            cursor=cursor,
            limit=limit,
            query_text=query,
        )

    # 5. Policy Updates
    def update_policy(
        self,
        session_id: str,
        expected_revision: int,
        add_exclude: list[str] = (),
        remove_exclude: list[str] = (),
        add_keep: list[str] = (),
        remove_keep: list[str] = (),
    ) -> PolicyRecord:
        curr = self.store.get_policy(session_id)
        new_exclude = [x for x in curr.exclude_scan if x not in remove_exclude]
        for item in add_exclude:
            if item not in new_exclude:
                new_exclude.append(item)

        new_keep = [x for x in curr.keep if x not in remove_keep]
        for item in add_keep:
            if item not in new_keep:
                new_keep.append(item)

        return self.store.update_policy(
            session_id=session_id,
            expected_revision=expected_revision,
            new_exclude=new_exclude,
            new_keep=new_keep,
        )

    # 6. Plans, Approval, and Execution (M3)
    def create_preview_job(
        self,
        session_id: str,
        request_id: str,
        generation: int,
        node_ids: list[int],
        policy_revision: int,
        budget_gib: Optional[int] = None,
        background: bool = False,
    ) -> dict:
        def prepare_preview(is_cancelled=None, is_paused=None, on_progress=None):
            return self.plan_manager.prepare_preview(
                session_id=session_id,
                generation=generation,
                node_ids=node_ids,
                policy_revision=policy_revision,
                on_pause_lease=self.job_manager.acquire_pause_lease,
                on_release_lease=self.job_manager.release_pause_lease,
                budget_gib=budget_gib,
                is_cancelled=is_cancelled,
                on_progress=on_progress,
            )

        def preview_metrics(plan):
            return {
                "plan_id": plan.id,
                "session_id": plan.session_id,
                "status": plan.status.value,
                "total_items": plan.total_items,
                "total_bytes": plan.total_bytes,
                "expires_at": plan.expires_at,
                "content_budget_bytes": plan.content_budget_bytes,
                "verification_mode": plan.verification_mode,
            }

        def complete_preview(prepared, job):
            plan, items = prepared
            completed = replace(job, metrics=preview_metrics(plan))
            self.store.create_plan(plan, items, completed_job=completed)

        if background:
            payload = {
                "generation": generation,
                "node_ids": sorted(node_ids),
                "policy_revision": policy_revision,
                "budget_gib": budget_gib,
            }
            job = self.job_manager.start_job(
                session_id=session_id,
                request_id=request_id,
                operation="preview",
                payload=payload,
                target_fn=prepare_preview,
                generation=generation,
                persist_completion=complete_preview,
            )
            return {
                "job_id": job.id,
                "id": job.id,
                "status": job.status.value,
                "session_id": job.session_id,
                "operation": job.operation,
            }
        plan, items = prepare_preview()
        self.store.create_plan(plan, items)
        return preview_metrics(plan)

    def list_session_plans(self, session_id: str, limit: int = 20) -> list[dict]:
        session = self.store.get_session(session_id)
        plans = self.store.list_plans_for_session(session_id, limit=limit)
        results = []
        for plan in plans:
            items = self.store.get_plan_items(plan.id)
            if plan.status.value == "DRAFT" and not any(it.status.value != "PENDING" for it in items):
                continue
            results.append({
                "id": plan.id,
                "session_id": plan.session_id,
                "root_path": session.root_path,
                "generation": plan.generation,
                "policy_revision": plan.policy_revision,
                "status": plan.status.value,
                "total_items": plan.total_items,
                "total_bytes": plan.total_bytes,
                "created_at": plan.created_at,
                "updated_at": plan.updated_at,
                "expires_at": plan.expires_at,
                "content_budget_bytes": plan.content_budget_bytes,
                "verification_mode": plan.verification_mode,
                "items": [
                    {
                        "id": it.id,
                        "node_id": it.node_id,
                        "relative_path": it.relative_path,
                        "kind": it.kind,
                        "size_bytes": it.size_bytes,
                        "status": it.status.value,
                        "error": it.error,
                        "receipt": it.receipt,
                    }
                    for it in items
                ],
            })
        return results

    def get_plan(self, plan_id: str) -> dict:
        plan = self.store.get_plan(plan_id)
        session = self.store.get_session(plan.session_id)
        items = self.store.get_plan_items(plan_id)
        return {
            "id": plan.id,
            "session_id": plan.session_id,
            "root_path": session.root_path,
            "generation": plan.generation,
            "policy_revision": plan.policy_revision,
            "status": plan.status.value,
            "total_items": plan.total_items,
            "total_bytes": plan.total_bytes,
            "expires_at": plan.expires_at,
            "content_budget_bytes": plan.content_budget_bytes,
            "verification_mode": plan.verification_mode,
            "items": [
                {
                    "id": it.id,
                    "node_id": it.node_id,
                    "relative_path": it.relative_path,
                    "kind": it.kind,
                    "size_bytes": it.size_bytes,
                    "status": it.status.value,
                    "error": it.error,
                    "receipt": it.receipt,
                }
                for it in items
            ],
        }

    def approve_plan(self, plan_id: str, request_id: str, expected_revision: int) -> dict:
        return self.plan_manager.approve_plan(plan_id, request_id, expected_revision)

    def execute_plan(
        self,
        plan_id: str,
        request_id: str,
        approval_token: str,
        expected_revision: int,
        simulate_recycler: bool = False,
        background: bool = False,
    ) -> dict:
        def _do_execute(is_cancelled=None):
            return self.plan_manager.execute_plan(
                plan_id, request_id, approval_token, expected_revision, simulate_recycler, is_cancelled=is_cancelled
            )

        if background:
            plan = self.store.get_plan(plan_id)
            payload = {
                "plan_id": plan_id,
                "expected_revision": expected_revision,
                "simulate_recycler": simulate_recycler,
            }
            job = self.job_manager.start_job(
                session_id=plan.session_id,
                request_id=request_id,
                operation="execution",
                payload=payload,
                target_fn=lambda is_cancelled, is_paused: _do_execute(is_cancelled=is_cancelled),
                generation=plan.generation,
            )
            return {
                "job_id": job.id,
                "id": job.id,
                "status": job.status.value,
                "session_id": job.session_id,
                "operation": job.operation,
            }
        return _do_execute()

    def cancel_plan(self, plan_id: str) -> dict:
        plan = self.plan_manager.cancel_plan(plan_id)
        return {"id": plan.id, "status": plan.status.value}

    # 7. Content Understanding and User Draft/Decisions
    def get_node_details(self, session_id: str, node_id: int) -> dict:
        detail = self.analysis_service.get_details(session_id, node_id)
        try:
            policy = self.store.get_policy(session_id)
            rel_norm = str(detail.get("relative_path") or "").replace("\\", "/").strip("/").lower()
            keep_norms = {str(k).replace("\\", "/").strip("/").lower() for k in (policy.keep or [])}
            detail["is_kept_path"] = bool(rel_norm and rel_norm in keep_norms)
            detail["policy_revision"] = policy.revision
        except Exception:
            detail["is_kept_path"] = False
        return detail

    def start_analysis_job(
        self,
        session_id: str,
        request_id: str,
        node_id: int,
        cloud_mode: str = "disabled",
        question: str = "",
        turn=None,
    ) -> JobRecord:
        latest_gen = self.store.get_latest_generation(session_id)
        payload = {
            "node_id": node_id,
            "cloud_mode": cloud_mode,
            "question": question,
        }

        def run_task(is_cancelled, is_paused):
            if is_cancelled():
                return {"node_id": node_id, "status": "CANCELLED"}
            return self.analysis_service.run_explanation(
                session_id=session_id,
                node_id=node_id,
                question=question,
                cloud_authorized=(cloud_mode == "content"),
                turn=turn,
            )

        return self.job_manager.start_job(
            session_id=session_id,
            request_id=request_id,
            operation="analysis",
            payload=payload,
            target_fn=run_task,
            generation=latest_gen,
        )

    def get_draft(self, session_id: str) -> dict:
        self.store.get_session(session_id)
        latest_gen = self.store.get_latest_generation(session_id)
        raw = self.store.get_draft(session_id)
        if not raw:
            return {
                "session_id": session_id,
                "generation": latest_gen,
                "items": [],
                "effective_items_count": 0,
                "effective_bytes": 0,
                "updated_at": "",
            }

        raw_items = raw.get("items") or []
        node_ids = raw.get("node_ids") or []
        # If raw_items is empty but node_ids present, reconstruct
        if not raw_items and node_ids:
            for nid in node_ids:
                try:
                    node = self.store.get_node(nid)
                    size_bytes = node.size_bytes
                    if node.kind == NodeKind.DIR:
                        agg = self.store.get_aggregate(node.id)
                        if agg and agg.logical_bytes is not None:
                            size_bytes = agg.logical_bytes
                    raw_items.append({
                        "node_id": node.id,
                        "relative_path": node.relative_path,
                        "name": node.name,
                        "kind": node.kind.value,
                        "size_bytes": size_bytes,
                        "file_identity": node.file_identity,
                    })
                except Exception:
                    pass

        # Re-associate with latest generation
        decorated = []
        for it in raw_items:
            rel = it.get("relative_path", "")
            current_node = self.store.get_node_by_path(session_id, latest_gen, rel)
            status = "VALID"
            warning = None
            if current_node and current_node.observation_status != "RECYCLED":
                old_ident = it.get("file_identity")
                curr_ident = current_node.file_identity
                if old_ident and curr_ident:
                    if old_ident.get("st_dev") != curr_ident.get("st_dev") or old_ident.get("st_ino") != curr_ident.get("st_ino"):
                        status = "STALE_REPLACED"
                        warning = "文件已被替换，需重新确认"
                node_id = current_node.id
                size_bytes = current_node.size_bytes
                if current_node.kind == NodeKind.DIR:
                    agg = self.store.get_aggregate(current_node.id)
                    if agg and agg.logical_bytes is not None:
                        size_bytes = agg.logical_bytes
                kind = current_node.kind.value
                name = current_node.name
            elif current_node and current_node.observation_status == "RECYCLED":
                status = "MISSING"
                warning = "对象已移入回收站"
                node_id = current_node.id
                size_bytes = it.get("size_bytes", 0)
                kind = current_node.kind.value
                name = current_node.name
            else:
                session = self.store.get_session(session_id)
                disk_path = Path(session.root_path) / rel
                if disk_path.exists():
                    status = "STALE_GENERATION"
                    warning = "扫描版本已更新，请刷新扫描重新关联"
                else:
                    status = "MISSING"
                    warning = "对象已在磁盘上消失"
                node_id = it.get("node_id")
                size_bytes = it.get("size_bytes", 0)
                kind = it.get("kind", "file")
                name = it.get("name", "")
                if size_bytes == 0 and node_id and kind == "dir":
                    try:
                        agg = self.store.get_aggregate(node_id)
                        if agg and agg.logical_bytes is not None:
                            size_bytes = agg.logical_bytes
                    except Exception:
                        pass

            decorated.append({
                "node_id": node_id,
                "relative_path": rel,
                "name": name,
                "kind": kind,
                "size_bytes": size_bytes,
                "status": status,
                "warning": warning,
                "file_identity": it.get("file_identity"),
                "effective": (status == "VALID"),
                "subsumed_by": None,
                "dedup_note": None,
            })

        # Deduplicate parent/child selections
        # Sort by relative_path depth (fewest slashes first, root "" first)
        decorated.sort(key=lambda x: (0 if x["relative_path"] == "" else (x["relative_path"].count("/") + 1)))
        valid_parents = []
        for it in decorated:
            if it["status"] != "VALID":
                it["effective"] = False
                continue
            child_rel = it["relative_path"]
            def _is_descendant(parent_rel: str, child_r: str) -> bool:
                if parent_rel == "":
                    return child_r != ""
                p = parent_rel.rstrip("/") + "/"
                c = child_r.rstrip("/") + "/"
                return c.startswith(p) and c != p

            parent = next((p for p in valid_parents if _is_descendant(p["relative_path"], child_rel)), None)
            if parent:
                it["effective"] = False
                it["subsumed_by"] = parent["relative_path"]
                it["dedup_note"] = f"已由父目录 {parent['relative_path'] or '根目录'} 包含，合并操作避免重复计数"
            else:
                it["effective"] = True
                valid_parents.append(it)

        effective_count = sum(1 for it in decorated if it["effective"])
        effective_bytes = sum(it["size_bytes"] for it in decorated if it["effective"])

        policy = self.store.get_policy(session_id)
        return {
            "session_id": session_id,
            "generation": latest_gen,
            "policy_revision": policy.revision,
            "items": decorated,
            "effective_items_count": effective_count,
            "effective_bytes": effective_bytes,
            "updated_at": raw.get("updated_at", ""),
        }

    def save_decisions(
        self,
        session_id: str,
        request_id: str,
        action: str,
        node_ids: list[int] = (),
    ) -> dict:
        session = self.store.get_session(session_id)
        latest_gen = self.store.get_latest_generation(session_id)

        # Recheck session and generation ownership for every node ID before operations
        if action not in ("deselect", "clear"):
            for nid in node_ids:
                try:
                    node = self.store.get_node(nid)
                except RecordNotFound:
                    raise ValidationError(f"节点 {nid} 不存在")
                if node.session_id != session_id:
                    raise ValidationError(f"节点 {nid} 不属于当前会话 {session_id}")
                if node.generation != latest_gen:
                    raise ValidationError(f"节点 {nid} 属于代际 {node.generation}，不属于当前最新代际 {latest_gen}")
                if action == "select" and node.observation_status == "RECYCLED":
                    raise ValidationError(f"节点 {nid} 已移入回收站，无需重复选择")

        current_draft = self.store.get_draft(session_id)
        existing_ids = set(current_draft.get("node_ids") or []) if current_draft else set()

        if action == "select":
            new_ids = existing_ids.union(node_ids)
        elif action == "deselect":
            new_ids = existing_ids.difference(node_ids)
        elif action == "clear":
            new_ids = set()
        elif action == "keep_path":
            # Add each node's relative path to policy keep list
            policy = self.store.get_policy(session_id)
            current_keep = list(policy.keep)
            for nid in node_ids:
                try:
                    node = self.store.get_node(nid)
                    if node.relative_path not in current_keep:
                        current_keep.append(node.relative_path)
                    self.store.save_user_decision(session_id, latest_gen, nid, node.relative_path, "keep_path")
                except Exception:
                    pass
            self.store.update_policy(
                session_id=session_id,
                expected_revision=policy.revision,
                new_exclude=policy.exclude_scan,
                new_keep=current_keep,
            )
            # Remove keep paths from draft
            new_ids = existing_ids.difference(node_ids)
        elif action == "unkeep_path":
            policy = self.store.get_policy(session_id)
            remove_norms: set[str] = set()
            for nid in node_ids:
                try:
                    node = self.store.get_node(nid)
                    remove_norms.add(node.relative_path.replace("\\", "/").strip("/").lower())
                    self.store.save_user_decision(session_id, latest_gen, nid, node.relative_path, "unkeep_path")
                except Exception:
                    pass
            new_keep = [
                kp for kp in policy.keep
                if kp.replace("\\", "/").strip("/").lower() not in remove_norms
            ]
            if new_keep != list(policy.keep):
                self.store.update_policy(
                    session_id=session_id,
                    expected_revision=policy.revision,
                    new_exclude=policy.exclude_scan,
                    new_keep=new_keep,
                )
            new_ids = existing_ids
        elif action == "keep_once":
            for nid in node_ids:
                try:
                    node = self.store.get_node(nid)
                    self.store.save_user_decision(session_id, latest_gen, nid, node.relative_path, "keep_once")
                except Exception:
                    pass
            new_ids = existing_ids.difference(node_ids)
        else:
            raise ValidationError(f"未知的决策动作: {action}")

        # Reconstruct draft items in one batched SQL query (eliminates N+1)
        items = []
        ordered_ids = sorted(new_ids)
        batch_map = self.store.get_nodes_with_aggregates_by_ids(ordered_ids)
        for nid in ordered_ids:
            entry = batch_map.get(nid)
            if not entry:
                continue
            node = entry["node"]
            items.append({
                "node_id": node.id,
                "relative_path": node.relative_path,
                "name": node.name,
                "kind": node.kind.value,
                "size_bytes": entry["size_bytes"],
                "file_identity": node.file_identity,
            })

        self.store.save_draft(session_id, latest_gen, ordered_ids, items)
        return self.get_draft(session_id)
