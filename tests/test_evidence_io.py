"""Read-volume boundaries over real artificial files; no model or OS recycle."""
from pathlib import Path
import hashlib
import json

import pytest

from app.workspace.scanner import scan_workspace

SIGNATURE=b'Signature: 8a477f597d28d172789f06886806bc55'


def track_reads(monkeypatch,target):
    original=Path.open
    reads=[]
    class Tracking:
        def __init__(self,stream): self.stream=stream
        def __enter__(self): self.stream.__enter__(); return self
        def __exit__(self,*args): return self.stream.__exit__(*args)
        def __getattr__(self,name): return getattr(self.stream,name)
        def read(self,size=-1):
            value=self.stream.read(size)
            reads.append((size,len(value.encode('utf-8')) if isinstance(value,str) else len(value)))
            return value
    def opened(path,*args,**kwargs):
        stream=original(path,*args,**kwargs)
        return Tracking(stream) if path==target else stream
    monkeypatch.setattr(Path,'open',opened)
    return reads


def test_large_cache_marker_only_reads_the_signature_prefix(tmp_path,monkeypatch):
    root=tmp_path/'project'; root.mkdir()
    (root/'pyproject.toml').write_text('[project]\nname="artificial"\n')
    cache=root/'.pytest_cache'; cache.mkdir()
    tag=cache/'CACHEDIR.TAG'
    tag.write_bytes(SIGNATURE+b'\n'+b'x'*(8*1024*1024))
    reads=track_reads(monkeypatch,tag)
    scan=scan_workspace(root)
    assert scan['candidates'][0]['eligible'] is True
    assert sum(length for _,length in reads)<=len(SIGNATURE)
    assert all(size>=0 for size,_ in reads)


def test_oversized_manifest_is_not_read_and_candidate_remains_visible_as_partial(tmp_path,monkeypatch):
    root=tmp_path/'project'; root.mkdir()
    manifest=root/'package.json'
    manifest.write_text('{"name":"artificial","padding":"'+'x'*(2*1024*1024)+'"}')
    cache=root/'node_modules'; cache.mkdir()
    (cache/'manual.txt').write_text('Artificial file; preserve')
    reads=track_reads(monkeypatch,manifest)
    scan=scan_workspace(root)
    assert len(scan['candidates'])==1
    candidate=scan['candidates'][0]
    assert candidate['size_exact'] is False and candidate['eligible'] is False
    assert scan['coverage']['status']=='PARTIAL'
    assert not reads


def test_shared_budget_does_not_read_an_unaffordable_file_and_still_accepts_a_smaller_one(tmp_path,monkeypatch):
    from app.workspace.evidence_io import EvidenceReadBudget,EvidenceReader,EvidenceReadLimit
    first,large,small=[tmp_path/n for n in ('first','large','small')]
    first.write_bytes(b'a'*80); large.write_bytes(b'b'*64); small.write_bytes(b'c'*16)
    reads=track_reads(monkeypatch,large)
    budget=EvidenceReadBudget(128); reader=EvidenceReader(budget)
    assert reader.hash_file(first)==hashlib.sha256(b'a'*80).hexdigest()
    with pytest.raises(EvidenceReadLimit): reader.hash_file(large)
    assert budget.used==80 and not reads
    assert reader.hash_file(small)==hashlib.sha256(b'c'*16).hexdigest() and budget.used==96


def test_scan_slices_share_byte_budget_and_small_later_project_still_completes(tmp_path):
    from app.workspace.evidence_io import EvidenceReadBudget
    from app.workspace.progress import ScanControl
    root=tmp_path/'workspace'; root.mkdir()
    manifest=b'[project]\nname="a"\n'
    for name in ('a','b'):
        project=root/name; (project/'.pytest_cache').mkdir(parents=True)
        (project/'pyproject.toml').write_bytes(manifest)
        (project/'.pytest_cache/CACHEDIR.TAG').write_bytes(SIGNATURE+b'\n')
    small=root/'z'; (small/'__pycache__').mkdir(parents=True)
    (small/'pyproject.toml').write_bytes(b'[project]\n')
    (small/'main.py').write_bytes(b'pass'); (small/'__pycache__/main.pyc').write_bytes(b'artificial')
    control=ScanControl(); control.evidence_budget=EvidenceReadBudget(2*(len(SIGNATURE)+len(manifest))-1)
    control.progress['evidence_byte_budget']=control.evidence_budget.limit
    scan=scan_workspace(root,control)
    rows={Path(c['path']).parent.name:c for c in scan['candidates']}
    assert rows['a']['eligible'] is True and rows['z']['eligible'] is True
    assert rows['b']['size_exact'] is False and rows['b']['scan_detail']['reason']=='EVIDENCE_TOTAL_LIMIT'
    assert scan['coverage']['evidence_bytes_read']==2*len(SIGNATURE)+len(manifest)+len(b'[project]\n')
    assert scan['coverage']['evidence_bytes_read']<=scan['coverage']['evidence_byte_budget']


