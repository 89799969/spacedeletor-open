"""Scoped, indexed summaries of durable assistant jobs; no provider replay."""
import base64
import hashlib
import json
import math
import os
import re

from app.workspace.scanner import EvidenceError

PAGE_SIZE=20
INDEX='assistant_history_scope_created_v1'
KEY="json_extract(data,'$._history_root')"
CREATED="json_extract(data,'$.created_at')"


def root_key(raw):
    if not isinstance(raw,str) or not raw.strip() or len(raw)>4096 or '\x00' in raw:
        raise EvidenceError('请选择需要查看历史的工作区')
    return os.path.normcase(os.path.abspath(raw))


def initialize(service):
    # Backfill metadata in bounded batches; do not deserialize provider traces
    # into Python or change historical updated_at/creation timestamps.
    with service.connection() as conn:
        last=''
        while True:
            rows=conn.execute("SELECT id,json_extract(data,'$.root') FROM documents "
                "WHERE kind='assistant_job' AND json_type(data,'$._history_root') IS NULL AND id>? "
                "ORDER BY id LIMIT 100",(last,)).fetchall()
            if not rows:break
            for id,root in rows:
                last=id
                try:key=root_key(root)
                except EvidenceError:continue
                conn.execute("UPDATE documents SET data=json_set(data,'$._history_root',?) WHERE id=?",(key,id))
        conn.execute(f"CREATE INDEX IF NOT EXISTS {INDEX} ON documents({KEY},{CREATED} DESC,id DESC) WHERE kind='assistant_job'")


def decode_cursor(cursor,key):
    try:
        if not isinstance(cursor,str) or len(cursor)>512 or not re.fullmatch('[A-Za-z0-9_-]+',cursor):raise ValueError()
        data=json.loads(base64.b64decode(cursor+'='*(-len(cursor)%4),altchars=b'-_',validate=True))
        if not isinstance(data,dict) or set(data)!={'v','root','at','id'}:raise ValueError()
        if type(data['v']) is not int or data['v']!=1 or data['root']!=hashlib.sha256(key.encode()).hexdigest():raise ValueError()
        if type(data['at']) not in (int,float) or not math.isfinite(data['at']) or data['at']<0:raise ValueError()
        if not isinstance(data['id'],str) or not re.fullmatch('assistant_[a-f0-9]{32}',data['id']):raise ValueError()
        return data['at'],data['id']
    except (ValueError,TypeError,KeyError,UnicodeError):
        raise EvidenceError('历史分页标识无效，请刷新当前工作区的记录') from None


def list_jobs(service,raw_root,limit=10,cursor=None):
    key=root_key(raw_root)
    if type(limit) is not int or not 1<=limit<=PAGE_SIZE:
        raise EvidenceError('历史记录每页最多 20 项')
    parameters=[key]
    where=f"kind='assistant_job' AND {KEY}=?"
    if cursor is not None:
        at,id=decode_cursor(cursor,key)
        where+=f" AND ({CREATED},id)<(?,?)"
        parameters.extend((at,id))
    parameters.append(limit+1)
    # Select only allowlisted summaries. Full jobs/trace/usage/results remain
    # behind the existing explicit detail GET, never serialized into this page.
    with service.connection() as conn:
        rows=conn.execute("SELECT id,substr(json_extract(data,'$.task'),1,160),"
            f"json_extract(data,'$.status'),{CREATED},json_extract(data,'$.finished_at') "
            f"FROM documents WHERE {where} ORDER BY {CREATED} DESC,id DESC LIMIT ?",parameters).fetchall()
    page=rows[:limit]
    jobs=[dict(zip(('id','task_preview','status','created_at','finished_at'),row)) for row in page]
    next_cursor=None
    if len(rows)>limit:
        last=jobs[-1]
        data={'v':1,'root':hashlib.sha256(key.encode()).hexdigest(),'at':last['created_at'],'id':last['id']}
        next_cursor=base64.urlsafe_b64encode(json.dumps(data,separators=(',',':')).encode()).decode().rstrip('=')
    return {'root':os.path.abspath(raw_root),'jobs':jobs,'next_cursor':next_cursor,'execution_authorization':False}
