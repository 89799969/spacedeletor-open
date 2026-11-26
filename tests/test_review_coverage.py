"""Task coverage is distinct from truth, completion state and execution rights."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from app.workspace.grounding import grounded_output
from app.workspace.review import review
from app.workspace.review_coverage import explanation_coverage
from app.workspace.service import WorkspaceService
from scripts.workspace_fixtures import content_snapshot
from tests.test_evidence_review import fixture
from tests.test_grounding import FACTS, output


def assess(claims, *, facts=FACTS, kind='dist'):
    return explanation_coverage(grounded_output(output(claims), facts, []), facts, kind)


def test_true_repeated_metadata_does_not_cover_the_rebuild_question():
    partial = assess([{'fact_id': 'P1', 'field': 'build_declared', 'value': True}])
    assert partial['status'] == 'PARTIAL' and partial['covered_count'] == 0
    assert {c['id'] for c in partial['checks'] if not c['covered']} == {'build_verification', 'dependency_restore'}
    complete = assess([{'fact_id': 'P1', 'field': 'build_verified', 'value': False},
                       {'fact_id': 'L1', 'field': 'reinstall_verified', 'value': False}])
    assert complete['status'] == 'COMPLETE' and complete['covered_count'] == 2


@pytest.mark.parametrize('risk', ['local_dependencies', 'custom_output'])
def test_observed_risks_cannot_be_omitted_from_a_complete_explanation(risk):
    facts = deepcopy(FACTS)
    facts[0]['value'][risk] = True
    if risk == 'custom_output':
        facts[0]['value']['inspected_manifest'] = 'Cargo.toml'
        facts[0]['value']['local_dependencies'] = None
    claims = [{'fact_id': 'P1', 'field': 'build_verified', 'value': False},
              {'fact_id': 'L1', 'field': 'reinstall_verified', 'value': False}]
    partial = assess(claims, facts=facts)
    assert partial['status'] == 'PARTIAL' and partial['required_count'] == 3
    assert [c['id'] for c in partial['checks'] if not c['covered']] == [risk]
    assert assess(claims + [{'fact_id': 'P1', 'field': risk, 'value': True}], facts=facts)['status'] == 'COMPLETE'


def test_unavailable_inspection_is_covered_by_admitting_the_gap_not_guessing():
    facts = [{'id': 'P1', 'tool': 'project_manifest', 'value': {'status': 'UNAVAILABLE'}}, FACTS[1]]
    complete = assess([{'fact_id': 'P1', 'field': 'status', 'value': 'UNAVAILABLE'},
                       {'fact_id': 'L1', 'field': 'reinstall_verified', 'value': False}], facts=facts)
    assert complete['status'] == 'COMPLETE'
    assert complete['checks'][0]['field'] == 'status'
    with pytest.raises(ValueError):
        assess([{'fact_id': 'P1', 'field': 'build_verified', 'value': False}], facts=facts)


def test_bytecode_coverage_includes_other_files_and_unverified_versions():
    partial = assess([{'fact_id': 'B1', 'field': 'missing_sources', 'value': 1}], kind='__pycache__')
    assert partial['status'] == 'PARTIAL' and partial['covered_count'] == 1
    claims = [{'fact_id': 'B1', 'field': field, 'value': FACTS[2]['value'][field]}
              for field in ('missing_sources', 'other_entries', 'source_versions_verified')]
    assert assess(claims, kind='__pycache__')['status'] == 'COMPLETE'
    facts = [{'id': 'B1', 'tool': 'bytecode_sources', 'value': {'status': 'UNAVAILABLE'}}]
    assert assess([{'fact_id': 'B1', 'field': 'status', 'value': 'UNAVAILABLE'}],
                  facts=facts, kind='__pycache__')['status'] == 'COMPLETE'


def test_coverage_runs_after_locally_completing_tools_the_model_omitted(tmp_path):
    root, scan, candidate = fixture(tmp_path)
    before, calls = content_snapshot(root), []
    def irrelevant(*_):
        calls.append(1)
        return {'content': json.dumps(output([{'fact_id': 'S1', 'field': 'kind', 'value': 'dist'}]))}, {}
    result = review(scan, candidate, use_cloud=True, turn=irrelevant)
    assert result['model_explanation'] and result['error'] is None
    assert result['explanation_coverage']['status'] == 'PARTIAL'
    assert result['explanation_coverage']['covered_count'] == 0
    assert {c['fact_id'] for c in result['explanation_coverage']['checks']} == {'P1', 'L1'}
    assert {t['tool'] for t in result['tool_trace']} == {'project_manifest', 'dependency_locks'}
    assert len(calls) == 1 and content_snapshot(root) == before
    assert not result['eligible'] and not result['execution_authorization']
    assert review(scan, candidate)['explanation_coverage'] is None


def test_persisted_coverage_and_command_receipt_survive_restart_without_more_calls(tmp_path):
    root, _, _ = fixture(tmp_path)
    database = tmp_path / 'coverage.sqlite'
    service = WorkspaceService(database)
    try:
        scan = service.scan(root)
        doc = service.review_sessions.create(scan['id'], scan['candidates'][0]['candidate_id'], uuid4())
        while doc['status'] == 'READY':
            doc = service.review_sessions.command(doc['id'], uuid4(), doc['revision'], 'advance')
        command_id, revision, calls = uuid4(), doc['revision'], []
        def complete(*_):
            calls.append(1)
            return {'content': json.dumps(output([
                {'fact_id': 'P1', 'field': 'build_verified', 'value': False},
                {'fact_id': 'L1', 'field': 'reinstall_verified', 'value': False}]))}, {'total_tokens': 8}
        doc = service.review_sessions.command(doc['id'], command_id, revision, 'explain', turn=complete)
        expected = doc['report']['explanation_coverage']
        assert expected['status'] == 'COMPLETE' and doc['status'] == 'WAITING_CONTEXT'
        assert not doc['execution_authorization'] and doc['total_tokens'] == 8
    finally:
        service.close()
    restarted = WorkspaceService(database)
    try:
        recovered = restarted.review_sessions.get(doc['id'])
        replay = restarted.review_sessions.command(doc['id'], command_id, revision, 'explain',
                                                   turn=lambda *_: pytest.fail('recovery repeated provider request'))
        assert recovered['report']['explanation_coverage'] == replay['report']['explanation_coverage'] == expected
        assert recovered['cloud_calls'] == 1 and calls == [1]
    finally:
        restarted.close()
