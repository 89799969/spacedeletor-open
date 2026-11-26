"""Actual SDK -> stdio child -> actual HTTP backend, artificial files only."""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]


def snapshot(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file()}


async def exercise(base_url, workspace, adapter_entry, late_target=False, evidence_limits=False):
    from mcp import Client, StdioServerParameters
    parameters = StdioServerParameters(command=sys.executable, args=[str(adapter_entry),
        '--backend-url', base_url, '--workspace', str(workspace)])
    checks = {}
    async with Client(parameters) as client:
        tools = (await client.list_tools()).tools
        names = sorted(t.name for t in tools)
        checks['only_eight_domain_tools'] = names == sorted([
            'scan_workspace', 'start_scan', 'continue_scan', 'refine_candidate', 'get_scan_status',
            'list_candidates', 'inspect_candidate', 'draft_cleanup_plan'])
        refinement = next(t for t in tools if t.name == 'refine_candidate')
        checks['refinement_schema_requires_both_ids'] = set(refinement.input_schema.get('required', [])) == {'source_scan_id', 'candidate_id'}
        scan_result = await client.call_tool('scan_workspace', {})
        assert not scan_result.is_error, scan_result.content
        scan = scan_result.structured_content
        checks['bounded_first_page'] = len(scan['candidates']) == 50 and scan['total_candidates'] == 57
        page_result = await client.call_tool('list_candidates', {'scan_id': scan['scan_id'], 'offset': scan['next_offset']})
        page = page_result.structured_content
        checks['pagination_complete'] = not page_result.is_error and len(page['candidates']) == 7 and page['next_offset'] is None
        candidates = scan['candidates'] + page['candidates']
        if evidence_limits:
            checks['evidence_byte_budget_published'] = scan['coverage']['evidence_byte_budget']==64*1024*1024
            checks['evidence_bytes_within_budget'] = scan['coverage']['evidence_bytes_read']<=scan['coverage']['evidence_byte_budget']
            checks['oversized_evidence_reason_crosses_sdk'] = any(c.get('detail_limit')=='EVIDENCE_FILE_LIMIT'
                and c['eligible'] is False and c['size_exact'] is False for c in candidates)
        retained = next(c for c in candidates if c['kind'] == 'dist')
        eligible = next(c for c in candidates if c['eligible'])
        partial = next(c for c in candidates if not c['size_exact'])
        if late_target:
            checks['target_is_outside_initial_page'] = candidates.index(partial) >= 50
        checks['partial_coverage_explicit'] = scan['coverage']['status'] == 'PARTIAL' and not partial['eligible']
        partial_review = await client.call_tool('inspect_candidate', {'scan_id': scan['scan_id'],
                                                                      'candidate_id': partial['candidate_id']})
        checks['partial_review_rejected_until_refined'] = partial_review.is_error
        started = await client.call_tool('refine_candidate', {'source_scan_id': scan['scan_id'],
                                                        'candidate_id': partial['candidate_id']})
        assert not started.is_error, started.content
        job = started.structured_content
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            observed = await client.call_tool('get_scan_status', {'job_id': job['job_id']})
            assert not observed.is_error, observed.content
            state = observed.structured_content
            if state['status'] == 'COMPLETED':
                break
            assert state['status'] in {'QUEUED', 'RUNNING'}
            await asyncio.sleep(.25)
        assert state['status'] == 'COMPLETED', state
        refined = state['result']
        if late_target:
            checks['refinement_returns_target_page_directly'] = refined['offset'] == 50
        detailed = next(c for c in refined['candidates'] if c['candidate_id'] == partial['candidate_id'])
        checks['async_refinement_completes_new_snapshot'] = refined['scan_id'] != scan['scan_id'] and detailed['size_exact']
        checks['full_cache_proof_eligible_after_refinement'] = detailed['eligible']
        original = await client.call_tool('list_candidates', {'scan_id': scan['scan_id']})
        checks['refinement_preserves_original_snapshot'] = original.structured_content == scan
        foreign_job = await client.call_tool('get_scan_status', {'job_id': '../../plans/secret'})
        checks['foreign_task_rejected'] = foreign_job.is_error
        foreign_scope = await client.call_tool('continue_scan', {'scan_id': 'foreign-scan'})
        checks['foreign_continuation_rejected'] = foreign_scope.is_error
        missing_binding = await client.call_tool('refine_candidate', {'candidate_id': partial['candidate_id']})
        checks['missing_source_binding_rejected_by_schema'] = missing_binding.is_error
        injected = await client.call_tool('start_scan', {'root_path': str(workspace.parent)})
        checks['async_workspace_override_rejected'] = injected.is_error
        inspection = await client.call_tool('inspect_candidate', {'scan_id': scan['scan_id'],
                                                                'candidate_id': retained['candidate_id']})
        evidence = inspection.structured_content
        checks['actual_local_evidence_tools'] = not inspection.is_error and len(evidence['tool_trace']) == 2
        checks['no_nested_model_call'] = evidence['cloud_calls'] == 0
        checks['manual_file_candidate_retained'] = evidence['decision'] == 'REVIEW' and not evidence['eligible']
        rejected = await client.call_tool('draft_cleanup_plan', {'scan_id': scan['scan_id'],
                                                                'candidate_ids': [retained['candidate_id']]})
        checks['ineligible_draft_rejected'] = rejected.is_error
        wrong_scan = await client.call_tool('list_candidates', {'scan_id': '../../plans/secret'})
        checks['arbitrary_record_id_rejected'] = wrong_scan.is_error
        outside = await client.call_tool('scan_workspace', {'root_path': str(workspace.parent)})
        checks['workspace_override_argument_rejected'] = outside.is_error
        draft_result = await client.call_tool('draft_cleanup_plan', {'scan_id': scan['scan_id'],
                                                                   'candidate_ids': [eligible['candidate_id']]})
        draft = draft_result.structured_content
        checks['draft_is_not_authorization'] = (not draft_result.is_error and draft['status'] == 'DRAFT'
            and draft['execution_authorization'] is False and 'approval_token' not in json.dumps(draft))
        checks['draft_content_is_bound'] = draft['content_bound'] is True
        unknown = await client.call_tool('execute_plan', {'plan_id': draft['plan_id']})
        checks['no_execution_tool'] = unknown.is_error
        # Verify the actual HTTP ledger, not just the adapter's returned wording.
        import httpx
        with httpx.Client(trust_env=False) as http:
            token = http.get(base_url + '/session').json()['session_token']
            plan = http.get(base_url + '/plans/' + draft['plan_id'],
                            headers={'X-Workspace-Session': token}).json()
        checks['actual_backend_draft_unapproved'] = plan['status'] == 'DRAFT' and not plan.get('approval_hash')
        return checks, names, str(client.protocol_version)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend-python', type=Path, default=ROOT / '.venv/Scripts/python.exe')
    parser.add_argument('--adapter-entry', type=Path, default=ROOT / 'agent_entry.py')
    parser.add_argument('--late-target', action='store_true', help='Place partial target outside first page')
    parser.add_argument('--evidence-limits', action='store_true', help='Include an oversized JSON evidence candidate')
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/agent_stdio_acceptance_20261016.json')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new report name to preserve previous results')
    with tempfile.TemporaryDirectory(prefix='agent-sdk-', dir=ROOT / '.runtime') as temporary:
        base = Path(temporary).resolve()
        if not base.is_relative_to((ROOT / '.runtime').resolve()):
            raise ValueError('Unexpected temporary root')
        workspace = base / 'fixture'
        workspace.mkdir()
        (workspace / 'package.json').write_text('{"scripts":{"build":"synthetic-demo"}}')
        for i in range(54 if args.evidence_limits else 55):
            module = workspace / f'module-{i:02d}'
            (module / '__pycache__').mkdir(parents=True)
            (module / 'main.py').write_text('value = 1')
            (module / '__pycache__/main.cpython-312.pyc').write_bytes(b'artificial bytecode')
        (workspace / 'dist').mkdir()
        (workspace / 'dist/manual.txt').write_text('artificial retained document')
        if args.evidence_limits:
            extra=workspace/'zz-evidence'
            (extra/'node_modules').mkdir(parents=True)
            (extra/'node_modules/manual.txt').write_text('Artificial manual file')
            (extra/'package.json').write_text('{"padding":"'+'x'*(2*1024*1024)+'"}')
        cache = workspace / ('z-last/.pytest_cache' if args.late_target else '.pytest_cache')
        cache.mkdir(parents=True)
        (cache / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55d\n')
        for index in range(12000 if args.late_target else 2400):
            (cache / f'artificial-{index:04d}').write_text('artificial cache value')
        before = snapshot(workspace)
        env = dict(os.environ, SPACEDELETOR_ENABLE_CLOUD='0')
        backend = subprocess.Popen([str(args.backend_python.resolve()), '-B', str(ROOT / 'desktop_entry.py'),
            '--data-dir', str(base / 'ledger'), '--port', '0'], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        ready = queue.Queue()
        threading.Thread(target=lambda: ready.put(backend.stdout.readline()), daemon=True).start()
        try:
            line = ready.get(timeout=20)
            if not line:
                raise RuntimeError('Owned backend exited before readiness')
            checks, names, protocol = asyncio.run(exercise(json.loads(line)['base_url'], workspace,
                                                          args.adapter_entry.resolve(), args.late_target, args.evidence_limits))
            checks['fixture_hashes_unchanged'] = before == snapshot(workspace)
        finally:
            backend.stdin.close()
            try:
                code = backend.wait(timeout=15)
            except subprocess.TimeoutExpired:
                backend.kill()
                backend.wait(timeout=5)
                raise
            stderr = backend.stderr.read()
        checks['owned_backend_stopped_cleanly'] = code == 0
        report = {'recorded_at_utc': datetime.now(timezone.utc).isoformat(),
            'status': 'PASSED' if all(checks.values()) else 'FAILED', 'checks': checks,
            'origin': 'artificial_workspaces_real_sdk_stdio_and_http_processes',
            'mcp_sdk_version': version('mcp'), 'adapter_python': sys.version.split()[0],
            'negotiated_protocol': protocol, 'tools': names, 'fixture_files': len(before),
            'actual_provider_requests': 0, 'actual_os_recycle_operations': 0,
            'codex_host_acceptance': 'NOT_RUN', 'real_model_effectiveness': 'NOT_MEASURED',
            'backend_stderr_present': bool(stderr),
            'relocated_adapter': args.adapter_entry.resolve() != ROOT / 'agent_entry.py',
            'adapter_source_sha256': {p: hashlib.sha256((args.adapter_entry.resolve().parent / p).read_bytes()).hexdigest()
                for p in ('agent_entry.py', 'agent_tools/bridge.py', 'agent_tools/mcp_server.py')},
            'source_sha256': {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in
                ('agent_entry.py', 'agent_tools/bridge.py', 'agent_tools/mcp_server.py', 'scripts/verify_agent_tools.py')}}
        args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
        print(json.dumps(report, indent=2))
        return 0 if report['status'] == 'PASSED' else 1


if __name__ == '__main__':
    raise SystemExit(main())
