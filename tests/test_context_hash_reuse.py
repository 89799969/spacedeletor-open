"""Scan-only evidence reuse must never become an execution-time shortcut."""
import hashlib
from pathlib import Path
import os
import pytest

from app.workspace.evidence_io import EvidenceReadBudget
from app.workspace.progress import ScanControl
from app.workspace.scanner import scan_workspace
from app.workspace.service import WorkspaceService
from app.workspace.evidence_io import ContextHashObservations, EvidenceReader, EvidenceReadLimit


def fixture(tmp_path, count=12):
    root=tmp_path/'project'; root.mkdir()
    manifest=root/'pyproject.toml'
    manifest.write_bytes(b'[project]\nname="artificial"\n#'+b'x'*(256*1024))
    for index in range(count):
        folder=root/f'module-{index:02}'
        (folder/'__pycache__').mkdir(parents=True)
        (folder/'unit.py').write_bytes(b'pass')
        (folder/'__pycache__/unit.pyc').write_bytes(b'artificial')
    return root,manifest


def test_one_round_reuses_shared_project_context_without_starving_small_caches(tmp_path):
    root,manifest=fixture(tmp_path)
    control=ScanControl()
    control.evidence_budget=EvidenceReadBudget(512*1024)
    result=scan_workspace(root,control)
    assert len(result['candidates'])==12
    assert all(c['eligible'] and c['size_exact'] for c in result['candidates'])
    assert result['coverage']['evidence_bytes_read']==manifest.stat().st_size
    assert result['coverage']['context_hash_cache_hits']==11


def test_next_round_rehashes_context_and_keeps_old_scan_immutable(tmp_path):
    root,manifest=fixture(tmp_path,2)
    first=scan_workspace(root)
    old=hashlib.sha256(manifest.read_bytes()).hexdigest()
    manifest.write_bytes(manifest.read_bytes().replace(b'artificial',b'replacement'))
    second=scan_workspace(root)
    new=hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert old!=new
    assert all(c['context'][str(manifest)]==old for c in first['candidates'])
    assert all(c['context'][str(manifest)]==new for c in second['candidates'])
    assert second['coverage']['evidence_bytes_read']==manifest.stat().st_size


def test_execution_rehashes_context_even_when_scan_reused_it(tmp_path):
    root,manifest=fixture(tmp_path,3)
    calls=[]
    service=WorkspaceService(tmp_path/'ledger.sqlite',lambda p:calls.append(p))
    try:
        scan=service.scan(root)
        assert scan['coverage']['context_hash_cache_hits']==2
        plan=service.create_plan(scan['id'],[c['candidate_id'] for c in scan['candidates']])
        token=service.approve(plan['id'],True)['approval_token']
        manifest.write_bytes(manifest.read_bytes().replace(b'artificial',b'replacement'))
        result=service.execute(plan['id'],token)
        assert all(item['status']=='STALE' for item in result['items'])
        assert not calls and all((root/f'module-{i:02}/__pycache__/unit.pyc').is_file() for i in range(3))
    finally: service.close()


def test_visible_context_change_invalidates_the_scan_observation(tmp_path):
    path=tmp_path/'manifest'; path.write_bytes(b'original')
    observations=ContextHashObservations()
    budget=EvidenceReadBudget(); reader=EvidenceReader(budget)
    old=reader.hash_file(path,observations=observations)
    path.write_bytes(b'new content with a different size')
    new=reader.hash_file(path,observations=observations)
    assert old!=new and new==hashlib.sha256(path.read_bytes()).hexdigest()
    assert observations.hits==0 and observations.misses==2
    assert budget.used==len(b'original')+path.stat().st_size


def test_cached_observation_cannot_bypass_a_stricter_file_limit(tmp_path):
    path=tmp_path/'manifest'; path.write_bytes(b'x'*32)
    observations=ContextHashObservations(); reader=EvidenceReader()
    reader.hash_file(path,observations=observations)
    with pytest.raises(EvidenceReadLimit): reader.hash_file(path,16,observations=observations)
    assert reader.budget.used==32 and observations.hits==0


def test_observation_storage_is_bounded_and_full_store_falls_back_to_reads(tmp_path):
    observations=ContextHashObservations(limit=1); reader=EvidenceReader()
    first,second=tmp_path/'first',tmp_path/'second'
    first.write_bytes(b'a'); second.write_bytes(b'bb')
    for path in (first,second,second,first):
        assert reader.hash_file(path,observations=observations)==hashlib.sha256(path.read_bytes()).hexdigest()
    assert len(observations.entries)==1 and observations.hits==1 and reader.budget.used==5


def test_execution_reads_each_item_even_when_the_context_is_unchanged(tmp_path,monkeypatch):
    root,manifest=fixture(tmp_path,3)
    trash=tmp_path/'fake-trash'; trash.mkdir(); calls=[]
    def fake_move(raw):
        path=Path(raw); calls.append(raw)
        path.rename(trash/path.parent.name)
    service=WorkspaceService(tmp_path/'ledger.sqlite',fake_move)
    try:
        scan=service.scan(root)
        plan=service.create_plan(scan['id'],[c['candidate_id'] for c in scan['candidates']])
        token=service.approve(plan['id'],True)['approval_token']
        original=EvidenceReader._read; reads=[]
        def tracking(self,path,**kwargs):
            value=original(self,path,**kwargs)
            if path==manifest: reads.append(path.stat().st_size)
            return value
        monkeypatch.setattr(EvidenceReader,'_read',tracking)
        result=service.execute(plan['id'],token)
        assert all(item['status']=='MOVED_TO_TRASH' for item in result['items'])
        assert reads==[manifest.stat().st_size]*3 and len(calls)==3
    finally: service.close()


def test_scan_metadata_collision_does_not_replace_execution_content_checks(tmp_path,monkeypatch):
    # Explicit fault injection of a metadata-cache collision; not a claim that
    # this operating system naturally preserves every timestamp on a write.
    root,manifest=fixture(tmp_path,2)
    old=hashlib.sha256(manifest.read_bytes()).hexdigest()
    saved=manifest.stat()
    manifest.write_bytes(manifest.read_bytes().replace(b'artificial',b'modifiedxx'))
    os.utime(manifest,ns=(saved.st_atime_ns,saved.st_mtime_ns))
    assert manifest.stat().st_size==saved.st_size
    monkeypatch.setattr(ContextHashObservations,'lookup',lambda *_:old)
    calls=[]; service=WorkspaceService(tmp_path/'ledger.sqlite',lambda p:calls.append(p))
    try:
        scan=service.scan(root)
        assert all(c['context'][str(manifest)]==old for c in scan['candidates'])
        plan=service.create_plan(scan['id'],[c['candidate_id'] for c in scan['candidates']])
        token=service.approve(plan['id'],True)['approval_token']
        result=service.execute(plan['id'],token)
        assert all(item['status']=='STALE' for item in result['items']) and not calls
    finally: service.close()
