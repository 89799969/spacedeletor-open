// Actual SFC setup and Vue reactivity; controlled lifecycle/HTTP, no DOM/native window.
import assert from 'node:assert/strict';
import test from 'node:test';
import { nextTick } from 'vue';
import { panel, renderPanel } from './assistant-panel-harness.js';
const id = 'assistant_00000000000040008000000000000001';
const result = { scan_id: 'scan-a', coverage: { status: 'PARTIAL' }, candidates: [] };

test('optional exact targets are sent only with backend capability and coverage stays distinct from facts', async () => {
  const state = panel((path, method, body) => ({ id, root:'D:/new-project', status:'INCOMPLETE',
    facts_verified:true, required_targets:body.required_targets, failure_code:'REQUIRED_TARGETS_INCOMPLETE',
    task_coverage:{required_count:2,complete_count:1,targets:[{relative_path:'dist',status:'COMPLETE'},
      {relative_path:'frontend/dist',status:'NOT_REPORTED'}]} }));
  await state.mount();
  assert.doesNotMatch(await renderPanel(state),/id="assistant-targets"/);
  state.props.capabilities.assistant_target_coverage = true;
  assert.match(await renderPanel(state),/id="assistant-targets"/);
  state.requiredTargets.value='dist\n\nfrontend/dist'; state.task.value='Inspect directories';
  await state.start();
  assert.deepEqual(state.calls[0].body.required_targets,['dist','frontend/dist']);
  const html=await renderPanel(state);
  assert.match(html,/1 \/ 2/); assert.match(html,/所列事实已核对，但必查目录未全部完整返回/);
  assert.match(html,/未列入结果/); assert.equal(state.calls.length,1);
});
test('assistant result is loaded only by explicit action and does not create or execute a plan', async () => {
  const completed = { id, root: 'D:/new-project', task: 'Inspect cache', status: 'COMPLETED', result, updated_at: 2 };
  const state = panel((path, method, body, values) => {
    if (method === 'POST') {
      assert.ok(values.get('workspaceAssistantId'));
      return { ...completed, status: 'RUNNING', result: null, updated_at: 1 };
    }
    if (path.startsWith('/snapshots/')) return { id: 'scan-a', root: 'D:/new-project', candidates: [] };
    return completed;
  });
  await state.mount();
  state.task.value = 'Inspect cache';
  await state.start();
  await state.refresh();
  assert.equal(state.job.value.status, 'COMPLETED');
  assert.equal(state.events.some(([name]) => name === 'result'), false);
  assert.equal(state.events.some(([name, root]) => name === 'start-intent' && root === state.props.root), true);
  await state.load();
  assert.equal(state.events.filter(([name]) => name === 'result').length, 1);
  assert.deepEqual(state.events.find(([name]) => name === 'result')[2], []);
  assert.equal(state.calls.filter(c => c.method === 'POST').length, 1);
  assert.equal(state.calls.some(c => c.path.includes('/plans')), false);
});
test('restoring a foreign completed task keeps current root and never automatically loads its snapshot', async () => {
  const state = panel(() => ({ id, root: 'D:/old-project', status: 'COMPLETED', result }),
    { workspaceAssistantId: id, workspaceAssistantRoot: 'D:/old-project' });
  await state.mount();
  assert.equal(state.props.root, 'D:/new-project');
  assert.equal(state.events.some(([name]) => ['result', 'start-intent'].includes(name)), false);
  assert.equal(state.calls.length, 1);
  assert.equal(state.calls[0].method, 'GET');
});
test('mismatched snapshot root is rejected before emitting result', async () => {
  const state = panel(path => path.startsWith('/snapshots/')
    ? { id: 'scan-a', root: 'D:/foreign', candidates: [] }
    : { id, root: 'D:/old-project', status: 'COMPLETED', result },
    { workspaceAssistantId: id });
  await state.mount();
  await state.load();
  assert.equal(state.events.some(([name]) => name === 'result'), false);
});

