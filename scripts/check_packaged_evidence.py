"""Check evidence limits using only the relocated delivered interpreter."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
CHILD = r'''
import json
from pathlib import Path
from app.workspace.service import WorkspaceService
from app.workspace.evidence_io import MAX_EVIDENCE_BYTES
root=Path.cwd()/'fixture'
(root/'node_modules').mkdir(parents=True)
(root/'package.json').write_bytes(b' '+b'x'*(2*1024*1024))
(root/'pyproject.toml').write_text('[project]\nname="artificial"')
(root/'.pytest_cache').mkdir()
(root/'.pytest_cache/CACHEDIR.TAG').write_bytes(b'Signature: 8a477f597d28d172789f06886806bc55d\n'+b'x'*(8*1024*1024))
calls=[]
service=WorkspaceService(Path.cwd()/'ledger.sqlite',lambda p:calls.append(p))
try:
    scan=service.scan(root)
    cache=next(c for c in scan['candidates'] if Path(c['path']).name=='.pytest_cache')
    node=next(c for c in scan['candidates'] if Path(c['path']).name=='node_modules')
    assert cache['eligible'] and not node['eligible'] and not node['size_exact']
    assert node['scan_detail']['reason']=='EVIDENCE_FILE_LIMIT'
    assert scan['coverage']['status']=='PARTIAL'
    assert scan['coverage']['evidence_byte_budget']==MAX_EVIDENCE_BYTES
    assert scan['coverage']['evidence_bytes_read']<=MAX_EVIDENCE_BYTES
    plan=service.create_plan(scan['id'],[cache['candidate_id']])
    token=service.approve(plan['id'],True)['approval_token']
    with (root/'pyproject.toml').open('ab') as stream: stream.write(b'x'*(8*1024*1024))
    result=service.execute(plan['id'],token)
    assert result['items'][0]['status']=='RETAINED_LIMIT' and not calls
    assert service.execute(plan['id'],token)['items'][0]['status']=='RETAINED_LIMIT' and not calls
    assert (root/'.pytest_cache/CACHEDIR.TAG').is_file()
    print(json.dumps({'oversized_candidate_retained':True,'byte_budget_published':True,
        'execution_retained_limit':True,'duplicate_execution_does_not_retry':True,'recycler_calls':0}))
finally: service.close()
'''


def main():
    output=ROOT/'reports/evidence_io_packaged_limits_20261023.json'
    assert not output.exists(), 'Use a new report filename'
    build=json.loads((ROOT/'reports/desktop_build.json').read_text(encoding='utf-8'))
    package=ROOT/'releases/SpaceDeletor-0.2.0-windows-x64.zip'
    assert hashlib.sha256(package.read_bytes()).hexdigest()==build['sha256']
    with tempfile.TemporaryDirectory(prefix='packaged-evidence-',dir=ROOT/'.runtime') as temporary:
        destination=Path(temporary).resolve()
        assert destination.is_relative_to((ROOT/'.runtime').resolve())
        with zipfile.ZipFile(package) as archive:
            for member in archive.infolist():
                assert (destination/member.filename).resolve().is_relative_to(destination)
            archive.extractall(destination)
        result=subprocess.run([str(destination/'desktop-runtime/python/python.exe'),'-B','-c',CHILD],
            cwd=destination,capture_output=True,text=True,timeout=30)
        if result.returncode:
            failure={'status':'FAILED','returncode':result.returncode,
                'stderr':result.stderr.replace(str(destination),'<owned-fixture>'),
                'package_sha256':build['sha256']}
            (ROOT/'reports/evidence_io_packaged_limits_diagnostic_20261023.json').write_text(
                json.dumps(failure,indent=2),encoding='utf-8')
            raise RuntimeError(failure['stderr'])
        checks=json.loads(result.stdout)
    report={'status':'PASSED','package_sha256':build['sha256'],'checks':checks,
        'scope':'Relocated shipped Python/service and artificial files; no provider, native UI or system recycle'}
    output.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report))


if __name__=='__main__':
    main()
