import json

from fastapi.testclient import TestClient
import pytest

from app.workspace.review import EvidenceTools, MAX_MANIFEST_BYTES, review
from app.workspace.scanner import EvidenceError, scan_workspace
from app.workspace.service import WorkspaceService
from scripts.workspace_fixtures import content_snapshot


def fixture(tmp_path, kind='dist'):
    root = tmp_path / 'private-project'
    root.mkdir()
    (root / 'package.json').write_text(json.dumps({'name': 'private-project', 'scripts': {'build': 'private-command --secret PRIVATE_MARKER'}}))
    (root / 'package-lock.json').write_text('{}')
    (root / kind).mkdir()
    (root / kind / 'keep.txt').write_text('hand-kept file')
    scan = scan_workspace(root)
    return root, scan, scan['candidates'][0]


def test_local_evidence_reports_declarations_without_claiming_rebuild(tmp_path):
    root, scan, candidate = fixture(tmp_path)
    before = content_snapshot(root)
    output = review(scan, candidate)
    facts = {f['id']: f for f in output['facts']}
    assert facts['P1']['value']['build_declared'] is True
    assert facts['P1']['value']['build_verified'] is False
    assert facts['L1']['value']['lock_names'] == ['package-lock.json']
    assert {q['id'] for q in output['questions']} == {'usage', 'manual_changes'}
    assert output['eligible'] is False and output['execution_authorization'] is False
    assert output['cloud_calls'] == 0 and content_snapshot(root) == before


@pytest.mark.parametrize('context', [{'usage': 'active'}, {'manual_changes': 'yes'}])
def test_known_user_context_stops_analysis_without_model_or_tool_calls(tmp_path, context):
    _, scan, candidate = fixture(tmp_path)
    output = review(scan, candidate, use_cloud=True, turn=lambda *_: pytest.fail('unnecessary model call'), **context)
    assert output['decision'] == 'RETAIN'
    assert output['questions'] == [] and output['tool_trace'] == [] and output['cloud_calls'] == 0
    assert output['eligible'] is False


def test_bytecode_tool_finds_missing_sources_without_reading_source_contents(tmp_path):
    root = tmp_path / 'python'
    (root / '__pycache__').mkdir(parents=True)
    (root / 'pyproject.toml').write_text('[project]\nname="sample"')
    (root / 'kept.py').write_text('PRIVATE_SOURCE_CONTENT')
    (root / '__pycache__' / 'kept.pyc').write_bytes(b'fake')
    (root / '__pycache__' / 'gone.pyc').write_bytes(b'fake')
    scan = scan_workspace(root)
    output = review(scan, scan['candidates'][0])
    inventory = next(f['value'] for f in output['facts'] if f['id'] == 'B1')
    assert inventory['matched_sources'] == 1 and inventory['missing_sources'] == 1
    assert 'PRIVATE_SOURCE_CONTENT' not in json.dumps(output)


@pytest.mark.parametrize('change', ['candidate', 'manifest'])
def test_changed_evidence_never_reaches_model(tmp_path, change):
    root, scan, candidate = fixture(tmp_path)
    path = root / ('dist/keep.txt' if change == 'candidate' else 'package.json')
    path.write_text('changed')
    with pytest.raises(EvidenceError, match='变化'):
        review(scan, candidate, use_cloud=True, turn=lambda *_: pytest.fail('stale evidence reached model'))


def tool_request(name='project_manifest', arguments='{}'):
    return {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call-1', 'type': 'function',
                'function': {'name': name, 'arguments': arguments}}]}


def final_message(**changes):
    value = {'decision': 'REVIEW', 'citations': ['P1'], 'questions': [],
             'claims': [{'fact_id': 'P1', 'field': 'build_declared', 'value': True}]}
    value.update(changes)
    return {'role': 'assistant', 'content': json.dumps(value)}


def test_model_selects_bound_tool_then_cites_fact_without_private_data(tmp_path):
    root, scan, candidate = fixture(tmp_path)
    before = content_snapshot(root)
    calls = []
    def model(messages, descriptors):
        encoded = json.dumps(messages)
        assert str(root) not in encoded and 'PRIVATE_MARKER' not in encoded and 'private-command' not in encoded
        calls.append(descriptors)
        if len(calls) == 1:
            assert {d['function']['name'] for d in descriptors} == {'project_manifest', 'dependency_locks'}
            return tool_request(), {'total_tokens': 11}
        assert descriptors is None
        assert messages[-1]['role'] == 'tool' and json.loads(messages[-1]['content'])['id'] == 'P1'
        return final_message(), {'total_tokens': 13}
    output = review(scan, candidate, use_cloud=True, turn=model)
    assert output['cloud_calls'] == 2 and output['total_tokens'] == 24
    assert output['model_explanation']['citations'] == ['P1']
    # The model's empty question list must not hide unknown user intent.
    assert len(output['questions']) == 2
    assert {t['tool'] for t in output['tool_trace']} == {'project_manifest', 'dependency_locks'}
    assert candidate['eligible'] is False and content_snapshot(root) == before


@pytest.mark.parametrize('model_response', [tool_request('delete'), tool_request(arguments='{"path":"outside"}'),
                                    {'tool_calls': [tool_request()['tool_calls'][0]] * 2},
                                    {'content': json.dumps({'decision': 'CLEAN'})}])
def test_invalid_model_plans_fall_back_to_local_checks(tmp_path, model_response):
    root, scan, candidate = fixture(tmp_path)
    before = content_snapshot(root)
    output = review(scan, candidate, use_cloud=True, turn=lambda *_: (model_response, {}))
    assert output['error'] and output['decision'] == 'REVIEW'
    assert output['cloud_calls'] == 1 and output['total_tokens'] is None
    assert output['token_receipts_missing'] == 1
    assert {t['tool'] for t in output['tool_trace']} == {'project_manifest', 'dependency_locks'}
    assert content_snapshot(root) == before