test('budget failure restores a local snapshot only on explicit load with no model or scan resubmission', async () => {
  const saved_scan = { source: 'SAVED_LOCAL_SCAN', scan_id: 'scan-saved', coverage: { status: 'PARTIAL' },
    candidate_count: 70, partial_candidate_count: 2, execution_authorization: false };
  const snapshot = { id: saved_scan.scan_id, root: 'D:/old-project', candidates: [], coverage: saved_scan.coverage };
  const state = panel(path => path.startsWith('/snapshots/') ? snapshot
    : { id, root: snapshot.root, status: 'INCOMPLETE', failure_code: 'REQUEST_BUDGET_EXHAUSTED', result: null, saved_scan },
    { workspaceAssistantId: id, workspaceAssistantRoot: snapshot.root });
  await state.mount();
  assert.equal(state.props.root, 'D:/new-project');
  assert.equal(state.running.value, false);
  assert.equal(state.events.some(([name]) => name === 'result'), false);
  await state.refresh();
  assert.equal(state.calls.some(c => c.path.startsWith('/snapshots/')), false);
  await state.load();
  assert.deepEqual(state.events.filter(([name]) => name === 'result'), [['result', snapshot]]);
  assert.equal(state.calls.filter(c => c.path.startsWith('/snapshots/')).length, 1);
  assert.ok(state.calls.every(c => c.method === 'GET'));
});

test('unverified local fallback still rejects foreign snapshot binding', async () => {
  const state = panel(path => path.startsWith('/snapshots/')
    ? { id: 'scan-saved', root: 'D:/foreign', candidates: [] }
    : { id, root: 'D:/old-project', status: 'INTERRUPTED', result: null, saved_scan: { scan_id: 'scan-saved' } },
    { workspaceAssistantId: id });
  await state.mount();
  await state.load();
  assert.equal(state.events.some(([name]) => name === 'result'), false);
  assert.ok(state.calls.every(c => c.method === 'GET'));
});

test('empty browser state can open ledger history, then explicitly load a saved scan without a POST', async () => {
  const saved_scan = { scan_id: 'scan-saved', coverage: { status: 'PARTIAL' }, candidate_count: 1, partial_candidate_count: 1 };
  const detail = { id, root: 'D:/new-project', status: 'INCOMPLETE', saved_scan, result: null };
  const snapshot = { id: 'scan-saved', root: detail.root, candidates: [] };
  const state = panel(path => path.startsWith('/assistant-jobs?')
    ? { root: detail.root, jobs: [{ id, task_preview: 'Earlier check', status: 'INCOMPLETE', created_at: 1 }], next_cursor: null, execution_authorization: false }
    : path.startsWith('/snapshots/') ? snapshot : detail);
  await state.mount();
  assert.equal(state.calls.length, 0);
  await state.loadHistory();
  assert.equal(state.job.value, null);
  await state.openHistory(state.historyState.value.items[0]);
  assert.equal(state.job.value.id, id);
  assert.equal(state.events.some(([name]) => ['result', 'start-intent'].includes(name)), false);
  await state.load();
  assert.deepEqual(state.events.filter(([name]) => name === 'result'), [['result', snapshot]]);
  assert.ok(state.calls.every(call => call.method === 'GET'));
});

test('changing the selected root discards old history rows without loading a snapshot', async () => {
  const state = panel(() => ({ root: 'D:/new-project', jobs: [{ id, task_preview: 'Old', status: 'INCOMPLETE', created_at: 1 }], next_cursor: null, execution_authorization: false }));
  await state.mount(); await state.loadHistory();
  state.props.root = 'D:/other'; await nextTick();
  assert.deepEqual(state.historyState.value.items, []);
  assert.equal(state.events.some(([name]) => ['result', 'start-intent'].includes(name)), false);
});

test('late snapshot load cannot replace a workspace chosen while awaiting the response', async () => {
  let resolveSnapshot;
  const snapshot = new Promise(resolve => { resolveSnapshot = resolve; });
  const state = panel(path => path.startsWith('/snapshots/') ? snapshot
    : { id, root: 'D:/new-project', status: 'COMPLETED', result }, { workspaceAssistantId: id });
  await state.mount();
  const loading = state.load();
  state.props.root = 'D:/chosen-later';
  await nextTick();
  resolveSnapshot({ id: 'scan-a', root: 'D:/new-project', candidates: [] });
  await loading;
  assert.equal(state.events.some(([name]) => name === 'result'), false);
  assert.equal(state.props.root, 'D:/chosen-later');
  assert.ok(state.calls.every(c => c.method === 'GET'));
});

const retained = { candidate_id: 'candidate-retained', relative_path: 'node_modules', kind: 'node_modules',
  size_exact: true, eligible: false, size_bytes: 8, file_count: 1 };
const selectedResult = { ...result, candidates: [retained] };
const sourceSnapshot = () => ({ id: 'scan-a', root: 'D:/new-project', candidates: [
  { ...retained, evidence: ['无法证明依赖目录没有手工修改，保留', '<script>do_not_execute()</script>'] },
  { candidate_id: 'not-selected', kind: '__pycache__', eligible: true, evidence: ['Unselected evidence'] }] });
