"""Run the shipped assistant in relocated Python, with an explicit HTTP double."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
CHILD = r'''
import asyncio, hashlib, importlib.util, json, os, sys, time
from pathlib import Path
from uuid import uuid4
assert importlib.util.find_spec('mcp') is None
from app.workspace.service import WorkspaceService
import app.workspace.assistant_jobs as jobs
import httpx
exhaust = sys.argv[1] == 'exhaust-budget'
root = Path.cwd() / 'fixture'
root.mkdir()
(root / 'pyproject.toml').write_text('[project]\nname="synthetic"\n')
(root / '.pytest_cache').mkdir()
(root / '.pytest_cache/CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55d\n')
if exhaust:
    import app.workspace.jobs as scans
    scans.MAX_ENTRIES = 35  # Controlled small budget; production remains 100,000.
    for name in ('.pytest_cache', '.ruff_cache'):
        folder = root / name
        folder.mkdir(exist_ok=True)
        (folder / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55d\n')
        for i in range(20):
            (folder / ('value-' + str(i))).write_bytes(b'artificial cache')
def hashes():
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
before = hashes()
service = WorkspaceService(Path.cwd() / 'ledger.sqlite', lambda _: (_ for _ in ()).throw(AssertionError('No recycle')))
jobs.configuration = lambda: {'base':'https://api.deepseek.com','key':'artificial-key','model':'deepseek-flash'}
attempts = []
def call(name, args):
    return {'role':'assistant','content':None,'tool_calls':[{'id':'call-' + str(len(attempts)), 'type':'function',
            'function':{'name':name,'arguments':json.dumps(args)}}]}
async def handler(request):
    payload = json.loads(request.content)
    attempts.append(payload)
    if len(payload['messages']) == 2:
        message = call('start_scan', {})
    else:
        observed = json.loads(payload['messages'][-1]['content'])
        if observed['status'] == 'COMPLETED' and not exhaust:
            page = observed['result']
            message = {'role':'assistant','content':json.dumps({'scan_id':page['scan_id'],
                'workspace_coverage':page['coverage']['status'],
                'candidates':[{k:c[k] for k in ('candidate_id','size_exact','eligible')} for c in page['candidates']],
                'execution_authorization':False})}
        else:
            for _ in range(200):
                if service.scan_jobs.get(observed['job_id'])['status'] == 'COMPLETED':
                    break
                await asyncio.sleep(.01)
            message = call('get_scan_status', {'job_id':observed['job_id']})
    return httpx.Response(200,json={'usage':{'total_tokens':100},'choices':[{
        'finish_reason':'tool_calls' if message.get('tool_calls') else 'stop','message':message}]})
original = httpx.AsyncClient
httpx.AsyncClient = lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handler))
try:
    id = uuid4()
    job = service.assistant_jobs.start(str(root), 'Inspect fixture', id)
    assert service.assistant_jobs.start(str(root), 'Inspect fixture', id)['id'] == job['id']
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        job = service.assistant_jobs.get(job['id'])
        if job['status'] not in {'QUEUED','RUNNING','CANCELLING'}:
            break
        time.sleep(.02)
    assert job['status'] == ('INCOMPLETE' if exhaust else 'COMPLETED'), job
    assert len(attempts) == job['request_count'] == (6 if exhaust else 3)
    assert job['total_tokens'] == len(attempts) * 100  # Artificial usage only.
    continuation = None
    if exhaust:
        assert job['result'] is None and job['failure_code'] == 'FINAL_RESPONSE_REQUIRED'
        saved = job['saved_scan']
        assert saved['candidate_count'] == saved['partial_candidate_count'] == 2
        source = service.get(saved['scan_id'], 'scan')
        target = source['candidates'][0]['candidate_id']
        next_job = service.scan_jobs.start(str(root), source_scan_id=source['id'], candidate_id=target)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            next_job = service.scan_jobs.get(next_job['id'])
            if next_job['status'] == 'COMPLETED':
                break
            time.sleep(.01)
        assert next_job['status'] == 'COMPLETED'
        refined = service.scan_jobs.result(next_job['id'])
        assert refined['id'] != source['id'] and refined['coverage']['status'] == 'PARTIAL'
        assert sum(c['size_exact'] is True and c['eligible'] is True for c in refined['candidates']) == 1
        assert sum(c['size_exact'] is False for c in refined['candidates']) == 1
        assert service.get(source['id'], 'scan') == source
        assert refined['scanned_entries'] <= 35 and refined['coverage']['entries_enumerated'] <= 35
        assert len(attempts) == 6
        continuation = {'saved_partial_candidates':2,'refined_one_complete':True,'other_still_partial':True,
            'source_snapshot_unchanged':True,'entry_budget_per_round':35,'no_more_model_calls':True}
    else:
        assert job['result']['candidates'][0]['eligible'] is True
    assert job['execution_authorization'] is False and not service.recent_plans()
    assert hashes() == before
    print(json.dumps({'packaged_job_status':job['status'],'no_mcp_dependency':True,'same_request_id_reused':True,
        'double_http_calls':len(attempts),'real_provider_requests':0,'fixture_hashes_unchanged':True,
        'no_plan_or_recycle':True,'local_continuation':continuation}))
finally:
    service.close()
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--mode', choices=['complete', 'exhaust-budget'], default='complete')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Use a new report filename')
    package = ROOT / 'releases/SpaceDeletor-0.2.0-windows-x64.zip'
    build = json.loads((ROOT / 'reports/desktop_build.json').read_text(encoding='utf-8'))
    assert hashlib.sha256(package.read_bytes()).hexdigest() == build['sha256']
    with tempfile.TemporaryDirectory(prefix='packaged-assistant-', dir=ROOT / '.runtime') as temporary:
        destination = Path(temporary).resolve()
        assert destination.is_relative_to((ROOT / '.runtime').resolve())
        with zipfile.ZipFile(package) as archive:
            for item in archive.infolist():
                assert (destination / item.filename).resolve().is_relative_to(destination)
            archive.extractall(destination)
        process = subprocess.run([str(destination / 'desktop-runtime/python/python.exe'), '-B', '-c', CHILD, args.mode],
            cwd=destination, capture_output=True, text=True, check=True, timeout=25)
        observed = json.loads(process.stdout)
    report = {'status':'PASSED', 'mode':args.mode, 'package_sha256':build['sha256'], **observed,
        'scope':'Relocated shipped interpreter and assistant jobs/local tools; HTTP provider double; no source environment, SDK, native UI or real provider'}
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
