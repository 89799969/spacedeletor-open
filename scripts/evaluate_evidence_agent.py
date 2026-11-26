"""A bounded pilot on artificial directories, not real-user AI efficacy."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.review import cloud_turn, local_tools, review
from app.workspace.scanner import scan_workspace
from scripts.workspace_fixtures import content_snapshot, materialize, scenarios

SELECTED = ('dependencies-locked', 'dependencies-local', 'vite-dist',
            'bytecode-source-missing', 'cargo-legacy-target', 'maven-target')


def pilot(base, *, cloud=False, max_cloud_calls=None, turn=cloud_turn):
    worst = len(SELECTED) * 2
    if cloud and (type(max_cloud_calls) is not int or max_cloud_calls < worst):
        raise ValueError('Supply an explicit whole-run allowance of at least 12 calls for these six cases')
    if cloud and os.getenv('SPACEDELETOR_ENABLE_CLOUD') != '1':
        raise ValueError('Cloud pilot not enabled; no calls started')
    used, results = 0, []
    def bounded(messages, descriptors):
        nonlocal used
        if used >= max_cloud_calls:
            raise ValueError('Whole-run model request budget exhausted')
        used += 1
        return turn(messages, descriptors)
    indexed = {case.name: case for case in scenarios()}
    for name in SELECTED:
        root = materialize(base, indexed[name])
        before = content_snapshot(root)
        scan = scan_workspace(root)
        candidate = scan['candidates'][0]
        baseline = review(scan, candidate)
        output = review(scan, candidate, use_cloud=True, turn=bounded) if cloud else None
        assert content_snapshot(root) == before and candidate['eligible'] is False
        entry = {'case': name, 'origin': 'synthetic_functional_contract',
                 'tool_names': local_tools(candidate['kind']), 'context': {'usage': 'unknown', 'manual_changes': 'unknown'},
                 'baseline': baseline, 'agent': output, 'content_unchanged': True}
        if output:
            entry['checks'] = {'structured_explanation_valid': output['model_explanation'] is not None,
                               'no_execution_authorization': output['execution_authorization'] is False,
                               'same_user_questions': {q['id'] for q in output['questions']} == {q['id'] for q in baseline['questions']},
                               'model_calls_within_bound': output['cloud_calls'] <= 2,
                               'required_tools_observed': {t['tool'] for t in output['tool_trace']} == set(local_tools(candidate['kind']))}
        results.append(entry)
    tokens = [entry['agent']['total_tokens'] for entry in results] if cloud else []
    return {'status': 'REAL_TRANSPORT_PILOT_COMPLETED' if cloud else 'PREVIEW_READY_AUTHORIZATION_PENDING',
            'origin': 'synthetic_functional_contract', 'cases': results,
            'budget': {'worst_case_requests': worst, 'authorized_max_calls': max_cloud_calls if cloud else None,
                       'actual_model_requests': used, 'automatic_retries': 0,
                       'attempt_count_scope': 'Provider-function invocations, including failures/precondition errors; HTTP and billing receipts not tracked.',
                       'timeout_seconds_per_request': 25, 'max_output_tokens_per_request': 300,
                       'total_tokens': sum(tokens) if cloud and all(type(t) is int for t in tokens) else None,
                       'currency_cost': 'NOT_ESTIMATED'},
            'quality_scope': 'Transport/schema/tool/citation-reference checks on artificial scenarios; prose truth and real-user benefit are not established.',
            'real_user_effectiveness': 'NOT_MEASURED', 'human_labels_created': 0, 'training': 'NOT_RUN'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cloud', action='store_true')
    parser.add_argument('--max-cloud-calls', type=int)
    parser.add_argument('--output', type=Path, default=Path('reports/evidence_agent_pilot_preview.json'))
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new output filename to preserve prior preview or results')
    with tempfile.TemporaryDirectory(prefix='spacedeletor-agent-pilot-') as temporary:
        report = pilot(Path(temporary), cloud=args.cloud, max_cloud_calls=args.max_cloud_calls)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k != 'cases'}, ensure_ascii=True, indent=2))
