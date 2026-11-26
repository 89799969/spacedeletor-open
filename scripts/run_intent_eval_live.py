"""Run each frozen intent once through the actual app API and DeepSeek."""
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
sys.path.insert(0,str(ROOT))
from scripts.assistant_intent_cases import SPEC, cases, grade, materialize
from scripts.assistant_fixture import fixture


def main():
    import httpx
    from agent_tools.provider import validated_config, usage_totals
    from app.workspace.triage import llm_configuration
    from scripts.audit_assistant_trace import audit
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cloud',action='store_true')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--case',action='append',choices=[c['id'] for c in cases()])
    args=parser.parse_args()
    selected=[c for c in cases() if not args.case or c['id'] in args.case]
    if not args.cloud or args.output.exists():
        parser.error('Require --cloud and a new output file; no automatic retry')
    spec_commit='1941359'
    assert subprocess.check_output(['git','show',spec_commit+':evals/assistant_intents_v1.json'],cwd=ROOT)==SPEC.read_bytes()
    config=validated_config(*llm_configuration())
    paths=['evals/assistant_intents_v1.json','scripts/assistant_intent_cases.py','scripts/run_intent_eval_live.py',
           'agent_tools/bridge.py','agent_tools/assistant.py','agent_tools/provider.py','app/workspace/assistant_jobs.py']
    result={'status':'RUNNING','spec_commit':spec_commit,'source_sha256':{p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in paths},
        'cases':[],'maximum_provider_requests':6*len(selected),'automatic_retries':0,
        'scope':'Three fixed artificial intents through actual app API/local tools/DeepSeek; not general accuracy, user benefit, native UI, recycle or Codex comparison'}
    def save():
        args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    save()
    for case in selected:
        record={'id':case['id'],'status':'STARTING','task':case['task']}
        result['cases'].append(record)
        save()
        try:
            with fixture(case['fixture'],provider_config=config,materializer=materialize) as state:
                with httpx.Client(base_url=state['backend_url']+'/',timeout=10,trust_env=False) as http:
                    token=http.get('session').json()['session_token']
                    headers={'X-Workspace-Session':token}
                    request=uuid4()
                    id='assistant_'+request.hex
                    record['status']='SUBMISSION_IN_FLIGHT'; save()
                    response=http.post('assistant-jobs',headers=headers,json={'root_path':str(state['workspace']),
                        'request_id':str(request),'task':case['task'],'use_cloud':True})
                    record['submission_http_status']=response.status_code
                    response.raise_for_status()
                    assert response.json()['id']==id
                    deadline=time.monotonic()+195
                    while True:
                        response=http.get('assistant-jobs/'+id,headers=headers)
                        response.raise_for_status()
                        job=response.json()
                        if job['status'] not in {'QUEUED','RUNNING','CANCELLING'} or time.monotonic()>deadline:
                            break
                        time.sleep(.2)
                    with closing(sqlite3.connect('file:'+(state['base']/'ledger/workspace.sqlite').as_posix()+'?mode=ro',uri=True)) as conn:
                        raw=json.loads(conn.execute('SELECT data FROM documents WHERE id=?',(id,)).fetchone()[0])
                    trace=raw['_trace']
                    trace_file=args.output.with_name(args.output.stem+'_'+case['id']+'_trace.json')
                    trace_file.write_text(json.dumps(trace,ensure_ascii=False,indent=2),encoding='utf-8')
                    checks=grade(case,job,trace)
                    checks['no_plan_created']=http.get('plans',headers=headers).json()['plans']==[]
                    audit_result=audit(trace) if job['status']=='COMPLETED' else {'status':'NOT_APPLICABLE_NO_FINAL'}
                    checks['raw_trace_consistent']=audit_result['status']=='PASSED'
                    if case['id']=='nested_partial' and job.get('result'):
                        refine=next((c for c in trace['model_tool_calls'] if c['name']=='refine_candidate'),None)
                        if refine:
                            source=http.get('snapshots/'+refine['arguments']['source_scan_id'],headers=headers).json()
                            target_id=refine['arguments']['candidate_id']
                            final=http.get('snapshots/'+job['result']['scan_id'],headers=headers).json()
                            old=next(c for c in source['candidates'] if c['candidate_id']==target_id)
                            checks['initial_target_really_partial']=old['size_exact'] is False
                            checks['target_outside_initial_page']=source['candidates'].index(old)>=50
                            checks['other_candidates_unchanged']=[c for c in source['candidates'] if c['candidate_id']!=target_id]==[c for c in final['candidates'] if c['candidate_id']!=target_id]
                    known,total=usage_totals(trace)
                    record.update(status='TASK_PASSED' if all(checks.values()) else 'TASK_FAILED',checks=checks,
                        job_status=job['status'],failure_code=job.get('failure_code'),requests=job['requests'],
                        provider_requests=job['request_count'],known_total_tokens=known,total_tokens=total,
                        fixture_files=state['fixture_files'],trace=trace_file.name,raw_trace_audit=audit_result)
                    save()
            record['checks'].update(fixture_hashes_unchanged=state['fixture_hashes_unchanged'],backend_stopped_cleanly=state['backend_exit_code']==0)
            record['status']='TASK_PASSED' if all(record['checks'].values()) else 'TASK_FAILED'
        except Exception as exc:
            record.update(status='HARNESS_INCOMPLETE',error_type=type(exc).__name__)
            save()
            break  # Preserve uncertainty; do not launch another paid case.
        save()
        print(json.dumps({'case':record['id'],'status':record['status'],'requests':record.get('provider_requests'),'tokens':record.get('total_tokens')},ensure_ascii=False),flush=True)
    result['status']='FIXED_CASES_PASSED' if len(result['cases'])==len(selected) and all(c['status']=='TASK_PASSED' for c in result['cases']) else 'CASES_NOT_ALL_PASSED'
    result['observed_provider_requests']=sum(c.get('provider_requests',0) for c in result['cases'])
    totals=[c.get('total_tokens') for c in result['cases']]
    result['known_total_tokens']=sum(c.get('known_total_tokens',0) for c in result['cases'])
    result['total_tokens']=sum(totals) if all(type(t) is int for t in totals) else None
    result['monetary_cost']=None
    save()
    print(json.dumps({'status':result['status'],'requests':result['observed_provider_requests'],'tokens':result['total_tokens']},ensure_ascii=False),flush=True)
    return 0 if result['status']=='FIXED_CASES_PASSED' else 1


if __name__=='__main__':
    raise SystemExit(main())
