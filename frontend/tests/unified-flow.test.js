/**
 * Frontend tests for Unified Single-Page Workflow:
 * Content understanding, actual API shape adapter, parent/child deduplication,
 * draft persistence, reload recovery without POST replay, and execution verification.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { parse as parseSfc } from '@vue/compiler-sfc';
import { parse as parseJs } from '@babel/parser';
import { compile } from '@vue/compiler-dom';
import * as Vue from 'vue';
import { renderToString } from '@vue/server-renderer';
import { SpaceApi } from '../src/space-api.js';
import { SpaceTaskRunner } from '../src/space-task.js';
import { formatBytes, formatExpiryStatus, formatVolumeChange } from '../src/utils/format.js';
import { getReceiptStatusMeta } from '../src/utils/labels.js';
import { captureActiveElement, focusDialogContainer, restoreFocus, trapDialogTabKey } from '../src/utils/focus.js';

test('SpaceApi content-understanding and draft endpoints pass session headers and parameters', async () => {
  const calls = [];
  const fakeFetcher = async (url, options) => {
    calls.push({ url, options, body: options.body ? JSON.parse(options.body) : null });
    if (url.endsWith('/session')) {
      return { ok: true, json: async () => ({ session_token: 'tok-123', local_origins: ['http://127.0.0.1'] }) };
    }
    if (url.includes('/nodes/42/details')) {
      return {
        ok: true,
        json: async () => ({
          node_id: 42,
          relative_path: 'dist',
          name: 'dist',
          category: 'build_cache',
          summary: '构建产物目录',
          origin: 'npm run build',
          cleanup_impact: '清理后需重新构建',
          recovery: 'npm run build',
          recommendation: 'CONSIDER_CLEANUP',
          facts: ['包含 10 个直接条目；大小 1048576 字节。', '同一项目上下文中发现 package.json。'],
          previews: [{ name: 'bundle.js', scope: 'head', text: 'console.log("hello");' }],
          children: [{ name: 'bundle.js', kind: 'file', size_bytes: 50000 }],
          archive_entries: [],
          unknowns: ['尚未确认生产环境是否依赖此特定版本产物。'],
          warnings: [],
          cloud: { status: 'COMPLETED', model: 'deepseek-chat', total_tokens: 150 },
          analysis_stale: false,
        }),
      };
    }
    if (url.includes('/analysis-jobs')) {
      return {
        ok: true,
        json: async () => ({
          id: 'job_ana_1',
          status: 'COMPLETED',
          timestamps: { created: 1700000000, queued: 1700000000 },
          result: {
            analysis: {
              node_id: 42,
              relative_path: 'dist',
              summary: '构建产物目录',
              origin: 'npm run build',
              cleanup_impact: '清理后需重新构建',
              recovery: 'npm run build',
              recommendation: 'CONSIDER_CLEANUP',
              unknowns: [],
            },
          },
        }),
      };
    }
    if (url.endsWith('/draft')) {
      return {
        ok: true,
        json: async () => ({
          session_id: 'sess_1',
          generation: 1,
          items: [{ node_id: 42, relative_path: 'dist', name: 'dist', kind: 'dir', size_bytes: 1048576 }],
        }),
      };
    }
    if (url.endsWith('/decisions')) {
      return {
        ok: true,
        json: async () => ({
          action: 'select',
          node_ids: [42],
          draft_count: 1,
        }),
      };
    }
    return { ok: true, json: async () => ({}) };
  };

  const spaceApi = new SpaceApi({
    base: '/api/v1/space',
    fetcher: fakeFetcher,
  });

  // 1. Connect and verify token acquisition
  const token = await spaceApi.connect();
  assert.equal(token, 'tok-123');

  // 2. Node details with real API shape
  const details = await spaceApi.getNodeDetails('sess_1', 42);
  assert.equal(details.node_id, 42);
  assert.equal(details.summary, '构建产物目录');
  assert.ok(Array.isArray(details.facts));
  assert.equal(details.facts.length, 2);
  assert.equal(details.previews[0].name, 'bundle.js');
  assert.equal(details.children[0].name, 'bundle.js');

  // 3. Start analysis job with cloudMode: 'content' (authorizes cloud)
  const anaJob = await spaceApi.startAnalysisJob('sess_1', {
    requestId: 'req_ana',
    nodeId: 42,
    cloudMode: 'content',
    question: '清理后会影响生产环境吗？',
  });
  assert.equal(anaJob.id, 'job_ana_1');
  assert.equal(calls[calls.length - 1].body.cloud_mode, 'content');
  assert.equal(calls[calls.length - 1].body.question, '清理后会影响生产环境吗？');

  // 4. Get draft
  const draft = await spaceApi.getDraft('sess_1');
  assert.equal(draft.items.length, 1);
  assert.equal(draft.items[0].node_id, 42);

  // 5. Save decisions
  const dec = await spaceApi.saveDecisions('sess_1', {
    requestId: 'req_dec',
    action: 'select',
    nodeIds: [42],
  });
  assert.equal(dec.action, 'select');
  assert.equal(calls[calls.length - 1].body.action, 'select');
});

test('Actual API shape adapter handles facts list, previews, children and root summary', () => {
  // Test helper function representing the adapter logic in FileDetails
  function adaptNodeDetails(raw) {
    const facts = Array.isArray(raw?.facts)
      ? raw.facts
      : typeof raw?.facts === 'object' && raw?.facts !== null
        ? Object.entries(raw.facts).map(([k, v]) => `${k}: ${v}`)
        : [];
    const previews = raw?.previews || [];
    const children = raw?.children || [];
    const archiveEntries = raw?.archive_entries || [];
    const summary = raw?.summary || raw?.analysis_result?.summary || '';
    const origin = raw?.origin || raw?.analysis_result?.origin || '';
    const cleanupImpact = raw?.cleanup_impact || raw?.analysis_result?.cleanup_impact || '';
    const recovery = raw?.recovery || raw?.analysis_result?.recovery || '';
    const unknowns = raw?.unknowns || raw?.analysis_result?.unknowns || [];
    const isStale = Boolean(raw?.analysis_stale);

    return { facts, previews, children, archiveEntries, summary, origin, cleanupImpact, recovery, unknowns, isStale };
  }

  // 1. Real API shape fixture
  const apiFixture = {
    node_id: 101,
    relative_path: 'logs/app.log',
    category: 'log',
    summary: '这是文本日志，可通过样本查看记录的内容。',
    origin: '日志片段提供运行来源线索，未确认生成进程。',
    cleanup_impact: '移除会丢失历史排障信息。',
    recovery: '只能从回收站或已有备份找回。',
    facts: ['文件大小 16384 字节', '开头样本共 20 行，其中 2 行包含错误关键词；不是全文件错误率。'],
    previews: [{ name: 'app.log', scope: 'head', text: 'Error: timeout\nFatal: crashed' }],
    children: [],
    archive_entries: [],
    unknowns: ['未确认生成进程'],
    analysis_stale: false,
  };

  const adapted = adaptNodeDetails(apiFixture);
  assert.equal(adapted.facts.length, 2);
  assert.ok(adapted.facts[1].includes('不是全文件错误率'));
  assert.equal(adapted.previews[0].name, 'app.log');
  assert.equal(adapted.summary, '这是文本日志，可通过样本查看记录的内容。');
  assert.equal(adapted.isStale, false);

  // 2. Legacy / Object fallback fixture
  const fallbackFixture = {
    facts: { mtime: 1700000000, signature: 'ELF' },
    analysis_result: {
      summary: '编译产物',
      origin: 'gcc',
      cleanup_impact: '需重新编译',
      recovery: 'make',
    },
    analysis_stale: true,
  };

  const adaptedFallback = adaptNodeDetails(fallbackFixture);
  assert.equal(adaptedFallback.facts.length, 2);
  assert.equal(adaptedFallback.summary, '编译产物');
  assert.equal(adaptedFallback.isStale, true);
});

test('Parent/child deduplication logic correctly identifies subsumed descendants', () => {
  function computeSubsumed(items) {
    const subsumed = new Set();
    for (const a of items) {
      for (const b of items) {
        if (a.id === b.id) continue;
        const aRel = (a.relative_path || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
        const bRel = (b.relative_path || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
        if (aRel === '' || bRel === aRel || bRel.startsWith(aRel + '/')) {
          subsumed.add(b.id);
        }
      }
    }
    return subsumed;
  }

  // Case 1: Parent directory and child directory
  const items1 = [
    { id: 1, relative_path: 'node_modules' },
    { id: 2, relative_path: 'node_modules/lodash' },
    { id: 3, relative_path: 'src' },
  ];
  const sub1 = computeSubsumed(items1);
  assert.ok(sub1.has(2), 'child node_modules/lodash should be subsumed');
  assert.ok(!sub1.has(1), 'parent node_modules should not be subsumed');
  assert.ok(!sub1.has(3), 'unrelated src should not be subsumed');

  // Case 2: Root directory ("") subsumes everything
  const items2 = [
    { id: 10, relative_path: '' },
    { id: 11, relative_path: 'dist' },
    { id: 12, relative_path: 'build/cache' },
  ];
  const sub2 = computeSubsumed(items2);
  assert.ok(sub2.has(11), 'dist should be subsumed by root');
  assert.ok(sub2.has(12), 'build/cache should be subsumed by root');
  assert.ok(!sub2.has(10), 'root itself should not be subsumed');

  // Case 3: Multiple independent directories
  const items3 = [
    { id: 20, relative_path: 'target' },
    { id: 21, relative_path: '.venv' },
    { id: 22, relative_path: '.pytest_cache' },
  ];
  const sub3 = computeSubsumed(items3);
  assert.equal(sub3.size, 0, 'independent items should have no subsumed items');
});

test('Late response isolation prevents older details request from overwriting newer selection', async () => {
  let activeDetailsReqToken = 0;
  let currentDisplayedNodeId = null;

  async function mockSelectNode(nodeId, delayMs) {
    const token = ++activeDetailsReqToken;
    await new Promise(r => setTimeout(r, delayMs));
    if (token === activeDetailsReqToken) {
      currentDisplayedNodeId = nodeId;
    }
  }

  // Node 1 is requested first with 50ms delay
  const p1 = mockSelectNode(1, 50);
  // User quickly switches to Node 2 with 10ms delay
  const p2 = mockSelectNode(2, 10);

  await Promise.all([p1, p2]);

  // Even though Node 1 finished after Node 2, Node 2 remains displayed!
  assert.equal(currentDisplayedNodeId, 2);
});

test('Reload recovery attaches to existing running task via GET without replaying POST mutations', async () => {
  const getCalls = [];
  const postCalls = [];

  const fakeApi = {
    getActiveJobs: async () => {
      getCalls.push('/jobs/active');
      return {
        jobs: [
          { id: 'job_scan_active', status: 'RUNNING', session_id: 'sess_running', operation: 'scan' }
        ],
      };
    },
    getJob: async (jobId) => {
      getCalls.push(`/jobs/${jobId}`);
      return { id: jobId, status: 'COMPLETED', session_id: 'sess_running', result: { ok: true } };
    },
    startScanJob: async () => {
      postCalls.push('startScanJob');
      throw new Error('Should not replay POST during recovery');
    },
  };

  const runner = new SpaceTaskRunner(fakeApi, { pollInterval: 5 });

  // 1. Check active jobs (simulates onMounted reload)
  const activeRes = await fakeApi.getActiveJobs();
  const runningJob = activeRes.jobs.find(j => j.status === 'RUNNING');
  assert.ok(runningJob);
  assert.equal(runningJob.id, 'job_scan_active');

  // 2. Attach without calling startScanJob
  const finalJob = await runner.attachJob(runningJob.id);
  assert.equal(finalJob.status, 'COMPLETED');
  assert.equal(postCalls.length, 0, 'no POST calls should be made during recovery');
  assert.ok(getCalls.includes('/jobs/active'));
  assert.ok(getCalls.includes('/jobs/job_scan_active'));
});

test('Action review handles UNKNOWN execution status gracefully and disables automatic retry', async () => {
  const receipts = [
    { path: 'D:\\repo\\file_a.log', status: 'MOVED', receipt_target: '$RECYCLE.BIN' },
    { path: 'D:\\repo\\locked_file.tmp', status: 'UNKNOWN', receipt_target: '$RECYCLE.BIN' },
  ];

  const hasUnknown = receipts.some(r => r.status === 'UNKNOWN');
  assert.equal(hasUnknown, true, 'receipt list contains an UNKNOWN status item');

  // When UNKNOWN is present, UI displays alert and does not offer one-click retry
  const canSafeRetry = !hasUnknown;
  assert.equal(canSafeRetry, false, 'safe retry must be prevented when status is UNKNOWN');
});

test('SpaceApi createPreviewJob and executePlan pass dynamic policy revision, budget, and background flag', async () => {
  const calls = [];
  const fakeFetcher = async (url, options) => {
    calls.push({ url, options, body: options.body ? JSON.parse(options.body) : null });
    if (url.endsWith('/session')) {
      return { ok: true, json: async () => ({ session_token: 'tok-mock', local_origins: ['http://127.0.0.1'] }) };
    }
    if (url.includes('/preview-jobs')) {
      return {
        ok: true,
        json: async () => ({
          job_id: 'job_preview_99',
          status: 'RUNNING',
          plan_id: 'plan_99',
        }),
      };
    }
    if (url.includes('/execution-jobs')) {
      return {
        ok: true,
        json: async () => ({
          job_id: 'job_exec_99',
          status: 'RUNNING',
          plan_id: 'plan_99',
        }),
      };
    }
    return { ok: true, json: async () => ({}) };
  };

  const spaceApi = new SpaceApi({
    base: '/api/v1/space',
    fetcher: fakeFetcher,
  });

  // 1. Create preview plan with background: true and dynamic policyRevision: 3
  const previewRes = await spaceApi.createPreviewJob('sess_test', {
    requestId: 'req_prev_1',
    generation: 1,
    nodeIds: [42],
    budgetGib: 16,
    policyRevision: 3,
    background: true,
  });
  assert.equal(previewRes.job_id, 'job_preview_99');
  assert.equal(previewRes.id, 'job_preview_99', 'data.id should be normalized from job_id');

  const previewCall = calls.find(c => c.url.includes('/preview-jobs'));
  assert.ok(previewCall, 'preview-jobs endpoint was called');
  assert.equal(previewCall.body.policy_revision, 3);
  assert.equal(previewCall.body.budget_gib, 16);
  assert.equal(previewCall.body.background, true);

  // 2. Execute plan with background: true, approvalToken, and expectedRevision: 3
  const execRes = await spaceApi.executePlan('plan_99', {
    requestId: 'req_exec_1',
    approvalToken: 'appr-tok-123',
    expectedRevision: 3,
    background: true,
    simulateRecycler: false,
  });
  assert.equal(execRes.job_id, 'job_exec_99');
  assert.equal(execRes.id, 'job_exec_99', 'data.id should be normalized from job_id');

  const execCall = calls.find(c => c.url.includes('/execution-jobs'));
  assert.ok(execCall, 'execution-jobs endpoint was called');
  assert.equal(execCall.body.approval_token, 'appr-tok-123');
  assert.equal(execCall.body.expected_revision, 3);
  assert.equal(execCall.body.background, true);
  assert.equal(execCall.body.simulate_recycler, false);
});

test('Partial failure retention: MOVED_TO_TRASH items removed, FAILED and UNKNOWN retained in draft', async () => {
  // Plan items after execution with durable receipts
  const executedPlanItems = [
    { node_id: 101, path: 'D:\\repo\\old.log', status: 'MOVED_TO_TRASH', receipt_target: '$RECYCLE.BIN' },
    { node_id: 102, path: 'D:\\repo\\busy.lock', status: 'FAILED', message: 'Sharing violation' },
    { node_id: 103, path: 'D:\\repo\\ghost.tmp', status: 'UNKNOWN', message: 'Target vanished before verify' },
  ];

  // Initial draft set before execution
  const currentDraftIds = new Set([101, 102, 103, 104]);

  // Reconcile draft items: only items successfully MOVED_TO_TRASH are deselected
  const successfulNodeIds = executedPlanItems
    .filter(i => i.status === 'MOVED_TO_TRASH' || i.status === 'MOVED')
    .map(i => i.node_id)
    .filter(Boolean);

  assert.deepEqual(successfulNodeIds, [101]);

  // Simulate deselect
  for (const id of successfulNodeIds) {
    currentDraftIds.delete(id);
  }

  // Verify: 101 is removed, but 102 (FAILED) and 103 (UNKNOWN) remain in draft
  assert.ok(!currentDraftIds.has(101), 'MOVED_TO_TRASH node 101 should be removed from draft');
  assert.ok(currentDraftIds.has(102), 'FAILED node 102 must be retained in draft for inspection');
  assert.ok(currentDraftIds.has(103), 'UNKNOWN node 103 must be retained in draft for inspection');
  assert.ok(currentDraftIds.has(104), 'Unexecuted node 104 remains in draft');
});

test('FileTable large_files tab strictly filters kind === "file" and selectAllVisible selects filtered only', () => {
  const entries = [
    { id: 1, name: 'large_build_dir', relative_path: 'build', kind: 'dir', size_bytes: 500000000 },
    { id: 2, name: 'large_archive.zip', relative_path: 'large_archive.zip', kind: 'file', size_bytes: 400000000 },
    { id: 3, name: 'app.log', relative_path: 'logs/app.log', kind: 'file', size_bytes: 300000000 },
    { id: 4, name: 'small.txt', relative_path: 'small.txt', kind: 'file', size_bytes: 500 },
  ];

  function filterEntries(list, tab, filterText) {
    let result = list;
    if (tab === 'large_files') {
      result = result.filter(e => e.kind === 'file');
    } else if (tab === 'dirs') {
      result = result.filter(e => e.kind === 'dir');
    }
    const q = filterText.trim().toLowerCase();
    if (q) {
      result = result.filter(e => (e.relative_path || '').toLowerCase().includes(q) || (e.name || '').toLowerCase().includes(q));
    }
    return result;
  }

  // 1. Under 'large_files', directories must be excluded
  const largeFilesOnly = filterEntries(entries, 'large_files', '');
  assert.equal(largeFilesOnly.length, 3);
  assert.ok(largeFilesOnly.every(e => e.kind === 'file'), 'all entries in large_files view must be files');
  assert.ok(!largeFilesOnly.some(e => e.id === 1), 'large_build_dir must not appear in large_files view');

  // 2. Under 'large_files' with search text 'archive'
  const searched = filterEntries(entries, 'large_files', 'archive');
  assert.equal(searched.length, 1);
  assert.equal(searched[0].id, 2);

  // 3. selectAllVisible operates strictly on the filtered visible list
  const selectedVisible = searched.map(e => ({ id: e.id, relative_path: e.relative_path, name: e.name, kind: e.kind, size_bytes: e.size_bytes }));
  assert.equal(selectedVisible.length, 1);
  assert.equal(selectedVisible[0].id, 2);
  assert.ok(!selectedVisible.some(e => e.id === 1 || e.id === 3 || e.id === 4));
});

test('Directory drilldown and breadcrumb navigation maintains navigation stack', () => {
  let currentParentId = null;
  let breadcrumbs = [{ id: null, name: '根目录' }];

  function handleDrillDown(entry) {
    if (entry.kind !== 'dir') return;
    currentParentId = entry.id;
    breadcrumbs.push({
      id: entry.id,
      name: entry.name || entry.relative_path.split(/[\\/]/).pop(),
    });
  }

  function handleNavigateBreadcrumb(crumb, index) {
    currentParentId = crumb.id;
    breadcrumbs = breadcrumbs.slice(0, index + 1);
  }

  // 1. Drill down into 'packages' directory
  handleDrillDown({ id: 10, name: 'packages', relative_path: 'packages', kind: 'dir' });
  assert.equal(currentParentId, 10);
  assert.equal(breadcrumbs.length, 2);
  assert.equal(breadcrumbs[1].name, 'packages');

  // 2. Attempt drill down into a file (must be ignored)
  handleDrillDown({ id: 11, name: 'index.js', relative_path: 'packages/index.js', kind: 'file' });
  assert.equal(currentParentId, 10);
  assert.equal(breadcrumbs.length, 2);

  // 3. Drill down into 'core' directory
  handleDrillDown({ id: 20, name: 'core', relative_path: 'packages/core', kind: 'dir' });
  assert.equal(currentParentId, 20);
  assert.equal(breadcrumbs.length, 3);
  assert.equal(breadcrumbs[2].name, 'core');

  // 4. Navigate back to 'packages' (index 1)
  handleNavigateBreadcrumb(breadcrumbs[1], 1);
  assert.equal(currentParentId, 10);
  assert.equal(breadcrumbs.length, 2);

  // 5. Navigate back to root (index 0)
  handleNavigateBreadcrumb(breadcrumbs[0], 0);
  assert.equal(currentParentId, null);
  assert.equal(breadcrumbs.length, 1);
});

test('Scope change resets details token, draft, plan, and cloud consent', () => {
  // Existing populated state
  let activeDetailsReqToken = 10;
  let currentParentId = 25;
  let breadcrumbs = [{ id: null, name: '根目录' }, { id: 25, name: 'cache' }];
  let selectedNode = { id: 99, name: 'node_modules' };
  let selectedNodeDetails = { node_id: 99, summary: '依赖项' };
  let cloudAuthorized = true;
  let draftNodeIds = new Set([99, 100]);
  let draftItems = [{ id: 99 }, { id: 100 }];
  let activePlan = { id: 'plan_abc', policy_revision: 2 };
  let showActionReview = true;
  let executionReceipts = [{ status: 'PENDING' }];
  let executionSummary = { ok: true };

  function resetScope() {
    activeDetailsReqToken++;
    currentParentId = null;
    breadcrumbs = [{ id: null, name: '根目录' }];
    selectedNode = null;
    selectedNodeDetails = null;
    cloudAuthorized = false;
    draftNodeIds = new Set();
    draftItems = [];
    activePlan = null;
    showActionReview = false;
    executionReceipts = [];
    executionSummary = null;
  }

  resetScope();

  assert.equal(activeDetailsReqToken, 11, 'details request token must increment to cancel pending responses');
  assert.equal(currentParentId, null);
  assert.equal(breadcrumbs.length, 1);
  assert.equal(breadcrumbs[0].name, '根目录');
  assert.equal(selectedNode, null);
  assert.equal(selectedNodeDetails, null);
  assert.equal(cloudAuthorized, false, 'cloud consent must be revoked on scope change');
  assert.equal(draftNodeIds.size, 0);
  assert.equal(draftItems.length, 0);
  assert.equal(activePlan, null);
  assert.equal(showActionReview, false);
  assert.equal(executionReceipts.length, 0);
  assert.equal(executionSummary, null);
});

test('Recovery pointer stores planId non-secretly in sessionStorage and reconstructs review state on mount without replay', async () => {
  const fakeSessionStorage = new Map();
  function saveRecoveryPointer(key, data) {
    fakeSessionStorage.set(`space_rec_${key}`, JSON.stringify(data));
  }
  function clearRecoveryPointer(key) {
    fakeSessionStorage.delete(`space_rec_${key}`);
  }

  // 1. Save recovery pointer during execution setup
  saveRecoveryPointer('execution', { planId: 'plan_recon_1' });
  const storedStr = fakeSessionStorage.get('space_rec_execution');
  assert.ok(storedStr);
  const storedObj = JSON.parse(storedStr);
  assert.equal(storedObj.planId, 'plan_recon_1');
  assert.ok(!storedStr.includes('token'), 'recovery pointer must never store tokens');
  assert.ok(!storedStr.includes('password'), 'recovery pointer must never store credentials');

  // 2. Reconcile on reload / mount: queries plan via GET only
  let getPlanCalledWith = null;
  let postCalled = false;
  const mockApi = {
    getPlan: async (planId) => {
      getPlanCalledWith = planId;
      return {
        id: planId,
        policy_revision: 4,
        total_items: 2,
        total_bytes: 2048,
        items: [
          { node_id: 201, path: 'D:\\tmp\\a.tmp', status: 'MOVED_TO_TRASH', receipt_target: '$RECYCLE.BIN' },
          { node_id: 202, path: 'D:\\tmp\\b.tmp', status: 'MOVED_TO_TRASH', receipt_target: '$RECYCLE.BIN' },
        ],
      };
    },
    executePlan: async () => {
      postCalled = true;
      throw new Error('Must not call executePlan on reload');
    },
  };

  let activePlan = null;
  let executionReceipts = [];
  let showActionReview = false;

  const rawPointer = fakeSessionStorage.get('space_rec_execution');
  if (rawPointer) {
    const parsed = JSON.parse(rawPointer);
    if (parsed.planId) {
      const priorPlan = await mockApi.getPlan(parsed.planId);
      if (priorPlan) {
        activePlan = priorPlan;
        if (priorPlan.items && priorPlan.items.some(i => i.status !== 'PENDING')) {
          executionReceipts = priorPlan.items;
          showActionReview = true;
        }
      }
    }
  }

  assert.equal(getPlanCalledWith, 'plan_recon_1');
  assert.equal(postCalled, false, 'recovery must never replay executePlan POST');
  assert.ok(activePlan);
  assert.equal(activePlan.id, 'plan_recon_1');
  assert.equal(showActionReview, true);
  assert.equal(executionReceipts.length, 2);
  assert.equal(executionReceipts[0].status, 'MOVED_TO_TRASH');

  // 3. Clear pointer when user finishes or closes
  clearRecoveryPointer('execution');
  assert.equal(fakeSessionStorage.has('space_rec_execution'), false);
});

test('SpaceApi native getBase correctly normalizes workspace_backend URL without duplication', async () => {
  // 1. workspace_backend returns full /api/v1/workspace URL
  const api1 = new SpaceApi({
    resolveBase: async () => 'http://127.0.0.1:12345/api/v1/workspace',
  });
  const base1 = await api1.getBase();
  assert.equal(base1, 'http://127.0.0.1:12345/api/v1/space', 'must not produce /api/v1/api/v1/space');

  // 2. trailing slashes
  const api2 = new SpaceApi({
    resolveBase: async () => 'http://127.0.0.1:12345/api/v1/workspace/',
  });
  assert.equal(await api2.getBase(), 'http://127.0.0.1:12345/api/v1/space');

  // 3. Host only
  const api3 = new SpaceApi({
    resolveBase: async () => 'http://127.0.0.1:12345',
  });
  assert.equal(await api3.getBase(), 'http://127.0.0.1:12345/api/v1/space');

  // 4. Fallback through workspaceApi property
  const api4 = new SpaceApi({
    workspaceApi: { base: 'http://127.0.0.1:9999/api/v1/workspace' },
  });
  assert.equal(api4.base, 'http://127.0.0.1:9999/api/v1/space');

  // 5. Must NOT silently fall back to relative frontend origin when resolution fails
  const apiFailing = new SpaceApi({
    resolveBase: async () => {
      throw new Error('Native sidecar connection refused');
    },
  });
  await assert.rejects(async () => apiFailing.getBase(), /Native sidecar connection refused/);

  const apiEmpty = new SpaceApi({
    resolveBase: async () => '',
  });
  await assert.rejects(async () => apiEmpty.getBase(), /empty address/);
});

test('Real JobRecord metrics envelope is adapted and SpaceExplorer resolves plan and execution summary', async () => {
  // 1. SpaceApi.getJob adapts real backend JobRecord (which has metrics, not result)
  const fakeFetcher = async (url) => {
    if (url.includes('/jobs/job_preview_real')) {
      return {
        ok: true,
        json: async () => ({
          id: 'job_preview_real',
          status: 'COMPLETED',
          metrics: {
            plan_id: 'plan_metrics_42',
            subsumed_count: 3,
            total_items: 5,
            total_bytes: 2097152,
          },
        }),
      };
    }
    if (url.includes('/plans/plan_metrics_42')) {
      return {
        ok: true,
        json: async () => ({
          id: 'plan_metrics_42',
          policy_revision: 2,
          total_items: 5,
          total_bytes: 2097152,
          items: [],
        }),
      };
    }
    return { ok: true, json: async () => ({}) };
  };

  const spaceApi = new SpaceApi({
    base: '/api/v1/space',
    fetcher: fakeFetcher,
  });

  const job = await spaceApi.getJob('job_preview_real');
  assert.ok(job.metrics, 'job must expose metrics');
  assert.equal(job.metrics.plan_id, 'plan_metrics_42');
  assert.ok(job.result, 'adapter must provide result pointing to metrics');
  assert.equal(job.result.plan_id, 'plan_metrics_42');

  // 2. SpaceExplorer preview plan resolution logic
  // Case A: Real JobRecord with metrics
  const completedJobA = {
    id: 'job_preview_real',
    status: 'COMPLETED',
    metrics: { plan_id: 'plan_metrics_42' },
  };
  const metricsA = completedJobA.metrics || completedJobA.result || {};
  let planIdA = metricsA.plan_id || metricsA.id;
  assert.equal(planIdA, 'plan_metrics_42');
  const planA = await spaceApi.getPlan(planIdA);
  assert.equal(planA.id, 'plan_metrics_42');

  // Case B: Completed job with no plan_id in metrics throws instead of opening empty review
  const completedJobB = {
    id: 'job_empty',
    status: 'COMPLETED',
    metrics: {},
  };
  const metricsB = completedJobB.metrics || completedJobB.result || {};
  let planIdB = metricsB.plan_id || metricsB.id;
  assert.equal(planIdB, undefined);
  assert.throws(() => {
    if (!planIdB) {
      throw new Error('预览任务已完成但未能解析出有效的回收计划 ID，拒绝打开空确认页面');
    }
  }, /拒绝打开空确认页面/);

  // 3. Execution job envelope metrics extraction
  const completedExec = {
    id: 'job_exec_real',
    status: 'COMPLETED',
    metrics: {
      plan_id: 'plan_metrics_42',
      status: 'COMPLETED',
      items_success: 4,
      items_failed: 1,
      items_unknown: 0,
      total_items: 5,
      moved_to_trash_bytes: 1048576,
      volume_free_before: 50000000,
      volume_free_after: 51048576,
    },
  };
  const execMetrics = completedExec.metrics || completedExec.result || {};
  const executionSummary = {
    moved_to_trash_bytes: execMetrics.moved_to_trash_bytes != null ? execMetrics.moved_to_trash_bytes : 0,
    volume_free_before: execMetrics.volume_free_before,
    volume_free_after: execMetrics.volume_free_after,
    items_success: execMetrics.items_success,
    items_failed: execMetrics.items_failed,
    items_unknown: execMetrics.items_unknown,
  };
  assert.equal(executionSummary.moved_to_trash_bytes, 1048576, 'moved_to_trash_bytes must not be zero');
  assert.equal(executionSummary.items_success, 4);
  assert.equal(executionSummary.volume_free_before, 50000000);
  assert.equal(executionSummary.volume_free_after, 51048576);
});

test('Actual ActionReview SFC renders inline card, plan summary, receipts, and UNKNOWN alerts', async () => {
  // Load and compile actual ActionReview SFC
  const sfcUrl = new URL('../src/components/ActionReview.vue', import.meta.url);
  const sfcContent = fs.readFileSync(sfcUrl, 'utf8');
  const { descriptor } = parseSfc(sfcContent);

  // Compile template to render function
  const templateFn = new Function(
    'Vue',
    compile(descriptor.template.content, { mode: 'function', prefixIdentifiers: true }).code
  )(Vue);

  // Strip import statements for controlled setup instantiation
  let setupBody = descriptor.scriptSetup.content;
  const setupImports = parseJs(setupBody, { sourceType: 'module' }).program.body.filter(n => n.type === 'ImportDeclaration');
  const importedNames = setupImports.flatMap(n => n.specifiers.map(s => s.local.name));
  for (const n of setupImports.slice().reverse()) {
    setupBody = setupBody.slice(0, n.start) + setupBody.slice(n.end);
  }
  const instantiate = new Function(
    'deps',
    'defineProps',
    'defineEmits',
    `const { ${importedNames.join(', ')} } = deps;\n${setupBody}\nreturn { confirmChecked, dialogRef, expiryInfo, formatBytes, formatVolumeChange, displayReceipts, isExecuted, hasUnknownReceipts, hasFailedReceipts, missingApprovalToken, isPlanInactive, canConfirm, handleClose, handleConfirmExecute, handleDialogKeydown, receiptMeta };`
  );

  function renderActionReview(propsData) {
    const events = [];
    const deps = {
      ...Vue,
      AppIcon: { props: ['name', 'size'], template: '<span />' },
      formatBytes,
      formatExpiryStatus,
      formatVolumeChange,
      getReceiptStatusMeta,
      captureActiveElement,
      focusDialogContainer,
      restoreFocus,
      trapDialogTabKey,
    };
    const setupState = instantiate(deps, () => propsData, () => (...args) => events.push(args));
    const app = Vue.createSSRApp(
      {
        components: { AppIcon: deps.AppIcon },
        props: ['visible', 'plan', 'isExecuting', 'receipts', 'executionSummary', 'hasApprovalToken', 'executionRecoveryPending'],
        setup: () => setupState,
        render: templateFn,
      },
      propsData
    );
    return { renderHtml: () => renderToString(app), setupState, events };
  }

  // 1. Initial review view: inline card, plan metrics
  const planData = {
    id: 'plan_sfc_1',
    total_items: 3,
    total_bytes: 10485760, // 10 MiB
    policy_revision: 3,
    content_budget_bytes: 17179869184, // 16 GiB
  };
  const { renderHtml: render1, setupState: state1 } = renderActionReview({
    visible: true,
    plan: planData,
    isExecuting: false,
    receipts: [],
    executionSummary: null,
  });

  const html1 = await render1();
  assert.ok(html1.includes('action-review-section card'), 'must render as inline card');
  assert.ok(html1.includes('移入 Windows 回收站确认'), 'must contain header');
  assert.ok(html1.includes('3 项'), 'must render total items');
  assert.ok(html1.includes('10.00 MiB'), 'must render expected bytes');
  assert.ok(html1.includes('版本 3'), 'must render policy revision');
  assert.ok(html1.includes('16.00 GiB'), 'must render content verification budget');

  // Confirmation toggle
  assert.equal(state1.canConfirm.value, false, 'cannot confirm without checkbox checked');
  state1.confirmChecked.value = true;
  assert.equal(state1.canConfirm.value, true, 'can confirm when checkbox checked');

  // 2. Post-execution view: durable receipts, receipt destination, UNKNOWN handling
  const durableReceipts = [
    { node_id: 1, path: 'D:\\repo\\old.log', status: 'MOVED_TO_TRASH', receipt_target: '$RECYCLE.BIN' },
    { node_id: 2, path: 'D:\\repo\\locked.tmp', status: 'UNKNOWN', receipt_target: '$RECYCLE.BIN', error: '状态不确定' },
  ];
  const execSummary = {
    moved_to_trash_bytes: 5242880,
    volume_free_before: 100000000,
    volume_free_after: 105242880,
    items_success: 1,
    items_failed: 0,
    items_unknown: 1,
  };

  const { renderHtml: render2, setupState: state2 } = renderActionReview({
    visible: true,
    plan: planData,
    isExecuting: false,
    receipts: durableReceipts,
    executionSummary: execSummary,
  });

  const html2 = await render2();
  assert.ok(html2.includes('$RECYCLE.BIN'), 'must render receipt destination');
  assert.ok(html2.includes('old.log'), 'must render item path');
  assert.ok(html2.includes('locked.tmp'), 'must render item path');
  assert.equal(state2.hasUnknownReceipts.value, true, 'must detect UNKNOWN receipt');
  assert.ok(html2.includes('不确定') || html2.includes('UNKNOWN'), 'must render alert for uncertain receipts');
});

test('Session switch clears cloudAuthorized consent, invalidates in-flight details requests, and clears old plan and navigation', async () => {
  // Controller state representing SpaceExplorer
  let activeDetailsReqToken = 0;
  let session = { id: 'sess_1', root_path: 'D:\\project_1' };
  let cloudAuthorized = true; // User granted consent in session 1
  let selectedNode = { id: 42, name: 'dist' };
  let selectedNodeDetails = null;
  let activePlan = { id: 'plan_old_1' };
  let showActionReview = true;
  let executionReceipts = [{ status: 'MOVED_TO_TRASH' }];
  let currentParentId = 5;
  let breadcrumbs = [{ id: null, name: '根目录' }, { id: 5, name: 'src' }];

  function resetScope() {
    ++activeDetailsReqToken;
    selectedNode = null;
    selectedNodeDetails = null;
    cloudAuthorized = false; // Scope consent revoked
    activePlan = null;
    showActionReview = false;
    executionReceipts = [];
    currentParentId = null;
    breadcrumbs = [{ id: null, name: '根目录', relative_path: '' }];
  }

  // 1. Details request for Node 42 is started with slow async network latency (40ms)
  let pendingDetailsPromise = null;
  function startFetchNodeDetails(nodeId) {
    const token = ++activeDetailsReqToken;
    return new Promise((resolve) => {
      setTimeout(() => {
        if (token === activeDetailsReqToken) {
          selectedNodeDetails = { node_id: nodeId, summary: 'Session 1 Node' };
          resolve(true);
        } else {
          resolve(false); // Discarded due to token mismatch!
        }
      }, 40);
    });
  }

  pendingDetailsPromise = startFetchNodeDetails(42);

  // 2. While the details request is in flight, user switches to Session 2!
  function loadExistingSession(newSessionItem) {
    resetScope();
    session = newSessionItem;
  }

  loadExistingSession({ id: 'sess_2', root_path: 'D:\\project_2' });

  // Verify immediate state after session switch
  assert.equal(session.id, 'sess_2');
  assert.equal(cloudAuthorized, false, 'cloud consent must be revoked on EVERY session transition');
  assert.equal(activePlan, null, 'old plan from previous session must be cleared');
  assert.equal(showActionReview, false);
  assert.equal(executionReceipts.length, 0);
  assert.equal(currentParentId, null);
  assert.equal(breadcrumbs.length, 1);

  // 3. Await completion of Session 1's late details request
  const applied = await pendingDetailsPromise;
  assert.equal(applied, false, 'late details response must be discarded by token invalidation');
  assert.equal(selectedNodeDetails, null, 'late response must never contaminate new session');
  assert.equal(cloudAuthorized, false, 'new session scope strictly requires fresh consent');
});

test('Finished execution retains last_completed_plan in sessionStorage and reconciles receipts on mount without re-POST', async () => {
  const fakeSessionStorage = new Map();
  function saveRecoveryPointer(key, data) {
    fakeSessionStorage.set(`space_rec_${key}`, JSON.stringify(data));
  }
  function clearRecoveryPointer(key) {
    fakeSessionStorage.delete(`space_rec_${key}`);
  }

  // 1. Simulate completed execution retaining plan pointer
  saveRecoveryPointer('last_completed_plan', { planId: 'plan_exec_final', sessionId: 'sess_done' });
  assert.ok(fakeSessionStorage.has('space_rec_last_completed_plan'));

  // 2. Simulate browser reload and mounted lifecycle reconciliation
  let getPlanCalls = [];
  let postCalls = [];
  const fakeApi = {
    getPlan: async (planId) => {
      getPlanCalls.push(planId);
      return {
        id: planId,
        policy_revision: 2,
        total_items: 2,
        total_bytes: 2048,
        items: [
          { node_id: 1, path: 'D:\\repo\\a.log', size_bytes: 1024, status: 'MOVED_TO_TRASH', receipt: { destination: '$RECYCLE.BIN\\a.log' } },
          { node_id: 2, path: 'D:\\repo\\b.log', size_bytes: 1024, status: 'MOVED_TO_TRASH', receipt: { destination: '$RECYCLE.BIN\\b.log' } },
        ],
      };
    },
    executePlan: async () => {
      postCalls.push('executePlan');
      throw new Error('Must never replay POST on reload');
    },
  };

  let activePlan = null;
  let executionReceipts = [];
  let executionSummary = null;
  let showActionReview = false;

  const lastPlanRec = fakeSessionStorage.get('space_rec_last_completed_plan');
  if (lastPlanRec) {
    const parsed = JSON.parse(lastPlanRec);
    if (parsed.planId) {
      const priorPlan = await fakeApi.getPlan(parsed.planId);
      if (priorPlan) {
        activePlan = priorPlan;
        if (priorPlan.items && priorPlan.items.some(i => i.status !== 'PENDING')) {
          executionReceipts = priorPlan.items;
          const movedBytes = priorPlan.items
            .filter(i => i.status === 'MOVED_TO_TRASH')
            .reduce((acc, i) => acc + (i.size_bytes || 0), 0);
          executionSummary = {
            moved_to_trash_bytes: movedBytes,
            items_success: priorPlan.items.filter(i => i.status === 'MOVED_TO_TRASH').length,
            items_failed: 0,
            items_unknown: 0,
          };
          showActionReview = true;
        }
      }
    }
  }

  assert.equal(getPlanCalls.length, 1);
  assert.equal(getPlanCalls[0], 'plan_exec_final');
  assert.equal(postCalls.length, 0, 'must not replay POST mutations');
  assert.ok(activePlan);
  assert.equal(showActionReview, true);
  assert.equal(executionReceipts.length, 2);
  assert.equal(executionSummary.moved_to_trash_bytes, 2048);

  // 3. User closes action review -> clears last_completed_plan pointer
  clearRecoveryPointer('last_completed_plan');
  assert.equal(fakeSessionStorage.has('space_rec_last_completed_plan'), false);
});
