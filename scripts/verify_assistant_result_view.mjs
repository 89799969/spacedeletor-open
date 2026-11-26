// Actual application GETs and actual SFC setup/template; no browser or paid calls.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash } from 'node:crypto';
import { panel, renderPanel } from '../frontend/tests/assistant-panel-harness.js';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const args = Object.fromEntries(Array.from({ length: (process.argv.length - 2) / 2 }, (_, i) => process.argv.slice(2 + i * 2, 4 + i * 2)));
assert.equal(process.argv.length, 8, 'Require --job-id ID --private-dir DIRECTORY --output FILE');
assert.match(args['--job-id'] || '', /^assistant_[a-f0-9]{32}$/);
const output = path.resolve(args['--output']);
const privateDir = path.resolve(args['--private-dir']);
assert.equal(path.dirname(privateDir), fs.realpathSync(path.join(root, '.runtime')));
assert.ok(!fs.existsSync(output) && !fs.existsSync(privateDir), 'Use new evidence paths');
fs.mkdirSync(privateDir);
const sha = data => createHash('sha256').update(data).digest('hex');
const calls = [];
let headers = {};
async function get(route) {
  assert.ok(route.startsWith('/api/v1/'));
  const response = await fetch('http://127.0.0.1:1420' + route, { method: 'GET', headers, redirect: 'error' });
  calls.push({ method: 'GET', status: response.status });
  assert.equal(response.status, 200);
  return response.json();
}
const session = await get('/api/v1/workspace/session');
headers = { 'X-Workspace-Session': session.session_token };
const endpoint = '/api/v1/workspace/assistant-jobs/' + args['--job-id'];
const before = await get(endpoint);
assert.equal(before.status, 'COMPLETED');
assert.match(before.result.scan_id, /^[a-f0-9]{32}$/);
fs.writeFileSync(path.join(privateDir, 'job-before.json'), JSON.stringify(before, null, 2));
const state = panel(async (route, method) => {
  assert.equal(method, 'GET');
  const value = await get('/api/v1/workspace' + route);
  if (route.startsWith('/snapshots/')) fs.writeFileSync(path.join(privateDir, 'snapshot.json'), JSON.stringify(value, null, 2));
  return value;
}, { workspaceAssistantId: before.id, workspaceAssistantRoot: before.root }, { root: before.root });
await state.mount();
assert.equal(state.evidenceInfo.value, null);
assert.equal(state.calls.filter(c => c.path.startsWith('/snapshots/')).length, 0);
await state.viewEvidence();
const info = state.evidenceInfo.value;
assert.ok(info && state.evidenceOpen.value);
assert.equal(info.rows.length, before.result.candidates.length);
assert.ok(info.rows.every(row => before.result.candidates.some(selected => selected.candidate_id === row.candidate_id)));
assert.ok(info.rows.every(row => row.evidence.length > 0));
const html = await renderPanel(state);
assert.ok(html.includes('助手列出 ' + info.rows.length + ' 项'));
assert.ok(html.includes('原快照共有 ' + info.candidateCount + ' 个候选'));
fs.writeFileSync(path.join(privateDir, 'result.html'), html);
await state.load();
const emitted = state.events.filter(([name]) => name === 'result');
assert.equal(emitted.length, 1);
assert.equal(emitted[0][1].id, before.result.scan_id);
assert.equal(emitted[0][1].root, before.root);
const after = await get(endpoint);
assert.deepEqual(after, before);
assert.ok(calls.every(c => c.method === 'GET' && c.status === 200));
const sources = ['frontend/src/components/AssistantPanel.vue', 'frontend/src/assistant-task.js',
  'frontend/src/workspace-selection.js', 'frontend/tests/assistant-panel-harness.js',
  'frontend/package-lock.json', 'scripts/verify_assistant_result_view.mjs'];
const report = { status: 'PASSED', checks: { evidence_requires_explicit_action: true,
  'selected_rows_bind_to_original_snapshot': true, 'selected_and_full_snapshot_counts_rendered': true,
  'actual_selected_rows_have_saved_evidence': true, 'explicit_load_emits_original_snapshot_only': true,
  'original_job_and_usage_unchanged': true, 'only_http_gets': true },
  selected_candidates: info.rows.length, snapshot_candidates: info.candidateCount,
  http_calls: calls, existing_provider_requests_before: before.request_count,
  existing_provider_requests_after: after.request_count, new_provider_requests_by_verifier: 0,
  html_sha256: sha(Buffer.from(html)), html_public: false,
  source_sha256: Object.fromEntries(sources.map(name => [name, sha(fs.readFileSync(path.join(root, name)))])),
  scope: 'Existing real app task and saved snapshot via GET; actual SFC setup/template rendered server-side with controlled lifecycle. No browser DOM, desktop, new scan, plan, execution, or provider call.' };
fs.writeFileSync(output, JSON.stringify(report, null, 2), { flag: 'wx' });
console.log(JSON.stringify({ status: report.status, selected: info.rows.length, snapshot: info.candidateCount,
  http_gets: calls.length, new_provider_requests: 0 }));
