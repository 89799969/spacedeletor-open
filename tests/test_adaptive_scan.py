"""Bounded work, fair discovery, explicit unknowns and immutable refinement."""
import copy
from pathlib import Path
import time
from uuid import uuid4

import pytest

from app.workspace.progress import ScanControl
from app.workspace.scanner import EvidenceError, refine_scan, scan_workspace
from app.workspace.service import WorkspaceService


def project(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'pyproject.toml').write_text('[project]\nname="fixture"')
    (root / 'main.py').write_text('value=1')
    (root / '__pycache__').mkdir()
    (root / '__pycache__/main.cpython-312.pyc').write_bytes(b'disposable')
    return root


def test_large_candidate_does_not_starve_small_eligible_neighbor(tmp_path):
    root = project(tmp_path)
    large = root / 'node_modules'
    large.mkdir()
    for i in range(180):
        (large / f'{i}.txt').write_bytes(b'keep')
    control = ScanControl(max_entries=60)
    result = scan_workspace(root, control)
    by_kind = {c['kind']: c for c in result['candidates']}
    assert by_kind['__pycache__']['eligible'] and by_kind['__pycache__']['size_exact']
    assert not by_kind['node_modules']['eligible'] and not by_kind['node_modules']['size_exact']
    assert by_kind['node_modules']['fingerprint'] is None
    assert 0 < by_kind['node_modules']['file_count'] < 180
    assert result['scanned_entries'] <= 60 and result['coverage']['entries_enumerated'] <= 60
    assert result['coverage']['discovery_complete'] and result['coverage']['status'] == 'PARTIAL'
    assert len(list(large.iterdir())) == 180


def test_on_demand_refinement_creates_full_evidence_without_mutating_source(tmp_path):
    root = project(tmp_path)
    cache = root / '.pytest_cache'
    cache.mkdir()
    (cache / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55')
    for i in range(100):
        (cache / f'{i}.txt').write_bytes(b'generated')
    source = scan_workspace(root, ScanControl(max_entries=35))
    original = copy.deepcopy(source)
    candidate = next(c for c in source['candidates'] if c['kind'] == '.pytest_cache')
    assert not candidate['size_exact'] and not candidate['eligible']
    result = refine_scan(source, candidate['candidate_id'], ScanControl(max_entries=250))
    complete = next(c for c in result['candidates'] if c['kind'] == '.pytest_cache')
    assert complete['eligible'] and complete['size_exact'] and complete['file_count'] == 101
    assert source == original


def test_continuation_discovers_other_branches_under_each_round_limit(tmp_path):
    root = project(tmp_path)
    for i in range(16):
        module = root / f'module-{i:02}'
        (module / '__pycache__').mkdir(parents=True)
        (module / 'unit.py').write_text('value=1')
        (module / '__pycache__/unit.cpython-312.pyc').write_bytes(b'x')
    result = None
    for _ in range(20):
        result = scan_workspace(root, ScanControl(max_entries=30), seed=result)
        assert result['scanned_entries'] <= 30 and result['coverage']['entries_enumerated'] <= 30
        assert len({c['candidate_id'] for c in result['candidates']}) == len(result['candidates'])
        if result['coverage']['discovery_complete']:
            break
    assert result['coverage']['discovery_complete']
    assert len(result['candidates']) == 17


def test_changed_directory_cannot_silently_resume_cursor(tmp_path):
    root = project(tmp_path)
    for i in range(20):
        (root / f'file-{i}').write_text('x')
    source = scan_workspace(root, ScanControl(max_entries=12))
    before_stamp = source['discovery_frontier'][0]['stamp']
    deadline = time.monotonic() + 0.5
    while True:
        (root / 'new-file').write_text('changes directory stamp')
        info = root.stat()
        if [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns] != before_stamp:
            break
        assert time.monotonic() < deadline
        (root / 'new-file').unlink()
        time.sleep(0.02)
    with pytest.raises(EvidenceError, match='目录已变化'):
        scan_workspace(root, ScanControl(max_entries=12), seed=source)


def test_flat_directory_reports_non_advancing_cursor_instead_of_infinite_continuation(tmp_path):
    root = project(tmp_path)
    for index in range(30):
        (root / f'flat-{index}').write_text('x')
    result = None
    for _ in range(8):
        result = scan_workspace(root, ScanControl(max_entries=12), seed=result)
        assert result['scanned_entries'] <= 12
        assert result['coverage']['entries_enumerated'] <= 12
        if not result['coverage']['can_continue_discovery']:
            break
    assert result['coverage']['status'] == 'PARTIAL'
    assert result['coverage']['pending_directories'] == 1
    assert not result['coverage']['can_continue_discovery']
    assert (root / 'flat-29').read_text() == 'x'


def test_partial_cannot_enter_plan_even_if_flag_is_corrupted_and_refinement_has_new_id(tmp_path):
    root = project(tmp_path)
    service = WorkspaceService(tmp_path / 'state.sqlite', lambda _p: pytest.fail('unexpected recycle'))
    try:
        source = service.scan(root)
        source['candidates'][0].update(size_exact=False, eligible=True)
        with service.connection() as conn:
            service._save(conn, source)
        with pytest.raises(EvidenceError):
            service.create_plan(source['id'], [source['candidates'][0]['candidate_id']])
        refined = service.scan_document(root, source_scan_id=source['id'],
                                        candidate_id=source['candidates'][0]['candidate_id'])
        assert refined['id'] != source['id'] and refined['candidates'][0]['size_exact']
        assert service.get(source['id'], 'scan')['candidates'][0]['size_exact'] is False
    finally:
        service.close()


def test_refinement_job_deduplicates_exact_scope_and_finishes(tmp_path):
    root = project(tmp_path)
    service = WorkspaceService(tmp_path / 'state.sqlite')
    try:
        source = service.scan(root)
        candidate_id = source['candidates'][0]['candidate_id']
        request_id = uuid4()
        job = service.scan_jobs.start(root, request_id, source_scan_id=source['id'], candidate_id=candidate_id)
        assert service.scan_jobs.start(root, request_id, source_scan_id=source['id'], candidate_id=candidate_id)['id'] == job['id']
        with pytest.raises(EvidenceError, match='范围'):
            service.scan_jobs.start(root, request_id, source_scan_id=source['id'])
        deadline = time.monotonic() + 5
        while service.scan_jobs.get(job['id'])['status'] in {'QUEUED', 'RUNNING'} and time.monotonic() < deadline:
            time.sleep(.01)
        result = service.scan_jobs.result(job['id'])
        assert result['id'] != source['id'] and result['candidates'][0]['eligible']
    finally:
        service.close()
