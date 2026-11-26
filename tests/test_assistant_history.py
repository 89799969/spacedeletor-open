"""Historical lookup is scoped and bounded, without provider execution."""
import base64
from contextlib import contextmanager,closing
import hashlib
import json
import os
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.workspace.assistant_history import INDEX,KEY,CREATED,root_key
from app.workspace.scanner import EvidenceError
from app.workspace.service import WorkspaceService


def document(root,number,at=100,status='INCOMPLETE'):
    return {'id':f'assistant_{number:032x}','kind':'assistant_job','root':str(root),'task':'人工需求'*80,
        'status':status,'created_at':at,'updated_at':7,'_run':None,'_requested_root':str(root),
        '_history_root':root_key(str(root)),'_trace':{'requests':[],'model_tool_calls':[],
        'pending_job_ids':[],'verified_result':None,'private_response':'ARTIFICIAL-NOT-FOR-HISTORY'*1000}}


def save(service,doc):
    with service.connection() as conn:service._save(conn,doc)


@pytest.fixture
def service(tmp_path):
    value=WorkspaceService(tmp_path/'ledger.sqlite',lambda _:pytest.fail('No recycler'))
    yield value
    value.close()


def test_projection_is_bounded_and_scoped_even_with_private_trace(service,tmp_path,monkeypatch):
    root=tmp_path/'project'
    for n in range(1,24):save(service,document(root,n))
    save(service,document(tmp_path/'foreign',99,999))
    monkeypatch.setattr(service.assistant_jobs,'public',lambda _:pytest.fail('Do not load full details'))
    result=service.assistant_jobs.history(str(root),20)
    assert len(result['jobs'])==20 and result['next_cursor']
    assert result['execution_authorization'] is False and result['root']==str(root)
    assert all(set(row)=={'id','task_preview','status','created_at','finished_at'} for row in result['jobs'])
    assert all(len(row['task_preview'])==160 for row in result['jobs'])
    encoded=json.dumps(result,ensure_ascii=False)
    assert 'ARTIFICIAL-NOT-FOR-HISTORY' not in encoded and '_history_root' not in encoded and '_trace' not in encoded
    assert f'assistant_{99:032x}' not in encoded


def test_keyset_ties_and_new_insertion_do_not_repeat_previous_page(service,tmp_path):
    root=tmp_path/'missing-project'
    for n in range(1,6):save(service,document(root,n))
    first=service.assistant_jobs.history(str(root),2)
    save(service,document(root,9,101))
    second=service.assistant_jobs.history(str(root),2,first['next_cursor'])
    third=service.assistant_jobs.history(str(root),2,second['next_cursor'])
    ids=[row['id'] for page in (first,second,third) for row in page['jobs']]
    assert ids==[f'assistant_{n:032x}' for n in (5,4,3,2,1)]
    assert third['next_cursor'] is None
    assert not root.exists()  # Historical reads do not require a live directory.


def test_cursor_is_bound_to_workspace_and_handles_windows_case(service,tmp_path):
    root=tmp_path/'Project'
    for n in range(1,4):save(service,document(root,n))
    cursor=service.assistant_jobs.history(str(root),1)['next_cursor']
    with pytest.raises(EvidenceError):service.assistant_jobs.history(str(tmp_path/'foreign'),1,cursor)
    if os.name=='nt':
        page=service.assistant_jobs.history(str(root).upper(),1,cursor)
        assert page['jobs'][0]['id']==f'assistant_{2:032x}'


@pytest.mark.parametrize('value',['invalid*','x'*513,'',base64.urlsafe_b64encode(b'[]').decode().rstrip('=')])
def test_invalid_cursor_is_rejected(service,tmp_path,value):
    with pytest.raises(EvidenceError):service.assistant_jobs.history(str(tmp_path),1,value)


