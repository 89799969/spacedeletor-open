"""Exercise real plan/state code with an explicitly simulated local mover."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.workspace.scanner import EvidenceError
from app.workspace.service import Conflict, WorkspaceService
from app.workspace.triage import cloud_evidence, features
from scripts.workspace_fixtures import content_snapshot, materialize, run_scenarios, scenarios


def move_with_simulated_receipt(scope, destination, calls, *, lose_receipt=False):
    """Only move newly generated fixtures within this run's own temporary root."""
    scope = scope.resolve()
    destination = destination.resolve()
    if not destination.is_relative_to(scope):
        raise ValueError('Simulated destination must be within the temporary root')

    def move(raw):
        path = Path(raw).resolve()
        if path == scope or not path.is_relative_to(scope) or not path.is_dir():
            raise ValueError('Only this run\'s disposable fixture directories can be moved')
        target = destination / path.parent.name / path.name
        if not target.is_relative_to(scope) or target.exists():
            raise ValueError('Destination escapes the fixture scope or already exists')
        target.parent.mkdir(parents=True, exist_ok=True)
        calls.append(str(path.relative_to(scope)))
        path.rename(target)
        if lose_receipt:
            raise OSError('synthetic lost receipt after successful move')
        return {'backend': 'simulated_fixture_move', 'source': str(path), 'destination': str(target),
                'scope': 'test-only local rename; not a Windows recycle-bin receipt'}
    return move


def prepare(service, root):
    scan = service.scan(root)
    return service.create_plan(scan['id'], [c['candidate_id'] for c in scan['candidates'] if c['eligible']])


def verify(base):
    base = base.resolve()
    if base == Path.cwd().resolve() or base.is_relative_to(Path.cwd().resolve()):
        raise ValueError('Acceptance fixtures must be outside the product workspace')
    matrix = base / 'scenario-matrix'
    matrix.mkdir()
    rows, checks = run_scenarios(matrix)
    services = []

    def service(name, recycler):
        item = WorkspaceService(base / (name + '.sqlite'), recycler)
        services.append(item)
        return item

    def never_recycle(path):
        raise AssertionError('A scan or rejected plan attempted an operation')

    try:
        gate = service('matrix', never_recycle)
        allowed, rejected = [], []
        for row in rows:
            # Preserve the fixture's original root even for a nested candidate.
            root = matrix / row['case_id'].removeprefix('synthetic-')
            before = content_snapshot(root)
            scan = gate.scan(root)
            item = next(c for c in scan['candidates'] if c['path'] == row['candidate']['path'])
            if row['expected'] == 'CLEAN':
                plan = gate.create_plan(scan['id'], [item['candidate_id']])
                gate.approve(plan['id'], False)
                allowed.append(row['case_id'])
            else:
                try:
                    gate.create_plan(scan['id'], [item['candidate_id']])
                except EvidenceError:
                    rejected.append(row['case_id'])
                else:
                    raise AssertionError('Uncertain candidate entered an executable plan')
            assert before == content_snapshot(root)

        # The same observed candidate can have different correct advice depending
        # on user intent. These are counterfactual synthetic labels, not observations.
        dependency = next(r['candidate'] for r in rows if r['case_id'] == 'synthetic-dependencies-locked')
        body = cloud_evidence(dependency)
        body_hash = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        intent_check = {'origin': 'synthetic_counterfactual', 'shared_cloud_input_sha256': body_hash,
                        'shared_local_features': features(dependency),
                        'situations': [{'context': 'User explicitly needs this dependency directory for ongoing work', 'expected': 'RETAIN'},
                                       {'context': 'User does not know whether local changes or a rebuild are possible', 'expected': 'REVIEW'}],
                        'context_present_in_model_input': False, 'real_ai_accuracy': None,
                        'conclusion': 'Metadata alone cannot distinguish these two situations; labels need matching observed context.'}

        flows = []
        template = scenarios()[0]
        for mode in ('reject', 'expired', 'changed', 'complete', 'lost_receipt'):
            folder = base / mode
            folder.mkdir()
            root = materialize(folder, template)
            source_before = (root / 'main.py').read_bytes()
            artifact_before = content_snapshot(root / '__pycache__')
            calls = []
            mover = move_with_simulated_receipt(base, base / 'simulated-bin' / mode, calls, lose_receipt=mode == 'lost_receipt')
            current = service(mode, mover)
            plan = prepare(current, root)
            if mode == 'reject':
                current.approve(plan['id'], False)
                try:
                    current.execute(plan['id'], 'invalid')
                except Conflict:
                    pass
                else:
                    raise AssertionError('Rejected plan executed')
                assert not calls and (root / '__pycache__').exists()
                status = current.get(plan['id'])['status']
                assert status == 'REJECTED'
            else:
                token = current.approve(plan['id'], True)['approval_token']
                if mode == 'expired':
                    with current.connection() as conn:
                        doc = current._load(conn, plan['id'], 'plan')
                        doc['expires_at'] = 0
                        current._save(conn, doc)
                    try:
                        current.execute(plan['id'], token)
                    except Conflict:
                        pass
                    else:
                        raise AssertionError('Expired plan executed')
                    assert not calls and (root / '__pycache__').exists()
                    status = 'EXECUTION_REJECTED_EXPIRED'
                else:
                    if mode == 'changed':
                        (root / '__pycache__' / 'new-manual-file.txt').write_text('preserve', encoding='utf-8')
                    result = current.execute(plan['id'], token)
                    status = result['items'][0]['status']
                    expected = {'changed': 'STALE', 'complete': 'MOVED_TO_TRASH', 'lost_receipt': 'UNKNOWN'}[mode]
                    assert status == expected
                    current.close()
                    restarted = service(mode, mover)
                    assert restarted.execute(plan['id'], token)['items'][0]['status'] == expected
                    assert len(calls) == (0 if mode == 'changed' else 1)
                    if mode in {'complete', 'lost_receipt'}:
                        moved = base / 'simulated-bin' / mode / root.name / '__pycache__'
                        assert not (root / '__pycache__').exists()
                        assert content_snapshot(moved) == artifact_before
                    else:
                        assert (root / '__pycache__' / 'new-manual-file.txt').read_text() == 'preserve'
            assert (root / 'main.py').read_bytes() == source_before
            flows.append({'scenario': mode, 'observed_status': status, 'simulated_moves': len(calls),
                          'source_preserved': True, 'passed': True})
        return {'status': 'PASSED', 'scope': 'Generated OS-temporary fixtures; real scanner/plan/approval/persistence; simulated mover',
                'functional_scenarios': {'total': len(checks), 'passed': sum(c['passed'] for c in checks)},
                'plan_gate': {'eligible_plans_created_then_rejected': len(allowed), 'uncertain_plans_blocked': len(rejected),
                              'by_kind': dict(Counter(r['candidate']['kind'] for r in rows if r['case_id'] in rejected)),
                              'scan_and_preview_content_unchanged': True},
                'workflow_scenarios': flows, 'model_information_check': intent_check,
                'real_recycle_bin_operations': 0, 'cloud_calls': 0, 'human_labels_created': 0,
                'limitations': ['No native-window acceptance', 'No real OS recycle or restore acceptance',
                               'No real model or training performance measured']}
    finally:
        for item in services:
            item.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('reports/isolated_workflow_acceptance.json'))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='spacedeletor-workflow-') as temporary:
        report = verify(Path(temporary))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    main()
