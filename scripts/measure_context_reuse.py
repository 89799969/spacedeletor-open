"""Compare scan-local context reuse with its frozen Git baseline on one fixture."""
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
SOURCES=['app/workspace/scanner.py','app/workspace/progress.py','app/workspace/evidence_io.py']
BASELINE='35be0a7'
CHILD=r'''
import hashlib,json,sys,time
from pathlib import Path
root=Path(sys.argv[1]); expected=Path(sys.argv[2]); budget=int(sys.argv[3])
sys.path.insert(0,str(expected))
import app.workspace.scanner as scanner
from app.workspace.progress import ScanControl
assert Path(scanner.__file__).resolve().is_relative_to(expected)
control=ScanControl()
if budget:
    from app.workspace.evidence_io import EvidenceReadBudget
    control.evidence_budget=EvidenceReadBudget(budget)
started=time.perf_counter(); result=scanner.scan_workspace(root,control)
duration=time.perf_counter()-started
digest=hashlib.sha256((root/'pyproject.toml').read_bytes()).hexdigest()
complete=[c for c in result['candidates'] if c['size_exact']]
assert len(result['candidates'])==300
assert all(c['eligible'] and c['context'][str(root/'pyproject.toml')]==digest for c in complete)
assert all(not c['eligible'] and c['fingerprint'] is None for c in result['candidates'] if not c['size_exact'])
assert result['coverage']['evidence_bytes_read']<=control.evidence_budget.limit
assert result['scanned_entries']<=100000 and result['coverage']['entries_enumerated']<=100000
print(json.dumps({'candidates':len(result['candidates']),'complete_eligible':len(complete),
 'partial':len(result['candidates'])-len(complete),'coverage':result['coverage']['status'],
 'evidence_bytes_read':result['coverage']['evidence_bytes_read'],
 'evidence_byte_budget':result['coverage']['evidence_byte_budget'],
 'context_hash_cache_hits':result['coverage'].get('context_hash_cache_hits'),
 'duration_seconds':duration,'context_digests_checked':True}))
'''


def main():
    output=ROOT/'reports/context_reuse_measurement_20261023.json'
    assert not output.exists(), 'Use a new report filename'
    with tempfile.TemporaryDirectory(prefix='context-reuse-measure-',dir=ROOT/'.runtime') as temporary:
        owned=Path(temporary).resolve()
        assert owned.is_relative_to((ROOT/'.runtime').resolve())
        baseline=owned/'baseline'
        for name in ['app/__init__.py','app/workspace/__init__.py',*SOURCES]:
            destination=baseline/name; destination.parent.mkdir(parents=True,exist_ok=True)
            content=subprocess.run(['git','show',BASELINE+':'+name],cwd=ROOT,capture_output=True,check=True).stdout
            destination.write_bytes(content)
        workspace=owned/'workspace'; workspace.mkdir()
        (workspace/'pyproject.toml').write_bytes(b'[project]\nname="artificial"\n#'+b'x'*(256*1024))
        for index in range(300):
            module=workspace/f'module-{index:03}'
            (module/'__pycache__').mkdir(parents=True)
            (module/'unit.py').write_bytes(b'pass')
            (module/'__pycache__/unit.pyc').write_bytes(b'artificial')
        def hashes():
            return {p.relative_to(workspace).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                for p in workspace.rglob('*') if p.is_file()}
        before=hashes(); samples=[]
        environment=dict(os.environ); environment.pop('PYTHONPATH',None)
        for repeat in range(3):
            for variant in (['before','after'] if repeat%2==0 else ['after','before']):
                source=baseline if variant=='before' else ROOT
                process=subprocess.run([sys.executable,'-B','-c',CHILD,str(workspace),str(source),'0'],
                    cwd=source,env=environment,capture_output=True,text=True,timeout=30)
                if process.returncode:
                    failure={'status':'FAILED','repeat':repeat+1,'variant':variant,'samples_completed':samples,
                        'returncode':process.returncode,'stderr':process.stderr.replace(str(owned),'[owned-fixture]').replace(str(ROOT),'[workspace]')}
                    (ROOT/'reports/context_reuse_measurement_diagnostic_20261023.json').write_text(json.dumps(failure,indent=2),encoding='utf-8')
                    raise RuntimeError(failure['stderr'])
                measured=json.loads(process.stdout)
                assert hashes()==before
                if variant=='after':
                    assert measured['complete_eligible']==300 and measured['context_hash_cache_hits']==299
                    assert measured['evidence_bytes_read']==(workspace/'pyproject.toml').stat().st_size
                else:
                    assert measured['complete_eligible']==255 and measured['partial']==45
                samples.append({'repeat':repeat+1,'variant':variant,**measured})
        report={'status':'PASSED','baseline_commit':BASELINE,'python':platform.python_version(),
            'platform':platform.system(),'fixture_files':len(before),'candidates':300,
            'manifest_bytes':(workspace/'pyproject.toml').stat().st_size,'fixture_hashes_unchanged':True,
            'fixture_hashes_sha256':hashlib.sha256(json.dumps(before,sort_keys=True).encode()).hexdigest(),
            'production_entry_budget':100000,'production_evidence_byte_budget':64*1024*1024,
            'samples':samples,'source_sha256':{p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in SOURCES},
            'baseline_source_sha256':{p:hashlib.sha256((baseline/p).read_bytes()).hexdigest() for p in SOURCES},
            'scope':'Same artificial 300-cache workspace, three alternating pairs; actual full scan/byte counters; no model, plan, execution or RSS measurement. OS file cache not controlled; no real-user speedup or business benefit claim.'}
    output.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps({'status':'PASSED','pairs':3,'files':report['fixture_files'],
        'before_complete':samples[0]['complete_eligible'],'after_complete':samples[1]['complete_eligible'],
        'before_bytes':samples[0]['evidence_bytes_read'],'after_bytes':samples[1]['evidence_bytes_read']}))


if __name__=='__main__':main()
