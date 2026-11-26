"""Compare the same true-but-irrelevant output against a verified old module."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import types
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.workspace.review import review
from app.workspace.scanner import scan_workspace
from scripts.workspace_fixtures import content_snapshot


def reproduce(base, archive):
    evidence = json.loads((ROOT / 'reports/task_coverage_counterexample_before.json').read_text(encoding='utf-8'))
    with zipfile.ZipFile(archive) as package:
        sources = {name: package.read('desktop-runtime/' + name) for name in evidence['source_sha256']}
    for name, source in sources.items():
        if hashlib.sha256(source).hexdigest() != evidence['source_sha256'][name]:
            raise ValueError('Baseline does not match the recorded prior project source')
    baseline = types.ModuleType('verified_review_coverage_baseline')
    exec(compile(sources['app/workspace/review.py'], '<hash-verified-prior-project-module>', 'exec'), baseline.__dict__)
    root = base / 'fixture'
    (root / 'dist').mkdir(parents=True)
    (root / 'package.json').write_text('{}', encoding='utf-8')
    (root / 'dist/keep.txt').write_text('artificial fixture', encoding='utf-8')
    scan = scan_workspace(root)
    candidate = scan['candidates'][0]
    original = content_snapshot(root)
    calls = {'old': 0, 'new': 0, 'control': 0}
    def irrelevant(name):
        def provider(*_):
            calls[name] += 1
            return {'content': json.dumps(evidence['proposed_output'])}, {}
        return provider
    old = baseline.review(scan, candidate, use_cloud=True, turn=irrelevant('old'))
    new = review(scan, candidate, use_cloud=True, turn=irrelevant('new'))
    def complete(messages, descriptors):
        calls['control'] += 1
        if descriptors:
            return {'tool_calls': [{'id': f'control-{i}', 'type': 'function',
                                    'function': {'name': d['function']['name'], 'arguments': '{}'}}
                                   for i, d in enumerate(descriptors)]}, {}
        return {'content': json.dumps({'decision': 'REVIEW', 'questions': [], 'claims': [
            {'fact_id': 'P1', 'field': 'build_verified', 'value': False},
            {'fact_id': 'L1', 'field': 'reinstall_verified', 'value': False}]})}, {}
    control = review(scan, candidate, use_cloud=True, turn=complete)
    checks = {'old_accepts_true_but_irrelevant_claim': old['model_explanation'] is not None,
              'old_has_no_product_coverage_report': old.get('explanation_coverage') is None,
              'new_preserves_the_true_claim': new['model_explanation'] == old['model_explanation'],
              'new_reports_partial_zero_of_two': new['explanation_coverage']['status'] == 'PARTIAL'
                  and new['explanation_coverage']['covered_count'] == 0 and new['explanation_coverage']['required_count'] == 2,
              'complete_control_reports_complete': control['explanation_coverage']['status'] == 'COMPLETE',
              'grading_causes_no_extra_requests': calls == {'old': 1, 'new': 1, 'control': 2},
              'no_flow_grants_execution': all(not r['eligible'] and not r['execution_authorization'] for r in (old, new, control)),
              'content_unchanged': original == content_snapshot(root)}
    return {'status': 'PASSED' if all(checks.values()) else 'FAILED', 'origin': 'synthetic_functional_contract',
            'baseline_archive_sha256': hashlib.sha256(archive.read_bytes()).hexdigest(),
            'baseline_source_sha256': evidence['source_sha256'],
            'current_source_sha256': {n: hashlib.sha256((ROOT / n).read_bytes()).hexdigest() for n in
                                      ['app/workspace/review.py', 'app/workspace/review_coverage.py']},
            'real_model_requests': 0, 'human_labels_created': 0, 'checks': checks,
            'before_coverage': old.get('explanation_coverage'), 'after_coverage': new['explanation_coverage'],
            'complete_control': control['explanation_coverage'], 'simulated_provider_invocations': calls,
            'scope': 'Prior known project module with current scanner/grounding dependencies. Finite coverage-reporting counterexample, not model quality or an execution-authority breach.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=ROOT / 'releases/SpaceDeletor-0.2.0-before-task-coverage.zip')
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/review_task_coverage_reproduced.json')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new filename to preserve previous results')
    with tempfile.TemporaryDirectory(prefix='spacedeletor-coverage-comparison-') as temporary:
        report = reproduce(Path(temporary), args.archive)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'status': report['status'], 'checks': report['checks']}, indent=2))
    raise SystemExit(0 if report['status'] == 'PASSED' else 1)
