import json

import httpx
import pytest

from app.workspace.triage import cloud_evidence, cloud_advice
from scripts.benchmark_workspace import CloudCallBudget


def item():
    return {'kind': 'node_modules', 'size_bytes': 100, 'file_count': 2,
            'project': r'D:\private\project', 'eligible': False,
            'context': {r'D:\private\project\package.json': 'local-hash',
                        '/private/project/package-lock.json': 'local-hash'},
            'evidence': ['未声明本地依赖']}


def labeled(index=0):
    # Synthetic unit-test labels only; these never enter the actual dataset.
    return {'case_id': f'test-{index}', 'expected': 'REVIEW', 'human_verified': True,
            'group_verified': True, 'group': 'synthetic-heldout', 'candidate': item()}


def test_remote_projection_cannot_include_arbitrary_local_text():
    candidate = item()
    candidate.update(path=r'D:\private\secret', file_contents='private source code',
                     label_reason='private human note', reviewer='private person')
    candidate['context'][r'D:\private\secret.txt'] = 'private hash'
    candidate['context']['$owned_build'] = 'private build hash'
    candidate['evidence'] += [r'所属项目：D:\private\project',
                             r'受管理构建记录不能放行：D:\private\secret is missing',
                             'credentials=private-token', '/private/project/file.txt',
                             r'锁文件：D:\private\passwords.txt']
    projected = cloud_evidence(candidate)
    encoded = json.dumps(projected, ensure_ascii=False)
    assert 'private' not in encoded
    assert '$owned_build' not in encoded
    assert 'passwords' not in encoded
    assert 'credentials' not in encoded
    assert projected['manifest_names'] == ['package-lock.json', 'package.json']
    assert projected['omitted_local_evidence_count'] == 2
    assert '未声明本地依赖' in projected['evidence']
    assert '锁文件：package-lock.json' in projected['evidence']


def test_actual_cloud_request_uses_only_projected_evidence(monkeypatch):
    import app.workspace.triage as triage
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    monkeypatch.setattr(triage, 'llm_configuration', lambda: ('https://unit-test.invalid', 'unit-test-key', 'test-model'))
    recorded = []

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {'choices': [{'message': {'content': '{"decision":"REVIEW","reason":"test-only","missing_evidence":[]}'}}],
                    'usage': {'total_tokens': 10}}

    def intercepted(url, **kwargs):
        recorded.append(kwargs)
        return Reply()

    import httpx
    monkeypatch.setattr(httpx, 'post', intercepted)
    result = cloud_advice(item())
    wire = json.loads(recorded[0]['json']['messages'][1]['content'])
    assert wire == cloud_evidence(item())
    assert recorded[0]['timeout'] == 25
    assert recorded[0]['json']['max_tokens'] == 300
    assert result['usage']['total_tokens'] == 10


@pytest.mark.parametrize('caller', ['advice', 'review'])
@pytest.mark.parametrize('base,model,cap', [
    ('https://api.xiaomimimo.com/v1', 'mimo-v2.5', 'max_completion_tokens'),
    ('https://api.deepseek.com', 'deepseek-flash', 'max_tokens'),
])
def test_provider_wire_caps_output_and_disables_default_thinking(monkeypatch, caller, base, model, cap):
    import app.workspace.triage as triage
    import app.workspace.review as evidence_review
    import httpx
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    configuration = lambda: (base, 'unit-test-key', model)
    monkeypatch.setattr(triage, 'llm_configuration', configuration)
    monkeypatch.setattr(evidence_review, 'llm_configuration', configuration)
    requests = []
    class Reply:
        def raise_for_status(self):
            pass
        def json(self):
            return {'choices': [{'message': {'content': '{"decision":"REVIEW","reason":"test-only"}'}}],
                    'usage': {'total_tokens': 10}}
    def transport(url, **kwargs):
        assert url == base + '/chat/completions'
        requests.append(kwargs['json'])
        return Reply()
    monkeypatch.setattr(httpx, 'post', transport)
    if caller == 'advice':
        triage.cloud_advice(item())
    else:
        evidence_review.cloud_turn([{'role': 'user', 'content': 'test-only JSON'}])
    assert len(requests) == 1
    assert requests[0][cap] == 300
    assert ('max_tokens' if cap == 'max_completion_tokens' else 'max_completion_tokens') not in requests[0]
    assert requests[0]['model'] == model
    assert requests[0]['thinking'] == {'type': 'disabled'}
    assert requests[0]['response_format'] == {'type': 'json_object'}


def test_deepseek_selected_credentials_do_not_fall_back_to_other_providers(monkeypatch):
    from app.core.config import Settings
    import app.core.config as configuration
    from app.workspace.triage import llm_configuration
    settings = Settings(_env_file=None, LLM_PROVIDER='deepseek', DEEPSEEK_API_KEY='',
                        MIMO_API_KEY='other-provider-key', LLM_API_KEY='generic-key')
    monkeypatch.setattr(configuration, 'settings', settings)
    assert llm_configuration() == ('https://api.deepseek.com', '', 'deepseek-flash')


def test_unknown_compatible_host_does_not_receive_deepseek_extensions():
    from app.workspace.triage import cloud_generation_parameters
    assert cloud_generation_parameters('https://api.deepseek.com.example.invalid', 'deepseek-flash') == {
        'temperature': 0, 'max_tokens': 300}


