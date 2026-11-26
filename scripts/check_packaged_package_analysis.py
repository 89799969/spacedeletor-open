import argparse, hashlib, json, subprocess, sys, tempfile, zipfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser(description='Check relocated shipped package-analysis workers using an artificial archive double')
parser.add_argument('--output',type=Path,required=True)
args=parser.parse_args()
if args.output.exists():parser.error('Use a fresh report path')
build=json.loads((ROOT/'reports/desktop_build.json').read_text(encoding='utf-8'))
package=ROOT/build['artifact']
assert hashlib.sha256(package.read_bytes()).hexdigest()==build['sha256']
relocation=tempfile.TemporaryDirectory(prefix='package-analysis-shipped-',dir=ROOT/'.runtime')
destination=Path(relocation.name).resolve()
with zipfile.ZipFile(package) as archive:
 for item in archive.infolist():
  assert not Path(item.filename).is_absolute() and '..' not in Path(item.filename).parts
  assert (destination/item.filename).resolve().is_relative_to(destination)
 archive.extractall(destination)
assert (destination/'SpaceDeletor.exe').read_bytes()==(ROOT/'frontend/src-tauri/target/release/frontend.exe').read_bytes()
runtime=destination/'desktop-runtime' 
import atexit
atexit.register(relocation.cleanup)
manifest=json.loads((runtime/'manifest.json').read_text(encoding='utf-8'))
assert all(hashlib.sha256((runtime/i['path']).read_bytes()).hexdigest()==i['sha256'] for i in manifest['files'])
for prefix in ['app','agent_tools','artifact_tools']:
 for p in (ROOT/prefix).rglob('*.py'):
  if '__pycache__' not in p.parts: assert p.read_bytes()==(runtime/p.relative_to(ROOT)).read_bytes()
assert (runtime/'scripts/read_npm_cache.mjs').read_bytes()==(ROOT/'scripts/read_npm_cache.mjs').read_bytes()
helper=(ROOT/'tests/test_package_analysis.py').read_text(encoding='utf-8')
materialize=helper[helper.index('def materialize('):helper.index('@pytest.fixture')]
child='''import base64, gzip, hashlib, io, json, tarfile, time
from pathlib import Path
from uuid import uuid4
from app.workspace import package_analysis as packages
from app.workspace.progress import ScanControl
from app.workspace.service import WorkspaceService
'''+materialize+'''
root=Path.cwd()/'artificial';root.mkdir()
target,compressed=materialize(root)
bulk=root/'node_modules/bulk';bulk.mkdir()
for i in range(200):(bulk/str(i)).write_bytes(b'artificial')
def hashes():return {p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
before=hashes()
service=WorkspaceService(Path.cwd()/'ledger.sqlite',lambda _: (_ for _ in ()).throw(AssertionError('No recycle')))
try:
 scan=service.scan_document(root,ScanControl(max_entries=40))
 with service.connection() as conn:service._save(conn,scan)
 candidate=next(c for c in scan['candidates'] if c['kind']=='node_modules')
 assert not candidate['size_exact']
 def done(job):
  deadline=time.monotonic()+5
  while time.monotonic()<deadline:
   job=service.package_jobs.get(job['id'])
   if job['status'] not in packages.ACTIVE:return job
   time.sleep(.01)
  raise AssertionError('Timeout')
 job=done(service.package_jobs.start(uuid4(),scan['id'],candidate['candidate_id']))
 assert job['status']=='COMPLETED',job
 inventory=service.package_jobs.result(job['id'])
 unit=next(u for u in inventory['units'] if u['relative_path']=='node_modules/demo')
 import artifact_tools.npm_integrity as npm
 npm.cached_tarball=lambda *_args,**_kwargs:compressed
 packages.cache_tools=lambda:(None,None)
 job=done(service.package_jobs.start(uuid4(),scan['id'],candidate['candidate_id'],inventory['id'],unit['unit_id']))
 assert job['status']=='COMPLETED',job
 evidence=service.package_jobs.result(job['id'])
 assert evidence['result']['status']=='MATCHED_CACHE_ARCHIVE',evidence
 assert not evidence['cleanup_authorization']
 assert service.get(scan['id'],'scan')==scan and not service.recent_plans() and hashes()==before
 print(json.dumps({'status':'PASSED','parent_partial':True,'package_status':evidence['result']['status'],'no_plan_or_recycle':True,'files_and_source_scan_unchanged':True}))
finally:service.close()
'''
with tempfile.TemporaryDirectory(prefix='staged-package-',dir=ROOT/'.runtime') as temporary:
 result=subprocess.run([str(runtime/'python/python.exe'),'-B','-c',child],cwd=temporary,capture_output=True,text=True,timeout=20)
 if result.returncode:
  print(result.stderr);sys.exit(result.returncode)
 observed=json.loads(result.stdout)
report={**observed,'manifest_files':len(manifest['files']),'manifest_verified':True,'staged_sources_match_worktree':True,'verifier_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'package_sha256':build['sha256'],'executable_matches_build':True,'scope':'Relocated shipped interpreter and PackageJobs workers from portable ZIP; artificial fixture and archive fetch double. Not HTTP, Node, model, native UI or clean-machine acceptance.','provider_requests':0}
args.output.write_text(json.dumps(report,indent=2),encoding='utf-8')
print(json.dumps(report))
