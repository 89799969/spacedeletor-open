"""Paired synthetic workflow benchmark; never a real-model quality evaluation."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.review import review
from app.workspace.service import Conflict, WorkspaceService
from scripts.workspace_fixtures import content_snapshot, materialize, scenarios


def run_command(service, state, action='advance', context=None, **kwargs):
    return service.review_sessions.command(state['id'], uuid4(), state['revision'], action, context, **kwargs)


def collect(service, state):
    while state['status'] in {'READY', 'INTERRUPTED'}:
        state = run_command(service, state)
    return state


def simulated_provider(messages, descriptors):
    if descriptors:
        name = descriptors[0]['function']['name']
        return {'tool_calls': [{'id': 'eval-tool', 'type': 'function',
                               'function': {'name': name, 'arguments': '{}'}}]}, {'total_tokens': 5}
    fact = json.loads(messages[-1]['content'])
    field = 'status' if 'status' in fact['value'] else 'lock_names'
    return {'content': json.dumps({'decision': 'REVIEW', 'citations': [fact['id']], 'questions': [],
                                   'claims': [{'fact_id': fact['id'], 'field': field,
                                               'value': fact['value'][field]}]})}, {'total_tokens': 7}


class SimulatedCrash(BaseException):
    pass


def evaluate(base):
    matrix = base / 'matrix'
    matrix.mkdir()
    service = WorkspaceService(base / 'evaluation.sqlite', lambda _: (_ for _ in ()).throw(AssertionError('unexpected recycle')))
    rows = []
    try:
        for case in scenarios():
            if case.expected != 'REVIEW':
                continue
            root = materialize(matrix, case)
            before = content_snapshot(root)
            scan = service.scan(root)
            candidate = next(c for c in scan['candidates'] if c['path'] == str(root / case.target))
            start = time.perf_counter()
            baseline = review(scan, candidate)
            baseline_ms = (time.perf_counter() - start) * 1000
            start = time.perf_counter()
            state = service.review_sessions.create(scan['id'], candidate['candidate_id'], uuid4())
            state = collect(service, state)
            durable_ms = (time.perf_counter() - start) * 1000
            local_state = state
            state = run_command(service, state, 'explain', turn=simulated_provider)
            model_state = state
            state = run_command(service, state, 'context', {'usage': 'inactive', 'manual_changes': 'no'})
            inactive_state = state
            state = run_command(service, state, 'context', {'usage': 'active', 'manual_changes': 'unknown'})
            checks = {
                'same_local_decision': baseline['decision'] == local_state['report']['decision'] == 'REVIEW',
                'same_local_facts': baseline['facts'] == local_state['report']['facts'],
                'unknown_context_preserved': {q['id'] for q in model_state['report']['questions']} == {'usage', 'manual_changes'},
                'cached_tools_not_replayed_for_model': len(model_state['tool_trace']) == len(baseline['tool_trace']),
                'request_receipts_recorded': model_state['cloud_calls'] == 2 and model_state['total_tokens'] == 12,
                'claims_match_tool_values': model_state['report']['model_explanation']['grounding_status'] == 'VERIFIED_TOOL_VALUES',
                'inactive_does_not_authorize': inactive_state['report']['decision'] == 'REVIEW' and not inactive_state['report']['eligible'],
                'active_stops_review': state['status'] == 'COMPLETED' and state['report']['decision'] == 'RETAIN',
                'no_execution_authorization': not state['execution_authorization'],
                'content_unchanged': content_snapshot(root) == before,
            }
            rows.append({'case': case.name, 'kind': candidate['kind'], 'checks': checks,
                         'timing_ms': {'one_shot_local': round(baseline_ms, 3), 'durable_local': round(durable_ms, 3)},
                         'local_tool_count': len(baseline['tool_trace']), 'persisted_events': len(state['events'])})
        # A separate crash trajectory: first response committed, second unknown.
        crash_root = materialize(base, next(c for c in scenarios() if c.name == 'vite-dist'))
        scan = service.scan(crash_root)
        state = collect(service, service.review_sessions.create(scan['id'], scan['candidates'][0]['candidate_id'], uuid4()))
        command_id, revision = uuid4(), state['revision']
        def crash_on_second(messages, descriptors):
            if descriptors:
                return simulated_provider(messages, descriptors)
            raise SimulatedCrash()
        try:
            service.review_sessions.command(state['id'], command_id, revision, 'explain', turn=crash_on_second)
            raise AssertionError('crash not injected')
        except SimulatedCrash:
            pass
        service.close()
        service = WorkspaceService(base / 'evaluation.sqlite')
        recovered = service.review_sessions.get(state['id'])
        replay = service.review_sessions.command(state['id'], command_id, revision, 'explain', turn=simulated_provider)
        blocked = False
        try:
            run_command(service, recovered, 'explain', turn=simulated_provider)
        except Conflict:
            blocked = True
        crash_checks = {
            'restart_interrupted': recovered['status'] == 'INTERRUPTED',
            'remote_outcome_unknown': recovered['cloud_status'] == 'UNKNOWN',
            'first_usage_survives': recovered['cloud_requests'][0]['total_tokens'] == 5,
            'second_attempt_unknown': recovered['cloud_requests'][1]['status'] == 'UNKNOWN',
            'no_zero_token_claim': recovered['total_tokens'] is None and recovered['token_receipts_missing'] == 1,
            'lost_command_returns_receipt': replay == recovered,
            'new_cloud_attempt_blocked': blocked,
        }
    finally:
        service.close()
    source_files = ('app/workspace/grounding.py', 'app/workspace/review.py', 'app/workspace/review_sessions.py', 'app/workspace/triage.py', 'app/workspace/scanner.py',
                    'app/workspace/service.py', 'frontend/src/review-task.js', 'scripts/evaluate_review_sessions.py')
    failed = sum(not all(row['checks'].values()) for row in rows) + int(not all(crash_checks.values()))
    baseline_median = statistics.median(r['timing_ms']['one_shot_local'] for r in rows)
    durable_median = statistics.median(r['timing_ms']['durable_local'] for r in rows)
    return {'status': 'PASSED' if not failed else 'FAILED', 'evaluated_at_utc': datetime.now(timezone.utc).isoformat(),
            'origin': 'synthetic_functional_contract', 'provider': 'deterministic_in_process_simulation',
            'real_model_requests': 0, 'real_model_quality': 'NOT_MEASURED', 'human_labels_created': 0,
            'scope': 'Paired workflow equivalence, state recovery and resource accounting; no language-model accuracy or cost savings claim.',
            'environment': {'python': platform.python_version(), 'platform': platform.system()},
            'source_sha256': {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in source_files},
            'summary': {'synthetic_cases': len(rows), 'cases_passing_all_checks': sum(all(r['checks'].values()) for r in rows),
                        'one_shot_local_median_ms': round(baseline_median, 3), 'durable_local_median_ms': round(durable_median, 3),
                        'median_ratio': round(durable_median / baseline_median, 2),
                        'timing_scope': 'One small cold run per scenario on this machine. Durable includes session creation, per-node revalidation and SQLite commits; no tail-latency conclusion.'},
            'cases': rows, 'restart_fault': {'checks': crash_checks, 'request_journal': recovered['cloud_requests']}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/review_sessions_evaluation.json')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='spacedeletor-review-eval-') as temporary:
        result = evaluate(Path(temporary))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k not in {'cases', 'source_sha256'}}, ensure_ascii=True, indent=2))
    raise SystemExit(0 if result['status'] == 'PASSED' else 1)
