import assert from 'node:assert/strict';
import test from 'node:test';
import { nextTick } from 'vue';
import { memoryStorage, panel, session } from './panel-setup-harness.js';

const id = 'scanjob_00000000000040008000000000000001';
const saved = { id: 'scan-a', root: 'D:/old-demo', candidates: [] };

test('assistant selection focuses exact IDs and can reveal the full snapshot without requests or preselection', async () => {
  const state = panel({ request: () => { throw new Error('Filtering must stay local'); } });
  const snapshot = { ...saved, candidates: Array.from({ length: 70 }, (_, i) => ({
    candidate_id: 'id-' + i, path: `D:/old-demo/module-${i}/dist`, size_bytes: i, eligible: i % 2 === 0,
  })) };
  state.loadAssistantResult(snapshot, ['id-63', 'id-2']);
  assert.deepEqual(new Set(state.visible.value.map(row => row.candidate_id)), new Set(['id-63', 'id-2']));
  assert.deepEqual(state.selected.value, []);
  assert.equal(state.scan.value.candidates.length, 70);
  await nextTick();
  state.page.value = 2;
  state.assistantOnly.value = false;
  await nextTick();
  assert.equal(state.page.value, 1);
  assert.equal(state.visible.value.length, 70);
  state.loadAssistantResult(snapshot, []);
  assert.equal(state.visible.value.length, 0); // Empty selection is not all candidates.
  state.loadAssistantResult(snapshot); // Unverified saved-scan fallback has no model selection.
  assert.equal(state.assistantOnly.value, false);
  assert.equal(state.assistantCandidateIds.value, null);
  assert.equal(state.visible.value.length, 70);
  state.chooseWorkspace('D:/new-project');
  assert.equal(state.assistantCandidateIds.value, null);
  assert.equal(state.assistantOnly.value, false);
  assert.equal(state.calls.length, 0);
});
function api(path, options) {
  if (path.endsWith('/session')) return session;
  if (path === '/api/v1/workspace/plans') return { data: { plans: [] } };
  if (path.endsWith('/snapshots/scan-a')) return { data: saved };
  if (path.endsWith('/scans') && options.method === 'POST') return { status: 400, data: { detail: 'Artificial rejected scan' } };
  throw new Error('Unexpected request: ' + path);
}

test('failed scan retains the chosen workspace across reload instead of the old launch path', async () => {
  const storage = memoryStorage({ workspaceRoot: 'D:/old-demo', workspaceScanResultId: 'scan-a' });
  const first = panel({ href: 'http://127.0.0.1:1420/?workspace=D%3A%2Fold-demo&view=keep#anchor', storage, request: api });
  await first.mount();
  first.root.value = 'D:/new-project';
  await first.startScan();
  const restored = panel({ href: first.window.location.href, storage, request: api });
  await restored.mount();
  assert.equal(restored.root.value, 'D:/new-project');
  assert.equal(restored.scan.value, null);
  assert.equal(new URL(first.window.location.href).searchParams.get('workspace'), null);
  assert.equal(new URL(first.window.location.href).searchParams.get('view'), 'keep');
  assert.equal(new URL(first.window.location.href).hash, '#anchor');
  assert.equal(first.window.location.href.includes('new-project'), false); // Do not add the path to URL history.
});

test('completion of an older task cannot override an explicitly requested new workspace', async () => {
  const storage = memoryStorage({ workspaceRoot: 'D:/old-demo', workspaceScanJobId: id });
  const state = panel({ href: 'http://127.0.0.1:1420/?workspace=D%3A%2Fnew-project', storage,
    request: (path, options) => {
      if (path.endsWith('/result')) return { data: saved };
      if (path.endsWith('/scans/' + id)) return { data: { id, root: saved.root, status: 'COMPLETED' } };
      return api(path, options);
    } });
  await state.mount();
  assert.equal(state.root.value, 'D:/new-project');
  assert.equal(state.scan.value, null);
  assert.equal(state.calls.some(c => c.method === 'POST'), false);
});

test('a foreign inactive plan is not automatically reopened for a new workspace', async () => {
  const storage = memoryStorage({ workspaceRoot: 'D:/new-project', workspacePlanId: 'plan-a' });
  const state = panel({ storage, request: (path, options) => path.endsWith('/plans/plan-a')
    ? { data: { id: 'plan-a', root: 'D:/old-demo', status: 'DRAFT', items: [] } } : api(path, options) });
  await state.mount();
  assert.equal(state.root.value, 'D:/new-project');
  assert.equal(state.plan.value, null);
  assert.equal(storage.getItem('workspacePlanId'), 'plan-a'); // Keep history, do not cancel it.
  assert.equal(state.calls.some(c => c.method === 'POST'), false);
});

