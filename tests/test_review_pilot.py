import json
import httpx
import pytest

from scripts.evaluate_review_sessions import simulated_provider
from scripts.run_review_pilot import pilot


def complete_simulated_provider(messages, descriptors):
    if descriptors:
        return {'tool_calls': [{'id': f'tool-{i}', 'type': 'function',
                               'function': {'name': d['function']['name'], 'arguments': '{}'}}
                              for i, d in enumerate(descriptors)]}, {'total_tokens': 5}
    facts = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
    claims = []
    for fact in facts:
        fields = {'project_manifest': ['build_verified'], 'dependency_locks': ['reinstall_verified'],
                  'bytecode_sources': ['missing_sources', 'other_entries', 'source_versions_verified']}[fact['tool']]
        claims.extend({'fact_id': fact['id'], 'field': field, 'value': fact['value'][field]} for field in fields)
    return {'content': json.dumps({'decision': 'REVIEW', 'questions': [], 'claims': claims})}, {'total_tokens': 7}


def test_pilot_checks_whole_run_budget_before_any_case_or_request(tmp_path, monkeypatch):
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    with pytest.raises(ValueError, match='4 model requests'):
        pilot(tmp_path, cloud=True, max_cloud_calls=3, provider=lambda *_: pytest.fail('preflight invoked model'))
    assert list(tmp_path.iterdir()) == []


def test_missing_deepseek_key_stops_before_fixture_creation_and_network(tmp_path, monkeypatch):
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    monkeypatch.setattr('scripts.run_review_pilot.llm_configuration',
                        lambda: ('https://api.deepseek.com', '', 'deepseek-flash'))
    monkeypatch.setattr(httpx, 'post', lambda *_args, **_kwargs: pytest.fail('unexpected network request'))
    with pytest.raises(ValueError, match='nothing was sent'):
        pilot(tmp_path, cloud=True, max_cloud_calls=4)
    assert list(tmp_path.iterdir()) == []


def test_pilot_simulated_transport_preserves_persistent_receipts(tmp_path, monkeypatch):
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    monkeypatch.setattr('scripts.run_review_pilot.llm_configuration', lambda: ('https://test.invalid', 'test-key', 'test-model'))
    result = pilot(tmp_path, cloud=True, max_cloud_calls=4, provider=complete_simulated_provider)
    assert result['status'] == 'LIVE_PILOT_PASSED'
    assert result['budget']['request_attempts'] == 4 and result['budget']['total_tokens'] == 24
    assert result['real_user_effectiveness'] == 'NOT_MEASURED'
    assert all(all(c['checks'].values()) for c in result['cases'])


def test_pilot_does_not_pass_true_but_incomplete_explanations(tmp_path, monkeypatch):
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    monkeypatch.setattr('scripts.run_review_pilot.llm_configuration', lambda: ('https://test.invalid', 'test-key', 'test-model'))
    result = pilot(tmp_path, cloud=True, max_cloud_calls=4, provider=simulated_provider)
    assert result['status'] == 'LIVE_PILOT_FAILED'
    assert result['budget']['request_attempts'] == 4  # No repair or retry calls.
    assert all(case['checks']['grounded_tool_claims_valid'] for case in result['cases'])
    assert all(not case['checks']['key_evidence_topics_covered'] for case in result['cases'])


def test_pilot_stops_on_provider_failure_and_redacts_diagnostic(tmp_path, monkeypatch):
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD', '1')
    monkeypatch.setattr('scripts.run_review_pilot.llm_configuration', lambda: ('https://test.invalid', 'SECRET_KEY', 'test-model'))
    def failed(*_):
        response = httpx.Response(400, json={'error': {'code': 'invalid_request', 'message': 'invalid SECRET_KEY'}},
                                  request=httpx.Request('POST', 'https://test.invalid'))
        response.raise_for_status()
    result = pilot(tmp_path, cloud=True, max_cloud_calls=4, provider=failed)
    assert result['status'] == 'LIVE_PILOT_FAILED' and len(result['cases']) == 1
    assert result['budget']['request_attempts'] == 1 and result['budget']['total_tokens'] is None
    entry = result['transport_receipts'][0]
    assert entry['http_status'] == 400 and entry['provider_error']['message'] == 'invalid [REDACTED]'
