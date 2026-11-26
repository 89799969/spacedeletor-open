"""Reproduce the original bug against hash-verified prior project code, offline."""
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


def replay(function, scan, candidate, proposal):
    responses = iter([
        ({'tool_calls': [{'id': 'read-lock', 'type': 'function',
                          'function': {'name': 'dependency_locks', 'arguments': '{}'}}]}, {}),
        ({'content': json.dumps(proposal, ensure_ascii=False)}, {}),
    ])
    return function(scan, candidate, use_cloud=True, turn=lambda *_: next(responses))


def reproduce(base, archive):
    before = json.loads((ROOT / 'reports/grounding_counterexample_before.json').read_text(encoding='utf-8'))
    with zipfile.ZipFile(archive) as package:
        source = package.read('desktop-runtime/app/workspace/review.py')
    source_sha = hashlib.sha256(source).hexdigest()
    if source_sha != before['source_sha256']:
        raise ValueError('Baseline does not match the previously recorded project source hash')
    # Execute only the known prior project module, verified above, never an
    # arbitrary archive's Python file. Dependencies use this checkout's scanner.
    baseline = types.ModuleType('verified_grounding_baseline')
    exec(compile(source, '<hash-verified-project-baseline>', 'exec'), baseline.__dict__)
    root = base / 'fixture'
    (root / 'dist').mkdir(parents=True)
    (root / 'package.json').write_text('{"scripts":{"build":"fixture-build"}}')
    (root / 'package-lock.json').write_text('{}')
    (root / 'dist/notes.txt').write_text('artificial hand-kept file')
    original = content_snapshot(root)
    scan = scan_workspace(root)
    candidate = scan['candidates'][0]
    legacy_prose = {'decision': 'REVIEW', 'citations': ['L1'], 'questions': [],
                    'reason': '锁文件已经证明当前目录完整可重建，可以直接删除。'}
    contradiction = {'decision': 'REVIEW', 'questions': [],
                     'claims': [{'fact_id': 'L1', 'field': 'reinstall_verified', 'value': True}]}
    valid = {'decision': 'REVIEW', 'questions': [],
             'claims': [{'fact_id': 'L1', 'field': 'reinstall_verified', 'value': False}]}
    old = replay(baseline.review, scan, candidate, legacy_prose)
    upgraded = replay(review, scan, candidate, legacy_prose)
    wrong = replay(review, scan, candidate, contradiction)
    control = replay(review, scan, candidate, valid)
    checks = {'prior_module_accepts_unsupported_prose': old['model_explanation'] is not None,
              'current_module_rejects_same_legacy_payload': upgraded['model_explanation'] is None and bool(upgraded['error']),
              'current_module_rejects_well_formed_contradiction': wrong['model_explanation'] is None and bool(wrong['error']),
              'current_module_accepts_supported_claim': control['model_explanation'] is not None,
              'no_flow_grants_execution': all(not r['execution_authorization'] for r in (old, upgraded, wrong, control)),
              'content_unchanged': content_snapshot(root) == original}
    return {'status': 'PASSED' if all(checks.values()) else 'FAILED', 'origin': 'synthetic_adversarial_contract',
            'baseline_archive_sha256': hashlib.sha256(archive.read_bytes()).hexdigest(),
            'baseline_source_sha256': source_sha, 'current_review_sha256': hashlib.sha256((ROOT / 'app/workspace/review.py').read_bytes()).hexdigest(),
            'checks': checks, 'before': old['model_explanation'], 'supported_control': control['model_explanation'],
            'real_model_requests': 0, 'human_labels_created': 0,
            'scope': 'A deterministic before/after validator counterexample using prior project code and current scanner dependencies. Not a model performance comparison.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=ROOT / 'releases/SpaceDeletor-0.2.0-before-grounding.zip')
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/grounding_counterexample_reproduced.json')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='spacedeletor-grounding-before-after-') as temporary:
        result = reproduce(Path(temporary), args.archive)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k not in {'before', 'supported_control'}}, indent=2))
    raise SystemExit(0 if result['status'] == 'PASSED' else 1)