def test_deepseek_tool_request_keeps_function_calling_contract(monkeypatch):
    import app.workspace.review as evidence_review
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    monkeypatch.setattr(evidence_review, 'llm_configuration',
                        lambda: ('https://api.deepseek.com', 'test-only-key', 'deepseek-flash'))
    descriptors = [{'type': 'function', 'function': {'name': 'project_manifest',
                    'parameters': {'type': 'object', 'properties': {}}}}]
    def transport(url, **kwargs):
        body = kwargs['json']
        assert body['tools'] == descriptors and body['tool_choice'] == 'auto'
        assert body['thinking'] == {'type': 'disabled'} and body['max_tokens'] == 300
        assert 'response_format' not in body
        return httpx.Response(200, json={'choices': [{'message': {'tool_calls': []}}]},
                              request=httpx.Request('POST', url))
    monkeypatch.setattr(httpx, 'post', transport)
    assert evidence_review.cloud_turn([{'role': 'user', 'content': 'test-only'}], descriptors)[0] == {'tool_calls': []}


def test_provider_balance_failure_uses_fixed_message_without_echoing_secrets(monkeypatch):
    import app.workspace.review as evidence_review
    from app.workspace.triage import CloudFailure
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    monkeypatch.setattr(evidence_review, 'llm_configuration', lambda: ('https://test.invalid', 'test-key', 'test-model'))
    response = httpx.Response(402, json={'error': {'message': 'PRIVATE_PROVIDER_ECHO'}},
                              request=httpx.Request('POST', 'https://test.invalid'))
    monkeypatch.setattr(httpx, 'post', lambda *args, **kwargs: response)
    with pytest.raises(CloudFailure, match='余额不足') as caught:
        evidence_review.cloud_turn([{'role': 'user', 'content': 'test-only JSON'}])
    assert caught.value.code == 'INSUFFICIENT_BALANCE'
    assert 'PRIVATE_PROVIDER_ECHO' not in str(caught.value)


def test_budget_counts_failed_attempts_and_prevents_new_calls():
    called = []

    def failed(candidate):
        called.append(candidate)
        raise TimeoutError('synthetic transport failure')

    budget = CloudCallBudget(1, failed)
    with pytest.raises(TimeoutError):
        budget(item())
    with pytest.raises(ValueError, match='上限'):
        budget(item())
    assert len(called) == budget.used == 1


@pytest.mark.parametrize('invalid', ['unverified', 'missing_budget', 'over_budget', 'cascade_over_budget'])
def test_paid_replay_rejects_invalid_preconditions_before_any_call(monkeypatch, invalid):
    import scripts.benchmark_workspace as bench
    monkeypatch.setattr(bench, 'cloud_advice', lambda _: pytest.fail('unexpected remote call'))
    monkeypatch.setattr(bench, 'require_cloud_configuration', lambda: pytest.fail('preflight should fail earlier'))
    rows = [labeled()]
    limit, model_dir = 1, None
    if invalid == 'unverified':
        rows[0]['group_verified'] = 'true'
    elif invalid == 'missing_budget':
        limit = None
    elif invalid == 'over_budget':
        rows.append(labeled(1))
    elif invalid == 'cascade_over_budget':
        model_dir = 'never-loaded'
    with pytest.raises(ValueError):
        bench.benchmark(rows, model_dir=model_dir, use_cloud=True, max_cloud_calls=limit)


def test_all_strategies_share_one_budget(monkeypatch):
    import scripts.benchmark_workspace as bench
    called = []
    monkeypatch.setattr(bench, 'require_cloud_configuration', lambda: None)

    class Router:
        config = {'split_groups': {'train': ['other'], 'calibration': ['another']}, 'model_sha256': 'test-only'}

        def __init__(self, _):
            pass

        def classify(self, candidate):
            return {'decision': 'RETAIN' if candidate['size_bytes'] == 100 else 'REVIEW', 'review_probability': .5}

    monkeypatch.setattr(bench, 'AdviceRouter', Router)

    def cloud(candidate):
        called.append(candidate)
        return {'decision': 'REVIEW', 'usage': {'total_tokens': 10}}

    monkeypatch.setattr(bench, 'cloud_advice', cloud)
    rows = [labeled(0), labeled(1)]
    rows[1]['candidate']['size_bytes'] = 1000
    report = bench.benchmark(rows, model_dir='synthetic-test-router', use_cloud=True, max_cloud_calls=4)
    assert report['cloud_budget']['preflight_worst_case_invocations'] == 4
    assert report['cloud_budget']['function_invocations_used'] == len(called) == 3
    assert report['strategies']['rules_llm']['cloud_function_invocations'] == 2
    assert report['strategies']['cascade']['cloud_function_invocations'] == 1


def test_offline_pilot_selection_is_label_blind_and_covers_groups_and_types(tmp_path):
    from scripts.prepare_cloud_pilot import prepare, select_rows
    rows = [labeled(i) for i in range(12)]
    for i, row in enumerate(rows):
        row['group'] = f'synthetic-group-{i // 3}'
        row['candidate']['kind'] = ['build', 'dist', 'node_modules'][i % 3]
        row['expected'] = None
        row['human_verified'] = row['group_verified'] = False
    before = [r['case_id'] for r in select_rows(rows, 4)]
    for row in rows:
        row['expected'] = 'RETAIN'
    after = [r['case_id'] for r in select_rows(rows, 4)]
    assert before == after
    selected = select_rows(rows, 4)
    assert len({r['group'] for r in selected}) == 4
    assert len({r['candidate']['kind'] for r in selected}) == 3
    source = tmp_path / 'source.json'
    source.write_text(json.dumps(rows), encoding='utf-8')
    plan, _ = prepare(source, limit=4)
    assert plan['status'] == 'PREVIEW_READY_LABELS_PENDING'
    assert plan['actual_cloud_calls'] == 0
    assert all('private' not in json.dumps(p['body']) for p in plan['request_previews'])
