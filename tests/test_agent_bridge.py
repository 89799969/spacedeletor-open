"""Real API rules exercised through the narrow adapter, using artificial files."""
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_tools.bridge import BridgeError, WorkspaceBridge
from app.workspace.service import WorkspaceService


@pytest.fixture
def adapter(tmp_path):
    import app.workspace.api as api
    from app.main import app
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'package.json').write_text('{"scripts":{"build":"demo"}}')
    (root / 'main.py').write_text('value = 1')
    (root / '__pycache__').mkdir()
    (root / '__pycache__/main.cpython-312.pyc').write_bytes(b'test-only')
    (root / 'dist').mkdir()
    (root / 'dist/manual.txt').write_text('keep this artificial document')
    service = WorkspaceService(tmp_path / 'ledger.sqlite', lambda _p: pytest.fail('adapter invoked recycler'))
    app.dependency_overrides[api.get_service] = lambda: service
    calls = []
    with TestClient(app, base_url='http://127.0.0.1') as client:
        def transport(request):
            calls.append(request.url.path)
            response = client.request(request.method, request.url.path,
                                      headers=dict(request.headers), content=request.content)
            return httpx.Response(response.status_code, content=response.content, request=request)
        bridge = WorkspaceBridge('http://127.0.0.1:8000/api/v1/workspace', root,
                                 transport=httpx.MockTransport(transport))
        try:
            yield bridge, service, root, calls
        finally:
            bridge.close()
            app.dependency_overrides.clear()
            service.close()


def test_adapter_uses_existing_eligibility_and_only_creates_unapproved_draft(adapter):
    bridge, service, root, calls = adapter
    scan = bridge.scan_workspace()
    assert len(scan['candidates']) == 2 and scan['execution_authorization'] is False
    by_kind = {c['kind']: c for c in scan['candidates']}
    assert by_kind['__pycache__']['eligible'] and not by_kind['dist']['eligible']
    assert all(not c['relative_path'].startswith(str(root)) for c in scan['candidates'])
    review = bridge.inspect_candidate(scan['scan_id'], by_kind['dist']['candidate_id'])
    assert review['decision'] == 'REVIEW' and review['cloud_calls'] == 0
    assert not review['execution_authorization']
    with pytest.raises(BridgeError, match='program-verified'):
        bridge.draft_cleanup_plan(scan['scan_id'], [by_kind['dist']['candidate_id']])
    draft = bridge.draft_cleanup_plan(scan['scan_id'], [by_kind['__pycache__']['candidate_id']])
    stored = service.get(draft['plan_id'])
    assert stored['status'] == 'DRAFT' and not stored.get('approval_hash')
    assert not draft['execution_authorization'] and 'approval_token' not in json.dumps(draft)
    assert (root / '__pycache__').is_dir() and (root / 'dist/manual.txt').is_file()
    assert not any(p.endswith(('/approval', '/execute')) for p in calls)


