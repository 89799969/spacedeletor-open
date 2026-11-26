"""Durable app assistant jobs; model intent is committed before network I/O."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import threading
import time
from uuid import UUID, uuid4

import httpx

from agent_tools.assistant import AssistantFailure, STARTS, run_agent
from agent_tools.local_client import LocalClient
from agent_tools.provider import DeepSeekTurn, usage_totals, validated_config
from agent_tools.task_targets import normalize_targets, target_coverage, target_key
from app.workspace.scanner import validate_root
from app.workspace.service import Conflict, RecordNotFound

ACTIVE = {'QUEUED', 'RUNNING', 'CANCELLING'}


def configuration():
    if os.getenv('SPACEDELETOR_ENABLE_CLOUD') != '1':
        raise AssistantFailure('DEEPSEEK_NOT_CONFIGURED')
    from app.workspace.triage import llm_configuration
    return validated_config(*llm_configuration())


def available():
    try:
        configuration()
        return True
    except (AssistantFailure, ValueError):
        return False


class AssistantJobs:
    def __init__(self, service):
        self.service = service
        from app.workspace.assistant_history import initialize
        initialize(service)
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='workspace-assistant')
        self.closed = False
        with service.connection() as conn:
            for row in conn.execute("SELECT data FROM documents WHERE kind='assistant_job'").fetchall():
                doc = json.loads(row[0])
                if doc['status'] in ACTIVE:
                    for request in doc['_trace'].get('requests', []):
                        if request['status'] == 'IN_FLIGHT':
                            request['status'] = 'UNKNOWN'
                    doc.update(status='INTERRUPTED', finished_at=time.time(), _run=None,
                               error='服务已重启；已发出的模型请求不会自动重发，用量可能未知。')
                    service._save(conn, doc)

    def _saved_scan(self, doc):
        """Recover a completed local receipt, never synthesize a model final.

        Only IDs returned by this assistant's own scan submissions establish
        provenance. Model query arguments and claimed scan IDs are insufficient.
        The ledger supplies coverage/counts, even if the model never saw a page.
        """
        if doc['status'] not in {'INCOMPLETE', 'CANCELLED', 'INTERRUPTED'}:
            return None
        seen = set()
        for call in reversed(doc['_trace'].get('model_tool_calls', [])):
            if call.get('name') not in STARTS or call.get('status') != 'RETURNED':
                continue
            result = call.get('result')
            job_id = result.get('job_id') if isinstance(result, dict) else None
            if not isinstance(job_id, str) or not job_id.startswith('scanjob_') or job_id in seen:
                continue
            seen.add(job_id)
            try:
                job = self.service.scan_jobs.get(job_id)
                if (job['status'] != 'COMPLETED' or not job.get('result_id')
                        or Path(job['root']) != Path(doc['root'])):
                    continue
                scan = self.service.get(job['result_id'], 'scan')
            except RecordNotFound:
                continue
            if (Path(scan['root']) != Path(doc['root']) or not isinstance(scan.get('coverage'), dict)
                    or scan['coverage'].get('status') not in {'PARTIAL', 'COMPLETE'}):
                continue
            candidates = scan['candidates']
            return {'source': 'SAVED_LOCAL_SCAN', 'scan_id': scan['id'], 'scan_job_id': job_id,
                    'coverage': scan['coverage'], 'candidate_count': len(candidates),
                    'partial_candidate_count': sum(c.get('size_exact') is not True for c in candidates),
                    'eligible_candidate_count': sum(c.get('size_exact') is True and c.get('eligible') is True
                                                    for c in candidates),
                    'execution_authorization': False}
        return None

    def public(self, doc):
        trace = doc['_trace']
        known, total = usage_totals(trace)
        calls = trace.get('model_tool_calls', [])
        return {k: v for k, v in doc.items() if not k.startswith('_')} | {
            'request_count': sum(r.get('status') != 'NOT_SENT' for r in trace.get('requests', [])), 'request_limit': 6,
            'known_total_tokens': known, 'total_tokens': total,
            'last_tool': calls[-1]['name'] if calls else None,
            'pending_scan_ids': trace.get('pending_job_ids', []),
            'requests': [{k: r.get(k) for k in ('attempt', 'status', 'http_status', 'usage')}
                         for r in trace.get('requests', [])],
            'result': trace.get('verified_result') if doc['status'] == 'COMPLETED' else None,
            'required_targets': doc.get('required_targets', []),
            'facts_verified': trace.get('verified_result') is not None,
            'task_coverage': trace.get('task_coverage') or target_coverage(doc.get('required_targets', [])),
            'saved_scan': self._saved_scan(doc),
            'execution_authorization': False}

    def get(self, job_id):
        return self.public(self.service.get(job_id, 'assistant_job'))

    def history(self,root,limit=10,cursor=None):
        from app.workspace.assistant_history import list_jobs
        return list_jobs(self.service,root,limit,cursor)

    def start(self, raw_root, task, request_id, required_targets=()):
        job_id = 'assistant_' + UUID(str(request_id)).hex
        task = task.strip()
        if not 1 <= len(task) <= 2000:
            raise Conflict('请填写 1–2000 字的检查需求')
        try:
            required_targets = normalize_targets(required_targets)
        except ValueError:
            raise Conflict('必查目录需为工作区内相对路径，每行一个、最多 10 项，不含上级路径或首尾空白。') from None
        with self.lock:
            if self.closed:
                raise Conflict('服务正在退出')
            with self.service.connection() as conn:
                row = conn.execute("SELECT data FROM documents WHERE id=? AND kind='assistant_job'", (job_id,)).fetchone()
                if row:
                    existing = json.loads(row[0])
                    if (existing['_requested_root'] != os.path.abspath(raw_root) or existing['task'] != task
                            or [target_key(p) for p in existing.get('required_targets', [])] != [target_key(p) for p in required_targets]):
                        raise Conflict('同一智能检查请求不能更换路径或需求')
                    return self.public(existing)
            try:
                configuration()
            except (AssistantFailure, ValueError):
                raise Conflict('智能检查需要已启用的 DeepSeek Flash 配置') from None
            root = validate_root(raw_root)
            with self.service.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                count = conn.execute("SELECT count(*) FROM documents WHERE kind='assistant_job' "
                    "AND json_extract(data, '$.status') IN ('QUEUED','RUNNING','CANCELLING')").fetchone()[0]
                if count >= 2:
                    raise Conflict('已有智能检查正在处理或等待，请先查看其进度')
                doc = {'id': job_id, 'kind': 'assistant_job', 'root': str(root), 'task': task,
                       'required_targets': required_targets,
                       'status': 'QUEUED', 'created_at': time.time(), '_run': None,
                       '_requested_root': os.path.abspath(raw_root),
                       '_history_root': os.path.normcase(str(root)),
                       '_trace': {'status': 'CREATED', 'requests': [], 'model_tool_calls': [],
                                  'verified_result': None, 'pending_job_ids': []}}
                self.service._save(conn, doc)
            try:
                self.executor.submit(self._work, job_id)
            except RuntimeError:
                with self.service.connection() as conn:
                    doc.update(status='INTERRUPTED', error='服务正在退出，请查看已保存的记录')
                    self.service._save(conn, doc)
            return self.public(doc)

    def cancel(self, job_id):
        with self.lock, self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            doc = self.service._load(conn, job_id, 'assistant_job')
            if doc['status'] in ACTIVE:
                doc['status'] = 'CANCELLED' if doc['status'] == 'QUEUED' else 'CANCELLING'
                self.service._save(conn, doc)
            return self.public(doc)

    def _checkpoint(self, job_id, token, trace):
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            doc = self.service._load(conn, job_id, 'assistant_job')
            if doc['_run'] != token or doc['status'] not in {'RUNNING', 'CANCELLING'}:
                raise AssistantFailure('JOB_NO_LONGER_OWNED')
            doc['_trace'] = trace
            cancelled = doc['status'] == 'CANCELLING'
            self.service._save(conn, doc)
        if cancelled:
            raise AssistantFailure('CANCELLED')

    async def _loop(self, client, config, task, trace, save, required_targets=()):
        async with httpx.AsyncClient(timeout=25, trust_env=False, follow_redirects=False) as http:
            async with asyncio.timeout(180):
                await run_agent(client, DeepSeekTurn(http, config, trace, save), task, trace, save,
                                required_targets=required_targets)

    def _work(self, job_id):
        client = None
        token = uuid4().hex
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            doc = self.service._load(conn, job_id, 'assistant_job')
            if doc['status'] != 'QUEUED':
                return
            doc.update(status='RUNNING', _run=token, started_at=time.time())
            self.service._save(conn, doc)
        trace = doc['_trace']
        failure = None
        try:
            config = configuration()
            client = LocalClient(self.service, doc['root'])
            asyncio.run(self._loop(client, config, doc['task'], trace,
                                  lambda value: self._checkpoint(job_id, token, value), doc.get('required_targets', [])))
        except Exception as exc:
            failure = str(exc) if isinstance(exc, AssistantFailure) else 'RUNTIME_OR_PROVIDER_FAILURE'
        finally:
            if client:
                try:
                    client.close()
                except Exception:
                    failure = failure or 'LOCAL_SCAN_CLEANUP_UNCONFIRMED'
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = self.service._load(conn, job_id, 'assistant_job')
            if current['_run'] != token:
                return
            cancelled = current['status'] == 'CANCELLING'
            completed = not failure and trace.get('status') == 'VERIFIED_OBSERVED_CLAIMS'
            if cancelled or not completed:
                trace['status'] = 'CANCELLED' if cancelled else 'INCOMPLETE'
            current.update(status='CANCELLED' if cancelled else 'COMPLETED' if completed else 'INCOMPLETE',
                           finished_at=time.time(), _run=None, _trace=trace)
            if failure and not cancelled:
                current['error'] = '本次智能检查未完成；已保存结果，不会自动重发模型请求。'
                current['failure_code'] = failure
                trace['failure'] = failure
            self.service._save(conn, current)

    def close(self):
        with self.lock:
            self.closed = True
            with self.service.connection() as conn:
                for row in conn.execute("SELECT data FROM documents WHERE kind='assistant_job'").fetchall():
                    doc = json.loads(row[0])
                    if doc['status'] in ACTIVE:
                        doc['status'] = 'CANCELLED' if doc['status'] == 'QUEUED' else 'CANCELLING'
                        self.service._save(conn, doc)
        self.executor.shutdown(wait=True)
