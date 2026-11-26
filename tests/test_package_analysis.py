"""Artificial package trees exercise scoped discovery, proof and recovery."""
import base64
import gzip
import hashlib
import io
import json
import threading
import time
import tarfile
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.workspace import package_analysis as packages
from app.workspace.progress import ScanControl
from app.workspace.scanner import EvidenceError
from app.workspace.service import Conflict, WorkspaceService


def materialize(root, name='demo'):
    target = root / 'node_modules' / name
    target.mkdir(parents=True)
    manifest = json.dumps({'name': name, 'version': '1.0.0'})
    files = {'package.json': manifest, 'index.js': 'original'}
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        for key, value in files.items():
            data = value.encode()
            info = tarfile.TarInfo('package/' + key); info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
            (target / key).write_bytes(data)
    compressed = gzip.compress(stream.getvalue())
    integrity = 'sha512-' + base64.b64encode(hashlib.sha512(compressed).digest()).decode()
    (root / 'package.json').write_text('{"private":true}')
    lock_path = root / 'package-lock.json'
    lock = json.loads(lock_path.read_text()) if lock_path.exists() else {'lockfileVersion': 3, 'packages': {}}
    lock['packages']['node_modules/' + name] = {'version': '1.0.0',
        'resolved': 'https://registry.example.invalid/demo.tgz', 'integrity': integrity}
    lock_path.write_text(json.dumps(lock))
    return target, compressed


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / 'project'; root.mkdir()
    target, compressed = materialize(root)
    service = WorkspaceService(tmp_path / 'ledger.sqlite', lambda _: pytest.fail('No recycle allowed'))
    scan = service.scan(root)
    candidate = next(c for c in scan['candidates'] if c['kind'] == 'node_modules')
    yield service, root, target, compressed, scan, candidate
    service.close()


def saved_inventory(setup, control=None):
    service, _root, _target, _compressed, scan, candidate = setup
    inventory = packages.discover(service, scan['id'], candidate['candidate_id'], control or ScanControl(max_entries=2000))
    with service.connection() as conn:
        service._save(conn, inventory)
    return inventory


def done(jobs, job):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = jobs.get(job['id'])
        if state['status'] not in packages.ACTIVE:
            return state
        time.sleep(.01)
    pytest.fail('Package job did not settle')


def test_partial_parent_has_complete_independent_package_evidence(setup):
    service, root, _target, compressed, _scan, _candidate = setup
    bulk = root / 'node_modules/bulk'; bulk.mkdir()
    for i in range(200):
        (bulk / str(i)).write_bytes(b'artificial')
    partial = service.scan_document(root, ScanControl(max_entries=40))
    with service.connection() as conn:
        service._save(conn, partial)
    candidate = next(c for c in partial['candidates'] if c['kind'] == 'node_modules')
    assert candidate['size_exact'] is False and candidate['eligible'] is False
    inventory = packages.discover(service, partial['id'], candidate['candidate_id'], ScanControl(max_entries=40))
    assert inventory['parent_size_exact'] is False and inventory['discovery_complete']
    with service.connection() as conn:
        service._save(conn, inventory)
    unit = next(u for u in inventory['units'] if u['relative_path'] == 'node_modules/demo')
    control = ScanControl(max_entries=40)
    evidence = packages.verify(service, inventory['id'], unit['unit_id'], control, fetch=lambda _: compressed)
    assert evidence['result']['status'] == 'MATCHED_CACHE_ARCHIVE'
    assert not evidence['cleanup_authorization'] and evidence['entries_checked'] < 40
    assert service.get(partial['id'], 'scan') == partial
    with pytest.raises(EvidenceError, match='证据不足'):
        service.create_plan(partial['id'], [unit['unit_id']])
    assert not service.recent_plans()


@pytest.mark.parametrize('change', ['same_length', 'extra', 'source_missing', 'bad_lock', 'cache_miss'])
def test_package_results_do_not_confuse_difference_missing_proof_and_success(setup, change):
    service, root, target, compressed, _scan, _candidate = setup
    inventory = saved_inventory(setup); unit = inventory['units'][0]
    fetch = lambda _: compressed
    if change == 'same_length':
        original = (target / 'index.js').stat()
        (target / 'index.js').write_text('modified')
        import os
        os.utime(target / 'index.js', ns=(original.st_atime_ns, original.st_mtime_ns))
    elif change == 'extra':
        (target / 'manual.txt').write_text('keep artificial file')
    elif change == 'source_missing':
        (root / 'package-lock.json').unlink()
    elif change == 'bad_lock':
        (root / 'package-lock.json').write_text('{bad')
    else:
        def fetch(_): raise packages.IntegrityError('CACHE_MISS')
    evidence = packages.verify(service, inventory['id'], unit['unit_id'], ScanControl(max_entries=20000), fetch=fetch)
    assert evidence['result']['status'] == ('INSTALLED_CONTENT_DIFFERS' if change in {'same_length', 'extra'} else 'BLOCKED')
    assert not evidence['cleanup_authorization']