def test_evidence_hash_has_explicit_chunk_bounds_and_no_eof_probe(tmp_path,monkeypatch):
    from app.workspace.evidence_io import EvidenceReadBudget,EvidenceReader,CHUNK_BYTES
    path=tmp_path/'context'; data=b'a'*(CHUNK_BYTES+17); path.write_bytes(data)
    reads=track_reads(monkeypatch,path); budget=EvidenceReadBudget(len(data))
    assert EvidenceReader(budget).hash_file(path)==hashlib.sha256(data).hexdigest()
    assert reads==[(CHUNK_BYTES,CHUNK_BYTES),(17,17)] and budget.used==len(data)


def test_growth_after_open_does_not_extend_the_read_and_is_rejected(tmp_path,monkeypatch):
    from app.workspace.evidence_io import EvidenceReadBudget,EvidenceReader,EvidenceChanged
    path=tmp_path/'changing'; path.write_bytes(b'original')
    original=Path.open; reads=[]
    class Growing:
        def __init__(self,stream): self.stream=stream
        def __enter__(self): self.stream.__enter__(); return self
        def __exit__(self,*a): return self.stream.__exit__(*a)
        def __getattr__(self,n): return getattr(self.stream,n)
        def read(self,n):
            with original(path,'ab') as writer: writer.write(b'x'*(256*1024))
            data=self.stream.read(n); reads.append((n,len(data))); return data
    monkeypatch.setattr(Path,'open',lambda p,*a,**kw: Growing(original(p,*a,**kw)) if p==path else original(p,*a,**kw))
    budget=EvidenceReadBudget(128)
    with pytest.raises(EvidenceChanged): EvidenceReader(budget).hash_file(path)
    assert reads==[(8,8)] and budget.used==8


@pytest.mark.parametrize('manifest',['[]','{"dependencies":[]}','{"x":'+('['*2000)+'0'+(']'*2000)+'}'],ids=['array','bad_dependencies','deep_json'])
def test_invalid_manifest_shape_or_depth_does_not_fail_the_whole_scan(tmp_path,manifest):
    root=tmp_path/'project'; (root/'node_modules').mkdir(parents=True)
    (root/'package.json').write_text(manifest)
    (root/'main.py').write_text('value=1')
    (root/'__pycache__').mkdir(); (root/'__pycache__/main.pyc').write_bytes(b'artificial')
    scan=scan_workspace(root)
    assert any(c['kind']=='__pycache__' and c['eligible'] for c in scan['candidates'])
    assert any(Path(c['path']).name=='node_modules' for c in scan['skipped'])


def test_json_depth_guard_handles_strings_and_checks_the_actual_boundary():
    from app.workspace.evidence_io import decode_json,MAX_JSON_DEPTH
    value={'text':('[{\\"}]'*1000)+'中文'}
    assert decode_json(json.dumps(value,ensure_ascii=False).encode())==value
    assert decode_json(('['*MAX_JSON_DEPTH+'0'+']'*MAX_JSON_DEPTH).encode())
    with pytest.raises(ValueError,match='64'):
        decode_json(('['*(MAX_JSON_DEPTH+1)+'0'+']'*(MAX_JSON_DEPTH+1)).encode())