@pytest.mark.parametrize('at',[True,-1,float('inf'),float('nan'),'100'])
def test_cursor_timestamp_is_strict(service,tmp_path,at):
    key=root_key(str(tmp_path))
    data={'v':1,'root':hashlib.sha256(key.encode()).hexdigest(),'at':at,'id':f'assistant_{1:032x}'}
    cursor=base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip('=')
    with pytest.raises(EvidenceError):service.assistant_jobs.history(str(tmp_path),1,cursor)


@pytest.mark.parametrize('limit',[0,21,True])
def test_page_limit_is_enforced(service,tmp_path,limit):
    with pytest.raises(EvidenceError):service.assistant_jobs.history(str(tmp_path),limit)


def test_legacy_metadata_migration_preserves_terminal_times_and_recovers_active_job(tmp_path,monkeypatch):
    database=tmp_path/'ledger.sqlite'
    terminal=document(tmp_path/'old',1);active=document(tmp_path/'old',2,status='RUNNING')
    for doc in (terminal,active):doc.pop('_history_root')
    active['_trace']['requests']=[{'status':'IN_FLIGHT','attempt':1}]
    with closing(sqlite3.connect(database)) as conn,conn:
        conn.execute('CREATE TABLE documents (id TEXT PRIMARY KEY,kind TEXT NOT NULL,data TEXT NOT NULL)')
        for doc in (terminal,active):conn.execute('INSERT INTO documents VALUES (?,?,?)',(doc['id'],doc['kind'],json.dumps(doc)))
    monkeypatch.setattr('app.workspace.assistant_jobs.configuration',lambda:pytest.fail('History must not configure a provider'))
    service=WorkspaceService(database)
    try:
        rows=service.assistant_jobs.history(str(tmp_path/'old'))['jobs']
        assert len(rows)==2 and rows[0]['status']=='INTERRUPTED'
        recovered=service.assistant_jobs.get(active['id'])
        assert recovered['total_tokens'] is None and '_trace' not in recovered and '_history_root' not in recovered
        assert service.get(terminal['id'],'assistant_job')['updated_at']==7
        assert service.get(terminal['id'],'assistant_job')['created_at']==100
    finally:service.close()


def test_query_uses_scope_order_index_and_does_not_sort_full_history(service,tmp_path,monkeypatch):
    for n in range(1,30):save(service,document(tmp_path,n,n))
    original=service.connection;sql=[]
    @contextmanager
    def traced():
        with original() as conn:
            conn.set_trace_callback(sql.append)
            yield conn
    monkeypatch.setattr(service,'connection',traced)
    service.assistant_jobs.history(str(tmp_path),2)
    cursor=service.assistant_jobs.history(str(tmp_path),2)['next_cursor']
    service.assistant_jobs.history(str(tmp_path),2,cursor)
    queries=[statement for statement in sql if statement.startswith('SELECT id,substr')]
    assert len(queries)==3
    with original() as conn:
        for query in queries:
            plan=' '.join(row[3] for row in conn.execute('EXPLAIN QUERY PLAN '+query))
            assert INDEX in plan and 'TEMP B-TREE' not in plan


def test_http_history_requires_guard_and_does_not_need_cloud(service,tmp_path,monkeypatch):
    from app.workspace.api import SESSION_TOKEN,get_service
    from app.main import app
    save(service,document(tmp_path,1))
    app.dependency_overrides[get_service]=lambda:service
    monkeypatch.setenv('SPACEDELETOR_ENABLE_CLOUD','0')
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            params={'root_path':str(tmp_path)}
            assert client.get('/api/v1/workspace/assistant-jobs',params=params).status_code==403
            headers={'X-Workspace-Session':SESSION_TOKEN}
            response=client.get('/api/v1/workspace/assistant-jobs',params=params,headers=headers)
            assert response.status_code==200 and len(response.json()['jobs'])==1
            assert client.get('/api/v1/workspace/assistant-jobs',params={**params,'limit':21},headers=headers).status_code==422
            assert client.get('/api/v1/workspace/assistant-jobs',params=params,headers={**headers,'Origin':'https://invalid.example'}).status_code==403
    finally:app.dependency_overrides.clear()
