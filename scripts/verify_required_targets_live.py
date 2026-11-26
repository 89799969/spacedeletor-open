"""One bounded real provider task against a frozen explicit target contract."""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    import httpx
    from agent_tools.provider import validated_config
    from app.workspace.triage import llm_configuration
    from scripts.assistant_fixture import fixture
    from scripts.audit_assistant_trace import audit
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cloud', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--trace', type=Path, required=True)
    args = parser.parse_args()
    if not args.cloud or args.output.exists() or args.trace.exists():
        parser.error('Require --cloud and fresh output/trace paths')
    spec_path = ROOT / 'evals/required_targets_v1.json'
    assert subprocess.check_output(['git','show','HEAD:evals/required_targets_v1.json'],cwd=ROOT) == spec_path.read_bytes()
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    config = validated_config(*llm_configuration())

    def materialize(root,kind):
        root.mkdir()
        (root/'pyproject.toml').write_text('[project]\nname="artificial"\n',encoding='utf-8')
        (root/'package.json').write_text('{"name":"artificial"}',encoding='utf-8')
        (root/'.pytest_cache').mkdir()
        (root/'.pytest_cache/CACHEDIR.TAG').write_bytes(b'Signature: 8a477f597d28d172789f06886806bc55d\n')
        (root/'dist').mkdir()
        (root/'dist/manual.txt').write_text('Artificial manual file; keep',encoding='utf-8')

    with fixture(provider_config=config,materializer=materialize) as state:
        with httpx.Client(base_url=state['backend_url']+'/',trust_env=False,timeout=10) as http:
            session=http.get('session'); session.raise_for_status()
            headers={'X-Workspace-Session':session.json()['session_token']}
            started=http.post('assistant-jobs',headers=headers,json={'request_id':str(uuid4()),
                'root_path':str(state['workspace']),'task':spec['task'],
                'required_targets':spec['required_targets'],'use_cloud':True})
            started.raise_for_status()
            job=started.json(); deadline=time.monotonic()+195
            while job['status'] in {'QUEUED','RUNNING','CANCELLING'} and time.monotonic()<deadline:
                time.sleep(.2)
                current=http.get('assistant-jobs/'+job['id'],headers=headers); current.raise_for_status(); job=current.json()
            with closing(sqlite3.connect('file:'+(state['base']/'ledger/workspace.sqlite').as_posix()+'?mode=ro',uri=True)) as conn:
                trace=json.loads(conn.execute('SELECT data FROM documents WHERE id=?',(job['id'],)).fetchone()[0])['_trace']
            args.trace.write_text(json.dumps(trace,ensure_ascii=False,indent=2),encoding='utf-8')
            rows={c['relative_path']:c for c in (trace.get('verified_result') or {}).get('candidates',[])}
            raw_audit=audit(trace) if trace.get('verified_result') is not None else {'status':'NOT_APPLICABLE_NO_VERIFIED_FINAL'}
            plans=http.get('plans',headers=headers); plans.raise_for_status()
            checks={'completed':job['status']=='COMPLETED',
                'criteria_satisfied':job['task_coverage']['status']=='SATISFIED',
                'criteria_bound':job['required_targets']==spec['required_targets'],
                'requested_facts_match':all(p in rows and all(rows[p].get(k) is v for k,v in expected.items()) for p,expected in spec['expected'].items()),
                'raw_facts_audit':raw_audit['status']=='PASSED',
                'within_request_limit':job['request_count']<=6,
                'no_execution_authorization':job['execution_authorization'] is False,
                'no_plan':plans.json()['plans']==[]}
    checks.update(fixture_unchanged=state['fixture_hashes_unchanged'],backend_stopped=state['backend_exit_code']==0)
    sources=['agent_tools/assistant.py','agent_tools/task_targets.py','app/workspace/assistant_jobs.py',
        'app/workspace/api.py','scripts/verify_required_targets_live.py','evals/required_targets_v1.json']
    report={'status':'PASSED' if all(checks.values()) else 'FAILED','checks':checks,'job_status':job['status'],
        'failure_code':job.get('failure_code'),'task_coverage':job['task_coverage'],
        'requests':job['requests'],'provider_requests':job['request_count'],'total_tokens':job['total_tokens'],
        'known_total_tokens':job['known_total_tokens'],'trace_saved_privately':True,'raw_trace_audit':raw_audit,
        'fixture_files':state['fixture_files'],'source_commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
        'source_sha256':{p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in sources},
        'scope':spec['scope']+'; actual app subprocess/API/tools/DeepSeek, no user files or system recycle'}
    args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'status':report['status'],'requests':job['request_count'],'tokens':job['total_tokens']}))
    return 0 if report['status']=='PASSED' else 1


if __name__=='__main__': raise SystemExit(main())
