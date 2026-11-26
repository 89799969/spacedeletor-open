"""Verify scan-only hash reuse and uncached execution in delivered Python."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import zipfile

ROOT=Path(__file__).resolve().parents[1]
CHILD=r'''
import hashlib,json
from pathlib import Path
from app.workspace.service import WorkspaceService
from app.workspace.evidence_io import EvidenceReader
root=Path.cwd()/'fixture'; root.mkdir()
manifest=root/'pyproject.toml'
manifest.write_bytes(b'[project]\nname="artificial"\n#'+b'x'*(256*1024))
for index in range(3):
    folder=root/str(index); (folder/'__pycache__').mkdir(parents=True)
    (folder/'unit.py').write_bytes(b'pass'); (folder/'__pycache__/unit.pyc').write_bytes(b'artificial')
calls=[]; service=WorkspaceService(Path.cwd()/'ledger.sqlite',lambda p:calls.append(p))
try:
    scan=service.scan(root)
    assert len(scan['candidates'])==3 and all(c['eligible'] for c in scan['candidates'])
    assert scan['coverage']['context_hash_cache_hits']==2
    assert scan['coverage']['evidence_bytes_read']==manifest.stat().st_size
    plan=service.create_plan(scan['id'],[c['candidate_id'] for c in scan['candidates']])
    token=service.approve(plan['id'],True)['approval_token']
    manifest.write_bytes(manifest.read_bytes().replace(b'artificial',b'modifiedxx'))
    original=EvidenceReader._read; reads=[]
    def tracking(self,path,**kwargs):
        result=original(self,path,**kwargs)
        if path==manifest: reads.append(path.stat().st_size)
        return result
    EvidenceReader._read=tracking
    result=service.execute(plan['id'],token)
    assert all(item['status']=='STALE' for item in result['items']) and not calls
    assert reads==[manifest.stat().st_size]*3
    assert all((root/str(i)/'__pycache__/unit.pyc').read_bytes()==b'artificial' for i in range(3))
    print(json.dumps({'three_candidates_complete':True,'scan_cache_hits':2,
        'scan_bytes':scan['coverage']['evidence_bytes_read'],'fresh_execution_reads':3,
        'changed_context_retained':True,'recycler_calls':0,'artifacts_unchanged':True}))
finally: service.close()
'''


def main():
    output=ROOT/'reports/context_reuse_packaged_20261023.json'
    assert not output.exists(), 'Use a new report filename'
    build=json.loads((ROOT/'reports/desktop_build.json').read_text(encoding='utf-8'))
    package=ROOT/'releases/SpaceDeletor-0.2.0-windows-x64.zip'
    assert hashlib.sha256(package.read_bytes()).hexdigest()==build['sha256']
    with tempfile.TemporaryDirectory(prefix='packaged-context-',dir=ROOT/'.runtime') as temporary:
        destination=Path(temporary).resolve()
        assert destination.is_relative_to((ROOT/'.runtime').resolve())
        with zipfile.ZipFile(package) as archive:
            for member in archive.infolist():
                assert (destination/member.filename).resolve().is_relative_to(destination)
            archive.extractall(destination)
        result=subprocess.run([str(destination/'desktop-runtime/python/python.exe'),'-B','-c',CHILD],
            cwd=destination,capture_output=True,text=True,timeout=30)
        if result.returncode:
            output.with_name('context_reuse_packaged_failure_20261023.json').write_text(json.dumps({
                'status':'FAILED','stderr':result.stderr.replace(str(destination),'[owned-fixture]'),
                'package_sha256':build['sha256']},indent=2),encoding='utf-8')
            raise RuntimeError('Packaged check failed; diagnostic saved')
        checks=json.loads(result.stdout)
    report={'status':'PASSED','package_sha256':build['sha256'],'checks':checks,
        'scope':'Relocated shipped interpreter/service over artificial files; zero provider, native UI or system recycle'}
    output.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report))


if __name__=='__main__':main()