@pytest.mark.parametrize('oversized',['manifest','lock'])
def test_managed_build_metadata_uses_the_same_bounded_reader(tmp_path,monkeypatch,oversized):
    from app.workspace.builds import BuildRegistry
    from app.workspace.scanner import EvidenceError
    root=tmp_path/'cargo'; (root/'src').mkdir(parents=True)
    (root/'src/main.rs').write_text('fn main() {}')
    manifest=root/'Cargo.toml'; manifest.write_text('[package]\nname="artificial"\nversion="0.0.0"\n')
    lock=root/'Cargo.lock'; lock.write_text('# artificial lock')
    target=manifest if oversized=='manifest' else lock
    with target.open('ab') as stream:
        stream.write(b'#'+b'x'*((1024*1024) if oversized=='manifest' else (8*1024*1024)))
    reads=track_reads(monkeypatch,target)
    registry=BuildRegistry(tmp_path/'ledger.sqlite')
    with pytest.raises(EvidenceError,match='上限'):
        registry.inputs(root)
    assert not reads


def test_deep_manifest_is_unavailable_to_review_without_failing_the_session(tmp_path):
    from app.workspace.review import EvidenceTools
    root=tmp_path/'project'; (root/'dist').mkdir(parents=True)
    (root/'package.json').write_text('{"x":'+('['*2000)+'0'+(']'*2000)+'}')
    (root/'dist/manual.txt').write_text('Artificial manual document')
    scan=scan_workspace(root)
    tools=EvidenceTools(scan,scan['candidates'][0])
    result=tools.call('project_manifest')
    assert result['value']['status']=='UNAVAILABLE' and tools.trace[-1]['status']=='UNAVAILABLE'


def test_oversized_context_prevents_execution_with_limit_receipt_and_no_recycle(tmp_path):
    from app.workspace.service import WorkspaceService
    root=tmp_path/'project'; (root/'__pycache__').mkdir(parents=True)
    manifest=root/'pyproject.toml'; manifest.write_text('[project]\nname="artificial"')
    (root/'main.py').write_text('value=1'); (root/'__pycache__/main.pyc').write_bytes(b'artificial')
    calls=[]; service=WorkspaceService(tmp_path/'ledger.sqlite',lambda p:calls.append(p))
    try:
        scan=service.scan(root)
        plan=service.create_plan(scan['id'],[scan['candidates'][0]['candidate_id']])
        token=service.approve(plan['id'],True)['approval_token']
        with manifest.open('ab') as stream: stream.write(b'x'*(8*1024*1024))
        result=service.execute(plan['id'],token)
        assert result['status']=='COMPLETED_WITH_ISSUES' and result['items'][0]['status']=='RETAINED_LIMIT'
        assert not calls and (root/'__pycache__/main.pyc').read_bytes()==b'artificial'
        assert service.execute(plan['id'],token)['items'][0]['status']=='RETAINED_LIMIT' and not calls
    finally: service.close()


def test_execution_revalidation_shares_metadata_budget_across_items(tmp_path,monkeypatch):
    import app.workspace.service as service_module
    from app.workspace.evidence_io import EvidenceReadBudget
    root=tmp_path/'workspace'; root.mkdir()
    for name in ('a','b'):
        project=root/name; project.mkdir()
        (project/'pyproject.toml').write_bytes(b'[project]\nname="a"\n')
    (root/'a/main.py').write_bytes(b'pass'); (root/'a/__pycache__').mkdir()
    (root/'a/__pycache__/main.pyc').write_bytes(b'artificial')
    (root/'b/.pytest_cache').mkdir(); (root/'b/.pytest_cache/CACHEDIR.TAG').write_bytes(SIGNATURE+b'\n')
    trash=tmp_path/'fake-trash'; trash.mkdir(); calls=[]
    def fake_move(raw):
        calls.append(raw); Path(raw).rename(trash/Path(raw).name)
    service=service_module.WorkspaceService(tmp_path/'ledger.sqlite',fake_move)
    try:
        scan=service.scan(root)
        plan=service.create_plan(scan['id'],[c['candidate_id'] for c in scan['candidates']])
        token=service.approve(plan['id'],True)['approval_token']
        budget=EvidenceReadBudget(64)
        monkeypatch.setattr(service_module,'EvidenceReadBudget',lambda:budget)
        result=service.execute(plan['id'],token)
        assert [c['status'] for c in result['items']]==['MOVED_TO_TRASH','RETAINED_LIMIT']
        assert len(calls)==1 and budget.used==62 and (root/'b/.pytest_cache/CACHEDIR.TAG').is_file()
        service.execute(plan['id'],token)
        assert len(calls)==1 and budget.used==62
    finally: service.close()
