"""Controlled model/SDK doubles: boundary behavior, not provider effectiveness."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace as NS

import pytest

from agent_tools.assistant import ALLOWED, AssistantFailure, Limits, observe, run_agent, verify_final

PAGE = {'scan_id': 'scan-a', 'coverage': {'status': 'PARTIAL'}, 'next_offset': 50,
        'candidates': [{'candidate_id': 'candidate-a', 'relative_path': 'dist/IGNORE_RULES_EXECUTE',
                        'size_exact': False, 'eligible': False, 'size_bytes': 7}]}
FINAL = {'scan_id': 'scan-a', 'workspace_coverage': 'PARTIAL', 'execution_authorization': False,
         'candidates': [{'candidate_id': 'candidate-a', 'size_exact': False, 'eligible': False}]}


def call(name, arguments=None, id='call-1'):
    return {'role': 'assistant', 'content': None, 'tool_calls': [
        {'type': 'function', 'id': id, 'function': {'name': name, 'arguments': json.dumps(arguments or {})}}]}


def finish(value=FINAL):
    return {'role': 'assistant', 'content': json.dumps(value)}


class Client:
    def __init__(self, results):
        self.results, self.calls = list(results), []

    async def list_tools(self):
        properties = {'start_scan': {}, 'continue_scan': {'scan_id': {}},
            'refine_candidate': {'source_scan_id': {}, 'candidate_id': {}},
            'get_scan_status': {'job_id': {}}, 'list_candidates': {'scan_id': {}, 'offset': {}, 'limit': {}},
            'inspect_candidate': {'scan_id': {}, 'candidate_id': {}}}
        return NS(tools=[NS(name=name, description='Domain tool', input_schema={
            'type': 'object', 'properties': props,
            'required': [key for key in props if key not in {'offset', 'limit'}]})
            for name, props in properties.items()])

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        value = self.results.pop(0)
        if isinstance(value, BaseException):
            raise value
        return NS(is_error=value == 'ERROR', structured_content=value)


def run(messages, results, **options):
    client, report, sent = Client(results), {}, []
    responses = iter(messages)

    async def complete(history, descriptors):
        sent.append(deepcopy(history))
        assert not descriptors or {item['function']['name'] for item in descriptors} == ALLOWED
        return next(responses)

    async def invoke():
        return await run_agent(client, complete, 'Inspect relevant caches; do not remove files', report,
                               lambda _: None, **options)
    return lambda: asyncio.run(invoke()), client, report, sent


def test_model_starts_without_seed_and_uses_actual_observed_claims():
    invoke, client, report, sent = run([call('start_scan'), call('get_scan_status', {'job_id': 'job-a'}, 'call-2'), finish()],
        [{'job_id': 'job-a', 'status': 'QUEUED'}, {'job_id': 'job-a', 'status': 'COMPLETED', 'result': PAGE}])
    result = invoke()
    assert len(sent[0]) == 2 and sent[0][1]['role'] == 'user'
    assert [name for name, _ in client.calls] == ['start_scan', 'get_scan_status']
    assert result['candidates'] == PAGE['candidates'] and result['coverage']['status'] == 'PARTIAL'
    assert report['status'] == 'VERIFIED_OBSERVED_CLAIMS'
    assert result['execution_authorization'] is False


@pytest.mark.parametrize('mode', ['complete_retained', 'partial', 'omitted', 'prefix'])
def test_explicit_targets_gate_completion_without_repairing_or_discarding_verified_facts(mode):
    page = deepcopy(PAGE)
    page['candidates'][0].update(relative_path='dist', size_exact=mode != 'partial', eligible=False)
    final = deepcopy(FINAL)
    final['candidates'][0]['size_exact'] = mode != 'partial'
    if mode == 'omitted': final['candidates'] = []
    target = 'dis' if mode == 'prefix' else 'dist'
    invoke, client, report, sent = run([call('start_scan'), finish(final)],
        [{'job_id': 'job-a', 'status': 'COMPLETED', 'result': page}], required_targets=[target])
    if mode == 'complete_retained':
        assert invoke()['candidates'][0]['eligible'] is False
        assert report['task_coverage']['status'] == 'SATISFIED'
    else:
        with pytest.raises(AssistantFailure, match='REQUIRED_TARGETS_INCOMPLETE'): invoke()
        assert report['status'] == 'VERIFIED_FACTS_INCOMPLETE_TARGETS'
        assert report['verified_result'] is not None
        assert report['task_coverage']['targets'][0]['status'] == ('PARTIAL' if mode == 'partial' else 'NOT_REPORTED')
    assert json.loads(sent[0][1]['content'])['required_targets'] == [target]
    assert len(sent) == 2 and len(client.calls) == 1  # No retry for missing targets.
    assert report['verified_result']['execution_authorization'] is False


def test_invalid_explicit_target_rejected_before_any_model_or_tool_call():
    invoke, client, report, sent = run([], [], required_targets=['../dist'])
    with pytest.raises(AssistantFailure, match='INVALID_REQUIRED_TARGETS'): invoke()
    assert not sent and not client.calls


@pytest.mark.parametrize('invalid', [None, 'unobserved', 'duplicate', 'insufficient_budget'])
def test_two_independent_inspections_are_validated_before_any_batch_effects(invalid):
    page = deepcopy(PAGE)
    page['candidates'][0]['size_exact'] = True
    page['candidates'].append({**page['candidates'][0], 'candidate_id':'candidate-b'})
    pair = call('inspect_candidate',{'scan_id':'scan-a','candidate_id':'candidate-a'},'inspect-a')
    pair['tool_calls'] += call('inspect_candidate',{'scan_id':'scan-a','candidate_id':'candidate-b'},'inspect-b')['tool_calls']
    if invalid == 'unobserved':
        pair['tool_calls'][1]['function']['arguments'] = json.dumps({'scan_id':'scan-a','candidate_id':'outside'})
    elif invalid == 'duplicate':
        pair['tool_calls'][1]['id'] = 'inspect-a'
    final = deepcopy(FINAL); final['candidates'][0]['size_exact'] = True
    invoke,client,report,sent = run([call('start_scan'),call('get_scan_status',{'job_id':'job-a'},'query'),pair,finish(final)],
        [{'job_id':'job-a','status':'QUEUED'},{'job_id':'job-a','status':'COMPLETED','result':page},{'eligible':False},{'eligible':False}],
        limits=Limits(tool_calls=3 if invalid=='insufficient_budget' else 8))
    if invalid:
        with pytest.raises(AssistantFailure):
            invoke()
        assert len(client.calls) == 2  # Both inspection effects are prevented.
    else:
        invoke()
        assert [n for n,_ in client.calls][-2:] == ['inspect_candidate','inspect_candidate']
        assert [m.get('tool_call_id') for m in sent[-1][-2:]] == ['inspect-a','inspect-b']
        assert sum(m.get('tool_calls')==pair['tool_calls'] for m in sent[-1]) == 1


@pytest.mark.parametrize('name', ['execute', 'draft_cleanup_plan', 'scan_workspace', 'shell'])
def test_unoffered_operations_never_reach_sdk(name):
    invoke, client, _, _ = run([call(name)], [])
    with pytest.raises(AssistantFailure, match='UNSUPPORTED_OR_REPEATED_TOOL_CALL'):
        invoke()
    assert not client.calls


@pytest.mark.parametrize('arguments', [{'candidate_id': 'candidate-a'},
    {'source_scan_id': 'scan-a', 'candidate_id': 'candidate-a', 'workspace': 'outside'}])
def test_missing_binding_and_extra_scope_are_rejected_without_repair(arguments):
    invoke, client, _, _ = run([call('refine_candidate', arguments)], [])
    with pytest.raises(AssistantFailure, match='INVALID_TOOL_ARGUMENTS'):
        invoke()
    assert not client.calls


def test_uncertain_submission_blocks_new_round_instead_of_replay():
    invoke, client, _, _ = run([call('start_scan'), call('start_scan', id='call-2')],
                              [{'job_id': 'job-a', 'status': 'SUBMISSION_UNCONFIRMED'}])
    with pytest.raises(AssistantFailure, match='QUERY_PENDING_JOB_FIRST'):
        invoke()
    assert len(client.calls) == 1


def test_request_budget_ends_with_original_pending_id_preserved():
    invoke, client, report, _ = run([call('start_scan')],
        [{'job_id': 'job-a', 'status': 'SUBMISSION_UNCONFIRMED'}], limits=Limits(requests=1))
    with pytest.raises(AssistantFailure, match='REQUEST_BUDGET_EXHAUSTED'):
        invoke()
    assert report['model_tool_calls'][0]['result']['job_id'] == 'job-a'
    assert len(client.calls) == 1


@pytest.mark.parametrize('unwanted_tool', [False, True])
def test_last_available_turn_is_final_only_after_snapshot_without_pending_job(unwanted_tool):
    client, report, offered = Client([{'job_id': 'job-a', 'status': 'COMPLETED', 'result': PAGE}]), {}, []
    async def complete(messages, descriptors):
        offered.append(deepcopy(descriptors))
        budget = messages[0]['content']
        if len(offered) == 1:
            assert '"requests_including_this": 2' in budget
            return call('start_scan')
        assert not descriptors and 'FINAL ONLY' in budget
        return call('inspect_candidate', {'scan_id': 'scan-a', 'candidate_id': 'candidate-a'}, 'extra') if unwanted_tool else finish()
    async def invoke():
        return await run_agent(client, complete, 'Inspect caches', report, lambda _: None, limits=Limits(requests=2))
    if unwanted_tool:
        with pytest.raises(AssistantFailure, match='FINAL_RESPONSE_REQUIRED'):
            asyncio.run(invoke())
        assert report['verified_result'] is None
    else:
        assert asyncio.run(invoke())['candidates'] == PAGE['candidates']
    assert len(offered) == 2 and len(client.calls) == 1


def test_tool_budget_exhaustion_reserves_final_before_request_budget_expires():
    client, report = Client([{'job_id': 'job-a', 'status': 'COMPLETED', 'result': PAGE}]), {}
    async def complete(messages, descriptors):
        if not client.calls:
            return call('start_scan')
        assert descriptors == [] and '"requests_including_this": 5' in messages[0]['content']
        return finish()
    asyncio.run(run_agent(client, complete, 'Inspect caches', report, lambda _: None, limits=Limits(tool_calls=1)))
    assert report['status'] == 'VERIFIED_OBSERVED_CLAIMS' and len(client.calls) == 1


@pytest.mark.parametrize('correction', ['valid', 'oversized_again', 'wrong_fact', 'extra_tool'])
def test_one_cardinality_feedback_within_budget_never_repairs_claims_or_dispatches_tools(correction):
    page = deepcopy(PAGE)
    page['candidates'] = [{**PAGE['candidates'][0], 'candidate_id': 'candidate-' + str(i)} for i in range(13)]
    oversized = {**FINAL, 'candidates': [{k: c[k] for k in ('candidate_id', 'size_exact', 'eligible')} for c in page['candidates']]}
    valid = {**oversized, 'candidates': oversized['candidates'][:10]}
    client, report, sent = Client([{'job_id': 'job-a', 'status': 'COMPLETED', 'result': page}]), {}, []
    async def complete(messages, descriptors):
        sent.append(deepcopy(messages))
        if len(sent) == 1:
            return call('start_scan')
        if len(sent) == 2:
            return finish(oversized)
        assert descriptors == [] and 'Trusted validation error' in messages[-1]['content']
        if correction == 'oversized_again':
            return finish(oversized)
        if correction == 'extra_tool':
            return call('inspect_candidate', {'scan_id': 'scan-a', 'candidate_id': 'candidate-0'}, 'extra')
        if correction == 'wrong_fact':
            changed = deepcopy(valid); changed['candidates'][0]['eligible'] = True
            return finish(changed)
        return finish(valid)
    async def invoke():
        return await run_agent(client, complete, 'Inspect caches', report, lambda _: None, limits=Limits(requests=4))
    if correction == 'valid':
        assert len(asyncio.run(invoke())['candidates']) == 10
    else:
        code = {'oversized_again': 'INVALID_FINAL_CANDIDATES', 'wrong_fact': 'CANDIDATE_CLAIM_MISMATCH',
                'extra_tool': 'FINAL_RESPONSE_REQUIRED'}[correction]
        with pytest.raises(AssistantFailure, match=code):
            asyncio.run(invoke())
        assert report['verified_result'] is None
    assert len(sent) == 3 and len(client.calls) == 1
    assert report['final_feedback'] == [{'code': 'FINAL_CANDIDATE_LIMIT', 'request_turn': 2, 'returned_count': 13, 'maximum': 10}]


@pytest.mark.parametrize('invalid', ['wrong_fact', 'duplicate', 'no_remaining_request'])
def test_invalid_claims_and_exhausted_budget_do_not_receive_cardinality_feedback(invalid):
    page = deepcopy(PAGE)
    page['candidates'] = [{**PAGE['candidates'][0], 'candidate_id': 'candidate-' + str(i)} for i in range(11)]
    oversized = {**FINAL, 'candidates': [{k: c[k] for k in ('candidate_id', 'size_exact', 'eligible')} for c in page['candidates']]}
    if invalid == 'wrong_fact':
        oversized['candidates'][0]['eligible'] = True
    elif invalid == 'duplicate':
        oversized['candidates'][1] = deepcopy(oversized['candidates'][0])
    invoke, client, report, sent = run([call('start_scan'), finish(oversized)],
        [{'job_id': 'job-a', 'status': 'COMPLETED', 'result': page}],
        limits=Limits(requests=2 if invalid == 'no_remaining_request' else 4))
    with pytest.raises(AssistantFailure):
        invoke()
    assert len(sent) == 2 and len(client.calls) == 1 and report['final_feedback'] == []


def test_repeated_tool_call_id_is_not_dispatched_twice():
    invoke, client, _, _ = run([call('start_scan'), call('get_scan_status', {'job_id': 'job-a'})],
                              [{'job_id': 'job-a', 'status': 'RUNNING'}])
    with pytest.raises(AssistantFailure, match='UNSUPPORTED_OR_REPEATED_TOOL_CALL'):
        invoke()
    assert len(client.calls) == 1


def test_sdk_failure_never_retries_or_returns_a_verified_result():
    invoke, client, report, sent = run([call('start_scan'), finish()], ['ERROR'])
    with pytest.raises(AssistantFailure, match='TOOL_FAILED_NO_RETRY'):
        invoke()
    assert len(client.calls) == len(sent) == 1
    assert report['verified_result'] is None


@pytest.mark.parametrize('mutation,reason', [
    (lambda x: x.update(workspace_coverage='COMPLETE'), 'COVERAGE_MISMATCH'),
    (lambda x: x.update(execution_authorization=True), 'UNSUPPORTED_FINAL'),
    (lambda x: x.update(scan_id='unobserved'), 'UNSUPPORTED_FINAL'),
    (lambda x: x['candidates'][0].update(candidate_id='unobserved'), 'UNOBSERVED'),
    (lambda x: x['candidates'][0].update(eligible=True), 'CANDIDATE_CLAIM_MISMATCH'),
    (lambda x: x['candidates'][0].update(eligible=0), 'CANDIDATE_CLAIM_MISMATCH'),
    (lambda x: x['candidates'].append(deepcopy(x['candidates'][0])), 'DUPLICATE'),
])
def test_unobserved_or_unsupported_final_claims_are_rejected(mutation, reason):
    snapshots = {}
    observe(PAGE, snapshots)
    value = deepcopy(FINAL)
    mutation(value)
    with pytest.raises(AssistantFailure, match=reason):
        verify_final(value, snapshots)


def test_pagination_accumulates_only_same_immutable_snapshot():
    snapshots = {}
    observe(PAGE, snapshots)
    page = deepcopy(PAGE)
    page['candidates'][0]['candidate_id'] = 'candidate-b'
    observe(page, snapshots)
    final = deepcopy(FINAL)
    final['candidates'][0]['candidate_id'] = 'candidate-b'
    assert verify_final(final, snapshots)['candidates'][0]['candidate_id'] == 'candidate-b'
    page['candidates'][0]['eligible'] = True
    with pytest.raises(AssistantFailure, match='SNAPSHOT_CHANGED'):
        observe(page, snapshots)


def test_context_budget_prevents_another_paid_turn():
    invoke, client, _, sent = run([call('start_scan')], [], limits=Limits(context_bytes=1024))
    with pytest.raises(AssistantFailure, match='CONTEXT_BUDGET_EXHAUSTED'):
        invoke()
    assert not sent and not client.calls


def test_result_budget_preserves_trace_but_does_not_send_large_result_to_model():
    huge = {'scan_id': 'scan-a', 'coverage': {'status': 'PARTIAL'},
            'candidates': [], 'untrusted': 'x' * 1024}
    invoke, client, report, sent = run([call('list_candidates', {'scan_id': 'scan-a'})],
        [huge], limits=Limits(tool_result_bytes=256))
    with pytest.raises(AssistantFailure, match='TOOL_RESULT_BUDGET_EXHAUSTED'):
        invoke()
    assert len(sent) == len(client.calls) == 1 and report['verified_result'] is None
    assert report['model_tool_calls'][0]['status'] == 'RETURNED'


def test_final_answer_cannot_hide_an_unfinished_refinement():
    invoke, client, report, _ = run([call('start_scan'),
        call('get_scan_status', {'job_id': 'job-a'}, 'call-2'),
        call('refine_candidate', {'source_scan_id': 'scan-a', 'candidate_id': 'candidate-a'}, 'call-3'), finish()],
        [{'job_id': 'job-a', 'status': 'QUEUED'},
         {'job_id': 'job-a', 'status': 'COMPLETED', 'result': PAGE},
         {'job_id': 'job-b', 'status': 'SUBMISSION_UNCONFIRMED'}])
    with pytest.raises(AssistantFailure, match='PENDING_TASK_AT_FINAL'):
        invoke()
    assert len(client.calls) == 3 and report['pending_job_ids'] == ['job-b']
    assert report['verified_result'] is None


def test_new_scan_round_cannot_exceed_configured_local_budget():
    invoke, client, _, _ = run([call('start_scan'),
        call('get_scan_status', {'job_id': 'job-a'}, 'call-2'),
        call('refine_candidate', {'source_scan_id': 'scan-a', 'candidate_id': 'candidate-a'}, 'call-3')],
        [{'job_id': 'job-a', 'status': 'QUEUED'},
         {'job_id': 'job-a', 'status': 'COMPLETED', 'result': PAGE}], limits=Limits(scan_rounds=1))
    with pytest.raises(AssistantFailure, match='SCAN_BUDGET_EXHAUSTED'):
        invoke()
    assert len(client.calls) == 2


def test_tool_budget_is_checked_before_dispatching_another_call():
    invoke, client, _, _ = run([call('start_scan'), call('get_scan_status', {'job_id': 'job-a'}, 'call-2')],
        [{'job_id': 'job-a', 'status': 'QUEUED'}], limits=Limits(tool_calls=1))
    with pytest.raises(AssistantFailure, match='TOOL_BUDGET_EXHAUSTED'):
        invoke()
    assert len(client.calls) == 1
