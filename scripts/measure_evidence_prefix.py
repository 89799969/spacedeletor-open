"""Count predicate read bytes, not RSS, latency or end-to-end scan performance."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from app.workspace.evidence_io import EvidenceReader


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    if args.output.exists(): parser.error('Use a new output filename')
    before=subprocess.check_output(['git','show','5e32014:app/workspace/scanner.py'],cwd=ROOT)
    assert b'tag.read_text(errors="replace").startswith(' in before
    prefix=b'Signature: 8a477f597d28d172789f06886806bc55'
    payload=prefix+b'\n'+b'x'*(8*1024*1024)
    samples=[]
    with tempfile.TemporaryDirectory(prefix='evidence-prefix-',dir=ROOT/'.runtime') as tmp:
        tag=Path(tmp)/'CACHEDIR.TAG'; tag.write_bytes(payload)
        original=Path.open
        reads=[]
        class Measured:
            def __init__(self,stream): self.stream=stream
            def __enter__(self): self.stream.__enter__(); return self
            def __exit__(self,*a): return self.stream.__exit__(*a)
            def __getattr__(self,n): return getattr(self.stream,n)
            def read(self,size=-1):
                value=self.stream.read(size)
                reads.append({'requested':size,'returned_bytes':len(value.encode('ascii')) if isinstance(value,str) else len(value)})
                return value
        def opened(path,*a,**kw):
            stream=original(path,*a,**kw)
            return Measured(stream) if path==tag else stream
        with patch.object(Path,'open',opened):
            for repeat in range(3):
                for method in (('old','bounded') if repeat%2==0 else ('bounded','old')):
                    reads.clear()
                    result=tag.is_file() and (tag.read_text(errors='replace').startswith(prefix.decode('ascii')) if method=='old'
                        else EvidenceReader().prefix(tag,len(prefix))==prefix)
                    samples.append({'repeat':repeat+1,'method':method,'recognized':result,
                        'bytes_returned':sum(r['returned_bytes'] for r in reads),'reads':list(reads)})
        unchanged=tag.read_bytes()==payload
    assert unchanged and all(s['recognized'] and s['bytes_returned']==(len(payload) if s['method']=='old' else len(prefix)) for s in samples)
    report={'status':'PASSED','fixture_bytes':len(payload),'fixture_sha256':hashlib.sha256(payload).hexdigest(),
        'before_commit':'5e32014','before_scanner_sha256':hashlib.sha256(before).hexdigest(),
        'after_reader_sha256':hashlib.sha256((ROOT/'app/workspace/evidence_io.py').read_bytes()).hexdigest(),
        'samples':samples,'fixture_unchanged':unchanged,'real_provider_requests':0,
        'scope':'ASCII valid-signature predicate only; old production expression vs new reader, three alternating pairs. No RSS, wall-clock, full scan, plan hashing or generalized benefit measured',
        'cost':'New reader performs descriptor/path identity and stability checks; their time cost was not measured'}
    args.output.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps({'status':'PASSED','old_bytes_per_predicate':len(payload),'new_bytes_per_predicate':len(prefix),'pairs':3}))


if __name__=='__main__': main()
