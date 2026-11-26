"""Exercise history via two real local app processes and a synthetic ledger."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import httpx
from app.workspace.service import WorkspaceService


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    assert not args.output.exists(),'Use a new report filename'
    checks={};processes=[];clients=[]
    with tempfile.TemporaryDirectory(prefix='assistant-history-http-',dir=ROOT/'.runtime') as temporary:
        owned=Path(temporary).resolve();assert owned.is_relative_to((ROOT/'.runtime').resolve())
        root=owned/'project';(root/'.pytest_cache').mkdir(parents=True)
        (root/'pyproject.toml').write_bytes(b'[project]\nname="artificial"')
        (root/'.pytest_cache/CACHEDIR.TAG').write_bytes(b'Signature: 8a477f597d28d172789f06886806bc55\n')
        before={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
        data=owned/'data';service=WorkspaceService(data/'workspace.sqlite',lambda _:(_ for _ in ()).throw(AssertionError('No recycler')))
        try:
            submitted=service.scan_jobs.start(str(root))
            deadline=time.monotonic()+10
            while service.scan_jobs.get(submitted['id'])['status'] not in {'COMPLETED','FAILED','CANCELLED'}:
                assert time.monotonic()<deadline
                time.sleep(.02)
            scan=service.scan_jobs.result(submitted['id'])
        finally:service.close()
        # Legacy metadata is explicitly synthetic. No provider was contacted,
        # including for the seeded RUNNING/IN_FLIGHT request intent.
        docs=[]
        for number in range(1,15):
            target=root if number<=12 else owned/'foreign'
            trace={'requests':[],'model_tool_calls':[],'verified_result':None,'pending_job_ids':[],
                'private_response':'ARTIFICIAL-PRIVATE-TRACE'}
            doc={'id':f'assistant_{number:032x}','kind':'assistant_job','root':str(target),
                'task':'Artificial earlier check '+str(number),'status':'INCOMPLETE','created_at':number,
                'updated_at':number,'_requested_root':str(target),'_run':None,'_trace':trace}
            if number==1:trace['model_tool_calls']=[{'name':'start_scan','status':'RETURNED','result':{'job_id':submitted['id']}}]
            if number==12:
                doc['status']='RUNNING';trace['requests']=[{'attempt':1,'status':'IN_FLIGHT'}]
            docs.append(doc)
        with closing(sqlite3.connect(data/'workspace.sqlite')) as conn,conn:
            for doc in docs:conn.execute('INSERT INTO documents VALUES (?,?,?)',(doc['id'],doc['kind'],json.dumps(doc)))
        environment=dict(os.environ,SPACEDELETOR_ENABLE_CLOUD='0')
        for name in list(environment):
            if name.endswith(('_API_KEY','_TOKEN')):environment.pop(name,None)
        def launch(log):
            process=subprocess.Popen([sys.executable,'-B',str(ROOT/'run_app.py'),'--port','0','--no-browser','--data-dir',str(data)],
                cwd=ROOT,env=environment,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
            processes.append(process);ready=queue.Queue()
            threading.Thread(target=lambda:ready.put(process.stdout.readline()),daemon=True).start()
            raw=ready.get(timeout=20);assert raw,'App exited without readiness'
            info=json.loads(raw);assert info['application']=='spacedeletor-user'
            client=httpx.Client(base_url=info['url'].rstrip('/'),trust_env=False,timeout=10)
            clients.append(client)
            client.headers.update({'X-Workspace-Session':client.get('/api/v1/workspace/session').json()['session_token']})
            return process,client
        def stop(process,client):
            client.post('/api/v1/runtime/shutdown').raise_for_status()
            assert process.wait(timeout=15)==0
        def history(client,**params):
            response=client.get('/api/v1/workspace/assistant-jobs',params={'root_path':str(root),**params})
            response.raise_for_status();return response.json()
        try:
            with (owned/'stderr.bin').open('wb') as log:
                first,http=launch(log)
                capabilities=http.get('/api/v1/workspace/session').json()['capabilities']
                assert capabilities['assistant_history']
                checks['history_available_without_cloud']=capabilities['assistant_cloud'] is False and capabilities['cloud_advice'] is False
                rows=[];cursor=None
                for _ in range(8):
                    page=history(http,limit=2,**({'cursor':cursor} if cursor else {}))
                    assert page['execution_authorization'] is False
                    rows.extend(page['jobs']);cursor=page['next_cursor']
                    if not cursor:break
                checks['bounded_pages_and_scope']=len(rows)==12 and len({r['id'] for r in rows})==12 and rows[-1]['id']==docs[0]['id']
                checks['legacy_active_is_interrupted']=rows[0]['status']=='INTERRUPTED'
                interrupted=http.get('/api/v1/workspace/assistant-jobs/'+docs[11]['id']).json()
                checks['synthetic_inflight_usage_remains_unknown']=interrupted['total_tokens'] is None and interrupted['requests'][0]['status']=='UNKNOWN'
                detail=http.get('/api/v1/workspace/assistant-jobs/'+docs[0]['id']).json()
                checks['recover_published_scan_from_history']=detail['result'] is None and detail['saved_scan']['scan_id']==scan['id']
                restored=http.get('/api/v1/workspace/snapshots/'+scan['id']).json()
                checks['snapshot_unchanged']=restored==scan
                checks['no_raw_trace_in_history_or_detail']=all('_trace' not in row and 'ARTIFICIAL-PRIVATE-TRACE' not in json.dumps(row) for row in [*rows,detail])
                without_token=http.get('/api/v1/workspace/assistant-jobs',params={'root_path':str(root)},headers={'X-Workspace-Session':''})
                checks['unguarded_list_rejected']=without_token.status_code==403
                first_page=history(http,limit=2)
                stop(first,http)
                second,reopened=launch(log)
                checks['same_history_after_restart']=history(reopened,limit=2)==first_page
                reopened_detail=reopened.get('/api/v1/workspace/assistant-jobs/'+docs[0]['id']).json()
                checks['same_saved_scan_after_restart']=reopened_detail['saved_scan']==detail['saved_scan']
                stop(second,reopened)
            checks['fixture_hashes_unchanged']=before=={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
            assert all(checks.values()),checks
            report={'status':'PASSED','checks':checks,'history_rows':12,'processes':2,'real_provider_requests':0,'system_recycle_operations':0,
                'origin':'Synthetic legacy assistant records, actual local scan receipt, two real app processes/HTTP; no browser/native UI or real model',
                'source_sha256':{name:hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in ('app/workspace/assistant_history.py','app/workspace/assistant_jobs.py','app/workspace/api.py','scripts/verify_assistant_history_http.py')}}
        except Exception as exc:
            report={'status':'FAILED','checks':checks,'error_type':type(exc).__name__,'error':str(exc).replace(str(owned),'[owned-fixture]'),
                'real_provider_requests':0,'system_recycle_operations':0}
            raise
        finally:
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                    try:process.wait(timeout=10)
                    except subprocess.TimeoutExpired:process.kill();process.wait(timeout=10)
                if process.stdout:process.stdout.close()
            for client in clients:client.close()
            if 'report' in locals():args.output.write_text(json.dumps(report,indent=2),encoding='utf-8')
            assert owned.resolve().is_relative_to((ROOT/'.runtime').resolve())
            for path in owned.rglob('*'):assert not path.is_symlink() and not path.is_junction()
    print(json.dumps(report))


if __name__=='__main__':main()
