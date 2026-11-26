"""Real ledger/local tools and controlled HTTP provider; no paid requests."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_tools.local_client import LocalClient
from app.workspace.service import Conflict, WorkspaceService


def settle(service, id):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        job = service.assistant_jobs.get(id)
        if job['status'] not in {'QUEUED', 'RUNNING', 'CANCELLING'}:
            return job
        time.sleep(.02)
    pytest.fail('Owned assistant worker did not reach a terminal state')


@pytest.fixture
def setup(tmp_path, monkeypatch):
    import app.workspace.assistant_jobs as jobs
    monkeypatch.setattr(jobs, 'configuration', lambda: {'base': 'https://api.deepseek.com',
        'key': 'artificial-private-key', 'model': 'deepseek-flash'})
    root = tmp_path / 'project'
    root.mkdir()
    (root / 'pyproject.toml').write_text('[project]\nname="synthetic"\n')
    (root / '.pytest_cache').mkdir()
    (root / '.pytest_cache/CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55d\n')
    service = WorkspaceService(tmp_path / 'ledger.sqlite', lambda _: pytest.fail('Unexpected recycler call'))
    original = httpx.AsyncClient

    def provider(handler):
        monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: original(**kwargs,
                            transport=httpx.MockTransport(handler)))
    yield SimpleNamespace(service=service, root=root, provider=provider)
    service.close()


def model_call(name, arguments, n):
    return {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call-' + str(n), 'type': 'function',
        'function': {'name': name, 'arguments': json.dumps(arguments)}}]}


def response(message):
    return httpx.Response(200, json={'usage': {'total_tokens': 100},
        'choices': [{'finish_reason': 'tool_calls' if message.get('tool_calls') else 'stop', 'message': message}]})


def install_model(setup):
    attempts = []

    async def handler(request):
        payload = json.loads(request.content)
        assert str(setup.root) not in request.content.decode()
        with setup.service.connection() as conn:
            row = conn.execute("SELECT data FROM documents WHERE kind='assistant_job' AND json_extract(data,'$.status')='RUNNING'").fetchone()
        assert json.loads(row[0])['_trace']['requests'][-1]['status'] == 'IN_FLIGHT'
        attempts.append(payload)
        if len(payload['messages']) == 2:
            return response(model_call('start_scan', {}, len(attempts)))
        observed = json.loads(payload['messages'][-1]['content'])
        if observed['status'] == 'COMPLETED':
            page = observed['result']
            final = {'scan_id': page['scan_id'], 'workspace_coverage': page['coverage']['status'],
                'candidates': [{k: c[k] for k in ('candidate_id', 'size_exact', 'eligible')} for c in page['candidates']],
                'execution_authorization': False}
            return response({'role': 'assistant', 'content': json.dumps(final)})
        # A provider double waits for the real scan, then asks the normal query tool.
        for _ in range(200):
            if setup.service.scan_jobs.get(observed['job_id'])['status'] == 'COMPLETED':
                break
            await asyncio.sleep(.01)
        return response(model_call('get_scan_status', {'job_id': observed['job_id']}, len(attempts)))
    setup.provider(handler)
    return attempts


def test_real_local_tools_and_ledger_complete_with_idempotent_request(setup):
    attempts = install_model(setup)
    request = uuid4()
    job = setup.service.assistant_jobs.start(str(setup.root), 'Inspect known cache', request)
    same = setup.service.assistant_jobs.start(str(setup.root), 'Inspect known cache', request)
    assert same['id'] == job['id']
    done = settle(setup.service, job['id'])
    assert done['status'] == 'COMPLETED' and done['request_count'] == len(attempts) == 3
    assert done['total_tokens'] == 300
    assert done['result']['candidates'][0]['eligible'] is True
    assert done['execution_authorization'] is False and not setup.service.recent_plans()
    assert '_trace' not in done and 'artificial-private-key' not in json.dumps(done)
    with pytest.raises(Conflict):
        setup.service.assistant_jobs.start(str(setup.root), 'Different task', request)


@pytest.mark.parametrize('target,expected', [('.pytest_cache','COMPLETED'), ('dist','INCOMPLETE')])
def test_target_contract_is_bound_to_request_and_persisted_with_local_fallback(setup,target,expected):
    attempts = install_model(setup)
    request = uuid4()
    started = setup.service.assistant_jobs.start(str(setup.root),'Inspect requested directory',request,[target])
    done = settle(setup.service,started['id'])
    assert done['status'] == expected and done['facts_verified'] is True
    assert done['required_targets'] == [target]
    assert done['task_coverage']['status'] == ('SATISFIED' if expected=='COMPLETED' else 'INCOMPLETE')
    assert done['request_count']==len(attempts)==3 and not setup.service.recent_plans()
    if expected=='INCOMPLETE':
        assert done['failure_code']=='REQUIRED_TARGETS_INCOMPLETE' and done['result'] is None
        assert done['saved_scan']['scan_id']
        assert done['task_coverage']['targets'][0]['status']=='NOT_REPORTED'
    before = len(attempts)
    assert setup.service.assistant_jobs.start(str(setup.root),'Inspect requested directory',request,[target])['id']==done['id']
    with pytest.raises(Conflict):
        setup.service.assistant_jobs.start(str(setup.root),'Inspect requested directory',request,[])
    assert len(attempts)==before


def test_invalid_target_never_allocates_job_or_contacts_provider(setup):
    attempts = install_model(setup)
    with pytest.raises(Conflict):
        setup.service.assistant_jobs.start(str(setup.root),'Inspect directory',uuid4(),['../dist'])
    with setup.service.connection() as conn:
        assert conn.execute("SELECT count(*) FROM documents WHERE kind='assistant_job'").fetchone()[0]==0
    assert not attempts


def test_cancel_inflight_preserves_known_usage_and_prevents_tool_dispatch(setup):
    entered, release = threading.Event(), threading.Event()
    attempts = []

    async def handler(request):
        attempts.append(request)
        entered.set()
        await asyncio.to_thread(release.wait, 5)
        return response(model_call('start_scan', {}, 1))
    setup.provider(handler)
    job = setup.service.assistant_jobs.start(str(setup.root), 'Inspect cache', uuid4())
    try:
        assert entered.wait(4)
        assert setup.service.assistant_jobs.cancel(job['id'])['status'] == 'CANCELLING'
    finally:
        release.set()
    done = settle(setup.service, job['id'])
    assert done['status'] == 'CANCELLED' and done['total_tokens'] == 100 and len(attempts) == 1
    with setup.service.connection() as conn:
        assert conn.execute("SELECT count(*) FROM documents WHERE kind='scan_job'").fetchone()[0] == 0


def test_cancel_before_send_does_not_count_an_intent_as_a_provider_request(setup, monkeypatch):
    attempts = []
    setup.provider(lambda request: attempts.append(request) or response(model_call('start_scan', {}, 1)))
    original = setup.service.assistant_jobs._loop

    async def loop(client, config, task, trace, save, required_targets=()):
        with setup.service.connection() as conn:
            id = conn.execute("SELECT id FROM documents WHERE kind='assistant_job'").fetchone()[0]
        setup.service.assistant_jobs.cancel(id)
        return await original(client, config, task, trace, save, required_targets)
    monkeypatch.setattr(setup.service.assistant_jobs, '_loop', loop)
    job = setup.service.assistant_jobs.start(str(setup.root), 'Inspect cache', uuid4())
    done = settle(setup.service, job['id'])
    assert done['status'] == 'CANCELLED' and done['request_count'] == 0 and not attempts
    assert done['total_tokens'] == 0
    assert done['requests'][0]['status'] == 'NOT_SENT'


def test_capacity_and_cancelled_queue_never_send_an_extra_request(setup):
    entered, release = threading.Event(), threading.Event()
    attempts = []
    async def handler(request):
        attempts.append(request)
        entered.set()
        await asyncio.to_thread(release.wait, 5)
        return response({'role': 'assistant', 'content': '{}'})
    setup.provider(handler)
    first = setup.service.assistant_jobs.start(str(setup.root), 'First task', uuid4())
    try:
        assert entered.wait(4)
        second = setup.service.assistant_jobs.start(str(setup.root), 'Second task', uuid4())
        with pytest.raises(Conflict):
            setup.service.assistant_jobs.start(str(setup.root), 'Third task', uuid4())
        assert setup.service.assistant_jobs.cancel(second['id'])['status'] == 'CANCELLED'
    finally:
        release.set()
    assert settle(setup.service, first['id'])['status'] == 'INCOMPLETE'
    assert settle(setup.service, second['id'])['status'] == 'CANCELLED' and len(attempts) == 1


def test_restart_marks_inflight_unknown_and_never_resubmits(tmp_path):
    path = tmp_path / 'ledger.sqlite'
    service = WorkspaceService(path)
    id = 'assistant_' + uuid4().hex
    doc = {'id': id, 'kind': 'assistant_job', 'root': 'synthetic', 'task': 'Synthetic task',
           'status': 'RUNNING', '_run': 'old-process', '_trace': {'requests': [
               {'attempt': 1, 'status': 'IN_FLIGHT', 'usage': None}], 'verified_result': None}}
    with service.connection() as conn:
        service._save(conn, doc)
    service.close()
    # Emulate an abrupt exit, rather than pretend graceful close leaves RUNNING.
    with service.connection() as conn:
        service._save(conn, doc)
    reopened = WorkspaceService(path)
    try:
        recovered = reopened.assistant_jobs.get(id)
        assert recovered['status'] == 'INTERRUPTED'
        assert recovered['requests'][0]['status'] == 'UNKNOWN' and recovered['total_tokens'] is None
        assert recovered['known_total_tokens'] == 0
    finally:
        reopened.close()


def test_http_guard_consent_and_result_contract(setup, monkeypatch):
    import app.workspace.api as api
    from app.main import app
    monkeypatch.setattr(api, '_service', setup.service)
    install_model(setup)
    body = {'root_path': str(setup.root), 'task': 'Inspect known cache', 'request_id': str(uuid4()), 'use_cloud': True,
            'required_targets': ['.pytest_cache']}
    headers = {'X-Workspace-Session': api.SESSION_TOKEN}
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert client.post('/api/v1/workspace/assistant-jobs', json=body).status_code == 403
        assert client.post('/api/v1/workspace/assistant-jobs', json=body | {'use_cloud': False}, headers=headers).status_code == 422
        for targets in (['dist']*11, ['x'*513], 'dist', [False]):
            assert client.post('/api/v1/workspace/assistant-jobs', json=body | {'required_targets':targets}, headers=headers).status_code == 422
        assert client.post('/api/v1/workspace/assistant-jobs', json=body | {'required_targets':['../dist']}, headers=headers).status_code == 409
        started = client.post('/api/v1/workspace/assistant-jobs', json=body, headers=headers)
        assert started.status_code == 202
        done = settle(setup.service, started.json()['id'])
        result = client.get('/api/v1/workspace/assistant-jobs/' + done['id'], headers=headers)
        assert result.status_code == 200 and result.json()['status'] == 'COMPLETED'
        assert result.json()['result']['scan_id'] == done['result']['scan_id']
        assert result.json()['task_coverage']['status']=='SATISFIED'


def test_local_client_rejects_execution_and_wrong_argument_types(setup):
    client = LocalClient(setup.service, setup.root)
    try:
        for name, args in [('execute', {}), ('start_scan', {'workspace': 'outside'}),
                           ('list_candidates', {'scan_id': 'outside', 'limit': True}),
                           ('list_candidates', {'scan_id': 'outside', 'limit': 51})]:
            assert asyncio.run(client.call_tool(name, args)).is_error
        assert not setup.service.recent_plans()
    finally:
        client.close()


def install_budget_model(setup):
    attempts = []
    async def handler(request):
        payload = json.loads(request.content)
        attempts.append(payload)
        if len(payload['messages']) == 2:
            message = model_call('start_scan', {}, len(attempts))
        else:
            observed = json.loads(payload['messages'][-1]['content'])
            job_id = observed['job_id']
            for _ in range(200):
                if setup.service.scan_jobs.get(job_id)['status'] == 'COMPLETED':
                    break
                await asyncio.sleep(.01)
            # Deliberately spends the remaining model budget querying the same
            # real job, never submits a final claim or a second scan.
            message = model_call('get_scan_status', {'job_id': job_id}, len(attempts))
        return response(message)
    setup.provider(handler)
    return attempts


def test_budget_exhaustion_keeps_completed_local_snapshot_loadable_without_model_final(setup):
    attempts = install_budget_model(setup)
    job = setup.service.assistant_jobs.start(str(setup.root), 'Inspect fixture cache', uuid4())
    done = settle(setup.service, job['id'])
    assert done['status'] == 'INCOMPLETE' and done['failure_code'] == 'FINAL_RESPONSE_REQUIRED'
    assert done['request_count'] == len(attempts) == 6 and done['total_tokens'] == 600
    assert done['result'] is None  # No model final was verified.
    saved = done['saved_scan']
    scan = setup.service.get(saved['scan_id'], 'scan')
    assert saved['source'] == 'SAVED_LOCAL_SCAN' and saved['candidate_count'] == len(scan['candidates']) == 1
    assert saved['eligible_candidate_count'] == 1 and saved['partial_candidate_count'] == 0
    assert saved['execution_authorization'] is False and not setup.service.recent_plans()
    # Reload and local snapshot access must not dispatch model calls.
    assert setup.service.assistant_jobs.get(job['id'])['saved_scan'] == saved
    assert len(attempts) == 6


def test_http_saved_partial_scan_can_be_refined_locally_without_more_model_calls(setup, monkeypatch):
    import app.workspace.api as api
    import app.workspace.jobs as scan_jobs
    from app.main import app
    monkeypatch.setattr(scan_jobs, 'MAX_ENTRIES', 35)
    monkeypatch.setattr(api, '_service', setup.service)
    for name in ('.pytest_cache', '.ruff_cache'):
        folder = setup.root / name
        folder.mkdir(exist_ok=True)
        (folder / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55d\n')
        for i in range(20):
            (folder / f'value-{i}').write_bytes(b'artificial cache')
    attempts = install_budget_model(setup)
    prefix = '/api/v1/workspace'
    headers = {'X-Workspace-Session': api.SESSION_TOKEN}
    with TestClient(app, base_url='http://127.0.0.1') as client:
        created = client.post(prefix + '/assistant-jobs', headers=headers, json={
            'root_path': str(setup.root), 'task': 'Inspect caches', 'request_id': str(uuid4()), 'use_cloud': True})
        assert created.status_code == 202
        done = settle(setup.service, created.json()['id'])
        visible = client.get(prefix + '/assistant-jobs/' + done['id'], headers=headers).json()
        saved = visible['saved_scan']
        assert visible['result'] is None and visible['status'] == 'INCOMPLETE'
        assert saved['candidate_count'] == saved['partial_candidate_count'] == 2
        source = client.get(prefix + '/snapshots/' + saved['scan_id'], headers=headers).json()
        candidate_id = source['candidates'][0]['candidate_id']
        blocked = client.post(prefix + '/plans', headers=headers, json={
            'scan_id': source['id'], 'candidate_ids': [candidate_id]})
        assert blocked.status_code == 400
        next_job = client.post(prefix + '/scans', headers=headers, json={'root_path': str(setup.root),
            'request_id': str(uuid4()), 'source_scan_id': source['id'], 'candidate_id': candidate_id}).json()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            next_job = client.get(prefix + '/scans/' + next_job['id'], headers=headers).json()
            if next_job['status'] == 'COMPLETED':
                break
            time.sleep(.01)
        assert next_job['status'] == 'COMPLETED'
        refined = client.get(prefix + '/scans/' + next_job['id'] + '/result', headers=headers).json()
        assert refined['id'] != source['id'] and refined['coverage']['status'] == 'PARTIAL'
        target = next(c for c in refined['candidates'] if c['candidate_id'] == candidate_id)
        assert target['eligible'] is True and target['size_exact'] is True
        assert sum(c['size_exact'] is False for c in refined['candidates']) == 1
        assert refined['scanned_entries'] <= 35 and refined['coverage']['entries_enumerated'] <= 35
        assert client.get(prefix + '/snapshots/' + source['id'], headers=headers).json() == source
        assert len(attempts) == 6 and not setup.service.recent_plans()


def test_provider_failure_before_reading_scan_page_preserves_partial_local_receipt(setup, monkeypatch):
    import app.workspace.jobs as scan_jobs
    monkeypatch.setattr(scan_jobs, 'MAX_ENTRIES', 35)
    for i in range(100):
        (setup.root / '.pytest_cache' / f'value-{i}').write_bytes(b'artificial cache')
    attempts = []
    async def handler(request):
        payload = json.loads(request.content)
        attempts.append(payload)
        if len(attempts) == 1:
            return response(model_call('start_scan', {}, 1))
        observed = json.loads(payload['messages'][-1]['content'])
        for _ in range(200):
            if setup.service.scan_jobs.get(observed['job_id'])['status'] == 'COMPLETED':
                break
            await asyncio.sleep(.01)
        return httpx.Response(402, json={'error': 'Artificial provider failure'})
    setup.provider(handler)
    started = setup.service.assistant_jobs.start(str(setup.root), 'Inspect cache', uuid4())
    done = settle(setup.service, started['id'])
    assert done['status'] == 'INCOMPLETE' and done['result'] is None
    assert len(attempts) == done['request_count'] == 2
    assert done['known_total_tokens'] == 100 and done['total_tokens'] is None
    assert done['requests'][-1]['http_status'] == 402
    saved = done['saved_scan']
    assert saved['coverage']['status'] == 'PARTIAL'
    assert saved['partial_candidate_count'] == 1 and saved['eligible_candidate_count'] == 0
    scan = setup.service.get(saved['scan_id'], 'scan')
    assert scan['scanned_entries'] <= 35 and scan['coverage']['entries_enumerated'] <= 35
    assert scan['candidates'][0]['eligible'] is False
    assert setup.service.get(started['id'], 'assistant_job')['_trace']['model_tool_calls'][0]['name'] == 'start_scan'
    assert len(setup.service.get(started['id'], 'assistant_job')['_trace']['model_tool_calls']) == 1
    assert setup.service.assistant_jobs.get(started['id'])['saved_scan'] == saved
    assert setup.service.get(saved['scan_id'], 'scan') == scan
    assert not setup.service.recent_plans() and len(attempts) == 2


@pytest.mark.parametrize('invalid', ['foreign_job', 'foreign_snapshot', 'query_only', 'forged_final',
                                    'unpublished', 'missing_job'])
def test_saved_scan_requires_owned_published_receipt_and_matching_workspace(setup, invalid):
    other = setup.root.parent / 'other-project'
    other.mkdir()
    job = setup.service.scan_jobs.start(str(other if invalid == 'foreign_job' else setup.root))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = setup.service.scan_jobs.get(job['id'])
        if job['status'] == 'COMPLETED':
            break
        time.sleep(.01)
    assert job['status'] == 'COMPLETED'
    call = {'name':'start_scan', 'status':'RETURNED', 'result':{'job_id':job['id']}}
    trace = {'requests':[], 'model_tool_calls':[call]}
    if invalid == 'foreign_snapshot':
        scan = setup.service.get(job['result_id'], 'scan')
        scan['root'] = str(other)
        with setup.service.connection() as conn:
            setup.service._save(conn, scan)
    elif invalid == 'query_only':
        call['name'] = 'get_scan_status'
        call['arguments'] = {'job_id':job['id']}
    elif invalid == 'forged_final':
        trace['model_tool_calls'] = []
        trace['verified_result'] = {'scan_id':job['result_id']}
    elif invalid == 'unpublished':
        job['status'] = 'CANCELLED'
        with setup.service.connection() as conn:
            setup.service._save(conn, job)
    elif invalid == 'missing_job':
        call['result']['job_id'] = 'scanjob_' + uuid4().hex
    doc = {'id':'assistant_' + uuid4().hex, 'root':str(setup.root), 'status':'INCOMPLETE', '_trace':trace}
    visible = setup.service.assistant_jobs.public(doc)
    assert visible['saved_scan'] is None and visible['result'] is None


def test_restart_can_read_owned_saved_scan_without_replaying_unknown_request(setup):
    job = setup.service.scan_jobs.start(str(setup.root))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = setup.service.scan_jobs.get(job['id'])
        if job['status'] == 'COMPLETED':
            break
        time.sleep(.01)
    assert job['status'] == 'COMPLETED'
    doc = {'id':'assistant_' + uuid4().hex,'kind':'assistant_job', 'root':str(setup.root),
        'status':'RUNNING','_run':'previous-process', 'task':'Artificial interrupted task',
        '_trace':{'requests':[{'attempt':1,'status':'RESPONSE_RECEIVED','usage':{'total_tokens':100}},
                              {'attempt':2,'status':'IN_FLIGHT','usage':None}],
                  'model_tool_calls':[{'name':'start_scan','status':'RETURNED','result':{'job_id':job['id']}}]}}
    setup.service.close()
    with setup.service.connection() as conn:
        setup.service._save(conn, doc)
    reopened = WorkspaceService(setup.service.db_path)
    try:
        recovered = reopened.assistant_jobs.get(doc['id'])
        assert recovered['status'] == 'INTERRUPTED' and recovered['result'] is None
        assert recovered['total_tokens'] is None and recovered['requests'][-1]['status'] == 'UNKNOWN'
        assert recovered['saved_scan']['scan_id'] == job['result_id']
        assert recovered['saved_scan']['candidate_count'] == 1
        with reopened.connection() as conn:
            assert conn.execute("SELECT count(*) FROM documents WHERE kind='scan_job'").fetchone()[0] == 1
    finally:
        reopened.close()