def test_refined_task_returns_the_requested_candidate_page_not_unrelated_first_page(adapter):
    bridge, service, root, _calls = adapter
    for i in range(60):
        folder = root / f'module-{i:02d}'
        (folder / '__pycache__').mkdir(parents=True)
        (folder / 'main.py').write_text('value=1')
        (folder / '__pycache__/main.cpython-312.pyc').write_bytes(b'artificial')
    target = root / 'z-last/.pytest_cache'
    target.mkdir(parents=True)
    (target / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55d')
    started = bridge.start_scan()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        first = bridge.get_scan_status(started['job_id'])
        if 'result' in first:
            break
        time.sleep(.01)
    page = first['result']
    assert page['offset'] == 0 and page['total_candidates'] > 50
    assert not any(c['relative_path']=='z-last/.pytest_cache' for c in page['candidates'])
    source = service.get(page['scan_id'], 'scan')
    candidate = next(c for c in source['candidates'] if c['path']==str(target))
    second = bridge.refine_candidate(source['id'],candidate['candidate_id'])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        refined = bridge.get_scan_status(second['job_id'])
        if 'result' in refined:
            break
        time.sleep(.01)
    result = refined['result']
    assert result['offset'] == 50 and len(result['candidates']) <= 50
    assert result['scan_id'] != source['id'] and result['total_candidates']==page['total_candidates']
    assert any(c['candidate_id']==candidate['candidate_id'] for c in result['candidates'])
    assert bridge.list_candidates(result['scan_id'],offset=0)['offset'] == 0
    assert service.get(source['id'], 'scan') == source and not service.recent_plans()


def test_arbitrary_history_and_injected_candidate_ids_fail_before_http(adapter):
    bridge, _service, _root, calls = adapter
    with pytest.raises(BridgeError, match='not owned'):
        bridge.list_candidates('../../plans/secret')
    assert calls == []
    scan = bridge.scan_workspace()
    count = len(calls)
    with pytest.raises(BridgeError, match='does not belong'):
        bridge.inspect_candidate(scan['scan_id'], '../../private')
    assert len(calls) == count + 1  # Only the owned snapshot was fetched.
    with pytest.raises(BridgeError, match='distinct'):
        bridge.draft_cleanup_plan(scan['scan_id'], ['same', 'same'])


def test_review_detects_changed_candidate_without_making_a_plan(adapter):
    bridge, service, root, _calls = adapter
    scan = bridge.scan_workspace()
    candidate = next(c for c in scan['candidates'] if c['kind'] == 'dist')
    (root / 'dist/manual.txt').write_text('changed after scanning')
    with pytest.raises(BridgeError, match='HTTP 400'):
        bridge.inspect_candidate(scan['scan_id'], candidate['candidate_id'])
    assert service.recent_plans() == []


def test_page_reuse_is_isolated_historical_data_but_review_still_reaches_backend(adapter):
    bridge, _service, root, calls = adapter
    page = bridge.scan_workspace()
    scan_id = page['scan_id']
    expected = json.loads(json.dumps(page))
    page['coverage']['status'] = 'MUTATED_BY_CALLER'
    page['candidates'][0]['eligible'] = 'MUTATED_BY_CALLER'
    count = len(calls)
    assert bridge.list_candidates(scan_id) == expected
    assert len(calls) == count
    reread = bridge.list_candidates(scan_id)
    reread['candidates'].clear()
    assert bridge.list_candidates(scan_id) == expected
    candidate = next(c for c in expected['candidates'] if c['kind'] == 'dist')
    (root / 'dist/manual.txt').write_text('changed after cached page')
    with pytest.raises(BridgeError, match='HTTP 400'):
        bridge.inspect_candidate(scan_id, candidate['candidate_id'])
    assert len(calls) > count
    # A cached page cannot establish ownership after an ID expires.
    del bridge.scans[scan_id]
    with pytest.raises(BridgeError, match='not owned'):
        bridge.list_candidates(scan_id)


def test_page_cache_has_byte_and_entry_limits_and_invalid_pages_do_not_fetch(adapter, monkeypatch):
    import agent_tools.bridge as module
    bridge, _service, _root, calls = adapter
    scan_id = bridge.scan_workspace()['scan_id']
    count = len(calls)
    for offset, limit in [(False, 1), (0, True), (-1, 50), (0, 51)]:
        with pytest.raises(BridgeError, match='offset'):
            bridge.list_candidates(scan_id, offset, limit)
    assert len(calls) == count
    monkeypatch.setattr(module, 'PAGE_CACHE_ENTRIES', 2)
    for offset in range(1, 5):
        bridge.list_candidates(scan_id, offset, 1)
        assert len(bridge.page_cache) <= 2
    monkeypatch.setattr(module, 'PAGE_CACHE_BYTES', 1)
    bridge.page_cache.clear()
    bridge.list_candidates(scan_id)
    assert not bridge.page_cache  # Oversize pages are returned, never truncated.
    monkeypatch.setattr(module, 'PAGE_CACHE_BYTES', 1200)
    for offset in range(6):
        bridge.list_candidates(scan_id, offset, 1)
        assert sum(map(len, bridge.page_cache.values())) <= 1200


@pytest.mark.parametrize('url', [
    'https://example.com/api/v1/workspace', 'http://localhost:8000/api/v1/workspace',
    'http://127.0.0.1:8000/arbitrary', 'http://user:pass@127.0.0.1:8000/api/v1/workspace',
    'http://127.0.0.1:8000/api/v1/workspace?redirect=evil',
    'http://127.0.0.1:8000/api/v1/workspace#fragment', 'http://127.0.0.1/api/v1/workspace',
])
def test_endpoint_is_fixed_loopback_without_credential_or_path_injection(tmp_path, url):
    with pytest.raises(BridgeError, match='exact loopback'):
        WorkspaceBridge(url, tmp_path)


def test_bridge_does_not_follow_redirects_or_retry_failed_mutations(tmp_path):
    calls = []
    def transport(request):
        calls.append(str(request.url))
        if request.url.path.endswith('/session'):
            return httpx.Response(200, json={'session_token': 'test-only-secret'})
        return httpx.Response(307, headers={'Location': 'https://outside.invalid/'})
    bridge = WorkspaceBridge('http://127.0.0.1:8000/api/v1/workspace', tmp_path,
                             transport=httpx.MockTransport(transport))
    try:
        with pytest.raises(BridgeError, match='HTTP 307'):
            bridge.scan_workspace()
        assert len(calls) == 2 and all(c.startswith('http://127.0.0.1:8000/') for c in calls)
    finally:
        bridge.close()


def test_candidate_projection_rejects_outside_paths(adapter):
    bridge, _service, root, _calls = adapter
    with pytest.raises(BridgeError, match='outside'):
        bridge._candidate({'path': str(root.parent / 'private')})


def completed(bridge, job):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = bridge.get_scan_status(job['job_id'])
        if state['status'] == 'COMPLETED':
            return state['result']
        assert state['status'] in {'QUEUED', 'RUNNING'}
        time.sleep(.01)
    pytest.fail('Owned scan did not complete')


def test_async_refinement_preserves_source_and_rejects_partial_inspection(adapter, monkeypatch):
    from app.workspace import jobs
    bridge, service, root, calls = adapter
    for index in range(60):
        (root / 'dist' / f'file-{index}').write_text('artificial retained content')
    monkeypatch.setattr(jobs, 'MAX_ENTRIES', 24)
    source = completed(bridge, bridge.start_scan())
    candidate = next(c for c in source['candidates'] if c['kind'] == 'dist')
    assert not candidate['size_exact'] and not candidate['eligible']
    assert source['coverage']['status'] == 'PARTIAL'
    before = service.get(source['scan_id'], 'scan')
    count = len(calls)
    with pytest.raises(BridgeError, match='incomplete'):
        bridge.inspect_candidate(source['scan_id'], candidate['candidate_id'])
    assert len(calls) == count + 1  # Read snapshot only, never start a review.
    monkeypatch.setattr(jobs, 'MAX_ENTRIES', 200)
    refined = completed(bridge, bridge.start_scan(source['scan_id'], candidate['candidate_id']))
    after = next(c for c in refined['candidates'] if c['candidate_id'] == candidate['candidate_id'])
    assert refined['scan_id'] != source['scan_id'] and after['size_exact']
    assert not after['eligible']  # Complete historical dist still has no rebuild proof.
    assert service.get(source['scan_id'], 'scan') == before
    assert service.recent_plans() == [] and (root / 'dist/manual.txt').is_file()


def test_async_continuation_and_scope_rejection(adapter, monkeypatch):
    from app.workspace import jobs
    bridge, service, root, calls = adapter
    for index in range(40):
        (root / f'ordinary-{index}').write_text('x')
    monkeypatch.setattr(jobs, 'MAX_ENTRIES', 24)
    source = completed(bridge, bridge.start_scan())
    assert source['coverage']['can_continue_discovery']
    before = service.get(source['scan_id'], 'scan')
    result = completed(bridge, bridge.start_scan(source['scan_id']))
    assert result['scan_id'] != source['scan_id']
    assert service.get(source['scan_id'], 'scan') == before
    count = len(calls)
    with pytest.raises(BridgeError, match='not owned'):
        bridge.start_scan('foreign-scan')
    with pytest.raises(BridgeError, match='not owned'):
        bridge.get_scan_status('../../plans/secret')
    with pytest.raises(BridgeError, match='requires'):
        bridge.start_scan(candidate_id='arbitrary')
    assert len(calls) == count


def test_lost_scan_response_and_temporary_404_reconcile_without_post_replay(tmp_path):
    posts, reads = [], []
    def transport(request):
        path = request.url.path
        if path.endswith('/session'):
            return httpx.Response(200, json={'session_token': 'test-token', 'capabilities': {'adaptive_scan': True}})
        if request.method == 'POST':
            data = json.loads(request.content)
            posts.append(data)
            raise httpx.ReadTimeout('Simulated response loss after submission', request=request)
        if path.endswith('/result'):
            return httpx.Response(200, json={'id': 'saved-snapshot', 'root': str(tmp_path),
                'candidates': [], 'coverage': {'status': 'COMPLETE'}})
        reads.append(path)
        if len(reads) == 1:
            return httpx.Response(404)
        job_id = 'scanjob_' + posts[0]['request_id'].replace('-', '')
        return httpx.Response(200, json={'id': job_id, 'root': str(tmp_path), 'status': 'COMPLETED'})
    bridge = WorkspaceBridge('http://127.0.0.1:8000/api/v1/workspace', tmp_path,
                             transport=httpx.MockTransport(transport))
    try:
        submitted = bridge.start_scan()
        assert submitted['status'] == 'SUBMISSION_UNCONFIRMED'
        assert bridge.get_scan_status(submitted['job_id'])['status'] == 'SUBMISSION_UNCONFIRMED'
        recovered = bridge.get_scan_status(submitted['job_id'])
        assert recovered['status'] == 'COMPLETED' and recovered['result']['scan_id'] == 'saved-snapshot'
        assert len(posts) == 1 and len(reads) == 2
        assert recovered['execution_authorization'] is False
    finally:
        bridge.close()


def test_uncertain_task_cache_is_bounded_without_evicting_recovery_ids(tmp_path):
    posts = []
    def transport(request):
        if request.url.path.endswith('/session'):
            return httpx.Response(200, json={'session_token': 'test-token', 'capabilities': {'adaptive_scan': True}})
        posts.append(request)
        raise httpx.ReadTimeout('Simulated lost response', request=request)
    bridge = WorkspaceBridge('http://127.0.0.1:8000/api/v1/workspace', tmp_path,
                             transport=httpx.MockTransport(transport))
    try:
        tasks = [bridge.start_scan()['job_id'] for _ in range(8)]
        with pytest.raises(BridgeError, match='Eight tasks'):
            bridge.start_scan()
        assert list(bridge.jobs) == tasks and len(posts) == 8
    finally:
        bridge.close()


def test_completed_task_keeps_recovery_id_until_result_is_delivered(tmp_path):
    result_reads = []
    def transport(request):
        if request.url.path.endswith('/session'):
            return httpx.Response(200, json={'session_token': 'test-token', 'capabilities': {'adaptive_scan': True}})
        if request.method == 'POST':
            job_id = 'scanjob_' + json.loads(request.content)['request_id'].replace('-', '')
            return httpx.Response(202, json={'id': job_id, 'root': str(tmp_path), 'status': 'COMPLETED'})
        if request.url.path.endswith('/result'):
            result_reads.append(request)
            if len(result_reads) == 1:
                raise httpx.ReadTimeout('Result download lost', request=request)
            return httpx.Response(200, json={'id': 'delivered', 'root': str(tmp_path), 'candidates': []})
        job_id = request.url.path.rsplit('/', 1)[-1]
        return httpx.Response(200, json={'id': job_id, 'root': str(tmp_path), 'status': 'COMPLETED'})
    bridge = WorkspaceBridge('http://127.0.0.1:8000/api/v1/workspace', tmp_path,
                             transport=httpx.MockTransport(transport))
    try:
        job = bridge.start_scan()
        assert bridge.jobs[job['job_id']] == 'RESULT_PENDING'
        with pytest.raises(BridgeError, match='outcome may be unknown'):
            bridge.get_scan_status(job['job_id'])
        assert bridge.jobs[job['job_id']] == 'RESULT_PENDING'
        result = bridge.get_scan_status(job['job_id'])
        assert result['result']['scan_id'] == 'delivered'
        assert bridge.jobs[job['job_id']] == 'COMPLETED'
        assert len(result_reads) == 2
    finally:
        bridge.close()


def test_old_backend_is_rejected_before_any_async_submission(tmp_path):
    calls = []
    def transport(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={'session_token': 'test-token', 'capabilities': {'scan_jobs': True}})
    bridge = WorkspaceBridge('http://127.0.0.1:8000/api/v1/workspace', tmp_path,
                             transport=httpx.MockTransport(transport))
    try:
        with pytest.raises(BridgeError, match='does not advertise adaptive_scan'):
            bridge.start_scan()
        assert calls == [('GET', '/api/v1/workspace/session')]
        assert not bridge.jobs
    finally:
        bridge.close()


def test_metadata_only_backend_cannot_create_agent_draft(tmp_path):
    calls = []
    def transport(request):
        calls.append(request.method)
        if request.url.path.endswith('/session'):
            return httpx.Response(200, json={'session_token': 'test-token', 'capabilities': {'adaptive_scan': True}})
        return httpx.Response(200, json={'id': 'owned', 'root': str(tmp_path),
            'candidates': [{'candidate_id': 'cache', 'eligible': True}]})
    bridge = WorkspaceBridge('http://127.0.0.1:8000/api/v1/workspace', tmp_path,
                             transport=httpx.MockTransport(transport))
    try:
        bridge.scans['owned'] = True
        with pytest.raises(BridgeError, match='content_bound_plans'):
            bridge.draft_cleanup_plan('owned', ['cache'])
        assert 'POST' not in calls
    finally:
        bridge.close()
