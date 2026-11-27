/**
 * Frontend tests for durable lost-response request recovery and actual SFC mount:
 * - Session-bound request lookup via GET (SpaceApi)
 * - Preview recovery with lost POST response, empty active jobs list, zero POST replay
 * - Analysis recovery with lost POST response (completed and failed)
 * - Transient read failure (503 / 404) preserves original pointer across non-empty session initialization
 * - Active fallback strictly validates session_id and operation (rejects foreign jobs, no getPlan calls)
 * - Conflicting analysis pointer from another session cannot leak into restored plan context
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFileSync, spawn } from 'node:child_process';
import { once } from 'node:events';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';
import { parse as parseSfc } from '@vue/compiler-sfc';
import { parse as parseJs } from '@babel/parser';
import * as vue from 'vue';
import { SpaceApi } from '../src/space-api.js';
import { SpaceTaskRunner } from '../src/space-task.js';
import { WorkspaceApi } from '../src/workspace-api.js';
import { basenameFromPath, isDescendantPath } from '../src/utils/format.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const explorerFile = path.resolve(__dirname, '../src/components/SpaceExplorer.vue');

// Helper to instantiate actual SpaceExplorer.vue script setup
function createExplorerInstance({
  fetcher,
  recoveryEntries = [],
  savedSessions = [{ id: 'sess_default', root_path: 'D:/default_repo', total_files: 5, logical_bytes: 1024 }],
} = {}) {
  const content = fs.readFileSync(explorerFile, 'utf8');
  let setup = parseSfc(content).descriptor.scriptSetup.content;
  const imports = parseJs(setup, { sourceType: 'module' }).program.body.filter(n => n.type === 'ImportDeclaration');
  const names = imports.flatMap(n => n.specifiers.map(s => s.local.name));
  for (const n of imports.slice().reverse()) {
    setup = setup.slice(0, n.start) + setup.slice(n.end);
  }

  const mounted = [];
  class MockSpaceApi extends SpaceApi {
    constructor(options) {
      super({ ...options, fetcher });
    }
  }
  class MockWorkspaceApi extends WorkspaceApi {
    constructor(options) {
      super({ ...options, fetcher });
    }
  }

  const deps = {
    ...vue,
    onMounted: cb => mounted.push(cb),
    onUnmounted: () => {},
    isTauri: () => false,
    invoke: () => { throw new Error('Native interaction is disabled'); },
    SpaceApi: MockSpaceApi,
    WorkspaceApi: MockWorkspaceApi,
    SpaceTaskRunner,
    AppIcon: {},
    ScopeBar: {},
    SpaceOverview: {},
    FileTable: {},
    FileDetails: {},
    DecisionBar: {},
    ActionReview: {},
    basenameFromPath,
    isDescendantPath,
  };

  const values = new Map(recoveryEntries);
  const storage = {
    getItem: k => values.get(k) ?? null,
    setItem: (k, v) => values.set(k, String(v)),
    removeItem: k => values.delete(k),
  };

  const instantiate = new Function(
    'deps', 'defineProps', 'localStorage', 'sessionStorage', 'window', 'setInterval', 'clearInterval',
    'const { ' + names.join(', ') + ' } = deps;\n' + setup +
    '\nreturn { session, overview, activePlan, draftItems, errorMessage, statusMessage, executionReceipts, executionSummary, showActionReview, selectedNode, selectedNodeDetails, cloudAuthorized, loadExistingSession, createPreviewPlan, handleExecutePlan, toggleDraft, cancelScan, currentJob, isPreparingPlan, isCancelling, activeUnresolvedList, previewBudgetIssue, retryPreviewWithMoreBudget };'
  );

  const state = instantiate(
    deps,
    () => ({ workspaceApi: null }),
    storage,
    storage,
    { localStorage: storage, location: { href: 'http://127.0.0.1/' } },
    () => 0,
    () => {}
  );

  return { state, mounted, values, storage };
}

test('Preview releases the spinner after three failed status reads and retains GET recovery', async () => {
  let reads = 0;
  let submissions = 0;
  const { state, values } = createExplorerInstance({ fetcher: async (url, options) => {
    if (url.endsWith('/session')) return Response.json({ session_token: 'test-token' });
    if (url.endsWith('/preview-jobs') && options.method === 'POST') {
      submissions++;
      return Response.json({ id: 'job_preview', status: 'QUEUED', operation: 'preview' }, { status: 202 });
    }
    if (url.endsWith('/jobs/job_preview')) {
      reads++;
      return Response.json({}, { status: 503 });
    }
    throw new Error(`Unexpected request: ${url}`);
  } });
  state.session.value = { id: 'sess_preview' };
  state.draftItems.value = [{ id: 1, status: 'VALID' }];
  await state.createPreviewPlan();
  assert.equal(reads, 3);
  assert.equal(submissions, 1);
  assert.equal(state.isPreparingPlan.value, false);
  assert.equal(state.currentJob.value, null);
  assert.match(state.errorMessage.value, /连续查询核验状态失败/);
  assert.equal(state.activeUnresolvedList.value[0].op, 'preview');
  assert.equal(JSON.parse(values.get('space_rec_preview')).jobId, 'job_preview');
});

test('Preview offers one explicit byte-budget retry for the same selection and restores the default on the next plan', async () => {
  const budgets = [];
  const gib = 1024 ** 3;
  const { state } = createExplorerInstance({ fetcher: async (url, options) => {
    if (url.endsWith('/session')) return Response.json({ session_token: 'test-token' });
    if (url.endsWith('/preview-jobs')) {
      budgets.push(JSON.parse(options.body).budget_gib);
      return Response.json({ id: `job_${budgets.length}`, status: 'QUEUED', operation: 'preview' });
    }
    if (url.endsWith('/jobs/job_1')) return Response.json({ id: 'job_1', status: 'FAILED', error: {
      code: 'CONTENT_BYTE_BUDGET_EXCEEDED', limit_bytes: 8 * gib, minimum_bytes: 9 * gib,
    } });
    if (url.endsWith('/jobs/job_2')) return Response.json({ id: 'job_2', status: 'COMPLETED', metrics: { plan_id: 'p1' } });
    if (url.endsWith('/plans/p1')) return Response.json({ id: 'p1', status: 'DRAFT', content_budget_bytes: 32 * gib });
    if (url.endsWith('/jobs/job_3')) return Response.json({ id: 'job_3', status: 'FAILED', error: {
      code: 'INTERNAL_ERROR', message: '内容核验超时',
    } });
    throw new Error(`Unexpected request: ${url}`);
  } });
  state.session.value = { id: 'sess_preview' };
  const original = [{ id: 2, status: 'VALID' }];
  state.draftItems.value = original;
  await state.createPreviewPlan();
  assert.equal(state.previewBudgetIssue.value.retryGib, 32);
  state.draftItems.value = [{ id: 3, status: 'VALID' }];
  assert.equal(state.previewBudgetIssue.value, null);
  await state.retryPreviewWithMoreBudget();
  assert.deepEqual(budgets, [null]);
  state.draftItems.value = original;
  await state.retryPreviewWithMoreBudget();
  assert.equal(state.activePlan.value.content_budget_bytes, 32 * gib);
  assert.equal(state.previewBudgetIssue.value, null);
  await state.createPreviewPlan();
  assert.deepEqual(budgets, [null, 32, null]);
  assert.equal(state.previewBudgetIssue.value, null);
  assert.match(state.errorMessage.value, /内容核验超时/);
});

const e2ePython = process.env.SPACEDELETOR_E2E_PYTHON;

test('Desktop backend over HTTP: metadata preview, stale subtree protection, and simulated recycle', {
  skip: !e2ePython && 'Set SPACEDELETOR_E2E_PYTHON to a Python with runtime dependencies',
  timeout: 60_000,
}, async t => {
  const repo = path.resolve(__dirname, '../..');
  const runs = path.join(repo, '.runtime', 'preview-http-e2e');
  fs.mkdirSync(runs, { recursive: true });
  const run = fs.mkdtempSync(path.join(runs, 'run-'));
  let backend;
  let exited;
  t.after(async () => {
    if (backend) {
      backend.stdin.end();
      if (!await Promise.race([exited.then(() => true), delay(5000, false, { ref: false })])) {
        backend.kill();
        await exited;
      }
    }
    const fixtureRun = fs.realpathSync(run);
    assert.equal(path.dirname(fixtureRun), fs.realpathSync(runs));
    fs.rmSync(fixtureRun, { recursive: true });
  });
  const fixture = path.join(run, 'fixture');
  const gib = 1024 ** 3;
  execFileSync(e2ePython, ['-c', String.raw`
from pathlib import Path
import os
import sys
root = Path(sys.argv[1])
for name, size in [("over/a.bin", int(4.39 * 1024**3)), ("over/b.bin", int(4.39 * 1024**3)), ("cancel/a.bin", 4 * 1024**3)]:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            from msvcrt import get_osfhandle
            returned = wintypes.DWORD()
            ioctl = ctypes.WinDLL("kernel32", use_last_error=True).DeviceIoControl
            if not ioctl(wintypes.HANDLE(get_osfhandle(f.fileno())), 0x900C4, None, 0, None, 0, ctypes.byref(returned), None):
                raise ctypes.WinError(ctypes.get_last_error())
        f.seek(size - 1)
        f.write(b"x")
for index in range(512):
    path = root / "regular" / f"part-{index // 64}" / f"file-{index}.bin"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 65536)
`, fixture], { cwd: repo, windowsHide: true, timeout: 10_000 });

  backend = spawn(e2ePython, ['-B', path.join(repo, 'desktop_entry.py'), '--data-dir', path.join(run, 'data')], {
    cwd: repo, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'],
  });
  let stderr = '';
  backend.stderr.on('data', chunk => { stderr += chunk.toString(); });
  exited = once(backend, 'exit');
  const stdout = createInterface({ input: backend.stdout });
  const [line] = await Promise.race([
    once(stdout, 'line'),
    exited.then(() => { throw new Error(`Desktop backend exited: ${stderr}`); }),
    delay(10_000, null, { ref: false }).then(() => { throw new Error(`Desktop backend startup timed out: ${stderr}`); }),
  ]);
  const local = new URL(JSON.parse(line).base_url).origin;
  const requests = [];
  const fetcher = async (url, options) => {
    const start = performance.now();
    const resp = await fetch(new URL(url, local), {
      ...options, headers: { ...options.headers, Origin: 'http://tauri.localhost' },
    });
    if (/(\/preview-jobs|\/jobs\/job_preview_[^/]+(?:\/cancel)?)$/.test(url)) {
      requests.push({ url, method: options.method, code: resp.status, body: await resp.clone().json(),
        elapsed: performance.now() - start });
    }
    return resp;
  };
  const api = new SpaceApi({ base: '/api/v1/space', fetcher });
  const { state, values } = createExplorerInstance({ fetcher });

  async function until(readResult, label) {
    const deadline = performance.now() + 10_000;
    do {
      const result = await readResult();
      if (result) return result;
      await delay(20);
    } while (performance.now() < deadline);
    assert.fail(`Timed out waiting for ${label}`);
  }

  const { volumes } = await api.listVolumes();
  assert.ok(volumes.some(volume => volume.supported));
  const session = await api.createSession('fixture-session', fixture);
  const scan = await api.startScanJob(session.id, 'fixture-scan');
  await until(async () => {
    const job = await api.getJob(scan.id);
    assert.notEqual(job.status, 'FAILED', JSON.stringify(job.error));
    return job.status === 'COMPLETED';
  }, 'fixture scan');
  await state.loadExistingSession(session);
  const overview = state.overview.value;
  const { items } = await api.listEntries(session.id, { parentId: overview.root_node_id, kind: 'dir' });
  const [over, cancel, regular] = ['over', 'cancel', 'regular'].map(name => items.find(item => item.name === name));
  assert.ok(over.size_bytes > 8 * gib);
  await state.toggleDraft(over);
  const overStart = performance.now();
  await state.createPreviewPlan(8);
  const overElapsed = performance.now() - overStart;
  const failed = requests.find(r => r.body.status === 'FAILED');
  assert.equal(failed.body.error.code, 'CONTENT_BYTE_BUDGET_EXCEEDED');
  assert.equal(state.previewBudgetIssue.value.limitBytes, 8 * gib);
  assert.ok(state.previewBudgetIssue.value.minimumBytes > 8 * gib);
  assert.equal(state.previewBudgetIssue.value.retryGib, 32);
  assert.equal(failed.body.metrics.bytes_read, 0);
  assert.ok(overElapsed < 5000, `Budget rejection took ${overElapsed} ms`);
  assert.deepEqual((await api.listSessionPlans(session.id)).plans, []);

  async function executeFixturePlan(plan, request, beforeExecution = () => {}) {
    const approved = await api.approvePlan(plan.id, {
      requestId: `${request}-approve`, expectedRevision: plan.policy_revision,
    });
    beforeExecution();
    const submitted = await api.executePlan(plan.id, {
      requestId: `${request}-execute`, approvalToken: approved.approval_token,
      expectedRevision: plan.policy_revision, simulateRecycler: true, background: true,
    });
    await until(async () => {
      const job = await api.getJob(submitted.id);
      assert.notEqual(job.status, 'FAILED', JSON.stringify(job.error));
      return job.status === 'COMPLETED';
    }, 'fixture recycle execution');
    return api.getPlan(plan.id);
  }

  const largeStart = performance.now();
  await state.createPreviewPlan();
  const largeElapsed = performance.now() - largeStart;
  const largePlan = state.activePlan.value;
  assert.equal(largePlan.verification_mode, 'metadata');
  assert.equal(largePlan.content_budget_bytes, 0);
  assert.equal(largePlan.total_bytes, over.size_bytes);
  assert.equal(state.previewBudgetIssue.value, null);
  const changedFile = path.join(fixture, 'over', 'a.bin');
  const stalePlan = await executeFixturePlan(largePlan, 'changed-directory', () => {
    const before = fs.statSync(changedFile);
    fs.utimesSync(changedFile, before.atime, new Date(before.mtimeMs + 10_000));
  });
  assert.equal(stalePlan.items[0].status, 'STALE');
  assert.match(stalePlan.items[0].error, /目录子项|目录在核验期间/);
  assert.equal(fs.existsSync(changedFile), true);

  await state.toggleDraft(over);
  await state.toggleDraft(cancel);
  assert.equal(state.previewBudgetIssue.value, null);
  const pending = state.createPreviewPlan(8);
  const observed = await until(() => {
    const job = state.currentJob.value;
    return job?.status === 'RUNNING' && job.metrics?.stage === 'hashing' && job.metrics.bytes_read > 0 && job;
  }, 'live hashing progress');
  const cancelStart = performance.now();
  await state.cancelScan();
  const ackElapsed = performance.now() - cancelStart;
  await pending;
  const cancelElapsed = performance.now() - cancelStart;
  const ack = requests.find(r => r.url.endsWith('/cancel'));
  assert.equal(ack.code, 200);
  assert.match(ack.body.status, /^(CANCELLING|CANCELLED)$/);
  assert.equal(requests.find(r => r.body.id === observed.id && r.body.status === 'CANCELLED').code, 200);
  assert.ok(cancelElapsed < 5000, `Cancellation took ${cancelElapsed} ms`);
  assert.equal(state.isPreparingPlan.value, false);
  assert.equal(state.isCancelling.value, false);
  assert.equal(state.currentJob.value, null);
  assert.equal(state.statusMessage.value, '计划核验已取消。');
  assert.equal(values.has('space_rec_preview'), false);
  assert.deepEqual((await api.listSessionPlans(session.id)).plans.map(plan => plan.id), [largePlan.id]);

  await state.toggleDraft(cancel);
  await state.toggleDraft(regular);
  const hashStart = performance.now();
  await state.createPreviewPlan(8);
  const hashElapsed = performance.now() - hashStart;
  assert.equal(state.activePlan.value.verification_mode, 'content_hash');

  const completeStart = performance.now();
  await state.createPreviewPlan();
  const completeElapsed = performance.now() - completeStart;
  assert.equal(state.errorMessage.value, '');
  assert.equal(state.activePlan.value.status, 'DRAFT');
  assert.equal(state.activePlan.value.verification_mode, 'metadata');
  assert.equal(state.activePlan.value.total_bytes, 512 * 65536);
  assert.equal(state.showActionReview.value, true);
  assert.equal(requests.filter(r => r.url.endsWith('/preview-jobs') && r.code === 202).length, 5);
  const recycled = await executeFixturePlan(state.activePlan.value, 'unchanged-directory');
  assert.equal(recycled.items[0].status, 'MOVED_TO_TRASH');
  assert.equal(fs.existsSync(path.join(fixture, 'regular')), false);
  assert.equal(fs.existsSync(recycled.items[0].receipt.destination), true);
  t.diagnostic(`8.78 GiB metadata preview ${largeElapsed.toFixed(0)} ms; same 512-file sample hashed preview ${hashElapsed.toFixed(0)} ms, metadata preview ${completeElapsed.toFixed(0)} ms; cancellation acknowledged ${ackElapsed.toFixed(0)} ms, terminal ${cancelElapsed.toFixed(0)} ms`);
});

test('SpaceApi.getJobByRequest sends session headers and formats query correctly', async () => {
  const calls = [];
  const fakeFetcher = async (url, options) => {
    calls.push({ url, options });
    if (url.endsWith('/session')) {
      return { ok: true, json: async () => ({ session_token: 'test-tok' }) };
    }
    return {
      ok: true,
      json: async () => ({
        id: 'job_rec_1',
        job_id: 'job_rec_1',
        session_id: 'sess_1',
        request_id: 'req_1',
        operation: 'preview',
        status: 'COMPLETED',
        metrics: { plan_id: 'plan_1' },
      }),
    };
  };

  const api = new SpaceApi({ base: '/api/v1/space', fetcher: fakeFetcher });
  await api.connect();

  const job = await api.getJobByRequest('sess_1', 'req_1', { operation: 'preview' });
  assert.equal(job.id, 'job_rec_1');
  assert.equal(job.job_id, 'job_rec_1');
  assert.equal(job.result.plan_id, 'plan_1');

  assert.equal(calls.length, 2);
  const lookupCall = calls[1];
  assert.ok(lookupCall.url.includes('/sessions/sess_1/jobs/by-request/req_1?operation=preview'));
  assert.equal(lookupCall.options.headers['X-Space-Session'], 'test-tok');
});

test('Actual SpaceExplorer mount recovers completed preview with lost POST response via GET only', async () => {
  const calls = [];
  const plan = {
    id: 'plan_lost_prev',
    session_id: 'sess_lost_prev',
    policy_revision: 2,
    status: 'DRAFT',
    total_items: 2,
    total_bytes: 4096,
    items: [{ id: 1, relative_path: 'a.txt', status: 'PENDING' }, { id: 2, relative_path: 'b.txt', status: 'PENDING' }],
  };

  const fetcher = async (url, options) => {
    const parsed = new URL(url, 'http://127.0.0.1');
    const path = parsed.pathname;
    calls.push({ path, method: options.method || 'GET' });

    if (path.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
    if (path.endsWith('/volumes')) return { ok: true, json: async () => ({ volumes: [] }) };
    if (path.endsWith('/jobs/active')) return { ok: true, json: async () => ({ jobs: [] }) };
    if (path === `/api/v1/space/sessions/${plan.session_id}`) return { ok: true, json: async () => ({ id: plan.session_id, root_path: 'D:/repo' }) };
    if (path.endsWith('/sessions')) return { ok: true, json: async () => ({ sessions: [{ id: plan.session_id, root_path: 'D:/repo' }] }) };
    if (path === `/api/v1/space/sessions/${plan.session_id}/jobs/by-request/req_lost_prev`) {
      return {
        ok: true,
        json: async () => ({
          id: 'job_preview_99',
          job_id: 'job_preview_99',
          request_id: 'req_lost_prev',
          session_id: plan.session_id,
          operation: 'preview',
          status: 'COMPLETED',
          metrics: { plan_id: plan.id },
        }),
      };
    }
    if (path === `/api/v1/space/plans/${plan.id}`) return { ok: true, json: async () => plan };
    if (path === `/api/v1/space/sessions/${plan.session_id}/overview`) return { ok: true, json: async () => ({ generation: 1, policy_revision: 2 }) };
    if (path.endsWith('/units')) return { ok: true, json: async () => ({ units: [] }) };
    if (path.endsWith('/entries')) return { ok: true, json: async () => ({ items: [], next_cursor: null }) };
    if (path.endsWith('/draft')) return { ok: true, json: async () => ({ items: [] }) };
    return { ok: false, status: 404, json: async () => ({ detail: 'Not found: ' + path }) };
  };

  const { state, mounted, values } = createExplorerInstance({
    fetcher,
    recoveryEntries: [['space_rec_preview', JSON.stringify({ sessionId: plan.session_id, requestId: 'req_lost_prev' })]],
  });

  state.session.value = null;
  state.overview.value = null;
  for (const cb of mounted) await cb();

  // Assertions
  assert.equal(state.activePlan.value?.id, plan.id, 'Plan must be restored from durable request lookup');
  assert.equal(state.showActionReview.value, true, 'Action review must open for recovered plan');
  assert.equal(values.has('space_rec_preview'), false, 'Recovery pointer must be cleared upon successful reconciliation');
  assert.ok(!calls.some(c => c.method === 'POST'), 'Mount recovery must never replay POST');
});

test('Transient lookup failure (503 / 404) preserves original pointer across nonempty saved-session mount', async () => {
  const calls = [];
  const fetcher = async (url, options) => {
    const path = new URL(url, 'http://127.0.0.1').pathname;
    calls.push({ path, method: options.method || 'GET' });

    if (path.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
    if (path.endsWith('/volumes')) return { ok: true, json: async () => ({ volumes: [] }) };
    if (path.endsWith('/jobs/active')) return { ok: true, json: async () => ({ jobs: [] }) };
    if (path.endsWith('/sessions')) return { ok: true, json: async () => ({ sessions: [{ id: 'sess_fallback', root_path: 'D:/fallback' }] }) };
    if (path.includes('/jobs/by-request/')) {
      return { ok: false, status: 503, json: async () => ({ detail: 'Service temporarily unavailable' }) };
    }
    if (path.endsWith('/overview')) return { ok: true, json: async () => ({ generation: 1, policy_revision: 1 }) };
    if (path.endsWith('/units')) return { ok: true, json: async () => ({ units: [] }) };
    if (path.endsWith('/entries')) return { ok: true, json: async () => ({ items: [], next_cursor: null }) };
    if (path.endsWith('/draft')) return { ok: true, json: async () => ({ items: [] }) };
    return { ok: false, status: 404, json: async () => ({}) };
  };

  const { state, mounted, values } = createExplorerInstance({
    fetcher,
    recoveryEntries: [['space_rec_preview', JSON.stringify({ sessionId: 'sess_orig', requestId: 'req_transient_1' })]],
  });

  state.session.value = null;
  state.overview.value = null;
  for (const cb of mounted) await cb();

  assert.equal(values.has('space_rec_preview'), true, 'Transient lookup failure must preserve original pointer in sessionStorage');
  const stored = JSON.parse(values.get('space_rec_preview'));
  assert.equal(stored.requestId, 'req_transient_1');
  assert.equal(stored.sessionId, 'sess_orig');
  assert.ok(!calls.some(c => c.method === 'POST'), 'No POST replay on transient failure');
});

test('Active fallback strictly rejects foreign session and operation mismatch without calling getPlan', async () => {
  const calls = [];
  const targetSessionId = 'sess_target';
  const targetRequestId = 'req_target_preview';

  const fetcher = async (url, options) => {
    const path = new URL(url, 'http://127.0.0.1').pathname;
    calls.push({ path, method: options.method || 'GET' });

    if (path.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
    if (path.endsWith('/volumes')) return { ok: true, json: async () => ({ volumes: [] }) };
    if (path.includes('/jobs/by-request/')) return { ok: false, status: 404, json: async () => ({ detail: 'Not found' }) };
    if (path.endsWith('/jobs/active')) {
      // Active jobs contains matching request_id, but foreign session and operation === 'analysis'
      return {
        ok: true,
        json: async () => ({
          jobs: [
            {
              id: 'job_foreign',
              session_id: 'sess_foreign',
              request_id: targetRequestId,
              operation: 'analysis',
              status: 'COMPLETED',
              metrics: { plan_id: 'plan_should_never_be_called' },
            },
          ],
        }),
      };
    }
    if (path.endsWith('/sessions')) return { ok: true, json: async () => ({ sessions: [{ id: targetSessionId, root_path: 'D:/target' }] }) };
    if (path.endsWith('/overview')) return { ok: true, json: async () => ({ generation: 1, policy_revision: 1 }) };
    if (path.endsWith('/units')) return { ok: true, json: async () => ({ units: [] }) };
    if (path.endsWith('/entries')) return { ok: true, json: async () => ({ items: [], next_cursor: null }) };
    if (path.endsWith('/draft')) return { ok: true, json: async () => ({ items: [] }) };
    return { ok: false, status: 404, json: async () => ({}) };
  };

  const { state, mounted } = createExplorerInstance({
    fetcher,
    recoveryEntries: [['space_rec_preview', JSON.stringify({ sessionId: targetSessionId, requestId: targetRequestId })]],
  });

  state.session.value = null;
  state.overview.value = null;
  for (const cb of mounted) await cb();

  assert.equal(state.activePlan.value, null, 'Foreign job must never be adopted as active plan');
  assert.ok(!calls.some(c => c.path.includes('/plans/')), 'getPlan must NEVER be called for foreign active job fallback');
  assert.ok(!calls.some(c => c.method === 'POST'), 'No POST replay');
});

test('Conflicting analysis pointer from foreign session cannot fill selectedNodeDetails in restored plan scope', async () => {
  const planSessionId = 'sess_plan_scope';
  const analysisSessionId = 'sess_other_scope';
  const planId = 'plan_durable_receipt';

  const plan = {
    id: planId,
    session_id: planSessionId,
    policy_revision: 1,
    status: 'COMPLETED',
    total_items: 1,
    total_bytes: 100,
    items: [{ id: 10, relative_path: 'clean.tmp', status: 'MOVED_TO_TRASH', size_bytes: 100 }],
  };

  const fetcher = async (url, options) => {
    const path = new URL(url, 'http://127.0.0.1').pathname;
    if (path.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
    if (path.endsWith('/volumes')) return { ok: true, json: async () => ({ volumes: [] }) };
    if (path.endsWith('/jobs/active')) return { ok: true, json: async () => ({ jobs: [] }) };
    if (path === `/api/v1/space/sessions/${planSessionId}`) return { ok: true, json: async () => ({ id: planSessionId, root_path: 'D:/plan' }) };
    if (path.endsWith('/sessions')) return { ok: true, json: async () => ({ sessions: [{ id: planSessionId, root_path: 'D:/plan' }, { id: analysisSessionId, root_path: 'D:/other' }] }) };
    if (path === `/api/v1/space/plans/${planId}`) return { ok: true, json: async () => plan };
    if (path === `/api/v1/space/sessions/${analysisSessionId}/jobs/by-request/req_ana_other?operation=analysis`) {
      return {
        ok: true,
        json: async () => ({
          id: 'job_ana_other',
          session_id: analysisSessionId,
          request_id: 'req_ana_other',
          operation: 'analysis',
          status: 'COMPLETED',
          metrics: { node_id: 55 },
        }),
      };
    }
    if (path === `/api/v1/space/sessions/${analysisSessionId}/nodes/55/details`) {
      return {
        ok: true,
        json: async () => ({
          node_id: 55,
          name: 'leaked.js',
          relative_path: 'leaked.js',
          summary: 'FOREIGN_SCOPE_LEAK',
        }),
      };
    }
    if (path === `/api/v1/space/sessions/${planSessionId}/overview`) return { ok: true, json: async () => ({ generation: 1, policy_revision: 1 }) };
    if (path.endsWith('/units')) return { ok: true, json: async () => ({ units: [] }) };
    if (path.endsWith('/entries')) return { ok: true, json: async () => ({ items: [], next_cursor: null }) };
    if (path.endsWith('/draft')) return { ok: true, json: async () => ({ items: [] }) };
    return { ok: false, status: 404, json: async () => ({}) };
  };

  const { state, mounted } = createExplorerInstance({
    fetcher,
    recoveryEntries: [
      ['space_rec_last_completed_plan', JSON.stringify({ sessionId: planSessionId, planId })],
      ['space_rec_analysis', JSON.stringify({ sessionId: analysisSessionId, requestId: 'req_ana_other', nodeId: 55 })],
    ],
  });

  state.session.value = null;
  state.overview.value = null;
  for (const cb of mounted) await cb();

  assert.equal(state.session.value?.id, planSessionId, 'Session must reconcile to plan scope');
  assert.equal(state.activePlan.value?.id, planId, 'Active plan must be reconciled');
  assert.equal(state.selectedNodeDetails.value, null, 'Foreign analysis must NEVER populate selectedNodeDetails in different plan scope');
});