@pytest.mark.parametrize('change', [{'citations': ['fabricated']}, {'questions': ['delete_now']}, {'decision': 'RETAIN'}])
def test_model_cannot_invent_citations_questions_or_user_intent(tmp_path, change):
    _, scan, candidate = fixture(tmp_path)
    responses = iter([(tool_request(), {}), (final_message(**change), {})])
    output = review(scan, candidate, use_cloud=True, turn=lambda *_: next(responses))
    assert output['error'] and output['model_explanation'] is None
    assert output['cloud_calls'] == 2 and output['decision'] == 'REVIEW'


def test_timeout_after_tool_preserves_observed_fact_and_does_not_retry(tmp_path):
    _, scan, candidate = fixture(tmp_path)
    calls = []
    def model(*_):
        calls.append(1)
        if len(calls) == 1:
            return tool_request(), {'total_tokens': 10}
        raise TimeoutError('synthetic timeout')
    output = review(scan, candidate, use_cloud=True, turn=model)
    assert len(calls) == 2 and output['cloud_calls'] == 2
    assert output['total_tokens'] is None and output['token_receipts_missing'] == 1
    assert any(f['id'] == 'P1' for f in output['facts'])


def test_tool_read_bound_and_duplicate_guard(tmp_path):
    root, _, _ = fixture(tmp_path)
    (root / 'package.json').write_text(json.dumps({'scripts': {'build': 'x' * MAX_MANIFEST_BYTES}}))
    scan = scan_workspace(root)
    tools = EvidenceTools(scan, scan['candidates'][0])
    assert tools.call('project_manifest')['value']['status'] == 'UNAVAILABLE'
    with pytest.raises(ValueError, match='重复'):
        tools.call('project_manifest')


def test_target_prefers_maven_manifest_in_mixed_project(tmp_path):
    root, _, _ = fixture(tmp_path, 'target')
    (root / 'package.json').write_text('{}')
    (root / 'pom.xml').write_text('<project><build><directory>private-custom-output</directory></build></project>')
    scan = scan_workspace(root)
    report = review(scan, scan['candidates'][0])
    value = next(f['value'] for f in report['facts'] if f['id'] == 'P1')
    assert value['build_declared'] and value['custom_output']
    assert 'private-custom-output' not in json.dumps(report)


def test_api_local_review_cloud_disabled_and_plan_gate(tmp_path, monkeypatch):
    from app.main import app
    from app.workspace.api import get_service
    root, _, _ = fixture(tmp_path)
    service = WorkspaceService(tmp_path / 'state.sqlite', lambda _: pytest.fail('review invoked recycler'))
    app.dependency_overrides[get_service] = lambda: service
    monkeypatch.delenv('SPACEDELETOR_ENABLE_CLOUD', raising=False)
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            session = client.get('/api/v1/workspace/session').json()
            assert session['capabilities']['evidence_review']
            headers = {'X-Workspace-Session': session['session_token']}
            scan = client.post('/api/v1/workspace/scan', json={'root_path': str(root)}, headers=headers).json()
            body = {'scan_id': scan['id'], 'candidate_id': scan['candidates'][0]['candidate_id']}
            assert client.post('/api/v1/workspace/review', json=body).status_code == 403
            output = client.post('/api/v1/workspace/review', json=body, headers=headers)
            assert output.status_code == 200 and output.json()['execution_authorization'] is False
            assert client.post('/api/v1/workspace/review', json={**body, 'candidate_id': 'foreign'}, headers=headers).status_code == 400
            assert client.post('/api/v1/workspace/review', json={**body, 'use_cloud': True}, headers=headers).status_code == 409
            assert client.post('/api/v1/workspace/review', json={**body, 'usage': 'invented'}, headers=headers).status_code == 422
            assert client.post('/api/v1/workspace/plans', json={'scan_id': scan['id'], 'candidate_ids': [body['candidate_id']]}, headers=headers).status_code == 400
    finally:
        app.dependency_overrides.clear()
        service.close()


def test_whole_pilot_budget_rejects_before_creating_cases_or_calls(tmp_path, monkeypatch):
    from scripts.evaluate_evidence_agent import pilot
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    with pytest.raises(ValueError, match='12'):
        pilot(tmp_path, cloud=True, max_cloud_calls=11, turn=lambda *_: pytest.fail('preflight invoked model'))
    assert list(tmp_path.iterdir()) == []


def test_pilot_combines_all_cases_under_one_budget_without_claiming_real_user_quality(tmp_path, monkeypatch):
    from scripts.evaluate_evidence_agent import pilot
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    calls = []
    def model(messages, descriptors):
        calls.append(1)
        if descriptors:
            return tool_request(descriptors[0]['function']['name']), {'total_tokens': 1}
        fact = json.loads(messages[-1]['content'])
        field = 'status' if 'status' in fact['value'] else 'lock_names'
        return final_message(citations=[fact['id']], claims=[{'fact_id': fact['id'], 'field': field,
                                                             'value': fact['value'][field]}]), {'total_tokens': 2}
    report = pilot(tmp_path, cloud=True, max_cloud_calls=12, turn=model)
    assert len(calls) == report['budget']['actual_model_requests'] == 12
    assert report['budget']['total_tokens'] == 18
    assert report['real_user_effectiveness'] == 'NOT_MEASURED'
    assert all(all(c['checks'].values()) for c in report['cases'])