test('connection failure before submission still saves the newly selected workspace', async () => {
  const storage = memoryStorage();
  const state = panel({ storage, request: () => { throw new Error('Artificial offline service'); } });
  state.root.value = 'D:/new-project';
  await state.startScan();
  const restored = panel({ storage, request: api });
  await restored.mount();
  assert.equal(restored.root.value, 'D:/new-project');
  assert.equal(state.calls.some(c => c.method === 'POST'), false);
});

test('a cached legacy snapshot cannot override a persisted new choice without a URL override', async () => {
  const storage = memoryStorage({ workspaceRoot: 'D:/new-project', workspaceScanResultId: 'scan-a' });
  const state = panel({ storage, request: api });
  await state.mount();
  assert.equal(state.root.value, 'D:/new-project');
  assert.equal(state.scan.value, null);
});

test('foreign executing plan remains available for receipt recovery without changing the chosen root', async () => {
  const storage = memoryStorage({ workspaceRoot: 'D:/new-project', workspacePlanId: 'plan-a' });
  const state = panel({ storage, request: (path, options) => path.endsWith('/plans/plan-a')
    ? { data: { id: 'plan-a', root: 'D:/old-demo', status: 'EXECUTING', items: [] } } : api(path, options) });
  await state.mount();
  assert.equal(state.root.value, 'D:/new-project');
  assert.equal(state.plan.value.status, 'EXECUTING');
  assert.equal(state.calls.some(c => c.method === 'POST'), false);
});

test('Windows case and separator differences do not reject the selected workspace result', async () => {
  const storage = memoryStorage({ workspaceRoot: 'd:\\OLD-demo\\', workspaceScanJobId: id });
  const state = panel({ storage, request: (path, options) => {
    if (path.endsWith('/result')) return { data: saved };
    if (path.endsWith('/scans/' + id)) return { data: { id, root: saved.root, status: 'COMPLETED' } };
    return api(path, options);
  } });
  await state.mount();
  assert.equal(state.scan.value.id, saved.id);
  assert.equal(state.root.value, saved.root);
});

test('persisted submission binding adopts canonical root using GET only after reload', async () => {
  const storage = memoryStorage({ workspaceRoot: './relative-project', workspaceScanJobId: id, workspaceIntentJobId: id });
  const state = panel({ storage, request: (path, options) => {
    if (path.endsWith('/result')) return { data: saved };
    if (path.endsWith('/scans/' + id)) return { data: { id, root: saved.root, status: 'COMPLETED' } };
    return api(path, options);
  } });
  await state.mount();
  assert.equal(state.root.value, saved.root);
  assert.equal(state.scan.value.id, saved.id);
  assert.equal(storage.getItem('workspaceIntentJobId'), null);
  assert.equal(state.calls.some(c => c.method === 'POST'), false);
});

test('a result from a different root than its owning job never populates the selector', async () => {
  const storage = memoryStorage({ workspaceRoot: 'D:/new-project', workspaceScanJobId: id, workspaceIntentJobId: id });
  const state = panel({ storage, request: (path, options) => {
    if (path.endsWith('/result')) return { data: saved };
    if (path.endsWith('/scans/' + id)) return { data: { id, root: 'D:/new-project', status: 'COMPLETED' } };
    return api(path, options);
  } });
  await state.mount();
  assert.equal(state.root.value, 'D:/new-project');
  assert.equal(state.scan.value, null);
});

test('lost submission and status responses retain the actual intent binding for GET-only reload', async () => {
  const storage = memoryStorage();
  const first = panel({ storage, request: (path, options) => {
    if (path.endsWith('/session')) return session;
    throw new Error('Artificial lost response');
  } });
  first.root.value = './relative-project';
  await first.startScan();
  const submittedId = storage.getItem('workspaceScanJobId');
  assert.match(submittedId, /^scanjob_[a-f0-9]{32}$/);
  assert.equal(storage.getItem('workspaceIntentJobId'), submittedId);
  assert.equal(first.calls.filter(c => c.method === 'POST').length, 1);
  const restored = panel({ storage, request: (path, options) => {
    if (path.endsWith('/result')) return { data: saved };
    if (path.endsWith('/scans/' + submittedId)) return { data: { id: submittedId, root: saved.root, status: 'COMPLETED' } };
    return api(path, options);
  } });
  await restored.mount();
  assert.equal(restored.root.value, saved.root);
  assert.equal(restored.scan.value.id, saved.id);
  assert.equal(restored.calls.some(c => c.method === 'POST'), false);
});
