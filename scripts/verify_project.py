"""Run repeatable source checks without a model key or system recycle opt-in."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
from uuid import uuid4
import xml.etree.ElementTree as ET

ROOT=Path(__file__).resolve().parents[1]


def test_counts(path):
    if not path.is_file():return None
    root=ET.parse(path).getroot()
    suites=[root] if root.tag=='testsuite' else root.findall('testsuite')
    if suites:
        counts={k:sum(int(s.get(k,'0')) for s in suites) for k in ('tests','failures','errors','skipped')}
    else:
        cases=list(root.iter('testcase'))
        counts={'tests':len(cases),'failures':sum(c.find('failure') is not None for c in cases),
            'errors':sum(c.find('error') is not None for c in cases),'skipped':sum(c.find('skipped') is not None for c in cases)}
    counts['passed']=counts['tests']-counts['failures']-counts['errors']-counts['skipped']
    return counts


def source_hashes():
    suffixes={'.py','.js','.mjs','.cjs','.ts','.vue','.json','.yml','.yaml','.css','.html','.svg','.toml','.lock','.rs','.cmd','.ps1','.cs','.manifest'}
    paths=set(ROOT.glob('*.py'))|set(ROOT.glob('*.cmd'))|set(ROOT.glob('*.ps1'))|set(ROOT.glob('*.toml'))|set(ROOT.glob('requirements*.txt'))
    paths.update(ROOT/name for name in ('pytest.ini','.gitattributes','frontend/package.json','frontend/package-lock.json','frontend/index.html'))
    paths.update((ROOT/'frontend').glob('*.config.*'))
    for name in ('app','agent_tools','artifact_tools','dataset','desktop','scripts','tests','frontend/src','frontend/tests','frontend/public',
                 'frontend/src-tauri/src','frontend/src-tauri/capabilities','evals','.github/workflows'):
        folder=ROOT/name
        if folder.is_dir():
            paths.update(p for p in folder.rglob('*') if p.suffix in suffixes and '__pycache__' not in p.parts)
    native=ROOT/'frontend/src-tauri'
    paths.update(native/name for name in ('Cargo.toml','Cargo.lock','tauri.conf.json'))
    paths.update(native.glob('*.rs'))
    icons=native/'icons'
    if icons.is_dir():paths.update(p for p in icons.rglob('*') if p.suffix in {'.png','.ico'})
    return {p.relative_to(ROOT).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths) if p.is_file()}


def redact(text):
    for private,replacement in [(str(ROOT),'[workspace]'),(str(Path.home()),'[user]'),(os.environ.get('COMPUTERNAME',''),'[host]')]:
        if private:
            for form in (private.replace('\\','\\\\'),private,private.replace('\\','/')):text=text.replace(form,replacement)
    return text


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=ROOT/'.runtime/verification'/uuid4().hex)
    args=parser.parse_args()
    output=args.output.resolve()
    output.mkdir(parents=True,exist_ok=False)
    started=time.monotonic(); before=source_hashes()
    environment=dict(os.environ)
    environment.update(SPACEDELETOR_ENABLE_CLOUD='0',SPACEDELETOR_TEST_RECYCLE='0',PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    steps=[]
    def run(name,argv,cwd=ROOT,timeout=120):
        log=output/(name+'.log')
        began=time.monotonic()
        result={'name':name,'status':'FAILED','log':log.name}
        try:
            with log.open('wb') as stream:
                process=subprocess.run(argv,cwd=cwd,env=environment,stdout=stream,stderr=subprocess.STDOUT,timeout=timeout)
            result.update(returncode=process.returncode,status='PASSED' if process.returncode==0 else 'FAILED')
        except subprocess.TimeoutExpired:
            result['error']=f'Timed out after {timeout} seconds'
        except OSError as exc:
            result['error']=redact(str(exc))
        result['seconds']=time.monotonic()-began
        steps.append(result)
        detail=f" ({result['error']})" if 'error' in result else ''
        print(name+': '+result['status']+detail,flush=True)
    node=shutil.which('node')
    npm=shutil.which('npm.cmd' if os.name=='nt' else 'npm')
    run('dependency-check',[sys.executable,'-B','-m','pip','check'])
    # Real user/demo subprocess tests serve built assets. A source checkout
    # has no ignored dist directory, so build before starting those tests.
    if npm:run('frontend-build',[npm,'run','build'],ROOT/'frontend')
    else:steps.append({'name':'frontend-build','status':'FAILED','error':'npm is unavailable'})
    if steps[-1]['status']=='PASSED':
        # The full suite includes multi-GiB fixtures and real backend subprocesses.
        run('backend',[sys.executable,'-B','-m','pytest','-q','--junitxml='+str(output/'backend.xml')],timeout=300)
    else:steps.append({'name':'backend','status':'SKIPPED','reason':'Frontend build prerequisite failed'})
    if node:
        environment['SPACEDELETOR_E2E_PYTHON'] = sys.executable
        files=[str(p) for p in sorted((ROOT/'frontend/tests').glob('*.test.js'))]
        run('frontend',[node,'--test','--test-reporter=junit','--test-reporter-destination='+str(output/'frontend.xml'),*files],ROOT/'frontend')
    else:steps.append({'name':'frontend','status':'FAILED','error':'Node.js is unavailable'})
    after=source_hashes()
    unchanged=before==after
    for path in output.glob('*.xml'):
        content=redact(path.read_text(encoding='utf-8'))
        ET.fromstring(content);path.write_text(content,encoding='utf-8')
    summary={'status':'PASSED' if unchanged and all(s['status']=='PASSED' for s in steps) else 'FAILED',
        'python':platform.python_version(),'platform':platform.system(),'steps':steps,
        'backend':test_counts(output/'backend.xml'),'frontend':test_counts(output/'frontend.xml'),
        'source_unchanged':unchanged,'source_sha256':before,'seconds':time.monotonic()-started,
        'cloud_enabled_by_runner':False,'system_recycle_opt_in':False,'pytest_plugin_autoload':False,
        'scope':'Source tests and frontend build; provider doubles/artificial files, not real model, Windows recycle, native UI or clean-machine acceptance',
        'logs':'Local logs retained separately; CI uploads only summary and redacted JUnit'}
    (output/'summary.json').write_text(json.dumps(summary,indent=2),encoding='utf-8')
    print('Verification: '+summary['status'],flush=True)
    return 0 if summary['status']=='PASSED' else 1


if __name__=='__main__':raise SystemExit(main())
