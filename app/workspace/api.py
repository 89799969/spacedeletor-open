from __future__ import annotations

import asyncio
import os
import secrets
import threading
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.workspace.service import Conflict, RecordNotFound, WorkspaceService
from app.workspace.scanner import EvidenceError
from app.local_session import ALLOWED_ORIGINS, SESSION_TOKEN, guard

router = APIRouter(prefix="/api/v1/workspace", tags=["workspace"])
_service = None
_service_lock = threading.Lock()
_scan_slots = asyncio.Semaphore(2)
_execution_slots = asyncio.Semaphore(1)
_plan_slots = asyncio.Semaphore(1)
_cloud_slots = asyncio.Semaphore(2)
_review_slots = asyncio.Semaphore(2)


def get_service():
    global _service
    with _service_lock:
        if _service is None:
            _service = WorkspaceService(Path(os.getenv("SPACEDELETOR_DATA_DIR", ".runtime")) / "workspace.sqlite")
    return _service


def shutdown_service():
    global _service
    with _service_lock:
        if _service is not None:
            _service.close()
            _service = None


async def run(operation, *args):
    try:
        return await asyncio.to_thread(operation, *args)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except RecordNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except (EvidenceError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


class ScanRequest(BaseModel):
    root_path: str = Field(min_length=1, max_length=4096)


class ScanJobRequest(ScanRequest):
    request_id: UUID | None = None
    source_scan_id: str | None = None
    candidate_id: str | None = None


class AssistantRequest(ScanRequest):
    request_id: UUID
    task: str = Field(min_length=1, max_length=2000)
    use_cloud: Literal[True]
    required_targets: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(default_factory=list, max_length=10)


class PlanRequest(BaseModel):
    scan_id: str
    candidate_ids: list[str] = Field(min_length=1, max_length=500)


class PackageAnalysisRequest(BaseModel):
    model_config = {'extra': 'forbid'}
    request_id: UUID
    scan_id: str = Field(min_length=1, max_length=128)
    candidate_id: str = Field(min_length=1, max_length=128)
    inventory_id: str | None = Field(default=None, min_length=1, max_length=128)
    unit_id: str | None = Field(default=None, min_length=1, max_length=128)


class ApprovalRequest(BaseModel):
    approved: bool


class ExecuteRequest(BaseModel):
    approval_token: str = Field(min_length=1)

class AdviceRequest(BaseModel):
    scan_id: str
    candidate_ids: list[str] = Field(min_length=1, max_length=10)


class ReviewRequest(BaseModel):
    scan_id: str
    candidate_id: str
    usage: Literal['unknown', 'active', 'inactive'] = 'unknown'
    manual_changes: Literal['unknown', 'yes', 'no'] = 'unknown'
    use_cloud: bool = False


class ReviewSessionRequest(BaseModel):
    scan_id: str
    candidate_id: str
    request_id: UUID


class ReviewCommand(BaseModel):
    command_id: UUID
    expected_revision: int = Field(ge=0, strict=True)


class ReviewContextCommand(ReviewCommand):
    usage: Literal['unknown', 'active', 'inactive']
    manual_changes: Literal['unknown', 'yes', 'no']


@router.get("/session")
def session(request: Request):
    origin = request.headers.get("origin")
    if origin and origin not in ALLOWED_ORIGINS:
        raise HTTPException(403, "不允许的来源")
    cloud_enabled = os.getenv("SPACEDELETOR_ENABLE_CLOUD") == "1"
    if cloud_enabled:
        from app.workspace.triage import llm_configuration
        base_url, key, model = llm_configuration()
        cloud_enabled = bool(base_url and key and key != "your_api_key_here" and model)
    from app.workspace.assistant_jobs import available
    return {"session_token": SESSION_TOKEN, "version": "0.2.0",
            "capabilities": {"cloud_advice": cloud_enabled, "plan_ttl_seconds": 1800,
                             "scan_jobs": True, "adaptive_scan": True, "bounded_evidence_reads": True,
                             "content_bound_plans": True, "assistant_jobs": True, "assistant_history": True,
                             "assistant_cloud": available(), "assistant_target_coverage": True,
                             "evidence_review": True, "review_sessions": True, "package_analysis": True}}


@router.post('/package-jobs', status_code=202, dependencies=[Depends(guard)])
async def start_package_analysis(request: PackageAnalysisRequest, service=Depends(get_service)):
    return await run(service.package_jobs.start, request.request_id, request.scan_id, request.candidate_id,
                     request.inventory_id, request.unit_id)


@router.get('/package-jobs/{job_id}', dependencies=[Depends(guard)])
async def package_analysis_status(job_id: str, service=Depends(get_service)):
    return await run(service.package_jobs.get, job_id)


@router.get('/package-jobs/{job_id}/result', dependencies=[Depends(guard)])
async def package_analysis_result(job_id: str, service=Depends(get_service)):
    return await run(service.package_jobs.result, job_id)


@router.post('/package-jobs/{job_id}/cancel', dependencies=[Depends(guard)])
async def cancel_package_analysis(job_id: str, service=Depends(get_service)):
    return await run(service.package_jobs.cancel, job_id)


@router.get('/package-inventories/{inventory_id}', dependencies=[Depends(guard)])
async def package_inventory(inventory_id: str, offset: int = Query(default=0, ge=0),
                            limit: int = Query(default=50, ge=1, le=50), service=Depends(get_service)):
    from app.workspace.package_analysis import inventory_page
    return inventory_page(await run(service.get, inventory_id, 'package_inventory'), offset, limit)


@router.post('/assistant-jobs', status_code=202, dependencies=[Depends(guard)])
async def start_assistant(request: AssistantRequest, service=Depends(get_service)):
    return await run(service.assistant_jobs.start, request.root_path, request.task, request.request_id, request.required_targets)


@router.get('/assistant-jobs', dependencies=[Depends(guard)])
async def assistant_history(root_path: str = Query(min_length=1,max_length=4096),
                            limit: int = Query(default=10,ge=1,le=20),
                            cursor: str | None = Query(default=None,max_length=512), service=Depends(get_service)):
    return await run(service.assistant_jobs.history,root_path,limit,cursor)


@router.get('/assistant-jobs/{job_id}', dependencies=[Depends(guard)])
async def get_assistant(job_id: str, service=Depends(get_service)):
    return await run(service.assistant_jobs.get, job_id)


@router.post('/assistant-jobs/{job_id}/cancel', dependencies=[Depends(guard)])
async def cancel_assistant(job_id: str, service=Depends(get_service)):
    return await run(service.assistant_jobs.cancel, job_id)


@router.post("/scan", dependencies=[Depends(guard)])
async def scan(request: ScanRequest, service=Depends(get_service)):
    async with _scan_slots:
        return await run(service.scan, request.root_path)


@router.post("/scans", status_code=202, dependencies=[Depends(guard)])
async def start_scan(request: ScanJobRequest, service=Depends(get_service)):
    return await run(lambda: service.scan_jobs.start(request.root_path, request.request_id,
                     source_scan_id=request.source_scan_id, candidate_id=request.candidate_id))


@router.get('/snapshots/{scan_id}', dependencies=[Depends(guard)])
async def get_scan_snapshot(scan_id: str, service=Depends(get_service)):
    return await run(service.get, scan_id, 'scan')


@router.get("/scans/{job_id}", dependencies=[Depends(guard)])
async def scan_status(job_id: str, service=Depends(get_service)):
    return await run(service.scan_jobs.get, job_id)


@router.get("/scans/{job_id}/result", dependencies=[Depends(guard)])
async def scan_result(job_id: str, service=Depends(get_service)):
    return await run(service.scan_jobs.result, job_id)


@router.post("/scans/{job_id}/cancel", dependencies=[Depends(guard)])
async def cancel_scan(job_id: str, service=Depends(get_service)):
    return await run(service.scan_jobs.cancel, job_id)


@router.post("/plans", dependencies=[Depends(guard)])
async def create_plan(request: PlanRequest, service=Depends(get_service)):
    async with _plan_slots:
        return await run(service.create_plan, request.scan_id, request.candidate_ids)


@router.get("/plans", dependencies=[Depends(guard)])
async def recent_plans(limit: int = Query(default=20, ge=1, le=50), service=Depends(get_service)):
    return {"plans": await run(service.recent_plans, limit)}


@router.get("/plans/{plan_id}", dependencies=[Depends(guard)])
async def get_plan(plan_id: str, service=Depends(get_service)):
    return service.public(await run(service.get, plan_id))


@router.post("/plans/{plan_id}/approval", dependencies=[Depends(guard)])
async def approval(plan_id: str, request: ApprovalRequest, service=Depends(get_service)):
    return await run(service.approve, plan_id, request.approved)


@router.post("/plans/{plan_id}/execute", dependencies=[Depends(guard)])
async def execute(plan_id: str, request: ExecuteRequest, service=Depends(get_service)):
    async with _execution_slots:
        return await run(service.execute, plan_id, request.approval_token)


@router.post("/plans/{plan_id}/pause", dependencies=[Depends(guard)])
async def pause(plan_id: str, service=Depends(get_service)):
    return await run(service.control, plan_id, "pause")


@router.post("/plans/{plan_id}/cancel", dependencies=[Depends(guard)])
async def cancel(plan_id: str, service=Depends(get_service)):
    return await run(service.control, plan_id, "cancel")


@router.post("/advice", dependencies=[Depends(guard)])
async def advice(request: AdviceRequest, service=Depends(get_service)):
    from app.workspace.triage import AdviceRouter, advise, cloud_advice
    if os.getenv("SPACEDELETOR_ENABLE_CLOUD") != "1":
        raise HTTPException(409, "云端建议未启用，请先配置模型；本地清理不依赖云端")
    scan = await run(service.get, request.scan_id, "scan")
    lookup = {c["candidate_id"]: c for c in scan["candidates"]}
    if len(set(request.candidate_ids)) != len(request.candidate_ids) or any(i not in lookup for i in request.candidate_ids):
        raise HTTPException(400, "候选项不属于该扫描记录或存在重复")
    try:
        model = AdviceRouter(os.getenv("SPACEDELETOR_ROUTER_DIR"))
    except (ImportError, OSError, ValueError) as exc:
        raise HTTPException(409, f"路由模型不可用：{exc}") from exc
    async def single(candidate_id):
        async with _cloud_slots:
            output = await asyncio.to_thread(advise, lookup[candidate_id], "cascade", model, cloud_advice)
            return {"candidate_id": candidate_id, **output}
    results = await asyncio.gather(*(single(i) for i in request.candidate_ids))
    doc = {"id": uuid4().hex, "kind": "analysis", "scan_id": scan["id"], "results": results}
    with service.connection() as conn:
        service._save(conn, doc)
    return doc


@router.post('/reviews', status_code=201, dependencies=[Depends(guard)])
async def create_review_session(request: ReviewSessionRequest, service=Depends(get_service)):
    return await run(service.review_sessions.create, request.scan_id, request.candidate_id, request.request_id)


@router.get('/reviews/{session_id}', dependencies=[Depends(guard)])
async def get_review_session(session_id: str, service=Depends(get_service)):
    return await run(service.review_sessions.get, session_id)


@router.post('/reviews/{session_id}/advance', dependencies=[Depends(guard)])
async def advance_review_session(session_id: str, request: ReviewCommand, service=Depends(get_service)):
    async with _review_slots:
        return await run(service.review_sessions.command, session_id, request.command_id, request.expected_revision, 'advance')


@router.post('/reviews/{session_id}/context', dependencies=[Depends(guard)])
async def review_session_context(session_id: str, request: ReviewContextCommand, service=Depends(get_service)):
    async with _review_slots:
        return await run(service.review_sessions.command, session_id, request.command_id, request.expected_revision, 'context',
                         {'usage': request.usage, 'manual_changes': request.manual_changes})


@router.post('/reviews/{session_id}/explain', dependencies=[Depends(guard)])
async def explain_review_session(session_id: str, request: ReviewCommand, service=Depends(get_service)):
    # Check deduplication/state before the provider configuration inside cloud_turn.
    # A replay of a completed command must still work when cloud is now disabled.
    async with _cloud_slots:
        return await run(service.review_sessions.command, session_id, request.command_id, request.expected_revision, 'explain')


@router.post('/reviews/{session_id}/cancel', dependencies=[Depends(guard)])
async def cancel_review_session(session_id: str, request: ReviewCommand, service=Depends(get_service)):
    return await run(service.review_sessions.command, session_id, request.command_id, request.expected_revision, 'cancel')


@router.post('/review', dependencies=[Depends(guard)])
async def evidence_review(request: ReviewRequest, service=Depends(get_service)):
    from app.workspace.review import review
    if request.use_cloud:
        if os.getenv('SPACEDELETOR_ENABLE_CLOUD') != '1':
            raise HTTPException(409, '云端证据分析未启用；可先使用本地证据检查')
        from app.workspace.triage import llm_configuration
        base, key, model = llm_configuration()
        if not base or not key or key == 'your_api_key_here' or not model:
            raise HTTPException(409, '云端模型未配置；可先使用本地证据检查')
    scan = await run(service.get, request.scan_id, 'scan')
    candidate = next((c for c in scan['candidates'] if c['candidate_id'] == request.candidate_id), None)
    if candidate is None:
        raise HTTPException(400, '候选项不属于该扫描记录')
    async with (_cloud_slots if request.use_cloud else _review_slots):
        output = await run(lambda: review(scan, candidate, usage=request.usage, manual_changes=request.manual_changes,
                                         use_cloud=request.use_cloud, registry=service.build_registry))
    doc = {'id': uuid4().hex, 'kind': 'evidence_review', 'scan_id': scan['id'],
           'candidate_id': request.candidate_id, **output}
    with service.connection() as conn:
        service._save(conn, doc)
    return doc
