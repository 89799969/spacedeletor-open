"""Check history migration/paging in the relocated delivered interpreter."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import zipfile

ROOT=Path(__file__).resolve().parents[1]
CHILD=r'''
from contextlib import closing
import inspect,json,sqlite3
from pathlib import Path
import app.workspace.service as module
assert Path(inspect.getfile(module)).resolve().is_relative_to(Path.cwd()/'desktop-runtime')
database=Path.cwd()/'ledger.sqlite'; root=Path.cwd()/'missing-workspace'
with closing(sqlite3.connect(database)) as conn,conn:
    conn.execute('CREATE TABLE documents (id TEXT PRIMARY KEY,kind TEXT NOT NULL,data TEXT NOT NULL)')
    for number in range(1,5):
        doc={'id':f'assistant_{number:032x}','kind':'assistant_job','root':str(root if number<4 else root.parent/'foreign'),
             'task':'Artificial historical request','status':'INCOMPLETE','created_at':100,'updated_at':7,
             '_requested_root':str(root),'_run':None,
             '_trace':{'requests':[],'model_tool_calls':[],'verified_result':None,'private_response':'DO-NOT-EXPORT'}}
        conn.execute('INSERT INTO documents VALUES (?,?,?)',(doc['id'],doc['kind'],json.dumps(doc)))
service=module.WorkspaceService(database,lambda _:(_ for _ in ()).throw(AssertionError('No recycler')))
try:
    first=service.assistant_jobs.history(str(root),2)
    second=service.assistant_jobs.history(str(root),2,first['next_cursor'])
    assert [r['id'] for r in first['jobs']+second['jobs']]==[f'assistant_{n:032x}' for n in (3,2,1)]
    assert second['next_cursor'] is None and first['execution_authorization'] is False
    assert 'DO-NOT-EXPORT' not in json.dumps(first) and '_trace' not in json.dumps(first)
    old=service.get(f'assistant_{1:032x}','assistant_job')
    assert old['updated_at']==7 and old['_history_root']
finally:service.close()
service=module.WorkspaceService(database)
try:assert service.assistant_jobs.history(str(root),2)==first
finally:service.close()
print(json.dumps({'relocated_source_import':True,'legacy_root_migration':True,'terminal_timestamp_preserved':True,
    'scoped_keyset_paging':True,'history_after_restart':True,'no_trace_in_list':True,'missing_directory_supported':not root.exists()}))
'''


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    assert not args.output.exists(),'Use a new report filename'
    build=json.loads((ROOT/'reports/desktop_build.json').read_text(encoding='utf-8'))
    package=ROOT/'releases/SpaceDeletor-0.2.0-windows-x64.zip'
    assert hashlib.sha256(package.read_bytes()).hexdigest()==build['sha256']
    with tempfile.TemporaryDirectory(prefix='packaged-history-',dir=ROOT/'.runtime') as temporary:
        destination=Path(temporary).resolve();assert destination.is_relative_to((ROOT/'.runtime').resolve())
        with zipfile.ZipFile(package) as archive:
            for member in archive.infolist():assert (destination/member.filename).resolve().is_relative_to(destination)
            archive.extractall(destination)
        result=subprocess.run([str(destination/'desktop-runtime/python/python.exe'),'-B','-c',CHILD],
            cwd=destination,capture_output=True,text=True,timeout=30)
        report={'status':'PASSED' if result.returncode==0 else 'FAILED','package_sha256':build['sha256'],
            'real_provider_requests':0,'system_recycle_operations':0,
            'scope':'Relocated shipped service/SQLite with synthetic legacy records; no SDK, browser/native UI or model'}
        if result.returncode:report['stderr']=result.stderr.replace(str(destination),'[owned-fixture]')
        else:report['checks']=json.loads(result.stdout)
        args.output.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report))
    return result.returncode


if __name__=='__main__':raise SystemExit(main())
