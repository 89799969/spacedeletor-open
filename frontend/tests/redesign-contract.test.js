/**
 * Behavior & contract regression tests for redesigned SpaceDeletor frontend:
 * - SpaceApi token object extraction, 403 GET-only single retry, timeout/disconnect errors
 * - SpaceTaskRunner uncertainty preservation across prolonged 404/503 and lost cancel
 * - Actual SFC SSR + setup tests for ScopeBar, SpaceOverview, FileTable, FileDetails, DecisionBar, ActionReview
 * - Actual SpaceExplorer SFC setup + transport tests for Tauri IPC, pagination, tab reset,
 *   effective draft totals, 409 lock retry without re-approval, memory-only approval token,
 *   unresolved pointer gating (scan/analysis/preview/execution), and async scope/close isolation
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse as parseSfc } from '@vue/compiler-sfc';
import { parse as parseJs } from '@babel/parser';
import { compile } from '@vue/compiler-dom';
import * as Vue from 'vue';
import { renderToString } from '@vue/server-renderer';

import { SpaceApi } from '../src/space-api.js';
import { SpaceTaskRunner } from '../src/space-task.js';
import { WorkspaceApi } from '../src/workspace-api.js';
import {
  basenameFromPath,
  formatBytes,
  formatDateTime,
  formatExpiryStatus,
  formatNumber,
  formatVolumeChange,
  isDescendantPath,
} from '../src/utils/format.js';
import {
  getCategoryMeta,
  getCloudStatusMeta,
  getDraftStatusMeta,
  getNodeKindMeta,
  getReceiptStatusMeta,
  getRecommendationMeta,
} from '../src/utils/labels.js';
import {
  captureActiveElement,
  focusDialogContainer,
  restoreFocus,
  trapDialogTabKey,
} from '../src/utils/focus.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const componentsDir = path.resolve(__dirname, '../src/components');

function compileAndMountSfc(filename, propsData, extraDeps = {}, extraProps = []) {
  const fullPath = path.join(componentsDir, filename);
  const source = fs.readFileSync(fullPath, 'utf8');
  const { descriptor } = parseSfc(source);
  const templateFn = new Function(
    'Vue',
    compile(descriptor.template.content, { mode: 'function', prefixIdentifiers: true }).code
  )(Vue);

  let setupBody = descriptor.scriptSetup.content;
  const imports = parseJs(setupBody, { sourceType: 'module' }).program.body.filter(n => n.type === 'ImportDeclaration');
  const importedNames = imports.flatMap(n => n.specifiers.map(s => s.local.name));
  for (const n of imports.slice().reverse()) {
    setupBody = setupBody.slice(0, n.start) + setupBody.slice(n.end);
  }

  // Extract top-level declared const/let/function identifiers in setup so template can access them
  const parsedSetup = parseJs(setupBody, { sourceType: 'module' });
  const declaredNames = new Set();
  for (const stmt of parsedSetup.program.body) {
    if (stmt.type === 'VariableDeclaration') {
      for (const decl of stmt.declarations) {
        if (decl.id?.name) declaredNames.add(decl.id.name);
      }
    } else if (stmt.type === 'FunctionDeclaration' && stmt.id?.name) {
      declaredNames.add(stmt.id.name);
    }
  }

  const returnNames = Array.from(new Set([...importedNames, ...declaredNames])).join(', ');
  const deps = {
    ...Vue,
    AppIcon: { props: ['name', 'size'], template: '<svg data-icon="name"></svg>' },
    basenameFromPath,
    formatBytes,
    formatDateTime,
    formatExpiryStatus,
    formatNumber,
    formatVolumeChange,
    isDescendantPath,
    getCategoryMeta,
    getCloudStatusMeta,
    getDraftStatusMeta,
    getNodeKindMeta,
    getReceiptStatusMeta,
    getRecommendationMeta,
    captureActiveElement,
    focusDialogContainer,
    restoreFocus,
    trapDialogTabKey,
    ...extraDeps,
  };

  const instantiate = new Function(
    'deps',
    'defineProps',
    'defineEmits',
    `const { ${importedNames.join(', ')} } = deps;\n${setupBody}\nreturn { ${returnNames} };`
  );

  const events = [];
  const setupState = instantiate(
    deps,
    () => propsData,
    () => (...args) => events.push(args)
  );

  const propKeys = Array.from(new Set([...Object.keys(propsData), ...extraProps]));
  const app = Vue.createSSRApp(
    {
      components: { AppIcon: deps.AppIcon },
      props: propKeys,
      setup: () => setupState,
      render: templateFn,
    },
    propsData
  );

  return {
    setupState,
    events,
    renderHtml: () => renderToString(app),
  };
}

function createExplorerHarness({ fetcher, recoveryEntries = [], native = false, invokeImpl } = {}) {
  const explorerPath = path.join(componentsDir, 'SpaceExplorer.vue');
  const content = fs.readFileSync(explorerPath, 'utf8');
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
    ...Vue,
    onMounted: cb => mounted.push(cb),
    onUnmounted: () => {},
    isTauri: () => native,
    invoke: invokeImpl || (() => { throw new Error('Native disabled'); }),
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
    `const { ${names.join(', ')} } = deps;\n${setup}\nreturn {
      session, overview, activeTab, units, entries, hasMoreUnits, breadcrumbs, currentParentId,
      customPath, activePlan, draftItems, draftEffectiveCount, totalDraftBytes, errorMessage, statusMessage,
      executionReceipts, executionSummary, showActionReview, selectedNode, selectedNodeDetails,
      cloudAuthorized, hasApprovalToken, executionRecoveryPending, unresolvedPointers, unconfirmedMissingOps,
      loadExistingSession, loadMoreUnits, handleTabChange, handleDrillDown, handleNavigateBreadcrumb,
      handleUnitCategoryChange, handleFilterTextChange, handleEntrySortChange, toggleDerivedGroup, handleOpenRecycleBin,
      startScan, createPreviewPlan, handleExecutePlan, reconcileExecutionState, reconcilePointer, abandonUnresolvedPointer,
      handleRequestAnalysis, selectNode, closeDetails, pickWorkspaceFolder, spaceApi
    };`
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

test('SpaceApi extracts string token from WorkspaceApi.connect() object and retries 403 only on GET', async () => {
  let tokenNum = 0;
  const calls = [];
  const fakeWorkspaceApi = {
    base: 'http://127.0.0.1:8000/api/v1/workspace',
    token: '',
    connect: async () => {
      tokenNum += 1;
      const tok = `tok-${tokenNum}`;
      fakeWorkspaceApi.token = tok;
      return { session_token: tok, capabilities: { scan_jobs: true } };
    },
    fetcher: async (url, options) => {
      calls.push({ url, method: options.method, token: options.headers['X-Space-Session'] });
      if (url.endsWith('/volumes') && options.headers['X-Space-Session'] === 'tok-1') {
        return { ok: false, status: 403, json: async () => ({ detail: '请重新连接本地服务' }) };
      }
      if (url.endsWith('/sessions') && options.method === 'POST') {
        return { ok: false, status: 403, json: async () => ({ detail: '会话已过期' }) };
      }
      return { ok: true, json: async () => ({ volumes: [{ drive: 'D:\\' }] }) };
    },
  };

  const api = new SpaceApi({ workspaceApi: fakeWorkspaceApi });
  const tok = await api.connect();
  assert.equal(tok, 'tok-1', 'Must extract session_token string from object');

  // 403 on GET retries once with fresh token
  const vols = await api.listVolumes();
  assert.equal(vols.volumes.length, 1);
  assert.equal(tokenNum, 2);
  assert.equal(calls[0].token, 'tok-1');
  assert.equal(calls[1].token, 'tok-2');

  // 403 on POST NEVER replays the mutation
  await assert.rejects(() => api.createSession('req-1', 'D:\\'), err => err.status === 403);
  assert.equal(tokenNum, 2, 'POST 403 must not auto-reconnect and replay');
  assert.equal(calls.filter(c => c.method === 'POST').length, 1);
  assert.equal(api.token, null);
});

test('SpaceApi classifies AbortError timeouts and disconnects with non-replay guidance', async () => {
  const apiTimeout = new SpaceApi({
    base: '/api/v1/space',
    fetcher: async (url, opts) => {
      if (url.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
      const err = new Error('aborted');
      err.name = 'AbortError';
      throw err;
    },
  });
  await assert.rejects(
    () => apiTimeout.executePlan('p1', { requestId: 'r1', approvalToken: 'a1', expectedRevision: 1 }),
    /切勿盲目重复提交/
  );
  await assert.rejects(
    () => apiTimeout.createPreviewJob('s1', { requestId: 'r2', generation: 1, nodeIds: [1], policyRevision: 1 }),
    /不要重复提交/
  );

  const apiOffline = new SpaceApi({
    base: '/api/v1/space',
    fetcher: async (url) => {
      if (url.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
      throw new TypeError('Failed to fetch');
    },
  });
  await assert.rejects(() => apiOffline.listVolumes(), /无法连接本地服务/);
});

test('SpaceTaskRunner preserves uncertainty across >5 transient 404/503 polls and lost cancel response', async () => {
  let polls = 0;
  const api = {
    getJob: async (id) => {
      polls++;
      if (polls <= 6) {
        const err = new Error('transient');
        err.status = polls % 2 === 0 ? 503 : 404;
        throw err;
      }
      return { id, status: 'COMPLETED', metrics: { ok: true } };
    },
    cancelJob: async () => {
      throw new Error('网络中断');
    },
  };

  const runner = new SpaceTaskRunner(api, { pollInterval: 2 });
  const done = await runner.attachJob('job_transient');
  assert.equal(polls, 7);
  assert.equal(done.status, 'COMPLETED', 'Must not fabricate FAILED after 5 404s');

  const api2 = {
    getJob: async (id) => ({ id, status: 'RUNNING' }),
    cancelJob: async () => {
      throw new Error('网络中断');
    },
  };
  const runner2 = new SpaceTaskRunner(api2, { pollInterval: 5 });
  const runPromise = runner2.runJob(Promise.resolve({ id: 'job_uncertain_cancel', status: 'RUNNING' }));
  await new Promise(r => setTimeout(r, 10));
  const cancelRes = await runner2.cancel();
  const finalRes = await runPromise;
  assert.equal(cancelRes.cancelUncertain, true);
  assert.equal(cancelRes.status, 'UNKNOWN');
  assert.notEqual(finalRes.status, 'CANCELLED', 'Lost cancel response must not claim confirmed CANCELLED');
});

test('SpaceTaskRunner preserves non-terminal CANCELLING, blocks older RUNNING polls, and handles completed-before-cancel race', async () => {
  const seenStatuses = [];
  let releaseSlowRunningPoll;
  let pollCall = 0;
  let cancelAcked = false;

  const api = {
    getJob: async (id) => {
      pollCall++;
      if (pollCall === 1) {
        return { id, status: 'RUNNING' };
      }
      if (pollCall === 2) {
        // Older in-flight poll that returns RUNNING AFTER cancelJob returns CANCELLING
        return new Promise(resolve => {
          releaseSlowRunningPoll = () => resolve({ id, status: 'RUNNING' });
        });
      }
      if (!cancelAcked || pollCall <= 4) {
        return { id, status: 'CANCELLING' };
      }
      return { id, status: 'CANCELLED' };
    },
    cancelJob: async (id) => {
      cancelAcked = true;
      return { id, status: 'CANCELLING' };
    },
  };

  const runner = new SpaceTaskRunner(api, {
    pollInterval: 5,
    onStatus: (j) => seenStatuses.push(j.status),
  });

  const runPromise = runner.runJob(Promise.resolve({ id: 'job_cancelling', status: 'QUEUED' }));
  await new Promise(r => setTimeout(r, 15));
  const cancelAck = await runner.cancel();
  assert.equal(cancelAck.status, 'CANCELLING', 'cancel() must preserve CANCELLING rather than prematurely returning CANCELLED');
  assert.equal(runner.activeJobId, 'job_cancelling', 'Must remain attached while CANCELLING');

  if (releaseSlowRunningPoll) releaseSlowRunningPoll();
  const finalJob = await runPromise;
  assert.equal(finalJob.status, 'CANCELLED');
  const idxCancelling = seenStatuses.indexOf('CANCELLING');
  assert.ok(idxCancelling !== -1);
  assert.ok(!seenStatuses.slice(idxCancelling + 1).includes('RUNNING'), 'Stale RUNNING poll must not overwrite CANCELLING');

  // Completed-before-cancel race: cancelJob returns COMPLETED idempotently
  const apiCompleted = {
    getJob: async (id) => ({ id, status: 'RUNNING' }),
    cancelJob: async (id) => ({ id, status: 'COMPLETED', metrics: { ok: true } }),
  };
  const runnerDone = new SpaceTaskRunner(apiCompleted, { pollInterval: 20 });
  const pDone = runnerDone.runJob(Promise.resolve({ id: 'job_race', status: 'QUEUED' }));
  await new Promise(r => setTimeout(r, 5));
  const raceAck = await runnerDone.cancel();
  const raceFinal = await pDone;
  assert.equal(raceAck.status, 'COMPLETED');
  assert.equal(raceFinal.status, 'COMPLETED', 'Must preserve COMPLETED when job finishes before cancel takes effect');
});

test('ScopeBar SFC keeps cloud toggle & history reachable when hasOverview=true and never fakes scan %', async () => {
  const { renderHtml: renderScan } = compileAndMountSfc('ScopeBar.vue', {
    volumes: [{ drive: 'D:\\', label: '本地磁盘', free_bytes: 1000, total_bytes: 5000, used_bytes: 4000 }],
    selectedRoot: 'D:\\',
    customPath: '',
    scanMode: 'full_metadata',
    cloudAuthorized: false,
    savedSessions: [{ id: 's1', root_path: 'D:\\work', total_files: 10, total_dirs: 2, logical_bytes: 2048, units_count: 1, coverage_status: 'COMPLETE' }],
    session: { id: 's1', root_path: 'D:\\work' },
    overview: { root_path: 'D:\\work', coverage_status: 'PARTIAL', units_count: 1 },
    isScanning: true,
    isCancelling: false,
    currentJob: { id: 'j1', operation: 'scan', status: 'RUNNING', metrics: { logical_bytes: 2000, files_count: 5, dirs_count: 1, entries_enumerated: 6 } },
    conflictJob: null,
    elapsedSeconds: 3,
    scanSpeed: 2,
    activeVolume: { drive: 'D:\\', used_bytes: 4000 },
    hasOverview: true,
    isNative: false,
    selectorOpen: false,
    hasActivePlan: false,
    showActionReview: false,
    connectionOk: true,
  });

  const scanHtml = await renderScan();
  assert.ok(scanHtml.includes('role="switch"'), 'Cloud toggle switch must remain rendered when overview is active');
  assert.ok(scanHtml.includes('aria-checked="false"'));
  assert.ok(scanHtml.includes('历史会话'));
  assert.ok(scanHtml.includes('切换范围'));
  assert.ok(scanHtml.includes('indeterminate'), 'Scan job with no credible total must use indeterminate progress');
  assert.ok(!scanHtml.includes('50%'), 'Must NEVER fabricate 50% from logical_bytes / volume.used_bytes');
});

test('ScopeBar shows preview bytes and cancellation acknowledgement without scan copy', async () => {
  const preview = {
    id: 'job_preview', operation: 'preview', status: 'RUNNING',
    metrics: { stage: 'hashing', bytes_read: 1024 ** 3, entries_checked: 32,
      current_path: 'candidate', target_index: 1, targets_total: 1 },
  };
  const render = currentJob => compileAndMountSfc('ScopeBar.vue', {
    hasOverview: true, isScanning: true, currentJob, connectionOk: true,
    cloudAuthorized: false, savedSessions: [], isCancelling: false, elapsedSeconds: 3,
    customPath: '', selectedRoot: 'D:\\',
    overview: { coverage_status: 'COMPLETE' }, hasActivePlan: false, conflictJob: null, scanSpeed: 0,
  }).renderHtml();
  const running = await render(preview);
  assert.match(running, /正在读取并核验文件内容/);
  assert.match(running, /已读取.*1(?:\.\d+)? GiB/s);
  assert.match(running, />取消</);
  assert.doesNotMatch(running, /初始化扫描队列|持续流式入库/);

  const metadata = await render({ ...preview, metrics: { ...preview.metrics, stage: 'metadata', bytes_read: 0 } });
  assert.match(metadata, /正在核对文件和目录/);
  assert.match(metadata, /已检查.*32/s);
  assert.doesNotMatch(metadata, /已读取/);

  const cancelling = await render({ ...preview, status: 'CANCELLING' });
  assert.match(cancelling, /已请求取消，等待当前操作返回/);
  assert.match(cancelling, /<button[^>]*disabled[^>]*>.*?取消中/s);
});

test('FileDetails SFC renders real {id,text} facts, Chinese recommendations, blockers, unknowns, refs, bytes_read and null tokens', async () => {
  const { renderHtml } = compileAndMountSfc('FileDetails.vue', {
    node: { id: 12, name: 'node_modules', relative_path: 'apps/web/node_modules', kind: 'dir', size_bytes: 1048576 },
    nodeDetails: {
      node_id: 12,
      kind: 'dir',
      size_bytes: 1048576,
      bytes_read: 4096,
      coverage: 'PARTIAL',
      category: 'dependency',
      summary: '[历史解释-待复核] 依赖包目录',
      origin: '同级存在 package.json',
      cleanup_impact: '移除后需重新安装',
      recovery: 'npm ci',
      recommendation: 'NEEDS_REVIEW',
      historical_recommendation: 'CONSIDER_CLEANUP',
      analysis_stale: true,
      facts: [
        { id: 'E1', text: '包含 100 个文件' },
        { id: 'E2', text: '发现锁文件 package-lock.json' },
      ],
      blockers: ['路径命中持续保留策略'],
      unknowns: ['未确认是否存在手工本地补丁'],
      evidence_refs: ['E1', 'E2'],
      warnings: ['对象在扫描后修改过'],
      cloud: { status: 'COMPLETED', model: 'deepseek-chat', total_tokens: null },
      previews: [{ name: 'package.json', scope: '文件开头抽样', text: '{"name":"web"}', bytes_read: 16, truncated: false }],
    },
    isLoadingDetails: false,
    isAnalyzing: false,
    cloudAuthorized: false,
    isInDraft: false,
    savedDecision: null,
  });

  const html = await renderHtml();
  assert.ok(!html.includes('[object Object]'), 'Facts objects must never serialize to [object Object]');
  assert.ok(html.includes('E1') && html.includes('包含 100 个文件'));
  assert.ok(html.includes('E2') && html.includes('发现锁文件 package-lock.json'));
  assert.ok(html.includes('需人工复核'), 'NEEDS_REVIEW must map to Chinese label');
  assert.ok(html.includes('可考虑清理'), 'historical_recommendation must map to Chinese');
  assert.ok(html.includes('路径命中持续保留策略'), 'blockers must be shown');
  assert.ok(html.includes('未确认是否存在手工本地补丁'), 'unknowns must be shown');
  assert.ok(html.includes('4.00 KiB'), 'bytes_read must be displayed');
  assert.ok(html.includes('历史解释已过期'));
  assert.ok(html.includes('Token：未返回'), 'Null token usage must render as 未返回, never 0');
  assert.ok(html.includes('开启云端理解'));
});

test('FileTable SFC derives categories from data, labels loaded-only filter, and bounds same-basis ratio bar', async () => {
  const { renderHtml, setupState } = compileAndMountSfc('FileTable.vue', {
    activeTab: 'units',
    units: [
      { id: 1, node_id: 10, relative_path: 'apps/web/node_modules', category: 'dependency', logical_bytes: 5000, file_count: 20 },
      { id: 2, node_id: 11, relative_path: 'mystery/node_modules', category: 'unknown', logical_bytes: 1000, file_count: 5 },
    ],
    entries: [],
    selectedNode: null,
    draftNodeIds: new Set(),
    nextCursor: null,
    hasMoreUnits: true,
    totalUnitsCount: 60,
    scopeLogicalBytes: 10000,
    currentDirLogicalBytes: null,
    isLoadingList: false,
    filterText: '',
    unitCategoryFilter: 'all',
    dirKindFilter: 'all',
    breadcrumbs: [{ id: null, name: '根目录', relative_path: '' }],
    hasDraft: false,
  });

  const html = await renderHtml();
  assert.ok(html.includes('依赖目录 (1)'));
  assert.ok(html.includes('未分类 (1)'), 'Data-driven categories must include unknown');
  assert.ok(html.includes('筛选当前已加载项'));
  assert.ok(html.includes('加载更多单元'));
  assert.ok(html.includes('剩余 58 项'));
  assert.equal(setupState.ratioPercent({ logical_bytes: 5000 }), 50);
  assert.equal(setupState.ratioPercent({ logical_bytes: 15000 }), 100, 'Bar width never exceeds 100%');
});

test('DecisionBar SFC displays backend effective counts, avoids freed-space claims, and supports expanding/removing items', async () => {
  const { renderHtml, setupState, events } = compileAndMountSfc('DecisionBar.vue', {
    draftCount: 1,
    draftBytes: 2048,
    draftItems: [
      { node_id: 1, relative_path: 'dist', size_bytes: 2048, status: 'VALID', effective: true },
      { node_id: 2, relative_path: 'dist/sub', size_bytes: 1024, status: 'VALID', effective: false, subsumed_by: 'dist', dedup_note: '已由父目录合并' },
      { node_id: 3, relative_path: 'gone.log', size_bytes: 512, status: 'MISSING', effective: false, warning: '对象已在磁盘上消失' },
    ],
    hasSubsumed: true,
    subsumedCount: 1,
    previewBudgetIssue: null,
    isPreparingPlan: false,
  });

  setupState.listExpanded.value = true;
  const html = await renderHtml();
  assert.ok(html.includes('待处理逻辑体积'), 'Must label as pending logical size, not guaranteed freed space');
  assert.ok(!html.includes('预计释放'), 'Must not promise freed disk space');
  assert.ok(html.includes('2.00 KiB'));
  assert.ok(html.includes('已被父项合并'));
  assert.ok(html.includes('目标已消失'));
  assert.ok(html.includes('移除'));
  assert.doesNotMatch(html, /核验上限|提高到/);
  assert.equal(events.length, 0);
});

test('DecisionBar adds a retry choice only when the byte-budget issue has a higher supported limit', async () => {
  const gib = 1024 ** 3;
  const render = previewBudgetIssue => compileAndMountSfc('DecisionBar.vue', {
    draftCount: 1, draftBytes: 9 * gib, draftItems: [{ node_id: 1, status: 'VALID' }],
    hasSubsumed: false, subsumedCount: 0, isPreparingPlan: false, previewBudgetIssue,
  }).renderHtml();
  const withRetry = await render({ limitBytes: 8 * gib, minimumBytes: 9 * gib, retryGib: 32 });
  assert.match(withRetry, /本次核验上限为 8\.00 GiB/);
  assert.match(withRetry, /缩小范围/);
  assert.match(withRetry, /本次提高到 32 GiB 并重试/);
  const noSupportedLimit = await render({ limitBytes: 128 * gib, minimumBytes: 129 * gib });
  assert.match(noSupportedLimit, /缩小范围/);
  assert.doesNotMatch(noSupportedLimit, /提高到/);
});

test('ActionReview SFC hides execute button on missing approval token or recovery pending and shows expiry', async () => {
  const futureIso = new Date(Date.now() + 20 * 60000).toISOString();
  const { renderHtml: renderApprovedNoToken, setupState: s1 } = compileAndMountSfc('ActionReview.vue', {
    visible: true,
    plan: { id: 'p_app', status: 'APPROVED', total_items: 1, total_bytes: 1024, policy_revision: 1, expires_at: futureIso, items: [] },
    isExecuting: false,
    receipts: [],
    executionSummary: null,
    hasApprovalToken: false,
    executionRecoveryPending: false,
  });
  const html1 = await renderApprovedNoToken();
  assert.ok(html1.includes('role="dialog"') && html1.includes('aria-modal="true"'));
  assert.ok(html1.includes('action-review-section card'));
  assert.ok(html1.includes('计划有效期'));
  assert.ok(html1.includes('无法安全恢复批准状态'));
  assert.ok(!html1.includes('确认移入回收站'), 'Must not show unusable execute button when approval token is missing');
  assert.equal(s1.canConfirm.value, false);

  const { renderHtml: renderApprovedWithToken, setupState: s2 } = compileAndMountSfc('ActionReview.vue', {
    visible: true,
    rootPath: 'D:\\work',
    plan: { id: 'p_app', status: 'APPROVED', total_items: 1, total_bytes: 1024, policy_revision: 1, expires_at: futureIso, items: [], verification_mode: 'metadata' },
    isExecuting: false,
    receipts: [],
    executionSummary: null,
    hasApprovalToken: true,
    executionRecoveryPending: false,
  });
  s2.confirmChecked.value = true;
  const html2 = await renderApprovedWithToken();
  assert.ok(html2.includes('重试移入回收站'));
  assert.match(html2, /核对对象身份、文件元数据和目录子项/);
  assert.doesNotMatch(html2, /内容核验预算/);
  assert.equal(s2.canConfirm.value, true);

  const { renderHtml: renderPendingRec } = compileAndMountSfc('ActionReview.vue', {
    visible: true,
    plan: { id: 'p_rec', status: 'APPROVED', total_items: 1, total_bytes: 1024, policy_revision: 1, expires_at: futureIso, items: [] },
    isExecuting: false,
    receipts: [],
    executionSummary: null,
    hasApprovalToken: false,
    executionRecoveryPending: true,
  });
  const html3 = await renderPendingRec();
  assert.ok(html3.includes('执行响应丢失，已禁止自动重试'));
  assert.ok(html3.includes('查询执行状态 (GET)'));
});

test('SpaceExplorer Tauri integration, units pagination, tab root reset, and effective draft bytes', async () => {
  const invokeCalls = [];
  const apiCalls = [];
  const fetcher = async (url) => {
    const parsed = new URL(url, 'http://127.0.0.1');
    const path = parsed.pathname;
    apiCalls.push({ path, search: parsed.search });
    if (path.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
    if (path.endsWith('/volumes')) return { ok: true, json: async () => ({ volumes: [] }) };
    if (path.endsWith('/jobs/active')) return { ok: true, json: async () => ({ jobs: [] }) };
    if (path.endsWith('/sessions')) {
      return { ok: true, json: async () => ({ sessions: [{ id: 's1', root_path: 'D:/work', total_files: 10, logical_bytes: 8000, units_count: 60 }] }) };
    }
    if (path.endsWith('/overview')) return { ok: true, json: async () => ({ generation: 1, root_node_id: 1, units_count: 60, logical_bytes: 8000, policy_revision: 1 }) };
    if (path.endsWith('/units')) {
      const offset = Number(parsed.searchParams.get('offset') || 0);
      const count = offset === 0 ? 50 : 10;
      return {
        ok: true,
        json: async () => ({
          units: Array.from({ length: count }, (_, i) => ({
            id: offset + i + 1,
            node_id: 100 + offset + i,
            relative_path: `pkg_${offset + i}/node_modules`,
            category: 'dependency',
            logical_bytes: 100,
          })),
        }),
      };
    }
    if (path.endsWith('/entries')) {
      return {
        ok: true,
        json: async () => ({
          items: [{ id: 500, name: 'sub', relative_path: 'sub', kind: 'dir', size_bytes: 4000 }],
          next_cursor: null,
        }),
      };
    }
    if (path.endsWith('/draft')) {
      return {
        ok: true,
        json: async () => ({
          items: [
            { node_id: 10, relative_path: 'dist', size_bytes: 5000, status: 'VALID', effective: true },
            { node_id: 11, relative_path: 'dist/a.js', size_bytes: 2000, status: 'VALID', effective: false, subsumed_by: 'dist' },
          ],
          effective_items_count: 1,
          effective_bytes: 5000,
        }),
      };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  const { state, mounted } = createExplorerHarness({
    fetcher,
    native: true,
    invokeImpl: async (cmd) => {
      invokeCalls.push(cmd);
      if (cmd === 'workspace_backend') return 'http://127.0.0.1:9123/api/v1/workspace';
      if (cmd === 'pick_workspace_folder') return 'D:\\PickedProject';
      throw new Error(`Unexpected invoke: ${cmd}`);
    },
  });

  for (const cb of mounted) await cb();

  assert.ok(!invokeCalls.includes('space_backend'), 'Must NEVER probe nonexistent space_backend');
  assert.ok(invokeCalls.includes('workspace_backend'));
  assert.equal(state.session.value, null, 'Cold launch must stay on initial scope/history page without auto-loading');
  await state.loadExistingSession({ id: 's1', root_path: 'D:/work', total_files: 10, logical_bytes: 8000, units_count: 60 });
  assert.equal(state.units.value.length, 50);
  assert.equal(state.hasMoreUnits.value, true);

  await state.loadMoreUnits();
  assert.equal(state.units.value.length, 60);
  assert.equal(state.hasMoreUnits.value, false);

  // Draft uses backend effective counts (5000, not 5000+2000)
  assert.equal(state.draftEffectiveCount.value, 1);
  assert.equal(state.totalDraftBytes.value, 5000);

  // Native folder picker
  await state.pickWorkspaceFolder();
  assert.equal(state.customPath.value, 'D:\\PickedProject');

  // Tab switch resets drilldown context
  state.handleTabChange('dirs');
  await new Promise(r => setTimeout(r, 10));
  state.handleDrillDown({ id: 500, name: 'sub', relative_path: 'sub', kind: 'dir', size_bytes: 4000 });
  assert.equal(state.currentParentId.value, 500);
  assert.equal(state.breadcrumbs.value.length, 2);

  state.handleTabChange('large_files');
  await new Promise(r => setTimeout(r, 10));
  assert.equal(state.currentParentId.value, null);
  assert.equal(state.breadcrumbs.value.length, 1);
  const lastEntriesCall = apiCalls.filter(c => c.path.endsWith('/entries')).at(-1);
  assert.ok(lastEntriesCall.search.includes('kind=file'));
  assert.ok(!lastEntriesCall.search.includes('parent_id=500'), 'large_files must not inherit dirs drilldown parent_id');
});

test('SpaceExplorer handles 409 lock-busy execution retry without re-approving and keeps approval token in memory only', async () => {
  let approveCalls = 0;
  let execCalls = 0;
  const fetcher = async (url, options) => {
    const path = new URL(url, 'http://127.0.0.1').pathname;
    if (path.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
    if (path.endsWith('/volumes')) return { ok: true, json: async () => ({ volumes: [] }) };
    if (path.endsWith('/jobs/active')) return { ok: true, json: async () => ({ jobs: [] }) };
    if (path.endsWith('/sessions')) return { ok: true, json: async () => ({ sessions: [{ id: 's1', root_path: 'D:/work', total_files: 2, logical_bytes: 100 }] }) };
    if (path.endsWith('/overview')) return { ok: true, json: async () => ({ generation: 1, policy_revision: 1, units_count: 0 }) };
    if (path.endsWith('/units')) return { ok: true, json: async () => ({ units: [] }) };
    if (path.endsWith('/entries')) return { ok: true, json: async () => ({ items: [], next_cursor: null }) };
    if (path.endsWith('/draft')) return { ok: true, json: async () => ({ items: [], effective_items_count: 0, effective_bytes: 0 }) };
    if (path === '/api/v1/space/plans/plan_409/approval') {
      approveCalls++;
      return { ok: true, json: async () => ({ plan_id: 'plan_409', status: 'APPROVED', approval_token: 'mem-only-secret-tok' }) };
    }
    if (path === '/api/v1/space/plans/plan_409/execution-jobs') {
      execCalls++;
      const body = JSON.parse(options.body);
      assert.equal(body.approval_token, 'mem-only-secret-tok');
      if (execCalls === 1) {
        return { ok: false, status: 409, json: async () => ({ detail: '当前已有其他清理任务正在执行中，请等待完成' }) };
      }
      return { ok: true, json: async () => ({ job_id: 'job_exec_ok', status: 'COMPLETED', metrics: { plan_id: 'plan_409', items_success: 1 } }) };
    }
    if (path === '/api/v1/space/plans/plan_409') {
      return {
        ok: true,
        json: async () => ({
          id: 'plan_409',
          session_id: 's1',
          policy_revision: 1,
          status: execCalls >= 2 ? 'COMPLETED' : 'APPROVED',
          items: [{ node_id: 1, relative_path: 'a.tmp', size_bytes: 100, status: execCalls >= 2 ? 'MOVED_TO_TRASH' : 'PENDING' }],
        }),
      };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  const { state, mounted, values } = createExplorerHarness({ fetcher });
  for (const cb of mounted) await cb();
  await state.loadExistingSession({ id: 's1', root_path: 'D:/work', total_files: 2, logical_bytes: 100 });

  state.activePlan.value = { id: 'plan_409', session_id: 's1', policy_revision: 1, status: 'DRAFT', items: [] };
  state.showActionReview.value = true;

  // Attempt 1: approves, then hits 409 lock busy
  await state.handleExecutePlan();
  assert.equal(approveCalls, 1);
  assert.equal(execCalls, 1);
  assert.equal(state.hasApprovalToken.value, true);
  assert.equal(state.activePlan.value.status, 'APPROVED');
  for (const v of values.values()) {
    assert.ok(!String(v).includes('mem-only-secret-tok'), 'Approval token must NEVER be persisted in sessionStorage');
  }

  // Attempt 2: retries executePlan directly without calling approvePlan again
  await state.handleExecutePlan();
  assert.equal(approveCalls, 1, 'Must NOT call approvePlan again after 409 lock busy');
  assert.equal(execCalls, 2);
  assert.equal(state.hasApprovalToken.value, false);
  assert.equal(state.executionReceipts.value.length, 1);
});

test('SpaceExplorer preserves pointer on single 404 reconcile, handles lost approvePlan response via GET, and isolates late async mutations', async () => {
  let scanPosts = 0;
  let previewPosts = 0;
  let analysisPosts = 0;
  let execPosts = 0;
  let approvePosts = 0;
  let scanReconcileCalls = 0;
  const saveDecisionsCalls = [];

  let resolveSlowDetails;
  let resolveSlowExec;

  const fetcher = async (url, options) => {
    const path = new URL(url, 'http://127.0.0.1').pathname;
    const method = options.method || 'GET';
    if (path.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
    if (path.endsWith('/volumes')) return { ok: true, json: async () => ({ volumes: [] }) };
    if (path.endsWith('/jobs/active')) return { ok: true, json: async () => ({ jobs: [] }) };
    if (path.endsWith('/sessions') && method === 'GET') {
      return {
        ok: true,
        json: async () => ({
          sessions: [
            { id: 's1', root_path: 'D:/s1', total_files: 5, logical_bytes: 500 },
            { id: 's2', root_path: 'D:/s2', total_files: 3, logical_bytes: 300 },
          ],
        }),
      };
    }
    if (path.endsWith('/sessions') && method === 'POST') {
      return { ok: true, json: async () => ({ id: 's_scan', root_path: 'D:/new' }) };
    }
    if (path.endsWith('/scan-jobs')) {
      scanPosts++;
      const err = new Error('aborted');
      err.name = 'AbortError';
      throw err;
    }
    if (path.endsWith('/preview-jobs')) {
      previewPosts++;
      const err = new Error('aborted');
      err.name = 'AbortError';
      throw err;
    }
    if (path.endsWith('/analysis-jobs')) {
      analysisPosts++;
      const err = new Error('aborted');
      err.name = 'AbortError';
      throw err;
    }
    if (path.endsWith('/overview')) return { ok: true, json: async () => ({ generation: 1, policy_revision: 1, units_count: 0 }) };
    if (path.endsWith('/units')) return { ok: true, json: async () => ({ units: [] }) };
    if (path.endsWith('/entries')) return { ok: true, json: async () => ({ items: [], next_cursor: null }) };
    if (path.endsWith('/draft')) return { ok: true, json: async () => ({ items: [{ node_id: 10, relative_path: 'a.log', size_bytes: 100, status: 'VALID', effective: true }], effective_items_count: 1, effective_bytes: 100 }) };
    if (path.includes('/decisions')) {
      saveDecisionsCalls.push({ path, body: JSON.parse(options.body) });
      return { ok: true, json: async () => ({ items: [], effective_items_count: 0, effective_bytes: 0 }) };
    }
    if (path.includes('/nodes/77/details')) {
      return new Promise(resolve => {
        resolveSlowDetails = () => resolve({ ok: true, json: async () => ({ node_id: 77, name: 'late.txt', summary: 'LATE' }) });
      });
    }
    if (path === '/api/v1/space/plans/p_lost_app/approval') {
      approvePosts++;
      const err = new Error('aborted');
      err.name = 'AbortError';
      throw err;
    }
    if (path === '/api/v1/space/plans/p_lost_app') {
      return { ok: true, json: async () => ({ id: 'p_lost_app', session_id: 's1', policy_revision: 1, status: 'APPROVED', items: [] }) };
    }
    if (path === '/api/v1/space/plans/p_scope/approval') {
      return { ok: true, json: async () => ({ plan_id: 'p_scope', status: 'APPROVED', approval_token: 'tok-scope' }) };
    }
    if (path === '/api/v1/space/plans/p_scope/execution-jobs') {
      execPosts++;
      return { ok: true, json: async () => ({ job_id: 'job_slow_exec', status: 'RUNNING' }) };
    }
    if (path === '/api/v1/space/jobs/job_slow_exec') {
      return new Promise(resolve => {
        resolveSlowExec = () => resolve({ ok: true, json: async () => ({ id: 'job_slow_exec', status: 'COMPLETED', metrics: { plan_id: 'p_scope' } }) });
      });
    }
    if (path === '/api/v1/space/plans/p_scope') {
      return {
        ok: true,
        json: async () => ({
          id: 'p_scope',
          session_id: 's1',
          status: 'COMPLETED',
          items: [{ node_id: 10, relative_path: 'a.log', size_bytes: 100, status: 'MOVED_TO_TRASH' }],
        }),
      };
    }
    if (path.includes('/jobs/by-request/')) {
      if (path.includes('/sessions/s_scan/')) {
        scanReconcileCalls++;
        const reqIdFromUrl = path.split('/').pop();
        if (scanReconcileCalls === 1) {
          return { ok: false, status: 404, json: async () => ({ detail: 'Not found yet' }) };
        }
        return {
          ok: true,
          json: async () => ({
            id: 'job_scan_found',
            session_id: 's_scan',
            request_id: reqIdFromUrl,
            operation: 'scan',
            status: 'COMPLETED',
            metrics: {},
          }),
        };
      }
      return { ok: false, status: 404, json: async () => ({ detail: 'Not found' }) };
    }
    if (path === '/api/v1/space/sessions/s_scan') {
      return { ok: true, json: async () => ({ id: 's_scan', root_path: 'D:/new', policy_revision: 1 }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  const { state, mounted, values } = createExplorerHarness({ fetcher });
  for (const cb of mounted) await cb();

  // 1. Scan lost response saves scan pointer and blocks duplicate scan POST even if error banner dismissed
  state.customPath.value = 'D:/new';
  await state.startScan();
  assert.equal(scanPosts, 1);
  assert.ok(values.has('space_rec_scan'));
  state.errorMessage.value = ''; // Dismissing banner must NOT permit replay
  await state.startScan();
  assert.equal(scanPosts, 1, 'Second startScan must be blocked while scan pointer is unresolved');

  // Single 404 on GET reconcile MUST NOT clear pointer or claim confirmed remote absence
  await state.reconcilePointer('scan');
  assert.equal(values.has('space_rec_scan'), true, 'Single 404 must preserve unresolved scan pointer');
  assert.equal(state.unconfirmedMissingOps.value.has('scan'), true);
  await state.startScan();
  assert.equal(scanPosts, 1, 'Must remain locked after single 404');

  // Second GET reconcile finds authoritative COMPLETED job and clears pointer
  await state.reconcilePointer('scan');
  assert.equal(values.has('space_rec_scan'), false);

  // 2. Preview & Analysis lost responses gate duplicates until reconciled
  await state.loadExistingSession({ id: 's1', root_path: 'D:/s1' });
  await state.createPreviewPlan();
  assert.equal(previewPosts, 1);
  assert.ok(values.has('space_rec_preview'));
  state.errorMessage.value = '';
  await state.createPreviewPlan();
  assert.equal(previewPosts, 1, 'Second createPreviewPlan must be blocked while preview pointer is unresolved');

  await state.handleRequestAnalysis({ nodeId: 10, question: '', cloudMode: 'disabled' });
  assert.equal(analysisPosts, 1);
  assert.ok(values.has('space_rec_analysis'));
  await state.handleRequestAnalysis({ nodeId: 10, question: 'retry', cloudMode: 'disabled' });
  assert.equal(analysisPosts, 1, 'Duplicate analysis must be blocked while analysis pointer is unresolved');

  // 3. Lost approvePlan response queries authoritative plan via GET and surfaces APPROVED without token
  state.activePlan.value = { id: 'p_lost_app', session_id: 's1', policy_revision: 1, status: 'DRAFT', items: [] };
  await state.handleExecutePlan();
  assert.equal(approvePosts, 1);
  assert.equal(state.activePlan.value.status, 'APPROVED', 'Lost approvePlan must reconcile authoritative APPROVED status via GET');
  assert.equal(state.hasApprovalToken.value, false);
  await state.handleExecutePlan();
  assert.equal(approvePosts, 1, 'Must NOT call approvePlan again once plan is known APPROVED without memory token');

  // 4. Closing details prevents late response from mutating selectedNodeDetails
  const detailsPromise = state.selectNode({ id: 77, name: 'late.txt' });
  await new Promise(r => setTimeout(r, 5));
  state.closeDetails();
  resolveSlowDetails();
  await detailsPromise;
  assert.equal(state.selectedNode.value, null);
  assert.equal(state.selectedNodeDetails.value, null, 'Closed details must not be repopulated by late response');

  // 5. Switching scope mid-execution prevents finishExecutionFromPlan from touching s2 or deselecting on s2
  state.activePlan.value = { id: 'p_scope', session_id: 's1', policy_revision: 1, status: 'DRAFT', items: [] };
  const execPromise = state.handleExecutePlan();
  await new Promise(r => setTimeout(r, 15));
  await state.loadExistingSession({ id: 's2', root_path: 'D:/s2' });
  assert.equal(state.session.value.id, 's2');
  resolveSlowExec();
  await execPromise;
  assert.equal(execPosts, 1);
  assert.equal(state.session.value.id, 's2');
  assert.equal(state.activePlan.value, null, 'Finished s1 execution must not overwrite s2 activePlan');
  assert.ok(saveDecisionsCalls.every(c => c.path.includes('/sessions/s1/decisions')), 'Post-execution deselect must target owning session s1, never s2');
});

test('Converged project derived directories, server-side unit filtering, and physical allocated bytes render accurately', async () => {
  // 1. SpaceOverview renders physical allocated_bytes alongside logical_bytes
  const { renderHtml: renderOverview } = compileAndMountSfc('SpaceOverview.vue', {
    overview: {
      coverage_status: 'COMPLETE',
      logical_bytes: 38117834752,
      allocated_bytes: 393216,
      total_files: 6,
      total_dirs: 1,
      units_count: 2,
    },
    session: { created_at: '2026-11-26T00:00:00Z' },
    isScanning: false,
  });
  const ovHtml = await renderOverview();
  assert.ok(ovHtml.includes('实际分配量'));
  assert.ok(ovHtml.includes('384.00 KiB') || ovHtml.includes('384 KiB'));

  // 2. FileDetails highlights sparse/low physical allocation
  const { renderHtml: renderDetails } = compileAndMountSfc('FileDetails.vue', {
    node: { id: 9, name: 'sparse.dat', relative_path: 'sparse.dat', kind: 'file', size_bytes: 1073741824 },
    nodeDetails: {
      node_id: 9,
      relative_path: 'sparse.dat',
      kind: 'file',
      size_bytes: 1073741824,
      allocated_bytes: 65536,
      summary: '稀疏测试文件。',
      recommendation: 'NEEDS_REVIEW',
      facts: [{ id: 'E1', text: '逻辑 1 GiB，实占 64 KiB' }],
    },
    isLoadingDetails: false,
    isAnalyzing: false,
    cloudAuthorized: false,
    isInDraft: false,
    savedDecision: null,
  });
  const detHtml = await renderDetails();
  assert.ok(detHtml.includes('磁盘分配'));
  assert.ok(detHtml.includes('(低实占)'));

  // 3. FileTable renders converged project derived pill, expands subrows, and displays sparse subline
  const { renderHtml: renderTable, setupState: tableState, events: tableEvents } = compileAndMountSfc('FileTable.vue', {
    activeTab: 'units',
    units: [
      {
        id: 1,
        node_id: 100,
        name: 'agentsight',
        relative_path: 'agentsight',
        category: 'project',
        logical_bytes: 6979321856,
        allocated_bytes: 6979321856,
        derived_logical_bytes: 6945767424,
        derived_units: [
          { id: 2, node_id: 101, name: 'target', relative_path: 'agentsight/target', category: 'cache', logical_bytes: 6945767424, file_count: 12274 },
        ],
      },
      {
        id: 3,
        node_id: 200,
        name: 'sparse_cache',
        relative_path: 'sparse_cache',
        category: 'cache',
        logical_bytes: 104857600,
        allocated_bytes: 65536,
      },
    ],
    entries: [],
    selectedNode: null,
    draftNodeIds: new Set(),
    nextCursor: null,
    hasMoreUnits: false,
    totalUnitsCount: 3,
    filteredUnitsTotal: 2,
    topLevelUnitsCount: 2,
    unitCategoryCounts: { project: 1, cache: 2, venv: 5 },
    serverUnitSearch: true,
    scopeLogicalBytes: 8000000000,
    currentDirLogicalBytes: null,
    isLoadingList: false,
    filterText: '',
    unitCategoryFilter: 'all',
    dirKindFilter: 'all',
    breadcrumbs: [{ id: null, name: '根目录', relative_path: '' }],
    hasDraft: false,
  });

  let tblHtml = await renderTable();
  assert.ok(tblHtml.includes('虚拟环境 (5)'), 'Must render full-session category counts from backend');
  assert.ok(tblHtml.includes('派生项 1'));
  assert.ok(tblHtml.includes('仅选派生项'));
  assert.ok(tblHtml.includes('实占'), 'Must show allocated subline when allocation diverges from logical size');

  // Expand project row -> reveals nested target row
  tableState.toggleProjectExpand(
    { node_id: 100, derived_units: [{ node_id: 101, relative_path: 'agentsight/target' }] },
    { stopPropagation() {} }
  );
  tblHtml = await renderTable();
  assert.ok(tblHtml.includes('derived-subrow'));
  assert.ok(tblHtml.includes('agentsight/target'));

  // Clicking 仅选派生项 emits toggle-derived-group with derived node only (not parent project 100)
  tableState.handleToggleDerivedGroup(
    {
      node_id: 100,
      derived_units: [{ id: 2, node_id: 101, name: 'target', relative_path: 'agentsight/target', category: 'cache', logical_bytes: 6945767424 }],
    },
    { stopPropagation() {} }
  );
  const derivedEvent = tableEvents.find(e => e[0] === 'toggle-derived-group');
  assert.ok(derivedEvent);
  assert.deepEqual(derivedEvent[1].map(n => n.id), [101]);

  // 4. SpaceExplorer wires server-side category & q params and toggleDerivedGroup decision mutation
  const unitRequests = [];
  const decisionBodies = [];
  const fetcher = async (url, options = {}) => {
    const parsed = new URL(url, 'http://127.0.0.1');
    const path = parsed.pathname;
    if (path.endsWith('/session')) return { ok: true, json: async () => ({ session_token: 'tok' }) };
    if (path.endsWith('/volumes')) return { ok: true, json: async () => ({ volumes: [] }) };
    if (path.endsWith('/jobs/active')) return { ok: true, json: async () => ({ jobs: [] }) };
    if (path.endsWith('/sessions')) return { ok: true, json: async () => ({ sessions: [{ id: 's1', root_path: 'D:/', total_files: 10, logical_bytes: 1000 }] }) };
    if (path.endsWith('/overview')) return { ok: true, json: async () => ({ generation: 1, policy_revision: 1, units_count: 60 }) };
    if (path.endsWith('/units')) {
      unitRequests.push(parsed.search);
      return {
        ok: true,
        json: async () => ({
          units: [{ id: 1, node_id: 55, relative_path: 'my_ai_brain/.venv', category: 'venv', logical_bytes: 5664766305 }],
          total_count: 1,
          top_level_count: 10,
          category_counts: { venv: 38, project: 10 },
          converged: false,
        }),
      };
    }
    if (path.endsWith('/draft')) return { ok: true, json: async () => ({ items: [], effective_items_count: 0, effective_bytes: 0 }) };
    if (path.endsWith('/decisions')) {
      const body = JSON.parse(options.body);
      decisionBodies.push(body);
      return {
        ok: true,
        json: async () => ({
          items: body.action === 'select' ? body.node_ids.map(id => ({ node_id: id, relative_path: 'p/target', size_bytes: 500, status: 'VALID', effective: true })) : [],
          effective_items_count: body.action === 'select' ? body.node_ids.length : 0,
          effective_bytes: body.action === 'select' ? 500 : 0,
        }),
      };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  const { state, mounted } = createExplorerHarness({ fetcher });
  for (const cb of mounted) await cb();
  await state.loadExistingSession({ id: 's_conv', root_path: 'D:/work', total_files: 10, logical_bytes: 1000, units_count: 2 });

  assert.ok(unitRequests[0].includes('converge_projects=true'));
  state.handleUnitCategoryChange('venv');
  await new Promise(r => setTimeout(r, 10));
  assert.ok(unitRequests.at(-1).includes('category=venv'));

  state.handleFilterTextChange('ai_brain');
  await new Promise(r => setTimeout(r, 10));
  assert.ok(unitRequests.at(-1).includes('q=ai_brain'));

  await state.toggleDerivedGroup([{ id: 301 }, { id: 302 }]);
  assert.deepEqual(decisionBodies[0].node_ids, [301, 302]);
  assert.equal(decisionBodies[0].action, 'select');

  // 5. Server-side entry search & mtime_asc sort on large_files + completed ActionReview recycle bin button
  const entryQueries = [];
  let openedBin = 0;
  const origFetcher = state.spaceApi._fetcher;
  state.spaceApi._fetcher = async (url, opts) => {
    const parsed = new URL(url, 'http://127.0.0.1');
    if (parsed.pathname.endsWith('/entries')) {
      entryQueries.push(parsed.search);
      return { ok: true, json: async () => ({ items: [], next_cursor: null }) };
    }
    if (parsed.pathname.endsWith('/recycle-bin/open')) {
      openedBin += 1;
      return { ok: true, json: async () => ({ opened: true }) };
    }
    return origFetcher(url, opts);
  };

  state.handleTabChange('large_files');
  await new Promise(r => setTimeout(r, 10));
  state.handleEntrySortChange('mtime_asc');
  await new Promise(r => setTimeout(r, 10));
  assert.ok(entryQueries.at(-1).includes('sort=mtime_asc'));

  state.handleFilterTextChange('.iso');
  await new Promise(r => setTimeout(r, 10));
  assert.ok(entryQueries.at(-1).includes('q=.iso'));

  await state.handleOpenRecycleBin();
  assert.equal(openedBin, 1);

  const { renderHtml: renderDoneReview } = compileAndMountSfc('ActionReview.vue', {
    visible: true,
    plan: { id: 'p_done', status: 'COMPLETED', total_items: 1, total_bytes: 1024, policy_revision: 1, expires_at: new Date().toISOString(), items: [] },
    isExecuting: false,
    receipts: [{ node_id: 1, relative_path: 'old.iso', size_bytes: 1024, status: 'MOVED_TO_TRASH', receipt: { destination: 'windows_recycle_bin:D:' } }],
    executionSummary: { moved_to_trash_bytes: 1024, items_success: 1, items_failed: 0, items_unknown: 0 },
    hasApprovalToken: false,
    executionRecoveryPending: false,
  });
  const doneHtml = await renderDoneReview();
  assert.ok(doneHtml.includes('打开系统回收站'));
});