function completedWithEvidence(request) {
  return panel(path => path.startsWith('/snapshots/') ? request()
    : { id, root: 'D:/new-project', status: 'COMPLETED', result: selectedResult }, { workspaceAssistantId: id });
}

test('local evidence is explicit GET only, retains selected rows only, and toggles without reloading', async () => {
  const state = completedWithEvidence(sourceSnapshot);
  await state.mount();
  assert.equal(state.calls.length, 1);
  assert.equal(state.evidenceInfo.value, null);
  await state.viewEvidence();
  assert.equal(state.evidenceInfo.value.candidateCount, 2);
  assert.equal(state.evidenceInfo.value.rows.length, 1);
  assert.equal(state.evidenceFor(retained)[0], '无法证明依赖目录没有手工修改，保留');
  assert.equal(state.evidenceFor({ candidate_id: 'not-selected' }).length, 0);
  await state.viewEvidence();
  assert.equal(state.evidenceOpen.value, false);
  await state.viewEvidence();
  assert.equal(state.evidenceOpen.value, true);
  assert.equal(state.calls.length, 2);
  assert.ok(state.calls.every(c => c.method === 'GET'));
  assert.equal(state.events.some(([name]) => name === 'result'), false);
});

test('actual template distinguishes selected and snapshot counts and escapes evidence as text', async () => {
  const state = completedWithEvidence(sourceSnapshot);
  await state.mount(); await state.viewEvidence();
  const html = await renderPanel(state);
  assert.match(html, /助手列出 1 项/);
  assert.match(html, /原快照共有 2 个候选/);
  assert.match(html, /无法证明依赖目录没有手工修改，保留/);
  assert.match(html, /&lt;script&gt;do_not_execute\(\)&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script>|Unselected evidence/);
});

for (const mutation of ['missing', 'eligible', 'kind', 'size', 'duplicate']) {
  test(`snapshot ${mutation} mismatch cannot be shown as bound evidence or loaded`, async () => {
    const snapshot = sourceSnapshot();
    if (mutation === 'missing') snapshot.candidates.shift();
    if (mutation === 'eligible') snapshot.candidates[0].eligible = true;
    if (mutation === 'kind') snapshot.candidates[0].kind = 'dist';
    if (mutation === 'size') snapshot.candidates[0].size_bytes = 9;
    if (mutation === 'duplicate') snapshot.candidates.push({ ...snapshot.candidates[0] });
    const state = completedWithEvidence(() => snapshot);
    await state.mount(); await state.viewEvidence(); await state.load();
    assert.equal(state.evidenceInfo.value, null);
    assert.equal(state.events.some(([name]) => name === 'result'), false);
    assert.match(state.error.value, /事实不匹配/);
    assert.ok(state.calls.every(c => c.method === 'GET'));
  });
}

test('leaving and returning to the same workspace still invalidates a pending evidence request', async () => {
  let resolveSnapshot;
  const response = new Promise(resolve => { resolveSnapshot = resolve; });
  const state = completedWithEvidence(() => response);
  await state.mount();
  const loading = state.viewEvidence();
  state.props.root = 'D:/other'; state.props.root = 'D:/new-project';
  resolveSnapshot(sourceSnapshot());
  await loading;
  assert.equal(state.evidenceInfo.value, null);
  assert.equal(state.events.some(([name]) => name === 'result'), false);
});

test('changing the task while fetching evidence prevents data from the previous task appearing', async () => {
  let resolveSnapshot;
  const response = new Promise(resolve => { resolveSnapshot = resolve; });
  const state = completedWithEvidence(() => response);
  await state.mount();
  const loading = state.viewEvidence();
  state.job.value = { id: id.replace(/1$/, '2'), root: 'D:/new-project', result: selectedResult };
  resolveSnapshot(sourceSnapshot());
  await loading;
  assert.equal(state.evidenceInfo.value, null);
});

test('partial file and round limits suggest different next actions and failures have a plain explanation', () => {
  const state = panel(() => { throw new Error('No request expected'); });
  assert.match(state.candidateStatus({ size_exact: false, detail_limit: 'EVIDENCE_FILE_LIMIT' }), /重复深入无法绕过/);
  assert.match(state.candidateStatus({ size_exact: false, detail_limit: 'EVIDENCE_TOTAL_LIMIT' }), /只深入这个目录/);
  assert.match(state.candidateStatus({ size_exact: true, eligible: false }), /尚未符合清理规则/);
  assert.match(state.failureReasons.INVALID_FINAL_CANDIDATES, /数量或格式/);
  assert.match(state.failureReasons.FINAL_RESPONSE_REQUIRED, /仍请求了工具/);
  assert.equal(state.calls.length, 0);
});
