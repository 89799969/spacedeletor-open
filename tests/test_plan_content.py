"""Plan preview must bind bytes, including Windows restored-time counterexamples."""
import os
from types import SimpleNamespace

import pytest

from app.workspace.service import Conflict, WorkspaceService
from app.workspace.scanner import EvidenceError


def fixture_project(tmp_path):
    root = tmp_path / 'project';root.mkdir()
    (root / 'pyproject.toml').write_text('[project]\nname="fixture"')
    cache = root / '.pytest_cache';cache.mkdir()
    (cache / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55')
    (cache / 'data').write_bytes(b'original')
    return root, cache


def test_same_length_change_after_approval_never_reaches_recycler(tmp_path):
    root, cache = fixture_project(tmp_path)
    data = cache / 'data'
    calls = []
    service = WorkspaceService(tmp_path / 'ledger.sqlite', lambda _: calls.append('unexpected'))
    try:
        scan = service.scan(root)
        plan = service.create_plan(scan['id'], [scan['candidates'][0]['candidate_id']])
        token = service.approve(plan['id'], True)['approval_token']
        info = data.stat()
        data.write_bytes(b'modified')
        os.utime(data, ns=(info.st_atime_ns, info.st_mtime_ns))
        result = service.execute(plan['id'], token)
        assert calls == []
        assert result['items'][0]['status'] == 'STALE'
        assert data.read_bytes() == b'modified'
    finally:
        service.close()


def test_missing_binding_blocks_legacy_approval_and_execution_but_allows_rejection(tmp_path):
    root, _cache = fixture_project(tmp_path)
    calls = []
    service = WorkspaceService(tmp_path / 'ledger.sqlite', lambda _: calls.append('unexpected'))
    try:
        scan = service.scan(root)
        plan = service.create_plan(scan['id'], [scan['candidates'][0]['candidate_id']])
        token = service.approve(plan['id'], True)['approval_token']
        with service.connection() as conn:
            plan = service._load(conn, plan['id'], 'plan')
            plan['items'][0].pop('content_binding')
            service._save(conn, plan)
        with pytest.raises(Conflict, match='旧计划'):
            service.approve(plan['id'], True)
        with pytest.raises(Conflict, match='旧计划'):
            service.execute(plan['id'], token)
        assert calls == [] and service.get(plan['id'])['status'] == 'APPROVED'
        assert service.approve(plan['id'], False)['plan']['status'] == 'REJECTED'
    finally:
        service.close()


def test_plan_content_budget_is_shared_across_selected_directories(tmp_path, monkeypatch):
    from app.workspace import plan_content
    root, _cache = fixture_project(tmp_path)
    extra = root / '.ruff_cache';extra.mkdir()
    (extra / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55')
    service = WorkspaceService(tmp_path / 'ledger.sqlite')
    try:
        scan = service.scan(root)
        sizes = [c['size_bytes'] for c in scan['candidates']]
        monkeypatch.setattr(plan_content, 'MAX_BINDING_BYTES', max(sizes))
        with pytest.raises(EvidenceError, match='预算'):
            service.create_plan(scan['id'], [c['candidate_id'] for c in scan['candidates']])
        assert service.recent_plans() == []
    finally:
        service.close()


def test_read_budget_failure_during_execution_preserves_item(tmp_path, monkeypatch):
    from app.workspace import plan_content
    root, cache = fixture_project(tmp_path)
    calls = []
    service = WorkspaceService(tmp_path / 'ledger.sqlite', lambda _: calls.append('unexpected'))
    try:
        scan = service.scan(root)
        plan = service.create_plan(scan['id'], [scan['candidates'][0]['candidate_id']])
        token = service.approve(plan['id'], True)['approval_token']
        monkeypatch.setattr(plan_content, 'MAX_BINDING_BYTES', 1)
        result = service.execute(plan['id'], token)
        assert calls == [] and result['items'][0]['status'] == 'STALE' and cache.is_dir()
    finally:
        service.close()


def test_descriptor_ctime_difference_does_not_reject_unchanged_content(tmp_path, monkeypatch):
    from app.workspace import plan_content
    root, _cache = fixture_project(tmp_path)
    original = plan_content.os.fstat
    def distinct_api_timestamp(fd):
        value = original(fd)
        fields = ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
        attributes = {k: getattr(value, k) for k in fields}
        attributes['st_ctime_ns'] += 1234567
        return SimpleNamespace(**attributes)
    service = WorkspaceService(tmp_path / 'ledger.sqlite')
    try:
        scan = service.scan(root)
        monkeypatch.setattr(plan_content.os, 'fstat', distinct_api_timestamp)
        plan = service.create_plan(scan['id'], [scan['candidates'][0]['candidate_id']])
        assert plan['items'][0]['content_binding']['format'] == plan_content.DIRECTORY_FORMAT
    finally:
        service.close()


def test_pause_arriving_during_content_check_stops_before_recycle(tmp_path, monkeypatch):
    import app.workspace.service as module
    root, cache = fixture_project(tmp_path)
    calls = []
    service = WorkspaceService(tmp_path / 'ledger.sqlite', lambda _: calls.append('unexpected'))
    try:
        scan = service.scan(root)
        plan = service.create_plan(scan['id'], [scan['candidates'][0]['candidate_id']])
        token = service.approve(plan['id'], True)['approval_token']
        actual = module.bind_directory
        def request_pause(*args):
            proof = actual(*args)
            service.control(plan['id'], 'pause')
            return proof
        monkeypatch.setattr(module, 'bind_directory', request_pause)
        result = service.execute(plan['id'], token)
        assert result['status'] == 'PAUSED' and result['items'][0]['status'] == 'PENDING'
        assert calls == [] and cache.is_dir()
    finally:
        service.close()
