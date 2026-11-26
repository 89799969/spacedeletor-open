"""Verify the staged interpreter without the source tree or virtual environment."""
import json
import hashlib
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time
import urllib.request
import urllib.error
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "frontend/src-tauri/desktop-runtime"


def main(runtime=RUNTIME):
    runtime = Path(runtime)
    manifest = json.loads((runtime / "manifest.json").read_text(encoding="utf-8"))
    assert not any(Path(item["path"]).name == ".env" or item["path"].endswith(".sqlite") for item in manifest["files"])
    with tempfile.TemporaryDirectory(prefix="desktop-smoke-", dir=ROOT / ".runtime") as temporary:
        data = Path(temporary) / "应用数据"
        workspace = Path(temporary) / "workspace"
        workspace.mkdir()
        (workspace / "pyproject.toml").write_text('[project]\nname="smoke"\nversion="0.1.0"\n')
        (workspace / "source.py").write_text("pass\n")
        cache = workspace / "__pycache__"
        cache.mkdir()
        (cache / "source.cpython-312.pyc").write_bytes(b"smoke")
        java = workspace / 'java-project'
        (java / 'target').mkdir(parents=True)
        (java / 'pom.xml').write_text('<project><artifactId>smoke-java</artifactId></project>')
        (java / 'target' / 'keep.txt').write_text('synthetic manual output; retain')
        retained = [workspace / 'source.py', cache / 'source.cpython-312.pyc', java / 'pom.xml', java / 'target' / 'keep.txt']
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in retained}
        log = Path(temporary) / "backend.log"
        with log.open("w", encoding="utf-8") as stderr:
            env = {**os.environ, 'SPACEDELETOR_ENABLE_CLOUD': '0'}
            process = subprocess.Popen([str(runtime / "python/python.exe"), "-B", str(runtime / "desktop_entry.py"),
                                        "--data-dir", str(data)], cwd=temporary, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=stderr, text=True, env=env)
            try:
                output = queue.Queue()
                threading.Thread(target=lambda: output.put(process.stdout.readline()), daemon=True).start()
                ready = json.loads(output.get(timeout=15))
                base = ready["base_url"]
                def call(path, body=None, token=""):
                    request = urllib.request.Request(base + path,
                        data=None if body is None else json.dumps(body).encode(),
                        headers={"Content-Type": "application/json", "X-Workspace-Session": token})
                    with urllib.request.urlopen(request, timeout=10) as response:
                        return json.load(response)
                session = call('/session')
                token = session['session_token']
                assert session['capabilities']['cloud_advice'] is False
                assert session['capabilities']['review_sessions'] is True
                job = call("/scans", {"root_path": str(workspace)}, token)
                deadline = time.monotonic() + 10
                while job["status"] in {"QUEUED", "RUNNING"} and time.monotonic() < deadline:
                    time.sleep(.05)
                    job = call("/scans/" + job["id"], token=token)
                assert job["status"] == "COMPLETED", job
                result = call("/scans/" + job["id"] + "/result", token=token)
                assert any(candidate["eligible"] for candidate in result["candidates"])
                target = next(c for c in result['candidates'] if Path(c['path']) == java / 'target')
                assert target['eligible'] is False
                assert any(e.startswith('Maven 构建目录') for e in target['evidence'])
                assert not any('Cargo' in e for e in target['evidence'])
                try:
                    call('/advice', {'scan_id': result['id'], 'candidate_ids': [target['candidate_id']]}, token)
                except urllib.error.HTTPError as exc:
                    assert exc.code == 409
                    advice_status = exc.code
                else:
                    raise AssertionError('Cloud-disabled runtime accepted advice request')
                # Exercise the shipped module in its own interpreter, not the
                # checkout module imported by this smoke script.
                projection_code = (
                    "import json; from app.workspace.triage import cloud_evidence; "
                    "c={'kind':'target','size_bytes':1,'file_count':1,'project':'D:/private/project',"
                    "'context':{'D:/private/project/pom.xml':'local-hash'},"
                    "'evidence':['Maven 构建目录；尚未核验自定义输出与手工文件，需人工核验',"
                    "'受管理构建记录不能放行：D:/private/secret','private user note'],"
                    "'file_contents':'private code','label_reason':'private reason'}; "
                    "print(json.dumps(cloud_evidence(c)))"
                )
                projection = subprocess.run([str(runtime / 'python/python.exe'), '-B', '-c', projection_code],
                                            cwd=temporary, env=env, capture_output=True, text=True, check=True, timeout=10)
                projected = json.loads(projection.stdout)
                assert 'private' not in json.dumps(projected)
                assert projected['manifest_names'] == ['pom.xml']
                assert projected['omitted_local_evidence_count'] == 1
                grounding_code = '''import json
from app.workspace.grounding import grounded_output
from app.workspace.review_coverage import explanation_coverage
facts = [{'id':'L1','tool':'dependency_locks','value':{'lock_names':['Cargo.lock'],'reinstall_verified':False}}]
valid = {'decision':'REVIEW','questions':[],'claims':[{'fact_id':'L1','field':'reinstall_verified','value':False}]}
assert grounded_output(valid, facts, [])['schema_version'] == 2
blocked = 0
for wrong in (True, 0):
    invalid = {'decision':'REVIEW','questions':[],'claims':[{'fact_id':'L1','field':'reinstall_verified','value':wrong}]}
    try:
        grounded_output(invalid, facts, [])
    except ValueError:
        blocked += 1
assert blocked == 2
facts.append({'id':'P1','tool':'project_manifest','value':{'status':'OBSERVED','build_verified':False}})
assert explanation_coverage(grounded_output(valid, facts, []), facts, 'target')['status'] == 'PARTIAL'
valid['claims'].append({'fact_id':'P1','field':'build_verified','value':False})
assert explanation_coverage(grounded_output(valid, facts, []), facts, 'target')['status'] == 'COMPLETE'
print(json.dumps({'schema_version':2,'contradiction_and_numeric_bool_blocked':True,'coverage_contract':True}))
'''
                grounded = subprocess.run([str(runtime / 'python/python.exe'), '-B', '-c', grounding_code],
                                         cwd=temporary, env=env, capture_output=True, text=True, check=True, timeout=10)
                assert json.loads(grounded.stdout)['contradiction_and_numeric_bool_blocked'] is True
                assert json.loads(grounded.stdout)['coverage_contract'] is True
                review_state = call('/reviews', {'scan_id': result['id'], 'candidate_id': target['candidate_id'],
                                                 'request_id': str(uuid4())}, token)
                while review_state['status'] == 'READY':
                    review_state = call('/reviews/' + review_state['id'] + '/advance',
                                        {'command_id': str(uuid4()), 'expected_revision': review_state['revision']}, token)
                assert review_state['status'] == 'WAITING_CONTEXT' and len(review_state['tool_trace']) == 2
                manifest_fact = next(f for f in review_state['facts'] if f['id'] == 'P1')['value']
                assert manifest_fact['inspected_manifest'] == 'pom.xml' and manifest_fact['local_dependencies'] is None
                process.stdin.close()
                exit_code = process.wait(timeout=15)
                assert exit_code == 0
                # Restart the delivered interpreter on the SAME isolated ledger.
                process = subprocess.Popen([str(runtime / 'python/python.exe'), '-B', str(runtime / 'desktop_entry.py'),
                                            '--data-dir', str(data)], cwd=temporary, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=stderr, text=True, env=env)
                output = queue.Queue()
                threading.Thread(target=lambda: output.put(process.stdout.readline()), daemon=True).start()
                base = json.loads(output.get(timeout=15))['base_url']
                token = call('/session')['session_token']
                restored = call('/reviews/' + review_state['id'], token=token)
                assert restored == review_state
                assert call('/snapshots/' + result['id'], token=token)['id'] == result['id']
                saved = call('/reviews/' + review_state['id'] + '/context',
                             {'command_id': str(uuid4()), 'expected_revision': restored['revision'],
                              'usage': 'inactive', 'manual_changes': 'no'}, token)
                assert saved['status'] == 'COMPLETED' and saved['report']['decision'] == 'REVIEW'
                assert saved['report']['eligible'] is False and saved['execution_authorization'] is False
                try:
                    call('/plans', {'scan_id': result['id'], 'candidate_ids': [target['candidate_id']]}, token)
                except urllib.error.HTTPError as exc:
                    assert exc.code == 400
                else:
                    raise AssertionError('Recorded user context granted execution eligibility')
                process.stdin.close()
                assert process.wait(timeout=15) == 0
                assert (cache / "source.cpython-312.pyc").exists()
                assert before == {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in retained}
                report = {"isolated_runtime": True, "foreign_working_directory": True,
                          "dynamic_loopback_ready": True, "scan_status": job["status"],
                          "candidates": len(result["candidates"]), "graceful_exit_code": exit_code,
                          "no_cleanup_executed": True, "runtime_files": len(manifest["files"]),
                          "runtime_bytes": sum(item["bytes"] for item in manifest["files"]),
                          'maven_target_evidence': 'PASSED', 'maven_target_retained': True,
                          'packaged_cloud_projection': 'PASSED', 'cloud_disabled_http_status': advice_status,
                          'retained_fixture_hashes_unchanged': True, 'real_model_calls': 0}
                report.update(review_checkpoint_restart='PASSED', review_context_resume='PASSED',
                              review_cannot_grant_plan_eligibility=True, packaged_grounding_contract='PASSED',
                              packaged_explanation_coverage='PASSED',
                              uninspected_dependencies_are_unknown=True)
                (ROOT / "reports/desktop_runtime_smoke.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                print(json.dumps(report, indent=2))
            finally:
                if process.poll() is None:
                    if not process.stdin.closed:
                        process.stdin.close()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


if __name__ == "__main__":
    main()
