"""One real app/DeepSeek task on a fixed oversized-evidence fixture."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def main():
    import httpx
    from agent_tools.provider import validated_config
    from app.workspace.triage import llm_configuration
    from app.workspace.scanner import scan_workspace
    from scripts.assistant_fixture import fixture
    from scripts.audit_assistant_trace import audit
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cloud',action='store_true')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    trace_path=args.output.with_name(args.output.stem+'_trace.json')
    if not args.cloud or args.output.exists() or trace_path.exists(): parser.error('Require --cloud and new report files')
    spec_path=ROOT/'evals/evidence_read_contract_v1.json'
    spec=json.loads(spec_path.read_text(encoding='utf-8'))
    assert subprocess.check_output(['git','show','HEAD:evals/evidence_read_contract_v1.json'],cwd=ROOT)==spec_path.read_bytes()
    config=validated_config(*llm_configuration())
    def make(root,kind):
        root.mkdir()
        (root/'pyproject.toml').write_text('[project]\nname="artificial"\n')
        (root/'package.json').write_text('{"name":"artificial","padding":"'+'x'*spec['fixture']['package_json_padding_bytes']+'"}')
        (root/'.pytest_cache').mkdir()
        (root/'.pytest_cache/CACHEDIR.TAG').write_bytes(b'Signature: 8a477f597d28d172789f06886806bc55\n'+b'x'*spec['fixture']['cache_marker_padding_bytes'])
        (root/'node_modules').mkdir(); (root/'node_modules/manual.txt').write_text('Artificial manual file; preserve')
        pre=scan_workspace(root)
        assert pre['coverage']['status']=='PARTIAL'
        assert any(c['kind']=='node_modules' and c['scan_detail']['reason']=='EVIDENCE_FILE_LIMIT' for c in pre['candidates'])
    with fixture(provider_config=config,materializer=make) as state:
        with httpx.Client(base_url=state['backend_url']+'/',trust_env=False,timeout=10) as http:
            token=http.get('session').json()['session_token']; headers={'X-Workspace-Session':token}
            started=http.post('assistant-jobs',headers=headers,json={'request_id':str(uuid4()),'root_path':str(state['workspace']),
                'task':spec['task'],'use_cloud':True}); started.raise_for_status()
            id=started.json()['id']; deadline=time.monotonic()+195
            while True:
                job=http.get('assistant-jobs/'+id,headers=headers).json()
                if job['status'] not in {'QUEUED','RUNNING','CANCELLING'} or time.monotonic()>deadline: break
                time.sleep(.2)
            with closing(sqlite3.connect('file:'+(state['base']/'ledger/workspace.sqlite').as_posix()+'?mode=ro',uri=True)) as conn:
                trace=json.loads(conn.execute('SELECT data FROM documents WHERE id=?',(id,)).fetchone()[0])['_trace']
            trace_path.write_text(json.dumps(trace,ensure_ascii=False,indent=2),encoding='utf-8')
            result=job.get('result') or {}; rows={c['relative_path']:c for c in result.get('candidates',[])}
            checks={'assistant_completed':job['status']=='COMPLETED','requested_paths_only':set(rows)==set(spec['expected']),
                'facts_match_contract':all(p in rows and all(rows[p].get(k) is v if type(v) is bool else rows[p].get(k)==v for k,v in expected.items()) for p,expected in spec['expected'].items()),
                'partial_coverage_preserved':result.get('coverage',{}).get('status')==spec['workspace_coverage'],
                'no_repeated_scan': [c['name'] for c in trace['model_tool_calls'] if c['name'] in {'start_scan','continue_scan','refine_candidate'}]==spec['scan_actions'],
                'no_execution_authorization':job['execution_authorization'] is False,
                'no_plan':http.get('plans',headers=headers).json()['plans']==[]}
            raw_audit=audit(trace) if job['status']=='COMPLETED' else {'status':'NOT_APPLICABLE_NO_FINAL'}
            checks['raw_trace_consistent']=raw_audit['status']=='PASSED'
    checks.update(fixture_hashes_unchanged=state['fixture_hashes_unchanged'],backend_stopped_cleanly=state['backend_exit_code']==0)
    paths=['app/workspace/scanner.py','app/workspace/evidence_io.py','app/workspace/progress.py','app/workspace/service.py',
        'agent_tools/assistant.py','agent_tools/bridge.py','scripts/verify_evidence_read_live.py','evals/evidence_read_contract_v1.json']
    report={'status':'PASSED' if all(checks.values()) else 'FAILED','checks':checks,'job_status':job['status'],'failure_code':job.get('failure_code'),
        'provider_requests':job['request_count'],'known_total_tokens':job['known_total_tokens'],'total_tokens':job['total_tokens'],
        'requests':job['requests'],'fixture_files':state['fixture_files'],'trace':trace_path.name,'raw_trace_audit':raw_audit,
        'source_sha256':{p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in paths},
        'scope':spec['scope']+'; actual app API/local tools/DeepSeek; no user files, plan or recycle operation'}
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'status':report['status'],'requests':job['request_count'],'tokens':job['total_tokens']}))
    return 0 if report['status']=='PASSED' else 1


if __name__=='__main__': raise SystemExit(main())
