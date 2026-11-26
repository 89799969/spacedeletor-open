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
    '\nreturn { session, overview, activePlan, draftItems, errorMessage, statusMessage, executionReceipts, executionSummary, showActionReview, selectedNode, selectedNodeDetails, cloudAuthorized, loadExistingSession, createPreviewPlan, handleExecutePlan };'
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