def test_scoped_packages_pagination_and_budget_are_truthful(setup):
    service, root, _target, _compressed, scan, candidate = setup
    materialize(root, '@scope/tiny')
    inventory = saved_inventory(setup)
    assert {u['relative_path'] for u in inventory['units']} == {'node_modules/demo', 'node_modules/@scope/tiny'}
    first = packages.inventory_page(inventory, 0, 1)
    second = packages.inventory_page(inventory, first['next_offset'], 1)
    assert len(first['units']) == len(second['units']) == 1
    assert '_identity' not in first['units'][0] and second['next_offset'] is None
    limited = packages.discover(service, scan['id'], candidate['candidate_id'], ScanControl(max_entries=1))
    assert limited['discovery_complete'] is False
    assert limited['entries_checked'] <= 1 and limited['entries_enumerated'] <= 1


def test_unit_scope_and_replaced_directory_are_rejected(setup):
    service, root, target, compressed, _scan, _candidate = setup
    inventory = saved_inventory(setup)
    with pytest.raises(EvidenceError, match='不属于'):
        packages.verify(service, inventory['id'], 'unknown', ScanControl(), fetch=lambda _: compressed)
    target.rename(root / 'saved-demo')
    materialize(root)
    with pytest.raises(EvidenceError, match='替换'):
        packages.verify(service, inventory['id'], inventory['units'][0]['unit_id'], ScanControl(), fetch=lambda _: compressed)


def test_job_recovery_binding_and_api_reject_paths(setup):
    import app.workspace.api as api
    from app.main import app
    service, _root, _target, _compressed, scan, candidate = setup
    app.dependency_overrides[api.get_service] = lambda: service
    request_id = str(uuid4())
    body = {'request_id': request_id, 'scan_id': scan['id'], 'candidate_id': candidate['candidate_id']}
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            token = client.get('/api/v1/workspace/session').json()['session_token']
            headers = {'X-Workspace-Session': token}
            assert client.post('/api/v1/workspace/package-jobs', json=body).status_code == 403
            assert client.post('/api/v1/workspace/package-jobs', headers=headers, json={**body, 'path': '../private'}).status_code == 422
            started = client.post('/api/v1/workspace/package-jobs', headers=headers, json=body)
            assert started.status_code == 202
            job = started.json(); assert done(service.package_jobs, job)['status'] == 'COMPLETED'
            assert client.post('/api/v1/workspace/package-jobs', headers=headers, json=body).json()['id'] == job['id']
            assert client.post('/api/v1/workspace/package-jobs', headers=headers, json={**body, 'candidate_id': 'other'}).status_code == 409
            result = client.get('/api/v1/workspace/package-jobs/' + job['id'] + '/result', headers=headers).json()
            assert result['observed_units'] == 1 and result['cleanup_authorization'] is False
            assert client.get('/api/v1/workspace/package-inventories/' + result['id'] + '?limit=51', headers=headers).status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_cancel_does_not_publish_result_and_restart_preserves_unknown(setup, monkeypatch):
    service, _root, _target, _compressed, scan, candidate = setup
    entered, release = threading.Event(), threading.Event()
    original = packages.discover
    def wait(*args):
        entered.set(); assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(packages, 'discover', wait)
    job = service.package_jobs.start(uuid4(), scan['id'], candidate['candidate_id'])
    try:
        assert entered.wait(5)
        service.package_jobs.cancel(job['id'])
    finally:
        release.set()
    assert done(service.package_jobs, job)['status'] == 'CANCELLED'
    with pytest.raises(Conflict): service.package_jobs.result(job['id'])
    with service.connection() as conn:
        service._save(conn, {'id': 'packagejob_' + uuid4().hex, 'kind': 'package_job', 'status': 'RUNNING'})
    service.package_jobs.close()
    recovered = packages.PackageJobs(service)
    try:
        with service.connection() as conn:
            rows = [json.loads(row[0]) for row in conn.execute("SELECT data FROM documents WHERE kind='package_job'")]
        assert any(row['status'] == 'INTERRUPTED' for row in rows)
    finally:
        recovered.close()


def test_shared_verification_budget_stops_without_claiming_match(setup):
    service, _root, _target, compressed, _scan, _candidate = setup
    inventory = saved_inventory(setup)
    control = ScanControl(max_entries=1)
    result = packages.verify(service, inventory['id'], inventory['units'][0]['unit_id'], control, fetch=lambda _: compressed)
    assert result['result']['status'] == 'PARTIAL'
    assert control.progress['entries_checked'] <= 1


def test_scope_links_are_not_followed_even_for_directory_type_checks(setup, monkeypatch):
    _service, root, _target, _compressed, _scan, _candidate = setup
    link = root / 'node_modules/@linked'; link.mkdir()
    original_link, original_dir = packages.is_link, type(link).is_dir
    monkeypatch.setattr(packages, 'is_link', lambda p, *args: True if p == link else original_link(p, *args))
    def directory(p):
        assert p != link, 'Must reject link before following directory metadata'
        return original_dir(p)
    monkeypatch.setattr(type(link), 'is_dir', directory)
    inventory = saved_inventory(setup)
    assert inventory['skipped_entries'] == 1
    assert all('@linked' not in u['relative_path'] for u in inventory['units'])
