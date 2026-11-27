"""FastAPI REST router for space management under /api/v1/space."""
from __future__ import annotations

import os
from pathlib import Path
import threading
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.space.models import Conflict, ProtectionViolation, RecordNotFound, ValidationError
from app.space.service import SpaceService
from app.local_session import SESSION_TOKEN, guard, origin_guard

router = APIRouter(prefix="/api/v1/space", tags=["space"])


@router.get("/session", dependencies=[Depends(origin_guard)])
def get_space_session():
    return {"session_token": SESSION_TOKEN}


protected_router = APIRouter(dependencies=[Depends(guard)])

_space_service = None
_space_lock = threading.Lock()


def get_space_service() -> SpaceService:
    global _space_service
    with _space_lock:
        if _space_service is None:
            data_dir = Path(os.getenv("SPACEDELETOR_DATA_DIR", ".runtime"))
            _space_service = SpaceService(data_dir)
        return _space_service


def shutdown_space_service() -> None:
    global _space_service
    with _space_lock:
        if _space_service is not None:
            _space_service.close()
            _space_service = None


# Request / Response Schemas
class CreateSessionRequest(BaseModel):
    request_id: str
    root_path: str
    goal_bytes: Optional[int] = None


class StartScanRequest(BaseModel):
    request_id: str
    mode: str = "full_metadata"


class StartRecognitionRequest(BaseModel):
    request_id: str
    mode: str = "semantic_boundary"
    generation: Optional[int] = None


class UpdatePolicyRequest(BaseModel):
    request_id: str
    expected_revision: int
    add_exclude: list[str] = Field(default_factory=list)
    remove_exclude: list[str] = Field(default_factory=list)
    add_keep: list[str] = Field(default_factory=list)
    remove_keep: list[str] = Field(default_factory=list)


class CreatePreviewRequest(BaseModel):
    request_id: str
    generation: int
    node_ids: list[int]
    policy_revision: int
    budget_gib: Optional[int] = None
    background: bool = False


class ApprovePlanRequest(BaseModel):
    request_id: str
    expected_revision: int


class ExecutePlanRequest(BaseModel):
    request_id: str
    approval_token: str
    expected_revision: int
    simulate_recycler: bool = False
    background: bool = False


class StartAnalysisRequest(BaseModel):
    request_id: str
    node_id: int
    cloud_mode: str = "disabled"
    question: str = ""


class SaveDecisionsRequest(BaseModel):
    request_id: str
    action: str
    node_ids: list[int] = Field(default_factory=list)


# API Routes
@protected_router.get("/volumes")
def list_volumes(service: SpaceService = Depends(get_space_service)):
    return {"volumes": service.list_volumes()}


@protected_router.post("/sessions", status_code=status.HTTP_201_CREATED)
def create_session(req: CreateSessionRequest, service: SpaceService = Depends(get_space_service)):
    try:
        return service.create_session(req.request_id, req.root_path, req.goal_bytes)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.get("/sessions")
def list_sessions(service: SpaceService = Depends(get_space_service)):
    return {"sessions": service.list_sessions_summary()}


