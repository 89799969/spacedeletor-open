"""Bounded package discovery and local archive evidence; never cleanup authority."""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import threading
import time
from uuid import UUID, uuid4

from artifact_tools.npm_integrity import PACKAGE_PATH, IntegrityError, MAX_FS_ENTRIES, compare_package
from app.workspace.progress import ScanCancelled, ScanControl
from app.workspace.scanner import (EvidenceError, ScanLimitExceeded, checked_path,
                                   directory_entries, is_link, validate_root)
from app.workspace.service import Conflict

ACTIVE = {'QUEUED', 'RUNNING', 'CANCELLING'}
DISCOVERY_ENTRIES = 2000
MAX_UNITS = 1000


def stamp(path, *, identity=False):
    info = path.lstat()
    if is_link(path, info) or not stat.S_ISDIR(info.st_mode):
        raise EvidenceError('包分析范围包含链接或已不再是目录，请重新发现')
    values = [info.st_dev, info.st_ino]
    return values if identity else values + [info.st_mtime_ns, info.st_ctime_ns]


@lru_cache(maxsize=1)
def cache_tools():
    """Host-controlled config only; no package install, network or project scripts."""
    node = shutil.which('node')
    if not node:
        raise IntegrityError('NODE_UNAVAILABLE')
    configured = os.getenv('SPACEDELETOR_NPM_CACHE')
    if not configured:
        cli = Path(node).resolve().parent / 'node_modules/npm/bin/npm-cli.js'
        if not cli.is_file():
            raise IntegrityError('CACHE_CONFIGURATION_REQUIRED')
        try:
            value = subprocess.run([node, str(cli), 'config', 'get', 'cache'],
                cwd=Path.home(), capture_output=True, timeout=5, check=True,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            configured = str(Path(value.stdout.decode().strip()) / '_cacache')
        except (OSError, ValueError, subprocess.SubprocessError):
            raise IntegrityError('CACHE_CONFIGURATION_REQUIRED') from None
    cache = Path(configured).absolute()
    if not cache.is_dir():
        raise IntegrityError('CACHE_MISS')
    return node, cache


def source_candidate(service, scan_id, candidate_id):
    scan = service.get(scan_id, 'scan')
    root = validate_root(scan['root'])
    candidate = next((c for c in scan['candidates'] if c['candidate_id'] == candidate_id), None)
    if not candidate or candidate['kind'] != 'node_modules' or not candidate.get('project'):
        raise EvidenceError('请选择扫描记录中有所属项目的 node_modules 候选')
    project = validate_root(candidate['project'])
    target = checked_path(root, candidate['path'])
    if not project.is_relative_to(root) or target != project / 'node_modules':
        raise EvidenceError('仅支持项目顶层 node_modules 包分析')
    stamp(target)
    return scan, project, target


def discover(service, scan_id, candidate_id, control):
    scan, project, target = source_candidate(service, scan_id, candidate_id)
    inventory_id = uuid4().hex
    before = {str(target): stamp(target)}
    units, skipped, complete = [], 0, True
    control.phase('discover_packages', target)

    def add(path):
        nonlocal skipped
        control.visit(path)
        relative = path.relative_to(project).as_posix()
        info = path.lstat()
        if not PACKAGE_PATH.fullmatch(relative) or is_link(path, info) or not stat.S_ISDIR(info.st_mode):
            skipped += 1
            return
        if len(units) >= MAX_UNITS:
            raise ScanLimitExceeded('包发现已达到本轮额度')
        units.append({'unit_id': 'npmunit_' + hashlib.sha256((inventory_id + ':' + relative).encode()).hexdigest()[:24],
            'relative_path': relative, 'status': 'NOT_CHECKED', 'cleanup_authorization': False,
            '_identity': stamp(path, identity=True)})

    try:
        for path in directory_entries(target, control):
            if path.name.startswith('@') and not is_link(path) and path.is_dir():
                control.visit(path)
                before[str(path)] = stamp(path)
                for package in directory_entries(path, control):
                    add(package)
            else:
                add(path)
    except ScanLimitExceeded:
        complete = False
    control.checkpoint()
    if any(stamp(Path(path)) != expected for path, expected in before.items()):
        raise EvidenceError('发现期间包目录已变化，请重新发现')
    units.sort(key=lambda row: row['relative_path'])
    return {'id': inventory_id, 'kind': 'package_inventory', 'root': scan['root'],
        'project': str(project), 'target': str(target), 'scan_id': scan_id, 'candidate_id': candidate_id,
        '_parent_identity': stamp(target, identity=True),
        '_scope_identities': {p: values[:2] for p, values in before.items()},
        'units': units, 'discovery_complete': complete, 'skipped_entries': skipped,
        'parent_size_exact': next(c.get('size_exact', True) for c in scan['candidates'] if c['candidate_id'] == candidate_id),
        'entries_checked': control.progress['entries_checked'],
        'entries_enumerated': control.progress['entries_enumerated'],
        'cleanup_authorization': False,
        'scope': 'Top-level package directory discovery only; package contents are not verified.'}


def inventory_page(inventory, offset=0, limit=50):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 50:
        raise EvidenceError('分页参数无效')
    rows = inventory['units']
    return {key: inventory[key] for key in ('id', 'root', 'scan_id', 'candidate_id', 'discovery_complete',
        'skipped_entries', 'parent_size_exact', 'entries_checked', 'entries_enumerated', 'cleanup_authorization', 'scope')} | {
        'units': [{k: v for k, v in row.items() if not k.startswith('_')} for row in rows[offset:offset + limit]],
        'observed_units': len(rows), 'offset': offset,
        'next_offset': offset + limit if offset + limit < len(rows) else None}


def verify(service, inventory_id, unit_id, control, fetch=None):
    inventory = service.get(inventory_id, 'package_inventory')
    unit = next((u for u in inventory['units'] if u['unit_id'] == unit_id), None)
    if unit is None:
        raise EvidenceError('包单元不属于该发现记录')
    _scan, project, target = source_candidate(service, inventory['scan_id'], inventory['candidate_id'])
    package = checked_path(project, project / unit['relative_path'])
    for name, expected in inventory['_scope_identities'].items():
        if Path(name) not in package.parents:
            continue
        checked_path(project, name)
        if stamp(Path(name), identity=True) != expected:
            raise EvidenceError('包目录已被替换，请重新发现')
    if stamp(package, identity=True) != unit['_identity']:
        raise EvidenceError('包目录已被替换，请重新发现')
    control.phase('verify_package', package)
    try:
        node, cache = cache_tools() if fetch is None else (None, None)
        evidence = compare_package(project, unit['relative_path'], node=node, cache=cache, fetch=fetch, control=control)
    except IntegrityError as exc:
        evidence = {'status': 'BLOCKED', 'code': str(exc), 'cleanup_authorization': False}
    except ScanLimitExceeded:
        evidence = {'status': 'PARTIAL', 'code': 'PACKAGE_ENTRY_LIMIT', 'cleanup_authorization': False}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        evidence = {'status': 'BLOCKED', 'code': 'IO_FORMAT_OR_BUDGET_FAILURE', 'cleanup_authorization': False}
    control.checkpoint()
    return {'id': uuid4().hex, 'kind': 'package_evidence', 'root': inventory['root'],
        'scan_id': inventory['scan_id'], 'candidate_id': inventory['candidate_id'],
        'inventory_id': inventory_id, 'unit_id': unit_id, 'relative_path': unit['relative_path'],
        'evidence_version': 1, 'verifier': 'npm-local-archive-v1', 'result': evidence,
        'entries_checked': control.progress['entries_checked'],
        'entries_enumerated': control.progress['entries_enumerated'], 'cleanup_authorization': False}


class PackageJobs:
    def __init__(self, service):
        self.service, self.lock, self.events = service, threading.Lock(), {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='package-analysis')
        self.closed = False
        with service.connection() as conn:
            for row in conn.execute("SELECT data FROM documents WHERE kind='package_job'").fetchall():
                job = json.loads(row[0])
                if job['status'] in ACTIVE:
                    job.update(status='INTERRUPTED', finished_at=time.time(), error='服务已重启；原分析不会自动重发')
                    service._save(conn, job)

    def start(self, request_id, scan_id, candidate_id, inventory_id=None, unit_id=None):
        if bool(inventory_id) != bool(unit_id):
            raise EvidenceError('核验必须同时指定发现记录和包单元')
        binding = dict(scan_id=scan_id, candidate_id=candidate_id, inventory_id=inventory_id, unit_id=unit_id)
        job_id = 'packagejob_' + UUID(str(request_id)).hex
        with self.lock, self.service.connection() as conn:
            if self.closed:
                raise Conflict('服务正在退出')
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute("SELECT data FROM documents WHERE id=? AND kind='package_job'", (job_id,)).fetchone()
            if row:
                job = json.loads(row[0])
                if any(job.get(k) != v for k, v in binding.items()):
                    raise Conflict('同一请求不能更换包分析范围')
                return job
            count = conn.execute("SELECT count(*) FROM documents WHERE kind='package_job' AND "
                "json_extract(data, '$.status') IN ('QUEUED','RUNNING','CANCELLING')").fetchone()[0]
            if count >= 2:
                raise Conflict('已有包分析正在处理或等待，请先查看原记录')
            scan, _project, _target = source_candidate(self.service, scan_id, candidate_id)
            if inventory_id:
                inventory = self.service._load(conn, inventory_id, 'package_inventory')
                if (inventory['scan_id'], inventory['candidate_id']) != (scan_id, candidate_id) or not any(
                        u['unit_id'] == unit_id for u in inventory['units']):
                    raise EvidenceError('包单元与原候选不匹配')
            control = ScanControl(max_entries=MAX_FS_ENTRIES if unit_id else DISCOVERY_ENTRIES)
            job = {'id': job_id, 'kind': 'package_job', 'root': scan['root'], **binding,
                'status': 'QUEUED', 'created_at': time.time(), 'result_id': None, 'cleanup_authorization': False}
            self.service._save(conn, job)
            self.events[job_id] = control.cancelled
        with self.lock:
            if self.closed:
                control.cancelled.set()
            try:
                self.executor.submit(self._run, job_id, control)
            except RuntimeError:
                self.events.pop(job_id, None)
                self._finish(job_id, 'INTERRUPTED')
        return job

    def get(self, job_id):
        return self.service.get(job_id, 'package_job')

    def result(self, job_id):
        job = self.get(job_id)
        if job['status'] != 'COMPLETED' or not job['result_id']:
            raise Conflict('分析尚未完成或已中断')
        result = self.service.get(job['result_id'], 'package_evidence' if job['unit_id'] else 'package_inventory')
        return result if job['unit_id'] else inventory_page(result, limit=20)

    def cancel(self, job_id):
        with self.lock, self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            job = self.service._load(conn, job_id, 'package_job')
            if job['status'] in ACTIVE:
                job['status'] = 'CANCELLING'
                if job_id in self.events:
                    self.events[job_id].set()
                self.service._save(conn, job)
            return job

    def _finish(self, job_id, status, error=None):
        with self.service.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            job = self.service._load(conn, job_id, 'package_job')
            if job['status'] in ACTIVE:
                job.update(status='CANCELLED' if job['status'] == 'CANCELLING' else status, finished_at=time.time())
                if error:
                    job['error'] = error
                self.service._save(conn, job)

    def _run(self, job_id, control):
        try:
            with self.service.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                job = self.service._load(conn, job_id, 'package_job')
                control.checkpoint()
                if job['status'] != 'QUEUED':
                    raise ScanCancelled()
                job.update(status='RUNNING', started_at=time.time())
                self.service._save(conn, job)
            result = (verify(self.service, job['inventory_id'], job['unit_id'], control) if job['unit_id'] else
                      discover(self.service, job['scan_id'], job['candidate_id'], control))
            with self.service.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                job = self.service._load(conn, job_id, 'package_job')
                control.checkpoint()
                if job['status'] != 'RUNNING':
                    raise ScanCancelled()
                self.service._save(conn, result)
                job.update(status='COMPLETED', result_id=result['id'], finished_at=time.time())
                self.service._save(conn, job)
        except ScanCancelled:
            self._finish(job_id, 'CANCELLED')
        except Exception:
            self._finish(job_id, 'FAILED', '包分析范围已变化或不可读取，请保留原记录并重新发现')
        finally:
            with self.lock:
                self.events.pop(job_id, None)

    def close(self):
        with self.lock:
            self.closed = True
            for event in self.events.values():
                event.set()
        self.executor.shutdown(wait=True)
