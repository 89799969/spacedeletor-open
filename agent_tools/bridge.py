"""Narrow client for an existing backend, never a second ledger owner."""
from __future__ import annotations

from collections import OrderedDict
import json
from pathlib import Path
import stat
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

PAGE_CACHE_BYTES = 512 * 1024
PAGE_CACHE_ENTRIES = 8


class BridgeError(ValueError):
    def __init__(self, message, *, http_status=None):
        super().__init__(message)
        self.http_status = http_status


def workspace_path(value):
    path = Path(value).absolute()
    # Resolve only after checking links: resolve() alone hides a junction.
    for component in (path, *path.parents):
        if component.is_symlink() or getattr(component.lstat(), 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            raise BridgeError('Workspace links and junctions are not allowed')
    if not path.is_dir() or path == Path(path.anchor):
        raise BridgeError('Choose one existing project directory, not a drive root')
    return path.resolve()


class WorkspaceBridge:
    """A host-configured workspace and fixed domain operations; no generic HTTP tool."""

    def __init__(self, backend_url, workspace, *, transport=None):
        url = urlsplit(backend_url)
        try:
            valid_port = url.port is not None and 1 <= url.port <= 65535
        except ValueError:
            valid_port = False
        if (url.scheme != 'http' or url.hostname != '127.0.0.1' or not valid_port
                or url.username is not None or url.password is not None or url.query or url.fragment
                or url.path.rstrip('/') != '/api/v1/workspace'):
            raise BridgeError('Use the exact loopback backend URL, including /api/v1/workspace')
        self.workspace = workspace_path(workspace)
        self.client = httpx.Client(base_url=backend_url.rstrip('/') + '/', timeout=30,
                                   trust_env=False, follow_redirects=False, transport=transport)
        self.token = None
        self.capabilities = {}
        self.scans = OrderedDict()
        self.jobs = OrderedDict()
        self.page_cache = OrderedDict()
        self.lock = threading.RLock()

    def close(self):
        self.page_cache.clear()
        self.client.close()

    def _request(self, method, endpoint, body=None):
        try:
            if self.token is None or (method == 'GET' and endpoint == 'session'):
                response = self.client.get('session')
                response.raise_for_status()
                session = response.json()
                self.token = session['session_token']
                self.capabilities = session.get('capabilities', {})
                if method == 'GET' and endpoint == 'session':
                    return session
            response = self.client.request(method, endpoint, json=body,
                                           headers={'X-Workspace-Session': self.token})
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 403:
                self.token = None  # Next command may reconnect; never retry a mutation.
            raise BridgeError(f'Backend rejected operation (HTTP {exc.response.status_code}); no automatic retry',
                              http_status=exc.response.status_code) from None
        except (httpx.HTTPError, KeyError, ValueError):
            raise BridgeError('Backend unavailable or response invalid; outcome may be unknown, do not blindly retry') from None

    def _snapshot(self, scan_id):
        if scan_id not in self.scans:
            raise BridgeError('Scan is not owned by this adapter session; scan the configured workspace first')
        scan = self._request('GET', 'snapshots/' + scan_id)
        if Path(scan['root']).resolve() != self.workspace:
            raise BridgeError('Backend snapshot does not match the configured workspace')
        return scan

    def _candidate(self, candidate):
        try:
            relative = Path(candidate['path']).resolve().relative_to(self.workspace).as_posix()
        except ValueError:
            raise BridgeError('Backend candidate is outside the configured workspace') from None
        result = {'candidate_id': candidate['candidate_id'], 'relative_path': relative,
                'size_exact': candidate.get('size_exact', True),
                **{key: candidate[key] for key in ('kind', 'size_bytes', 'file_count', 'eligible')}}
        reason=candidate.get('scan_detail',{}).get('reason')
        if reason in {'EVIDENCE_FILE_LIMIT','EVIDENCE_TOTAL_LIMIT'}:
            result['detail_limit']=reason
        return result

    def scan_workspace(self):
        with self.lock:
            if workspace_path(self.workspace) != self.workspace:
                raise BridgeError('Configured workspace changed')
            scan = self._request('POST', 'scan', {'root_path': str(self.workspace)})
            if Path(scan['root']).resolve() != self.workspace:
                raise BridgeError('Backend scan does not match the configured workspace')
            self._remember_scan(scan)
            return self._page(scan, 0, 50)

    def _remember_scan(self, scan):
        if Path(scan['root']).resolve() != self.workspace:
            raise BridgeError('Backend scan does not match the configured workspace')
        self.scans[scan['id']] = True
        while len(self.scans) > 8:
            expired, _ = self.scans.popitem(last=False)
            for key in list(self.page_cache):
                if key[0] == expired:
                    del self.page_cache[key]

    def start_scan(self, source_scan_id=None, candidate_id=None):
        """Start one bounded round, retaining its ID before sending the write."""
        with self.lock:
            if workspace_path(self.workspace) != self.workspace:
                raise BridgeError('Configured workspace changed')
            if candidate_id and not source_scan_id:
                raise BridgeError('Refinement requires an owned source scan')
            if source_scan_id:
                source = self._snapshot(source_scan_id)
                if candidate_id:
                    if not any(c['candidate_id'] == candidate_id for c in source['candidates']):
                        raise BridgeError('Candidate does not belong to this scan')
                elif not source.get('coverage', {}).get('can_continue_discovery'):
                    raise BridgeError('This scan has no advancing discovery cursor; refine a candidate or choose a narrower workspace')
            # Do not silently lose a live or uncertain task to cache eviction.
            terminal = {'COMPLETED', 'CANCELLED', 'FAILED', 'INTERRUPTED'}
            for existing_id in list(self.jobs):
                if len(self.jobs) < 8:
                    break
                if self.jobs[existing_id] in terminal:
                    del self.jobs[existing_id]
            if len(self.jobs) >= 8:
                raise BridgeError('Eight tasks are still live or unconfirmed; query their status before starting another')
            self._request('GET', 'session')
            if self.capabilities.get('adaptive_scan') is not True:
                raise BridgeError('Backend does not advertise adaptive_scan; update and restart it before using asynchronous scope commands')
            request_id = uuid4()
            job_id = 'scanjob_' + request_id.hex
            self.jobs[job_id] = 'SUBMISSION_UNCONFIRMED'
            body = {'root_path': str(self.workspace), 'request_id': str(request_id)}
            if source_scan_id:
                body['source_scan_id'] = source_scan_id
            if candidate_id:
                body['candidate_id'] = candidate_id
            try:
                job = self._request('POST', 'scans', body)
            except BridgeError as exc:
                if exc.http_status is not None and 300 <= exc.http_status < 500:
                    del self.jobs[job_id]
                    raise
                return {'job_id': job_id, 'status': 'SUBMISSION_UNCONFIRMED',
                        'execution_authorization': False,
                        'next_step': 'Call get_scan_status with this job_id. Do not resubmit after a lost response.'}
            return self._job(job_id, job)

    def _job(self, expected_id, job):
        if job['id'] != expected_id or Path(job['root']).resolve() != self.workspace:
            raise BridgeError('Backend task does not match this adapter request')
        # A terminal task with an undelivered result still needs its recovery ID.
        self.jobs[expected_id] = 'RESULT_PENDING' if job['status'] == 'COMPLETED' else job['status']
        return {'job_id': expected_id, 'status': job['status'],
                'progress': {k: v for k, v in job.get('progress', {}).items() if k != 'current_path'},
                'execution_authorization': False,
                'next_step': ('Call get_scan_status to read the saved result.' if job['status'] == 'COMPLETED'
                              else 'Query this task; do not treat task completion as complete workspace coverage.')}

    def continue_scan(self, scan_id):
        return self.start_scan(source_scan_id=scan_id)

    def refine_candidate(self, source_scan_id, candidate_id):
        return self.start_scan(source_scan_id=source_scan_id, candidate_id=candidate_id)

    def get_scan_status(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                raise BridgeError('Task is not owned by this adapter session')
            try:
                job = self._request('GET', 'scans/' + job_id)
            except BridgeError as exc:
                if exc.http_status != 404:
                    raise
                # A timed-out POST can commit after this GET. A current 404
                # does not authorize replay, nor prove the task never existed.
                return {'job_id': job_id, 'status': 'SUBMISSION_UNCONFIRMED',
                        'execution_authorization': False,
                        'next_step': 'Task not visible now. Query again later; do not automatically resubmit.'}
            result = self._job(job_id, job)
            # Briefly wait for this owned local job instead of requiring a new
            # paid model turn for every progress poll. Never replay a write.
            deadline = time.monotonic() + 1.0
            for _ in range(19):
                if job['status'] not in {'QUEUED', 'RUNNING', 'CANCELLING'} or time.monotonic() >= deadline:
                    break
                time.sleep(.05)
                job = self._request('GET', 'scans/' + job_id)
                result = self._job(job_id, job)
            if job['status'] == 'COMPLETED':
                scan = self._request('GET', 'scans/' + job_id + '/result')
                self._remember_scan(scan)
                offset = 0
                if job.get('candidate_id'):
                    index = next((i for i,c in enumerate(scan['candidates'])
                                  if c['candidate_id'] == job['candidate_id']), None)
                    if index is None:
                        raise BridgeError('Refinement result does not contain its requested candidate')
                    offset = index // 50 * 50
                result['result'] = self._page(scan, offset, 50)
                self.jobs[job_id] = 'COMPLETED'
                result['next_step'] = 'Read coverage and size_exact; continue discovery or refine partial candidates as needed.'
            elif job['status'] in {'FAILED', 'CANCELLED', 'INTERRUPTED'}:
                result['next_step'] = 'No result published for this task. Inspect the task in SpaceDeletor before starting a new round.'
            return result

    def _page(self, scan, offset, limit):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 50:
            raise BridgeError('offset must be nonnegative and limit must be between 1 and 50')
        candidates = scan['candidates']
        end = offset + limit
        page = {'scan_id': scan['id'], 'offset': offset, 'total_candidates': len(candidates),
                'coverage': scan.get('coverage', {'status': 'COMPLETE'}),
                'candidates': [self._candidate(c) for c in candidates[offset:end]],
                'next_offset': end if end < len(candidates) else None,
                'execution_authorization': False}
        # Immutable historical projections only. Never use this cache for review,
        # refinement or plans: those operations must still reach the backend.
        payload = json.dumps(page, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        key = (scan['id'], offset, limit)
        self.page_cache.pop(key, None)
        if len(payload) <= PAGE_CACHE_BYTES:
            while self.page_cache and (len(self.page_cache) >= PAGE_CACHE_ENTRIES
                    or sum(map(len, self.page_cache.values())) + len(payload) > PAGE_CACHE_BYTES):
                self.page_cache.popitem(last=False)
            self.page_cache[key] = payload
        return page

    def list_candidates(self, scan_id, offset=0, limit=50):
        with self.lock:
            if scan_id not in self.scans:
                raise BridgeError('Scan is not owned by this adapter session; scan the configured workspace first')
            if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 50:
                raise BridgeError('offset must be nonnegative and limit must be between 1 and 50')
            key = (scan_id, offset, limit)
            if key in self.page_cache:
                self.page_cache.move_to_end(key)
                return json.loads(self.page_cache[key])
            return self._page(self._snapshot(scan_id), offset, limit)

    def inspect_candidate(self, scan_id, candidate_id):
        with self.lock:
            scan = self._snapshot(scan_id)
            candidate = next((c for c in scan['candidates'] if c['candidate_id'] == candidate_id), None)
            if candidate is None:
                raise BridgeError('Candidate does not belong to this scan')
            if not candidate.get('size_exact', True):
                raise BridgeError('Candidate is incomplete; call refine_candidate with source_scan_id and candidate_id first')
            review = self._request('POST', 'review', {'scan_id': scan_id, 'candidate_id': candidate_id,
                                                    'use_cloud': False})
            # No nested provider requests or arbitrary local source text.
            return {key: review[key] for key in ('decision', 'eligible', 'reason', 'facts', 'tool_trace',
                                                'questions', 'follow_up', 'execution_authorization', 'cloud_calls')}

    def draft_cleanup_plan(self, scan_id, candidate_ids):
        with self.lock:
            scan = self._snapshot(scan_id)
            if (not isinstance(candidate_ids, list) or not 1 <= len(candidate_ids) <= 500
                    or any(not isinstance(i, str) for i in candidate_ids)
                    or len(set(candidate_ids)) != len(candidate_ids)):
                raise BridgeError('Choose between 1 and 500 distinct candidate IDs')
            allowed = {c['candidate_id'] for c in scan['candidates'] if c['eligible'] and c.get('size_exact', True)}
            if any(i not in allowed for i in candidate_ids):
                raise BridgeError('Only candidates with program-verified eligibility can enter a draft')
            self._request('GET', 'session')
            if self.capabilities.get('content_bound_plans') is not True:
                raise BridgeError('Backend must advertise content_bound_plans; update it before drafting')
            plan = self._request('POST', 'plans', {'scan_id': scan_id, 'candidate_ids': candidate_ids})
            if plan['status'] != 'DRAFT' or not all(c.get('content_binding') for c in plan['items']):
                raise BridgeError('Unexpected plan state; execution is not authorized')
            return {'plan_id': plan['id'], 'status': 'DRAFT', 'expires_at': plan['expires_at'],
                    'items': [self._candidate(c) for c in plan['items']],
                    'content_bound': True,
                    'execution_authorization': False,
                    'next_step': 'Human must open this plan in SpaceDeletor, review exact targets and confirm there.'}
