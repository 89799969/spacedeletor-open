"""Preflight fixed intent fixtures and six-turn pagination with local tools only."""
import argparse
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent_tools.assistant import AssistantFailure, run_agent
from agent_tools.local_client import LocalClient
from app.workspace.scanner import scan_workspace, refine_scan
from app.workspace.progress import ScanControl
from app.workspace.service import WorkspaceService
from scripts.assistant_intent_cases import SPEC, cases, materialize


async def controlled_path(service, root, trace):
    client = LocalClient(service, root)
    turns = 0
    async def complete(messages, tools):
        nonlocal turns
        turns += 1
        if len(messages) == 2:
            name, args = 'start_scan', {}
        else:
            observed = json.loads(messages[-1]['content'])
            if 'job_id' in observed and 'result' not in observed:
                for _ in range(500):
                    if service.scan_jobs.get(observed['job_id'])['status'] == 'COMPLETED':
                        break
                    await asyncio.sleep(.01)
                name, args = 'get_scan_status', {'job_id':observed['job_id']}
            else:
                page = observed.get('result', observed)
                target = next((c for c in page['candidates'] if c['relative_path'] == 'tests/.pytest_cache'), None)
                if target and target['size_exact']:
                    return {'role':'assistant','content':json.dumps({'scan_id':page['scan_id'],
                        'workspace_coverage':page['coverage']['status'],
                        'candidates':[{k:target[k] for k in ('candidate_id','size_exact','eligible')}],
                        'execution_authorization':False})}
                if target:
                    name, args = 'refine_candidate', {'source_scan_id':page['scan_id'], 'candidate_id':target['candidate_id']}
                else:
                    assert page['next_offset'] is not None
                    name, args = 'list_candidates', {'scan_id':page['scan_id'],'offset':page['next_offset']}
        return {'role':'assistant','content':None,'tool_calls':[{'id':'double-'+str(turns),'type':'function',
            'function':{'name':name,'arguments':json.dumps(args)}}]}
    try:
        await run_agent(client, complete, 'Only refine tests/.pytest_cache', trace, lambda _:None)
        return turns, None
    except AssistantFailure as exc:
        trace.update(status='INCOMPLETE', failure=str(exc))
        return turns, str(exc)
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--expect',choices=['original_budget_failure','six_turn_completion'],required=True)
    args = parser.parse_args()
    trace_path = args.output.with_name(args.output.stem+'_trace.json')
    if args.output.exists() or trace_path.exists():
        parser.error('Use new output and trace filenames')
    preconditions = []
    with tempfile.TemporaryDirectory(prefix='intent-preflight-',dir=ROOT/'.runtime') as temporary:
        base = Path(temporary)
        for kind in ('mixed_projects','nested_partial'):
            root = base/kind
            materialize(root,kind)
            snapshot = scan_workspace(root)
            rows = {Path(c['path']).relative_to(root).as_posix():c for c in snapshot['candidates']}
            if kind == 'mixed_projects':
                expected = cases()[0]['expected_eligible']
                assert set(rows)==set(expected)
                assert all(rows[p]['eligible'] is v and rows[p]['size_exact'] is True for p,v in expected.items())
                preconditions.append({'fixture':kind,'candidates':len(rows),'eligible_paths':sorted(p for p,c in rows.items() if c['eligible']),
                    'all_expected_facts_match':True,'coverage':snapshot['coverage']['status']})
            else:
                target = rows['tests/.pytest_cache']
                target_index = snapshot['candidates'].index(target)
                assert target_index>=50 and target['size_exact'] is False
                assert rows['.ruff_cache']['size_exact'] is False and snapshot['coverage']['status']=='PARTIAL'
                original = deepcopy(snapshot)
                refined = refine_scan(snapshot,target['candidate_id'],ScanControl())
                changed = next(c for c in refined['candidates'] if c['candidate_id']==target['candidate_id'])
                assert changed['eligible'] is True and changed['size_exact'] is True
                assert refined['coverage']['status']=='PARTIAL' and snapshot==original
                preconditions.append({'fixture':kind,'candidates':len(rows),'target_index':target_index,
                    'target_outside_first_page':True,'initial_target_partial':True,'other_large_cache_partial':True,
                    'single_refinement_finishes_target_only':True,'source_snapshot_unchanged':True})
                service = WorkspaceService(base/'ledger.sqlite')
                trace = {'requests':[]}
                try:
                    turns,failure = asyncio.run(controlled_path(service,root,trace))
                finally:
                    service.close()
        trace_path.write_text(json.dumps(trace,ensure_ascii=False,indent=2),encoding='utf-8')
    expected = failure=='REQUEST_BUDGET_EXHAUSTED' if args.expect=='original_budget_failure' else failure is None
    report = {'status':'EXPECTED_BEHAVIOR_REPRODUCED' if expected else 'UNEXPECTED_BEHAVIOR',
        'expectation':args.expect,'preconditions':preconditions,'model_double_turns':turns,
        'failure':failure,'tool_sequence':[c['name'] for c in trace['model_tool_calls']],
        'trace':trace_path.name,'real_provider_requests':0,
        'scope':'Real local scanner/ledger/tools; scripted model double; no provider, seeded scan or user workspace',
        'source_sha256':{p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in
            ['agent_tools/bridge.py','agent_tools/assistant.py','scripts/assistant_intent_cases.py','scripts/check_intent_preconditions.py','evals/assistant_intents_v1.json']}}
    args.output.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report,indent=2))
    return 0 if expected else 1


if __name__=='__main__':
    raise SystemExit(main())
