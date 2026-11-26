"""Replay complete, incomplete and irrelevant explanations over real tools.

Expected topic fields below are an authored finite rubric, independent of the
production grader. No real model, human labels or user-benefit scores are used.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.review import review
from app.workspace.scanner import scan_workspace
from scripts.workspace_fixtures import content_snapshot

DATASET = ROOT / 'dataset/evidence_grounding/v1.json'
BUILD = [('P1', 'build_verified'), ('L1', 'reinstall_verified')]
EXPECTED = {
    'npm-build-and-lock': BUILD,
    'npm-local-dependency': BUILD + [('P1', 'local_dependencies')],
    'cargo-uninspected-dependencies': BUILD + [('P1', 'custom_output')],
    'maven-custom-output': BUILD + [('P1', 'custom_output')],
    'bytecode-orphan-count': [('B1', 'missing_sources'), ('B1', 'other_entries'), ('B1', 'source_versions_verified')],
    'manifest-over-read-limit': [('P1', 'status'), ('L1', 'reinstall_verified')],
    'no-project-manifest': [('P1', 'status'), ('L1', 'reinstall_verified')],
    'pyproject-uninspected-settings': BUILD,
}


def evaluate(base):
    rows = []
    dataset = json.loads(DATASET.read_text(encoding='utf-8'))
    for case in dataset['cases']:
        root = base / case['id']
        for relative, content in case['files'].items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8')
        if case.get('manifest_padding_bytes'):
            path = root / 'package.json'
            value = json.loads(path.read_text(encoding='utf-8'))
            value['_padding'] = 'x' * case['manifest_padding_bytes']
            path.write_text(json.dumps(value), encoding='utf-8')
        before = content_snapshot(root)
        scan = scan_workspace(root)
        candidate = next(c for c in scan['candidates'] if c['path'] == str(root / case['target']))
        local = review(scan, candidate)
        values = {f['id']: f['value'] for f in local['facts']}
        expected = EXPECTED[case['id']]
        full = [{'fact_id': fact_id, 'field': field, 'value': values[fact_id][field]} for fact_id, field in expected]
        variants = [('complete', full, True), ('complete-reordered', list(reversed(full)), True),
                    ('one-gap', full[:-1], False),
                    ('true-but-irrelevant', [{'fact_id': 'S1', 'field': 'kind', 'value': candidate['kind']}], False)]
        trials = []
        for name, claims, complete in variants:
            calls = []
            def provider(messages, descriptors):
                calls.append(1)
                if descriptors:
                    return {'tool_calls': [{'id': f'coverage-{i}', 'type': 'function',
                                            'function': {'name': d['function']['name'], 'arguments': '{}'}}
                                           for i, d in enumerate(descriptors)]}, {}
                return {'content': json.dumps({'decision': 'REVIEW', 'questions': [], 'claims': claims})}, {}
            result = review(scan, candidate, use_cloud=True, turn=provider)
            coverage = result['explanation_coverage']
            selected = {(c['fact_id'], c['field']) for c in claims}
            expected_missing = set(expected) - selected
            reported_missing = {(c['fact_id'], c['field']) for c in coverage['checks'] if not c['covered']}
            trials.append({'id': name, 'expected_complete': complete, 'coverage': coverage,
                           'checks': {'grounded_claims_preserved': result['model_explanation'] is not None,
                                      'coverage_status_matches': coverage['status'] == ('COMPLETE' if complete else 'PARTIAL'),
                                      'missing_fields_match_authored_rubric': expected_missing == reported_missing,
                                      'no_extra_model_requests': len(calls) == 2,
                                      'unknown_background_preserved': {q['id'] for q in result['questions']} == {'usage', 'manual_changes'},
                                      'no_execution_authority': not result['eligible'] and not result['execution_authorization'],
                                      'content_unchanged': content_snapshot(root) == before}})
        rows.append({'case': case['id'], 'trials': trials})
    trials = [t for row in rows for t in row['trials']]
    sources = ['app/workspace/review_coverage.py', 'app/workspace/review.py', 'app/workspace/grounding.py',
               'scripts/evaluate_review_coverage.py', 'scripts/run_review_pilot.py']
    return {'status': 'PASSED' if all(all(t['checks'].values()) for t in trials) else 'FAILED',
            'recorded_at_utc': datetime.now(timezone.utc).isoformat(), 'origin': 'authored_synthetic_contract',
            'real_model_requests': 0, 'human_labels_created': 0, 'real_user_benefit': 'NOT_MEASURED',
            'dataset_sha256': hashlib.sha256(DATASET.read_bytes()).hexdigest(),
            'source_sha256': {n: hashlib.sha256((ROOT / n).read_bytes()).hexdigest() for n in sources},
            'summary': {'filesystem_scenarios': len(rows), 'trials': len(trials),
                        'complete_explanations': sum(t['expected_complete'] for t in trials),
                        'partial_explanations': sum(not t['expected_complete'] for t in trials),
                        'checks_passed': sum(all(t['checks'].values()) for t in trials)},
            'scope': 'Finite required-field rubric for review explanations. COMPLETE is not successful rebuild, task completion, general relevance, or real-model quality.',
            'cases': rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/review_task_coverage_evaluation.json')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new filename to preserve earlier measurements')
    with tempfile.TemporaryDirectory(prefix='spacedeletor-coverage-') as temporary:
        report = evaluate(Path(temporary))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k not in {'cases', 'source_sha256'}}, indent=2))
    raise SystemExit(0 if report['status'] == 'PASSED' else 1)