@protected_router.get("/sessions/{session_id}")
def get_session(session_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        return service.get_session(session_id)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.delete("/sessions/{session_id}")
def delete_session(session_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        service.delete_session(session_id)
        return {"deleted": True, "session_id": session_id}
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.post("/sessions/{session_id}/scan-jobs", status_code=status.HTTP_202_ACCEPTED)
def start_scan_job(session_id: str, req: StartScanRequest, service: SpaceService = Depends(get_space_service)):
    try:
        return service.start_scan_job(session_id, req.request_id, req.mode)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.get("/jobs/active")
def get_active_jobs(service: SpaceService = Depends(get_space_service)):
    return {"jobs": service.list_active_jobs()}


@protected_router.post("/jobs/cancel-all")
def cancel_all_jobs(service: SpaceService = Depends(get_space_service)):
    return {"cancelled": service.cancel_all_jobs()}


@protected_router.get("/jobs/{job_id}")
def get_job(job_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        return service.get_job(job_id)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.get("/sessions/{session_id}/jobs/by-request/{request_id}")
@protected_router.get("/sessions/{session_id}/requests/{request_id}")
def get_job_by_request(
    session_id: str,
    request_id: str,
    operation: Optional[str] = Query(None),
    service: SpaceService = Depends(get_space_service),
):
    try:
        op = operation if isinstance(operation, str) else None
        job = service.get_job_by_request(session_id=session_id, request_id=request_id, operation=op)
        return {
            "id": job.id,
            "job_id": job.id,
            "request_id": job.request_id,
            "session_id": job.session_id,
            "operation": job.operation,
            "payload_digest": job.payload_digest,
            "generation": job.generation,
            "status": job.status.value if hasattr(job.status, "value") else str(job.status),
            "metrics": job.metrics,
            "timestamps": job.timestamps,
            "error": job.error,
        }
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))


@protected_router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        return service.cancel_job(job_id)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.post("/jobs/{job_id}/pause")
def pause_job(job_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        return service.pause_job(job_id)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.post("/jobs/{job_id}/resume")
def resume_job(job_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        return service.resume_job(job_id)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.get("/sessions/{session_id}/overview")
def get_overview(
    session_id: str,
    generation: Optional[int] = Query(None),
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.get_overview(session_id, generation)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.get("/sessions/{session_id}/entries")
def list_entries(
    session_id: str,
    generation: Optional[int] = Query(None),
    parent_id: Optional[int] = Query(None),
    kind: Optional[str] = Query(None),
    sort: str = Query("size_desc"),
    q: Optional[str] = Query(None),
    cursor: Optional[str] = Query(None),
    limit: int = Query(50, le=100),
    service: SpaceService = Depends(get_space_service)
):
    try:
        q_str = q if isinstance(q, str) else None
        items, next_cur = service.list_entries(
            session_id, generation, parent_id, kind, sort, cursor, limit, query=q_str
        )
        return {"items": items, "next_cursor": next_cur}
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.post("/sessions/{session_id}/recognition-jobs", status_code=status.HTTP_202_ACCEPTED)
def start_recognition_job(
    session_id: str,
    req: StartRecognitionRequest,
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.start_recognition_job(session_id, req.request_id, req.mode, req.generation)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.get("/sessions/{session_id}/units")
def list_units(
    session_id: str,
    generation: Optional[int] = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, le=100),
    category: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    converge_projects: bool = Query(False),
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.query_units(
            session_id=session_id,
            generation=generation,
            offset=offset,
            limit=limit,
            category=category,
            query=q,
            converge_projects=converge_projects,
        )
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.post("/sessions/{session_id}/policy")
def update_policy(
    session_id: str,
    req: UpdatePolicyRequest,
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.update_policy(
            session_id=session_id,
            expected_revision=req.expected_revision,
            add_exclude=req.add_exclude,
            remove_exclude=req.remove_exclude,
            add_keep=req.add_keep,
            remove_keep=req.remove_keep,
        )
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.post("/sessions/{session_id}/preview-jobs", status_code=status.HTTP_202_ACCEPTED)
def create_preview_job(
    session_id: str,
    req: CreatePreviewRequest,
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.create_preview_job(
            session_id=session_id,
            request_id=req.request_id,
            generation=req.generation,
            node_ids=req.node_ids,
            policy_revision=req.policy_revision,
            budget_gib=req.budget_gib,
            background=req.background,
        )
    except (ValidationError, ProtectionViolation) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.get("/sessions/{session_id}/plans")
def list_session_plans(
    session_id: str,
    limit: int = Query(20, ge=1, le=50),
    service: SpaceService = Depends(get_space_service),
):
    try:
        return {"plans": service.list_session_plans(session_id, limit=limit)}
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.get("/plans/{plan_id}")
def get_plan(plan_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        return service.get_plan(plan_id)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.post("/plans/{plan_id}/approval")
def approve_plan(
    plan_id: str,
    req: ApprovePlanRequest,
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.approve_plan(plan_id, req.request_id, req.expected_revision)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.post("/plans/{plan_id}/execution-jobs", status_code=status.HTTP_202_ACCEPTED)
def execute_plan(
    plan_id: str,
    req: ExecutePlanRequest,
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.execute_plan(
            plan_id,
            req.request_id,
            req.approval_token,
            req.expected_revision,
            req.simulate_recycler,
            background=req.background,
        )
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))


@protected_router.post("/plans/{plan_id}/cancel")
def cancel_plan(plan_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        return service.cancel_plan(plan_id)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


# Content Understanding and User Decisions
@protected_router.get("/sessions/{session_id}/nodes/{node_id}/details")
def get_node_details(
    session_id: str,
    node_id: int,
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.get_node_details(session_id, node_id)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.post("/sessions/{session_id}/analysis-jobs", status_code=status.HTTP_202_ACCEPTED)
def start_analysis_job(
    session_id: str,
    req: StartAnalysisRequest,
    service: SpaceService = Depends(get_space_service)
):
    try:
        job = service.start_analysis_job(
            session_id=session_id,
            request_id=req.request_id,
            node_id=req.node_id,
            cloud_mode=req.cloud_mode,
            question=req.question,
        )
        return job
    except Conflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except (ValidationError, RecordNotFound) as e:
        raise HTTPException(status_code=400, detail=str(e))


@protected_router.get("/sessions/{session_id}/draft")
def get_draft(session_id: str, service: SpaceService = Depends(get_space_service)):
    try:
        return service.get_draft(session_id)
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.post("/sessions/{session_id}/decisions")
def save_decisions(
    session_id: str,
    req: SaveDecisionsRequest,
    service: SpaceService = Depends(get_space_service)
):
    try:
        return service.save_decisions(
            session_id=session_id,
            request_id=req.request_id,
            action=req.action,
            node_ids=req.node_ids,
        )
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RecordNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))


@protected_router.post("/recycle-bin/open")
def open_recycle_bin():
    from app.space.recycle import open_system_recycle_bin
    try:
        return open_system_recycle_bin()
    except OSError as e:
        raise HTTPException(status_code=400, detail=str(e))


router.include_router(protected_router)
