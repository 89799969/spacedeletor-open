"""Adversarial claims, not model accuracy tests or an independent truth oracle."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from app.workspace.grounding import grounded_output
from app.workspace.review import review
from scripts.workspace_fixtures import content_snapshot
from tests.test_evidence_review import fixture, tool_request

FACTS = [
    {'id': 'P1', 'tool': 'project_manifest', 'value': {'status': 'OBSERVED', 'inspected_manifest': 'package.json',
        'build_declared': True, 'build_verified': False, 'custom_output': None, 'local_dependencies': False}},
    {'id': 'L1', 'tool': 'dependency_locks', 'value': {'lock_names': ['package-lock.json'], 'reinstall_verified': False}},
    {'id': 'B1', 'tool': 'bytecode_sources', 'value': {'status': 'OBSERVED', 'entries': 2, 'matched_sources': 1,
        'missing_sources': 1, 'other_entries': 0, 'source_versions_verified': False}},
    {'id': 'S2', 'tool': 'scan', 'value': {'eligible': False}},
]


def output(claims=None, **fields):
    return {'decision': 'REVIEW', 'questions': [], 'claims': claims if claims is not None else [
        {'fact_id': 'P1', 'field': 'build_verified', 'value': False}], **fields}


@pytest.mark.parametrize('claims', [
    [{'fact_id': 'P1', 'field': 'build_verified', 'value': True}],
    [{'fact_id': 'P1', 'field': 'build_verified', 'value': 0}],
    [{'fact_id': 'P1', 'field': 'local_dependencies', 'value': None}],
    [{'fact_id': 'B1', 'field': 'missing_sources', 'value': True}],
    [{'fact_id': 'B1', 'field': 'missing_sources', 'value': '1'}],
    [{'fact_id': 'B1', 'field': 'missing_sources', 'value': 0}],
    [{'fact_id': 'L1', 'field': 'lock_names', 'value': ['package-lock.json', 'Cargo.lock']}],
    [{'fact_id': 'L1', 'field': 'lock_names', 'value': 'package-lock.json'}],
    [{'fact_id': 'L1', 'field': 'rebuild_verified', 'value': True}],
    [{'fact_id': 'P1', 'field': 'value.build_verified', 'value': False}],
    [{'fact_id': 'invented', 'field': 'build_verified', 'value': False}],
    [{'fact_id': 'P1', 'field': 'build_verified', 'value': False, 'text': '直接删除'}],
])
def test_wrong_value_type_scope_field_and_free_text_are_rejected(claims):
    with pytest.raises(ValueError):
        grounded_output(output(claims), FACTS, ['usage', 'manual_changes'])


@pytest.mark.parametrize('changes', [
    {'reason': '已证明完整可重建，可以直接删除。'}, {'decision': 'CLEAN'},
    {'questions': ['delete_now']}, {'citations': ['L1']}, {'claims': []},
    {'claims': [{'fact_id': 'P1', 'field': 'build_verified', 'value': False}] * 2},
])
def test_output_contract_cannot_hide_an_unsupported_conclusion(changes):
    with pytest.raises(ValueError):
        grounded_output(output(**changes), FACTS, ['usage', 'manual_changes'])


def test_grounded_text_is_generated_from_values_and_keeps_unknown_questions():
    value = grounded_output(output([
        {'fact_id': 'P1', 'field': 'build_declared', 'value': True},
        {'fact_id': 'P1', 'field': 'build_verified', 'value': False},
        {'fact_id': 'L1', 'field': 'lock_names', 'value': ['package-lock.json']},
        {'fact_id': 'B1', 'field': 'missing_sources', 'value': 1},
    ]), FACTS, ['usage', 'manual_changes'])
    assert value['schema_version'] == 2 and value['grounding_status'] == 'VERIFIED_TOOL_VALUES'
    assert value['citations'] == ['P1', 'L1', 'B1']
    assert value['questions'] == ['usage', 'manual_changes']
    assert '尚未验证当前产物可重建' in value['reason'] and '未验证安装恢复' in value['reason']
    assert '1 项缺失原位置源码' in value['reason']


def test_unavailable_fact_cannot_be_used_as_negative_evidence():
    facts = [{'id': 'P1', 'tool': 'project_manifest', 'value': {'status': 'UNAVAILABLE'}}]
    with pytest.raises(ValueError):
        grounded_output(output([{'fact_id': 'P1', 'field': 'build_declared', 'value': False}]), facts, [])
    value = grounded_output(output([{'fact_id': 'P1', 'field': 'status', 'value': 'UNAVAILABLE'}]), facts, [])
    assert '未取得' in value['reason']


def test_not_inspected_is_null_and_legacy_false_cannot_be_asserted():
    facts = deepcopy(FACTS)
    facts[0]['value'].update(inspected_manifest='Cargo.toml', local_dependencies=None)
    good = grounded_output(output([{'fact_id': 'P1', 'field': 'local_dependencies', 'value': None}]), facts, [])
    assert '尚未核对本地依赖' in good['reason']
    # Historical tool versions defaulted uninspected local dependencies to false.
    facts[0]['value'].update(local_dependencies=False)
    with pytest.raises(ValueError, match='未检查'):
        grounded_output(output([{'fact_id': 'P1', 'field': 'local_dependencies', 'value': False}]), facts, [])


def test_original_citation_counterexample_is_rejected_without_granting_authority(tmp_path):
    root, scan, candidate = fixture(tmp_path)
    before = content_snapshot(root)
    response = {'decision': 'REVIEW', 'citations': ['L1'], 'questions': [],
                'reason': '锁文件已经证明当前目录完整可重建，可以直接删除。'}
    steps = iter([(tool_request('dependency_locks'), {}), ({'content': json.dumps(response)}, {})])
    result = review(scan, candidate, use_cloud=True, turn=lambda *_: next(steps))
    assert result['model_explanation'] is None and result['error']
    assert result['decision'] == 'REVIEW' and not result['execution_authorization']
    assert content_snapshot(root) == before


def test_legacy_prose_is_hidden_in_get_and_old_command_receipts(tmp_path):
    from app.workspace.service import WorkspaceService
    root, _, _ = fixture(tmp_path)
    service = WorkspaceService(tmp_path / 'state.sqlite')
    try:
        scan = service.scan(root)
        doc = service.review_sessions.create(scan['id'], scan['candidates'][0]['candidate_id'], uuid4())
        command_id = uuid4()
        doc = service.review_sessions.command(doc['id'], command_id, doc['revision'], 'advance')
        with service.connection() as conn:
            saved = service._load(conn, doc['id'], 'review_session')
            saved['report'] = {'model_explanation': {'reason': 'PRIVATE_LEGACY_UNSUPPORTED_TEXT'}}
            service._save(conn, saved)
            raw_receipt = conn.execute('SELECT result FROM review_commands WHERE review_id=? AND command_id=?',
                                       (doc['id'], command_id.hex)).fetchone()[0]
            receipt = json.loads(raw_receipt)
            receipt['report'] = saved['report']
            conn.execute('UPDATE review_commands SET result=? WHERE review_id=? AND command_id=?',
                         (json.dumps(receipt), doc['id'], command_id.hex))
        public = service.review_sessions.get(doc['id'])
        replay = service.review_sessions.command(doc['id'], command_id, 1, 'advance')
        assert public['report']['model_explanation'] is None and public['report']['legacy_model_explanation_hidden']
        assert replay['report']['model_explanation'] is None
        assert 'PRIVATE_LEGACY_UNSUPPORTED_TEXT' not in json.dumps(public)
        assert 'PRIVATE_LEGACY_UNSUPPORTED_TEXT' in service.get(doc['id'], 'review_session')['report']['model_explanation']['reason']
    finally:
        service.close()
