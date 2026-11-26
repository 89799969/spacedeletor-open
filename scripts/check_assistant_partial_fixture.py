"""Check the experiment's PARTIAL precondition locally before paid trials."""
import argparse
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent_tools.bridge import WorkspaceBridge
from scripts.assistant_fixture import fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new report filename')
    with fixture('partial') as state:
        bridge = WorkspaceBridge(state['backend_url'], state['workspace'])
        try:
            initial = bridge.scan_workspace()
            rows = {c['relative_path']: c for c in initial['candidates']}
            before = bridge.list_candidates(initial['scan_id'])
            job = bridge.refine_candidate(initial['scan_id'], rows['.ruff_cache']['candidate_id'])
            deadline = time.monotonic() + 20
            while True:
                observed = bridge.get_scan_status(job['job_id'])
                if observed['status'] == 'COMPLETED' or time.monotonic() >= deadline:
                    break
                time.sleep(.05)
            result = observed.get('result', {})
            refined = {c['relative_path']: c for c in result.get('candidates', [])}
            checks = {'initial_whole_scope_partial': initial['coverage']['status'] == 'PARTIAL',
                      'two_caches_initially_incomplete': not rows['.pytest_cache']['size_exact'] and not rows['.ruff_cache']['size_exact'],
                      'target_finishes_after_one_refinement': refined.get('.ruff_cache', {}).get('size_exact') is True,
                      'other_cache_remains_incomplete': refined.get('.pytest_cache', {}).get('size_exact') is False,
                      'whole_scope_remains_partial': result.get('coverage', {}).get('status') == 'PARTIAL',
                      'original_snapshot_unchanged': before == bridge.list_candidates(initial['scan_id'])}
        finally:
            bridge.close()
    checks.update(fixture_hashes_unchanged=state['fixture_hashes_unchanged'],
                  owned_backend_stopped_cleanly=state['backend_exit_code'] == 0)
    report = {'status': 'PASSED' if all(checks.values()) else 'FAILED', 'checks': checks,
              'fixture_files': state['fixture_files'], 'provider_requests': 0,
              'scope': 'Artificial fixture and actual backend/bridge; no model and no system recycle operation'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))
    return 0 if report['status'] == 'PASSED' else 1


if __name__ == '__main__':
    raise SystemExit(main())
