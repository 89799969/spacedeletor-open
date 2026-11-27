<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue';
import { isTauri, invoke } from '@tauri-apps/api/core';
import { SpaceApi } from '../space-api.js';
import { SpaceTaskRunner } from '../space-task.js';
import { WorkspaceApi } from '../workspace-api.js';

import AppIcon from './AppIcon.vue';
import ScopeBar from './ScopeBar.vue';
import SpaceOverview from './SpaceOverview.vue';
import FileTable from './FileTable.vue';
import FileDetails from './FileDetails.vue';
import DecisionBar from './DecisionBar.vue';
import ActionReview from './ActionReview.vue';
import { basenameFromPath, isDescendantPath } from '../utils/format.js';

const props = defineProps({
  workspaceApi: {
    type: Object,
    default: null,
  },
});

const UNITS_PAGE_SIZE = 50;
const native = isTauri();
const connectionOk = ref(true);

const spaceApi = new SpaceApi({
  ...(props.workspaceApi ? { workspaceApi: props.workspaceApi } : {}),
  ...(native ? { resolveBase: () => invoke('workspace_backend') } : { base: '/api/v1/space' }),
  onConnection: (ok) => {
    connectionOk.value = Boolean(ok);
  },
});

const taskRunner = new SpaceTaskRunner(spaceApi, {
  onStatus: (job) => {
    currentJob.value = job;
  },
});

// State: Scope & Environment
const volumes = ref([]);
const selectedRoot = ref('');
const customPath = ref('');
const scanMode = ref('full_metadata'); // 'full_metadata' | 'experiment_pruned'
const cloudAuthorized = ref(false); // Default OFF
const savedSessions = ref([]);
const isLoadingSessions = ref(false);
const sessionsError = ref('');
const deletingSessionId = ref(null);
const loadingSessionId = ref(null);
const session = ref(null);
const overview = ref(null);
const policyRevision = ref(1);
const selectorOpen = ref(false);

// State: Jobs & Progress
const currentJob = ref(null);
const activeJobs = ref([]);
const conflictJob = ref(null);
const isCancelling = ref(false);
const scanStartTime = ref(null);
const elapsedSeconds = ref(0);
let timerInterval = null;

// State: Navigation & Tables
const entries = ref([]);
const units = ref([]);
const hasMoreUnits = ref(false);
const unitsTotalFiltered = ref(null);
const unitsTopLevelCount = ref(null);
const unitsCategoryCounts = ref(null);
const unitsServerFiltered = ref(false);
const isLoadingUnits = ref(false);
const isLoadingEntries = ref(false);
const isLoadingList = computed(() => isLoadingUnits.value || isLoadingEntries.value);
const activeTab = ref('units'); // 'units' | 'large_files' | 'dirs'
const unitCategoryFilter = ref('all');
const dirKindFilter = ref('all'); // 'all' | 'dir'
const entrySortBy = ref('size_desc'); // 'size_desc' | 'mtime_asc'
const filterText = ref('');
const nextCursor = ref(null);
const currentParentId = ref(null);
const breadcrumbs = ref([{ id: null, name: '根目录', relative_path: '', size_bytes: null }]);

let entriesRequestToken = 0;
let unitsRequestToken = 0;
let activeScopeToken = 0;
let entriesAbortController = null;
let unitsAbortController = null;
let detailsAbortController = null;
let filterDebounceTimer = null;

// Lightweight LRU cache for node details (max 50 entries; invalidated on analysis/decision/scope change)
const DETAILS_CACHE_MAX = 50;
const detailsCache = new Map();

function detailCacheKey(sessionId, nodeId) {
  const gen = overview.value?.generation ?? 0;
  return `${sessionId}:${gen}:${nodeId}`;
}

function getCachedDetails(sessionId, nodeId) {
  const key = detailCacheKey(sessionId, nodeId);
  if (!detailsCache.has(key)) return null;
  const val = detailsCache.get(key);
  detailsCache.delete(key);
  detailsCache.set(key, val);
  return val;
}

function setCachedDetails(sessionId, nodeId, details) {
  if (!details) return;
  const key = detailCacheKey(sessionId, nodeId);
  if (detailsCache.has(key)) detailsCache.delete(key);
  detailsCache.set(key, details);
  if (detailsCache.size > DETAILS_CACHE_MAX) {
    const oldest = detailsCache.keys().next().value;
    detailsCache.delete(oldest);
  }
}

function invalidateDetailsCache(sessionId = null, nodeId = null) {
  if (sessionId && nodeId != null) {
    detailsCache.delete(detailCacheKey(sessionId, nodeId));
  } else {
    detailsCache.clear();
  }
}

function abortInFlightQueries() {
  if (filterDebounceTimer) {
    clearTimeout(filterDebounceTimer);
    filterDebounceTimer = null;
  }
  if (entriesAbortController) {
    entriesAbortController.abort();
    entriesAbortController = null;
  }
  if (unitsAbortController) {
    unitsAbortController.abort();
    unitsAbortController = null;
  }
  if (detailsAbortController) {
    detailsAbortController.abort();
    detailsAbortController = null;
  }
}

// State: Details & Content Understanding
const selectedNode = ref(null);
const selectedNodeDetails = ref(null);
const isLoadingDetails = ref(false);
const isAnalyzing = ref(false);
let activeDetailsReqToken = 0;

// State: Decisions & Draft
const draftItems = ref([]);
const draftNodeIds = ref(new Set());
const draftEffectiveCount = ref(0);
const draftEffectiveBytes = ref(0);
const savedDecisionsMap = ref(new Map()); // nodeId -> 'keep_once' | 'keep_path'

// State: Plan, Approval (memory-only), Verification Budget & Action Review
const lastPreviewBudgetIssue = ref(null);
const activePlan = ref(null);
const isPreparingPlan = ref(false);
const isExecuting = ref(false);
const showActionReview = ref(false);
const executionReceipts = ref([]);
const executionSummary = ref(null);
const hasApprovalToken = ref(false);
const executionRecoveryPending = ref(false);
let inMemoryApproval = null; // { planId, token, policyRevision } — memory-only, never persisted

// State: Unresolved durable pointers (never cleared by dismissing a banner)
const unresolvedPointers = ref({
  scan: null,
  analysis: null,
  preview: null,
  execution: null,
});
const unconfirmedMissingOps = ref(new Set()); // Ops where GET reconciliation checked and got 404/unconfirmed
const isReconciling = ref(false);

// Messages
const errorMessage = ref('');
const statusMessage = ref('');

// Computed
const activeRootPath = computed(() => {
  return (customPath.value.trim() || selectedRoot.value || '').trim();
});

const activeVolume = computed(() => {
  const root = activeRootPath.value;
  if (!root) return null;
  const upper = root.toUpperCase();
  return volumes.value.find(v => upper.startsWith(v.drive.toUpperCase())) || null;
});

const isScanning = computed(() => {
  return isCancelling.value || Boolean(
    currentJob.value && ['RUNNING', 'PAUSED', 'PAUSING', 'QUEUED', 'CANCELLING'].includes(currentJob.value.status)
  );
});

const scanSpeed = computed(() => {
  if (!elapsedSeconds.value || elapsedSeconds.value <= 0) return 0;
  const entriesCount = currentJob.value?.metrics?.entries_enumerated || 0;
  return Math.round(entriesCount / elapsedSeconds.value);
});

const currentDirLogicalBytes = computed(() => {
  if (activeTab.value !== 'dirs') return null;
  const last = breadcrumbs.value[breadcrumbs.value.length - 1];
  if (last && typeof last.size_bytes === 'number' && last.size_bytes > 0) {
    return last.size_bytes;
  }
  return overview.value?.logical_bytes ?? null;
});

const subsumedDraftIds = computed(() => {
  const subsumed = new Set();
  for (const item of draftItems.value) {
    if (item.subsumed_by != null || (item.effective === false && item.status === 'VALID')) {
      subsumed.add(item.id);
    }
  }
  if (subsumed.size > 0) return subsumed;
  for (const a of draftItems.value) {
    for (const b of draftItems.value) {
      if (a.id === b.id) continue;
      if (isDescendantPath(a.relative_path, b.relative_path)) {
        subsumed.add(b.id);
      }
    }
  }
  return subsumed;
});

const totalDraftBytes = computed(() => draftEffectiveBytes.value);

const previewNodeIds = computed(() => draftItems.value
  .filter(item => !['MISSING', 'STALE_REPLACED', 'STALE_GENERATION'].includes(item.status))
  .map(item => item.id || item.node_id));
const previewGeneration = computed(() => overview.value?.generation || 1);
const previewSelectionKey = computed(() => JSON.stringify([
  session.value?.id, previewGeneration.value, policyRevision.value,
  [...previewNodeIds.value].sort((a, b) => a - b),
]));
const previewBudgetIssue = computed(() => lastPreviewBudgetIssue.value?.selectionKey === previewSelectionKey.value
  ? lastPreviewBudgetIssue.value
  : null);

const activeUnresolvedList = computed(() => {
  // Never nag the user with recovery banners while a normal operation is actively running.
  if (isScanning.value || isAnalyzing.value || isPreparingPlan.value || isExecuting.value) {
    return [];
  }
  const previewPtr = unresolvedPointers.value.preview;
  const execPtr = unresolvedPointers.value.execution;
  const entries = [];
  if (previewPtr) entries.push({
    op: 'preview',
    message: '上次计划核验状态待确认',
    ptr: previewPtr,
  });
  if (execPtr) entries.push({
    op: 'execution',
    message: '上次清理操作未确认完成，点击同步最新结果',
    ptr: execPtr,
  });
  return entries;
});

// Timer
function startTimer() {
  stopTimer();
  scanStartTime.value = Date.now();
  elapsedSeconds.value = 0;
  timerInterval = setInterval(() => {
    elapsedSeconds.value = Math.floor((Date.now() - scanStartTime.value) / 1000);
  }, 1000);
}

function stopTimer() {
  if (timerInterval) {
    clearInterval(timerInterval);
    timerInterval = null;
  }
}

// Memory-only approval helpers
function setInMemoryApproval(planId, token, rev) {
  inMemoryApproval = token ? { planId, token, policyRevision: rev } : null;
  hasApprovalToken.value = Boolean(inMemoryApproval && activePlan.value?.id === planId);
}

function clearInMemoryApproval() {
  inMemoryApproval = null;
  hasApprovalToken.value = false;
}

function syncApprovalFlag() {
  hasApprovalToken.value = Boolean(
    inMemoryApproval &&
    activePlan.value &&
    inMemoryApproval.planId === activePlan.value.id &&
    inMemoryApproval.token
  );
}

// Recovery Pointers (never store approval tokens or secrets)
function readRecoveryPointer(key) {
  try {
    const raw = sessionStorage.getItem(`space_rec_${key}`);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function syncUnresolvedPointers() {
  unresolvedPointers.value = {
    scan: readRecoveryPointer('scan'),
    analysis: readRecoveryPointer('analysis'),
    preview: readRecoveryPointer('preview'),
    execution: readRecoveryPointer('execution'),
  };
}

function saveRecoveryPointer(key, data) {
  try {
    sessionStorage.setItem(`space_rec_${key}`, JSON.stringify(data));
  } catch {}
  if (key in unresolvedPointers.value) {
    unresolvedPointers.value = { ...unresolvedPointers.value, [key]: data };
  }
}

function clearRecoveryPointer(key) {
  try {
    sessionStorage.removeItem(`space_rec_${key}`);
  } catch {}
  if (key in unresolvedPointers.value) {
    unresolvedPointers.value = { ...unresolvedPointers.value, [key]: null };
  }
  if (unconfirmedMissingOps.value.has(key)) {
    const next = new Set(unconfirmedMissingOps.value);
    next.delete(key);
    unconfirmedMissingOps.value = next;
  }
}

function clearMatchingRecoveryPointer(key, expectedRequestId) {
  const current = readRecoveryPointer(key);
  if (!current) {
    clearRecoveryPointer(key);
    return;
  }
  if (!expectedRequestId || current.requestId === expectedRequestId) {
    clearRecoveryPointer(key);
  }
}

// Native Folder Picker
async function pickWorkspaceFolder() {
  if (!native) return;
  try {
    const picked = await invoke('pick_workspace_folder');
    if (typeof picked === 'string' && picked.trim()) {
      customPath.value = picked.trim();
    }
  } catch (err) {
    errorMessage.value = `打开系统目录选择器失败: ${err?.message || String(err)}`;
  }
}

// Environment & Sessions
async function loadVolumes() {
  try {
    const res = await spaceApi.listVolumes();
    volumes.value = res.volumes || [];
    if (volumes.value.length > 0 && !selectedRoot.value) {
      selectedRoot.value = volumes.value[0].drive;
    }
  } catch (err) {
    errorMessage.value = `加载卷列表失败: ${err.message}`;
  }
}

async function checkActiveJobs() {
  try {
    const res = await spaceApi.getActiveJobs();
    activeJobs.value = res.jobs || [];
    const running = activeJobs.value.find(j => ['RUNNING', 'QUEUED', 'PAUSED', 'PAUSING', 'CANCELLING'].includes(j.status));
    if (running && !isScanning.value) {
      conflictJob.value = running;
    } else if (!running) {
      conflictJob.value = null;
    }
  } catch {
    // Ignore transient polling failure
  }
}

async function loadSavedSessions() {
  isLoadingSessions.value = true;
  sessionsError.value = '';
  try {
    const res = await spaceApi.listSessions();
    savedSessions.value = (res.sessions || []).filter(s => s.total_files > 0 || s.logical_bytes > 0);
  } catch (err) {
    sessionsError.value = err?.message || '读取历史扫描记录失败，请稍后重试。';
  } finally {
    isLoadingSessions.value = false;
  }
}

async function refreshEnvironment() {
  errorMessage.value = '';
  await Promise.all([loadVolumes(), checkActiveJobs(), loadSavedSessions()]);
}

function resetScope({ preservePointers = false, preserveMessages = false } = {}) {
  abortInFlightQueries();
  invalidateDetailsCache();
  ++activeScopeToken;
  ++activeDetailsReqToken;
  ++entriesRequestToken;
  ++unitsRequestToken;

  selectedNode.value = null;
  selectedNodeDetails.value = null;
  isLoadingDetails.value = false;
  isAnalyzing.value = false;

  overview.value = null;
  selectorOpen.value = false;
  cloudAuthorized.value = false;

  if (!preserveMessages) {
    statusMessage.value = '';
    errorMessage.value = '';
  }

  draftItems.value = [];
  draftNodeIds.value = new Set();
  draftEffectiveCount.value = 0;
  draftEffectiveBytes.value = 0;
  savedDecisionsMap.value.clear();

  activePlan.value = null;
  showActionReview.value = false;
  executionReceipts.value = [];
  executionSummary.value = null;
  executionRecoveryPending.value = false;
  clearInMemoryApproval();

  policyRevision.value = 1;
  entries.value = [];
  units.value = [];
  hasMoreUnits.value = false;
  unitsTotalFiltered.value = null;
  unitsTopLevelCount.value = null;
  unitsCategoryCounts.value = null;
  unitsServerFiltered.value = false;
  filterText.value = '';
  unitCategoryFilter.value = 'all';
  dirKindFilter.value = 'all';
  entrySortBy.value = 'size_desc';
  nextCursor.value = null;
  currentParentId.value = null;
  breadcrumbs.value = [{ id: null, name: '根目录', relative_path: '', size_bytes: null }];

  // Only clear completed receipt pointer on scope switch; unresolved lost-response pointers remain protected!
  if (!preservePointers) {
    clearRecoveryPointer('last_completed_plan');
  }
  syncUnresolvedPointers();
}

async function hydrateSessionWorkspace(targetSession, scopeToken) {
  const sessionId = targetSession.id;
  const ov = await spaceApi.getOverview(sessionId);
  if (scopeToken !== activeScopeToken || session.value?.id !== sessionId) return;
  overview.value = ov;
  if (ov?.policy_revision) {
    policyRevision.value = ov.policy_revision;
  }
  breadcrumbs.value = [{
    id: null,
    name: '根目录',
    relative_path: '',
    size_bytes: ov?.logical_bytes ?? null,
  }];
  await Promise.all([
    loadUnits({ offset: 0, append: false, scopeToken }),
    loadEntries(null, { scopeToken }),
    loadDraft(scopeToken),
  ]);
}

async function loadExistingSession(sessionItem, { preservePointers = false, preserveMessages = false } = {}) {
  if (!sessionItem || loadingSessionId.value === sessionItem.id) return;
  loadingSessionId.value = sessionItem.id;
  resetScope({ preservePointers, preserveMessages });
  const scopeToken = activeScopeToken;

  if (!preserveMessages) {
    errorMessage.value = '';
    statusMessage.value = `正在载入分析记录 (${sessionItem.root_path})...`;
  }
  try {
    session.value = sessionItem;
    policyRevision.value = sessionItem.policy_revision || 1;
    await hydrateSessionWorkspace(sessionItem, scopeToken);
    if (scopeToken !== activeScopeToken) return;
    if (!preserveMessages) {
      statusMessage.value = `已载入分析记录：${sessionItem.root_path}`;
    }
  } catch (err) {
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `载入历史数据失败: ${err.message}`;
    }
  } finally {
    if (loadingSessionId.value === sessionItem.id) {
      loadingSessionId.value = null;
    }
  }
}

async function runRecognitionOnExisting(sessionItem) {
  if (!sessionItem) return;
  resetScope();
  const scopeToken = activeScopeToken;
  const sessionId = sessionItem.id;
  errorMessage.value = '';
  statusMessage.value = '正在基于已有元数据聚合识别用途单元...';
  try {
    session.value = sessionItem;
    policyRevision.value = sessionItem.policy_revision || 1;
    const recJob = await spaceApi.startRecognitionJob(sessionId, `rec_${Date.now()}`, 'semantic_boundary');
    if (scopeToken !== activeScopeToken || session.value?.id !== sessionId) return;
    currentJob.value = recJob;
    startTimer();
    const completedRec = await taskRunner.runJob(Promise.resolve(recJob));
    stopTimer();
    currentJob.value = null;
    if (scopeToken !== activeScopeToken || session.value?.id !== sessionId) return;

    if (completedRec?.status === 'COMPLETED') {
      statusMessage.value = '用途单元识别完成。';
    } else if (completedRec?.cancelUncertain) {
      errorMessage.value = completedRec.error?.message || '取消指令未确认，请刷新查看后台任务状态。';
    } else {
      errorMessage.value = `用途识别未完全成功 (${completedRec?.status || 'UNKNOWN'})`;
    }
    await hydrateSessionWorkspace(sessionItem, scopeToken);
    await loadSavedSessions();
  } catch (err) {
    isCancelling.value = false;
    stopTimer();
    currentJob.value = null;
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `启动用途识别失败: ${err.message}`;
    }
  }
}

async function viewSessionPlans(sessionItem) {
  if (!sessionItem) return;
  errorMessage.value = '';
  try {
    const res = await spaceApi.listSessionPlans(sessionItem.id);
    const plans = res?.plans || [];
    if (plans.length === 0) {
      statusMessage.value = '该扫描记录暂无历史处理回执。';
      return;
    }
    const latest = plans[0];
    clearInMemoryApproval();
    executionRecoveryPending.value = latest.status === 'EXECUTING';
    applyPlanReceipts(latest, {});
    showActionReview.value = true;
  } catch (err) {
    errorMessage.value = `读取历史处理记录失败: ${err.message}`;
  }
}

async function deleteExistingSession(sessionItem) {
  if (!sessionItem || deletingSessionId.value === sessionItem.id) return;
  deletingSessionId.value = sessionItem.id;
  errorMessage.value = '';
  try {
    await spaceApi.deleteSession(sessionItem.id);
    savedSessions.value = savedSessions.value.filter(s => s.id !== sessionItem.id);
    if (session.value?.id === sessionItem.id) {
      resetScope();
      session.value = null;
    }
    statusMessage.value = `已删除 ${sessionItem.root_path} 的本地扫描记录（未改动磁盘文件）。`;
    await loadSavedSessions();
  } catch (err) {
    errorMessage.value = `删除历史记录失败: ${err.message}`;
  } finally {
    if (deletingSessionId.value === sessionItem.id) {
      deletingSessionId.value = null;
    }
  }
}

// Scanning Flow (gates on unresolved scan pointer and persists pointer before POST)
async function startScan() {
  const existingScanPtr = readRecoveryPointer('scan');
  if (existingScanPtr) {
    errorMessage.value = '存在未确认状态的扫描请求，请先点击「查询原任务状态 (GET)」对账后再决定是否发起新扫描。';
    syncUnresolvedPointers();
    return;
  }

  const root = activeRootPath.value;
  if (!root) {
    errorMessage.value = '请选择或输入扫描根目录';
    return;
  }

  resetScope();
  const scopeToken = activeScopeToken;
  conflictJob.value = null;
  statusMessage.value = '正在创建分析会话...';

  const scanReqId = `scan_${Date.now()}`;
  let createdSession = null;

  try {
    const reqId = `req_${Date.now()}`;
    createdSession = await spaceApi.createSession(reqId, root);
    if (scopeToken !== activeScopeToken) return;
    session.value = createdSession;

    statusMessage.value = `正在执行${scanMode.value === 'full_metadata' ? '完整元数据扫描' : '快速剪枝扫描'}...`;
    startTimer();

    // Save durable non-secret scan recovery pointer BEFORE POST startScanJob
    saveRecoveryPointer('scan', {
      sessionId: createdSession.id,
      requestId: scanReqId,
      rootPath: createdSession.root_path || root,
    });

    const scanJob = await spaceApi.startScanJob(createdSession.id, scanReqId, scanMode.value);
    const actualScanJobId = scanJob?.job_id || scanJob?.id;
    if (actualScanJobId) {
      saveRecoveryPointer('scan', {
        sessionId: createdSession.id,
        requestId: scanReqId,
        rootPath: createdSession.root_path || root,
        jobId: actualScanJobId,
      });
    }

    if (scopeToken !== activeScopeToken || session.value?.id !== createdSession.id) return;
    currentJob.value = scanJob;

    const completedScan = await taskRunner.runJob(Promise.resolve(scanJob));
    isCancelling.value = false;
    if (scopeToken !== activeScopeToken || session.value?.id !== createdSession.id) {
      if (completedScan && ['COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED'].includes(completedScan.status)) {
        clearMatchingRecoveryPointer('scan', scanReqId);
      }
      return;
    }

    if (!completedScan || completedScan.status !== 'COMPLETED') {
      stopTimer();
      currentJob.value = null;
      if (completedScan?.cancelUncertain || completedScan?.status === 'UNKNOWN') {
        errorMessage.value = completedScan.error?.message || '扫描或取消状态未确认，保留原请求指针，请使用 GET 查询状态。';
      } else {
        clearMatchingRecoveryPointer('scan', scanReqId);
        const wasCancelled = completedScan?.status === 'CANCELLED';
        statusMessage.value = wasCancelled ? '扫描已取消。' : `扫描已结束 (${completedScan?.status || 'UNKNOWN'})。`;
      }
      await checkActiveJobs();
      await loadSavedSessions();
      return;
    }

    clearMatchingRecoveryPointer('scan', scanReqId);

    // Open workspace immediately after metadata enumeration so user can inspect large files/dirs right away
    activeTab.value = 'large_files';
    await hydrateSessionWorkspace(createdSession, scopeToken);
    await loadSavedSessions();
    if (scopeToken !== activeScopeToken || session.value?.id !== createdSession.id) {
      stopTimer();
      currentJob.value = null;
      return;
    }

    // Run semantic boundary recognition without blocking workspace browsing
    statusMessage.value = '已展示大文件与目录结构，后台正在识别用途单元...';
    try {
      const recJob = await spaceApi.startRecognitionJob(createdSession.id, `rec_${Date.now()}`, 'semantic_boundary');
      if (scopeToken !== activeScopeToken || session.value?.id !== createdSession.id) return;
      currentJob.value = recJob;
      const completedRec = await taskRunner.runJob(Promise.resolve(recJob));
      if (completedRec?.status === 'FAILED') {
        errorMessage.value = `用途聚合异常: ${completedRec?.error?.message || '未知错误'}，已保留基础列表数据。`;
      }
    } catch (recErr) {
      errorMessage.value = `用途聚合触发失败: ${recErr.message}，已保留基础列表数据。`;
    }

    stopTimer();
    currentJob.value = null;
    if (scopeToken !== activeScopeToken || session.value?.id !== createdSession.id) return;

    const refreshedOv = await spaceApi.getOverview(createdSession.id).catch(() => null);
    if (scopeToken !== activeScopeToken || session.value?.id !== createdSession.id) return;
    if (refreshedOv) {
      overview.value = refreshedOv;
      if (refreshedOv.units_count > 0) {
        await loadUnits({ offset: 0, append: false, scopeToken });
      }
    }
    await loadSavedSessions();
    if (!errorMessage.value) {
      statusMessage.value = '空间扫描与用途识别完成。';
    }
  } catch (err) {
    isCancelling.value = false;
    stopTimer();
    currentJob.value = null;
    // If failed synchronously with HTTP 400/409 (e.g. concurrency limit) BEFORE job created, clear pointer;
    // On timeout / network / 403 / 5xx, KEEP scan pointer for GET-only reconciliation!
    if (createdSession && err.status && err.status >= 400 && err.status < 500 && err.status !== 403) {
      clearMatchingRecoveryPointer('scan', scanReqId);
    }
    if (scopeToken !== activeScopeToken) return;
    if (err.message && err.message.includes('并发扫描任务数已达上限')) {
      errorMessage.value = '检测到后台已有扫描任务正在进行，请连接或终止后再试。';
      await checkActiveJobs();
    } else {
      errorMessage.value = `扫描出错: ${err.message}`;
    }
  } finally {
    stopTimer();
  }
}

async function pauseScan() {
  try {
    await taskRunner.pause();
    statusMessage.value = '任务已暂停';
  } catch (err) {
    errorMessage.value = `暂停失败: ${err.message}`;
  }
}

async function resumeScan() {
  try {
    await taskRunner.resume();
    statusMessage.value = '任务已恢复';
  } catch (err) {
    errorMessage.value = `恢复失败: ${err.message}`;
  }
}

async function cancelScan() {
  if (isCancelling.value) return;
  const cancellingPreview = currentJob.value?.operation === 'preview';
  isCancelling.value = true;
  statusMessage.value = '正在向服务发送取消请求...';
  try {
    const res = await taskRunner.cancel();
    // The preview owner clears its own recovery record and busy state after polling ends.
    if (cancellingPreview) return;
    if (res?.cancelUncertain || res?.status === 'UNKNOWN') {
      stopTimer();
      currentJob.value = null;
      isCancelling.value = false;
      errorMessage.value = res.error?.message || '取消响应丢失，无法确认远端任务已停止，请查询原任务状态。';
      statusMessage.value = '';
      await checkActiveJobs();
      return;
    }
    if (res?.status === 'CANCELLING') {
      // Backend only accepted cancel request; wait for attachJob/runJob polling to observe terminal status.
      currentJob.value = res;
      statusMessage.value = '已提交取消请求，等待后台停止...';
      return;
    }
    if (res?.status === 'COMPLETED') {
      // Job completed before cancel took effect; let runJob/attachJob finish hydrating results.
      statusMessage.value = '任务在取消前已完成，正在载入结果...';
      isCancelling.value = false;
      return;
    }
    // Confirmed terminal CANCELLED / FAILED / INTERRUPTED
    stopTimer();
    currentJob.value = null;
    isCancelling.value = false;
    clearMatchingRecoveryPointer('scan', res?.request_id);
    statusMessage.value = '扫描任务已取消。';
    errorMessage.value = '';
    await checkActiveJobs();
  } catch (err) {
    isCancelling.value = false;
    errorMessage.value = `取消失败: ${err.message}`;
  }
}

async function attachToRunningJob(job) {
  conflictJob.value = null;
  errorMessage.value = '';
  statusMessage.value = '正在同步后台任务进度...';
  const scopeToken = activeScopeToken;
  const isPreview = job.operation === 'preview';
  if (isPreview) isPreparingPlan.value = true;
  currentJob.value = job;
  startTimer();
  try {
    const finalJob = await taskRunner.attachJob(job.id, job.operation);
    isCancelling.value = false;
    stopTimer();
    currentJob.value = null;

    if (isPreview) {
      const pointer = readRecoveryPointer('preview');
      const selectionKey = pointer?.requestId === job.request_id ? pointer?.selectionKey : null;
      await finishPreviewJob(finalJob, job.request_id, job.session_id, scopeToken, selectionKey);
      return;
    }

    if (finalJob?.operation === 'scan' && ['COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED'].includes(finalJob.status)) {
      clearMatchingRecoveryPointer('scan', finalJob.request_id);
    }

    if (scopeToken !== activeScopeToken) return;

    if (finalJob?.status === 'COMPLETED' && job.session_id) {
      const targetSess = await spaceApi.getSession(job.session_id).catch(() => ({ id: job.session_id }));
      if (scopeToken !== activeScopeToken) return;
      session.value = targetSess;
      await hydrateSessionWorkspace(targetSess, scopeToken);
      await loadSavedSessions();
      statusMessage.value = '后台任务已完成，已同步最新视图。';
    } else if (finalJob?.cancelUncertain || finalJob?.status === 'UNKNOWN') {
      errorMessage.value = finalJob.error?.message || '任务状态不确定，请刷新后台任务列表。';
    }
  } catch (err) {
    isCancelling.value = false;
    stopTimer();
    currentJob.value = null;
    errorMessage.value = `连接后台任务失败: ${err.message}`;
  } finally {
    if (isPreview) isPreparingPlan.value = false;
    stopTimer();
    await checkActiveJobs();
  }
}

async function terminateAllBackgroundJobs(targetJob = null) {
  const jobId = targetJob?.id || targetJob?.job_id || conflictJob.value?.id || conflictJob.value?.job_id;
  try {
    if (jobId) {
      await spaceApi.cancelJob(jobId);
      if (conflictJob.value && (conflictJob.value.id === jobId || conflictJob.value.job_id === jobId)) {
        conflictJob.value = null;
      }
      if (currentJob.value && (currentJob.value.id === jobId || currentJob.value.job_id === jobId)) {
        currentJob.value = null;
        stopTimer();
      }
      if ((targetJob?.operation || conflictJob.value?.operation) === 'scan') {
        clearRecoveryPointer('scan');
      }
      statusMessage.value = '已请求停止该后台任务。';
    } else {
      await spaceApi.cancelAllJobs();
      conflictJob.value = null;
      currentJob.value = null;
      stopTimer();
      clearRecoveryPointer('scan');
      statusMessage.value = '已请求停止后台任务。';
    }
    errorMessage.value = '';
    await checkActiveJobs();
  } catch (err) {
    errorMessage.value = `停止后台任务失败: ${err.message}`;
  }
}

// Data Lists & Independent Tab Navigation
async function loadUnits({ offset = 0, append = false, scopeToken = activeScopeToken } = {}) {
  if (!session.value) return;
  const sessionId = session.value.id;
  if (unitsAbortController) unitsAbortController.abort();
  const controller = new AbortController();
  unitsAbortController = controller;
  const reqToken = ++unitsRequestToken;
  const requestedCat = unitCategoryFilter.value;
  const requestedQuery = filterText.value.trim();
  isLoadingUnits.value = true;
  try {
    const res = await spaceApi.listUnits(sessionId, {
      generation: overview.value?.generation ?? null,
      offset,
      limit: UNITS_PAGE_SIZE,
      category: requestedCat !== 'all' ? requestedCat : null,
      q: requestedQuery || null,
      convergeProjects: true,
      signal: controller.signal,
    });
    if (reqToken !== unitsRequestToken || scopeToken !== activeScopeToken || session.value?.id !== sessionId) return;

    const batch = res.units || [];
    const hasServerCounts = typeof res.total_count === 'number';
    unitsServerFiltered.value = hasServerCounts;
    if (hasServerCounts) {
      unitsTotalFiltered.value = res.total_count;
      unitsTopLevelCount.value = typeof res.top_level_count === 'number' ? res.top_level_count : res.total_count;
    } else if (!append) {
      unitsTotalFiltered.value = null;
      unitsTopLevelCount.value = null;
    }
    if (res.category_counts && typeof res.category_counts === 'object') {
      unitsCategoryCounts.value = res.category_counts;
    } else if (!append && !hasServerCounts) {
      unitsCategoryCounts.value = null;
    }

    if (append) {
      const seen = new Set(units.value.map(u => u.id || u.node_id));
      const merged = [...units.value];
      for (const u of batch) {
        const uid = u.id || u.node_id;
        if (!seen.has(uid)) {
          seen.add(uid);
          merged.push(u);
        }
      }
      units.value = merged;
    } else {
      units.value = batch;
      if (
        !hasServerCounts &&
        unitCategoryFilter.value !== 'all' &&
        !batch.some(u => (u.category || 'unknown') === unitCategoryFilter.value)
      ) {
        unitCategoryFilter.value = 'all';
      }
    }

    const total = hasServerCounts ? res.total_count : overview.value?.units_count;
    hasMoreUnits.value = batch.length >= UNITS_PAGE_SIZE && (total == null || units.value.length < total);
  } catch (err) {
    if (err?.isCancelled) return;
    if (reqToken === unitsRequestToken && scopeToken === activeScopeToken && session.value?.id === sessionId) {
      errorMessage.value = `加载用途单元失败: ${err.message}`;
    }
  } finally {
    if (unitsAbortController === controller) {
      unitsAbortController = null;
    }
    if (reqToken === unitsRequestToken) {
      isLoadingUnits.value = false;
    }
  }
}

function loadMoreUnits() {
  if (isLoadingUnits.value || !hasMoreUnits.value) return Promise.resolve();
  return loadUnits({ offset: units.value.length, append: true });
}

function handleUnitCategoryChange(nextCat) {
  const normalized = nextCat || 'all';
  if (unitCategoryFilter.value === normalized) return;
  unitCategoryFilter.value = normalized;
  if (session.value) {
    loadUnits({ offset: 0, append: false });
  }
}

function handleFilterTextChange(nextText) {
  const val = String(nextText ?? '');
  const prevTrimmed = filterText.value.trim();
  filterText.value = val;
  if (!session.value || val.trim() === prevTrimmed) return;
  if (activeTab.value === 'units') {
    if (unitsServerFiltered.value) {
      loadUnits({ offset: 0, append: false });
    }
  } else {
    entries.value = [];
    nextCursor.value = null;
    loadEntries(null);
  }
}

function handleEntrySortChange(nextSort) {
  const normalized = nextSort || 'size_desc';
  if (entrySortBy.value === normalized) return;
  entrySortBy.value = normalized;
  nextCursor.value = null;
  loadEntries(null);
}

async function handleOpenRecycleBin() {
  try {
    await spaceApi.openRecycleBin();
    statusMessage.value = '已请求系统打开 Windows 回收站。';
  } catch (err) {
    errorMessage.value = `打开系统回收站失败: ${err.message}`;
  }
}

async function loadEntries(cursor = null, { scopeToken = activeScopeToken } = {}) {
  if (!session.value || activeTab.value === 'units') return;
  const sessionId = session.value.id;
  const tab = activeTab.value;
  const qText = filterText.value.trim();
  const parent = tab === 'large_files'
    ? null
    : (currentParentId.value ?? (overview.value?.root_node_id ?? null));
  const kind = tab === 'large_files'
    ? 'file'
    : (dirKindFilter.value === 'dir' ? 'dir' : null);
  const sortVal = entrySortBy.value || 'size_desc';

  if (entriesAbortController) entriesAbortController.abort();
  const controller = new AbortController();
  entriesAbortController = controller;
  const reqToken = ++entriesRequestToken;
  isLoadingEntries.value = true;
  try {
    const res = await spaceApi.listEntries(sessionId, {
      generation: overview.value?.generation ?? null,
      sort: sortVal,
      q: qText || null,
      cursor,
      limit: 50,
      parentId: parent,
      kind,
      signal: controller.signal,
    });
    if (
      reqToken !== entriesRequestToken ||
      scopeToken !== activeScopeToken ||
      session.value?.id !== sessionId ||
      activeTab.value !== tab
    ) {
      return;
    }
    const items = res.items || [];
    entries.value = cursor ? [...entries.value, ...items] : items;
    nextCursor.value = res.next_cursor || null;
  } catch (err) {
    if (err?.isCancelled) return;
    if (reqToken === entriesRequestToken && scopeToken === activeScopeToken && session.value?.id === sessionId && activeTab.value === tab) {
      errorMessage.value = `加载条目失败: ${err.message}`;
    }
  } finally {
    if (entriesAbortController === controller) {
      entriesAbortController = null;
    }
    if (reqToken === entriesRequestToken) {
      isLoadingEntries.value = false;
    }
  }
}

function handleTabChange(nextTab) {
  const prevTrimmedFilter = filterText.value.trim();
  if (activeTab.value === nextTab) return;
  activeTab.value = nextTab;
  filterText.value = '';
  ++entriesRequestToken;
  currentParentId.value = null;
  breadcrumbs.value = [{
    id: null,
    name: '根目录',
    relative_path: '',
    size_bytes: overview.value?.logical_bytes ?? null,
  }];
  entries.value = [];
  nextCursor.value = null;

  if (nextTab === 'units') {
    if (units.value.length === 0 || prevTrimmedFilter) {
      loadUnits({ offset: 0, append: false });
    }
  } else {
    loadEntries(null);
  }
}

function handleDirKindFilterChange(kindVal) {
  dirKindFilter.value = kindVal;
  entries.value = [];
  nextCursor.value = null;
  loadEntries(null);
}

function handleDrillDown(dirItem) {
  if (dirItem.kind !== 'dir') return;
  const dirId = dirItem.node_id || dirItem.id;
  currentParentId.value = dirId;
  breadcrumbs.value = [
    ...breadcrumbs.value,
    {
      id: dirId,
      name: dirItem.name || basenameFromPath(dirItem.relative_path),
      relative_path: dirItem.relative_path,
      size_bytes: dirItem.size_bytes ?? null,
    },
  ];
  entries.value = [];
  nextCursor.value = null;
  loadEntries(null);
}

function handleNavigateBreadcrumb(crumb) {
  const idx = breadcrumbs.value.findIndex(b => b.id === crumb.id);
  if (idx !== -1) {
    breadcrumbs.value = breadcrumbs.value.slice(0, idx + 1);
  } else {
    breadcrumbs.value = [{
      id: null,
      name: '根目录',
      relative_path: '',
      size_bytes: overview.value?.logical_bytes ?? null,
    }];
  }
  currentParentId.value = crumb.id ?? null;
  entries.value = [];
  nextCursor.value = null;
  loadEntries(null);
}

// Draft & Decisions
function applyDraftResponse(draft) {
  if (!draft) return;
  if (draft.policy_revision) {
    policyRevision.value = draft.policy_revision;
  }
  const normalized = (draft.items || []).map(it => ({
    id: it.node_id || it.id,
    node_id: it.node_id || it.id,
    relative_path: it.relative_path,
    name: it.name || basenameFromPath(it.relative_path),
    kind: it.kind || 'dir',
    size_bytes: it.size_bytes || 0,
    status: it.status || 'VALID',
    warning: it.warning || null,
    effective: it.effective !== undefined ? it.effective : true,
    subsumed_by: it.subsumed_by ?? null,
    dedup_note: it.dedup_note ?? null,
  }));

  draftItems.value = normalized;
  draftNodeIds.value = new Set(normalized.map(it => it.id));

  if (typeof draft.effective_items_count === 'number') {
    draftEffectiveCount.value = draft.effective_items_count;
  } else {
    draftEffectiveCount.value = normalized.filter(it => it.status === 'VALID' && it.effective).length;
  }

  if (typeof draft.effective_bytes === 'number') {
    draftEffectiveBytes.value = draft.effective_bytes;
  } else {
    draftEffectiveBytes.value = normalized
      .filter(it => it.status === 'VALID' && it.effective)
      .reduce((sum, it) => sum + (it.size_bytes || 0), 0);
  }
}

async function loadDraft(scopeToken = activeScopeToken) {
  if (!session.value) return;
  const sessionId = session.value.id;
  try {
    const draft = await spaceApi.getDraft(sessionId);
    if (scopeToken !== activeScopeToken || session.value?.id !== sessionId) return;
    applyDraftResponse(draft);
  } catch {
    // Ignore transient draft loading error
  }
}

async function toggleDerivedGroup(derivedNodes) {
  if (!session.value || !Array.isArray(derivedNodes) || derivedNodes.length === 0) return;
  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  const ids = derivedNodes.map(n => n.id || n.node_id).filter(Boolean);
  if (ids.length === 0) return;
  const allSelected = ids.every(id => draftNodeIds.value.has(id));
  const action = allSelected ? 'deselect' : 'select';
  const targetIds = allSelected ? ids : ids.filter(id => !draftNodeIds.value.has(id));
  if (targetIds.length === 0) return;

  try {
    const res = await spaceApi.saveDecisions(targetSessionId, {
      requestId: `dec_drv_${Date.now()}`,
      action,
      nodeIds: targetIds,
    });
    if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
    applyDraftResponse(res);
    if (!res || !Array.isArray(res.items)) {
      await loadDraft(scopeToken);
    }
  } catch (err) {
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `更新派生目录清单失败: ${err.message}`;
    }
  }
}

async function toggleDraft(node) {
  if (!session.value) return;
  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  const nid = node.id || node.node_id;
  const inDraft = draftNodeIds.value.has(nid);
  const action = inDraft ? 'deselect' : 'select';

  // Optimistic checkbox feedback (reconciled by backend response; rolled back on error)
  const optimisticIds = new Set(draftNodeIds.value);
  if (inDraft) optimisticIds.delete(nid);
  else optimisticIds.add(nid);
  draftNodeIds.value = optimisticIds;

  try {
    const res = await spaceApi.saveDecisions(targetSessionId, {
      requestId: `dec_${Date.now()}`,
      action,
      nodeIds: [nid],
    });
    if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
    applyDraftResponse(res);
    if (!res || !Array.isArray(res.items)) {
      await loadDraft(scopeToken);
    }
  } catch (err) {
    if (scopeToken === activeScopeToken) {
      const rollbackIds = new Set(draftNodeIds.value);
      if (inDraft) rollbackIds.add(nid);
      else rollbackIds.delete(nid);
      draftNodeIds.value = rollbackIds;
      errorMessage.value = `更新待处理清单失败: ${err.message}`;
    }
  }
}

async function removeDraftItem(item) {
  if (!session.value) return;
  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  const nid = item.node_id || item.id;
  try {
    const res = await spaceApi.saveDecisions(targetSessionId, {
      requestId: `dec_${Date.now()}`,
      action: 'deselect',
      nodeIds: [nid],
    });
    if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
    applyDraftResponse(res);
    if (!res || !Array.isArray(res.items)) {
      await loadDraft(scopeToken);
    }
  } catch (err) {
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `移除清单项失败: ${err.message}`;
    }
  }
}

async function clearDraft() {
  if (!session.value) {
    draftNodeIds.value.clear();
    draftItems.value = [];
    draftEffectiveCount.value = 0;
    draftEffectiveBytes.value = 0;
    return;
  }
  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  try {
    const res = await spaceApi.saveDecisions(targetSessionId, {
      requestId: `dec_${Date.now()}`,
      action: 'clear',
      nodeIds: [],
    });
    if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
    applyDraftResponse(res);
    if (!res || !Array.isArray(res.items)) {
      draftNodeIds.value.clear();
      draftItems.value = [];
      draftEffectiveCount.value = 0;
      draftEffectiveBytes.value = 0;
    }
  } catch (err) {
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `清空待处理清单失败: ${err.message}`;
    }
  }
}

async function selectAllVisible(providedItems = null) {
  if (!session.value) return;
  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  let targetItems = Array.isArray(providedItems) ? providedItems : null;
  if (!targetItems) {
    if (activeTab.value === 'units') {
      let list = units.value;
      if (unitCategoryFilter.value !== 'all') {
        list = list.filter(u => (u.category || 'unknown') === unitCategoryFilter.value);
      }
      const q = filterText.value.trim().toLowerCase();
      if (q) {
        list = list.filter(u => (u.relative_path || '').toLowerCase().includes(q) || (u.rule_id || '').toLowerCase().includes(q));
      }
      targetItems = list.map(u => ({ id: u.node_id, relative_path: u.relative_path, name: basenameFromPath(u.relative_path), kind: 'dir', size_bytes: u.logical_bytes }));
    } else {
      let list = entries.value;
      if (activeTab.value === 'large_files') {
        list = list.filter(e => e.kind === 'file');
      } else if (activeTab.value === 'dirs' && dirKindFilter.value === 'dir') {
        list = list.filter(e => e.kind === 'dir');
      }
      const q = filterText.value.trim().toLowerCase();
      if (q) {
        list = list.filter(e => (e.relative_path || '').toLowerCase().includes(q) || (e.name || '').toLowerCase().includes(q));
      }
      targetItems = list.map(e => ({ id: e.id, relative_path: e.relative_path, name: e.name, kind: e.kind, size_bytes: e.size_bytes }));
    }
  }

  const toAdd = targetItems.filter(it => !draftNodeIds.value.has(it.id));
  if (toAdd.length === 0) return;

  try {
    const res = await spaceApi.saveDecisions(targetSessionId, {
      requestId: `dec_${Date.now()}`,
      action: 'select',
      nodeIds: toAdd.map(it => it.id),
    });
    if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
    applyDraftResponse(res);
    if (!res || !Array.isArray(res.items)) {
      await loadDraft(scopeToken);
    }
  } catch (err) {
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `批量加入清单失败: ${err.message}`;
    }
  }
}

async function saveDecision({ action, node }) {
  if (!session.value) return;
  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  try {
    const res = await spaceApi.saveDecisions(targetSessionId, {
      requestId: `dec_${Date.now()}`,
      action,
      nodeIds: [node.id],
    });
    if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
    applyDraftResponse(res);
    if (!res || !Array.isArray(res.items)) {
      await loadDraft(scopeToken);
    }
    if (action === 'unkeep_path') {
      savedDecisionsMap.value.delete(node.id);
    } else {
      savedDecisionsMap.value.set(node.id, action);
    }

    if (activePlan.value) {
      activePlan.value = null;
      showActionReview.value = false;
      clearInMemoryApproval();
    }

    invalidateDetailsCache(targetSessionId, node.id);
    await selectNode(node, { forceRefresh: true });
  } catch (err) {
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `保存决策失败: ${err.message}`;
    }
  }
}

// Details & Content Understanding (with unresolved pointer gating & close-safe isolation)
function closeDetails() {
  if (detailsAbortController) {
    detailsAbortController.abort();
    detailsAbortController = null;
  }
  ++activeDetailsReqToken;
  selectedNode.value = null;
  selectedNodeDetails.value = null;
  isLoadingDetails.value = false;
}

async function selectNode(node, { forceRefresh = false } = {}) {
  selectedNode.value = node;
  if (!session.value || !node?.id) {
    selectedNodeDetails.value = null;
    return;
  }

  const sessionId = session.value.id;
  const nodeId = node.id;
  const scopeToken = activeScopeToken;
  if (detailsAbortController) {
    detailsAbortController.abort();
    detailsAbortController = null;
  }
  const token = ++activeDetailsReqToken;

  if (!forceRefresh) {
    const cached = getCachedDetails(sessionId, nodeId);
    if (cached) {
      selectedNodeDetails.value = cached;
      isLoadingDetails.value = false;
      return;
    }
  }

  const controller = new AbortController();
  detailsAbortController = controller;
  isLoadingDetails.value = true;
  try {
    const details = await spaceApi.getNodeDetails(sessionId, nodeId, { signal: controller.signal });
    setCachedDetails(sessionId, nodeId, details);
    if (
      token === activeDetailsReqToken &&
      scopeToken === activeScopeToken &&
      session.value?.id === sessionId &&
      selectedNode.value?.id === nodeId
    ) {
      selectedNodeDetails.value = details;
    }
  } catch (err) {
    if (err?.isCancelled) return;
    if (
      token === activeDetailsReqToken &&
      scopeToken === activeScopeToken &&
      session.value?.id === sessionId &&
      selectedNode.value?.id === nodeId
    ) {
      selectedNodeDetails.value = null;
      errorMessage.value = `加载对象详情失败: ${err.message}`;
    }
  } finally {
    if (detailsAbortController === controller) {
      detailsAbortController = null;
    }
    if (token === activeDetailsReqToken) {
      isLoadingDetails.value = false;
    }
  }
}

async function handleRequestAnalysis({ nodeId, question, cloudMode }) {
  if (!session.value || !nodeId) return;

  const unresolvedAna = readRecoveryPointer('analysis');
  if (unresolvedAna) {
    errorMessage.value = '存在未确认结果的内容分析请求，请先点击「查询原任务状态 (GET)」对账，禁止重复触发模型请求。';
    syncUnresolvedPointers();
    return;
  }

  isAnalyzing.value = true;
  errorMessage.value = '';
  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  const reqId = `ana_${Date.now()}`;
  const mode = cloudMode || (cloudAuthorized.value ? 'content' : 'disabled');

  try {
    saveRecoveryPointer('analysis', { sessionId: targetSessionId, nodeId, requestId: reqId });
    const job = await spaceApi.startAnalysisJob(targetSessionId, {
      requestId: reqId,
      nodeId,
      cloudMode: mode,
      question,
    });
    const actualJobId = job?.job_id || job?.id;
    if (actualJobId) {
      saveRecoveryPointer('analysis', { sessionId: targetSessionId, nodeId, requestId: reqId, jobId: actualJobId });
    }

    const analysisRunner = new SpaceTaskRunner(spaceApi);
    const completed = await analysisRunner.runJob(Promise.resolve(job));
    if (completed?.status === 'COMPLETED') {
      clearMatchingRecoveryPointer('analysis', reqId);
      invalidateDetailsCache(targetSessionId, nodeId);
      if (
        scopeToken === activeScopeToken &&
        session.value?.id === targetSessionId &&
        selectedNode.value?.id === nodeId
      ) {
        const updated = await spaceApi.getNodeDetails(targetSessionId, nodeId);
        setCachedDetails(targetSessionId, nodeId, updated);
        if (
          scopeToken === activeScopeToken &&
          session.value?.id === targetSessionId &&
          selectedNode.value?.id === nodeId
        ) {
          selectedNodeDetails.value = updated;
        }
      }
    } else if (completed?.status === 'FAILED') {
      clearMatchingRecoveryPointer('analysis', reqId);
      throw new Error(completed?.error?.message || '分析未成功');
    } else {
      throw new Error(completed?.error?.message || '分析状态未确定，保留原请求指针，请使用 GET 查询状态');
    }
  } catch (err) {
    if (err.status && err.status >= 400 && err.status < 500 && err.status !== 403) {
      clearMatchingRecoveryPointer('analysis', reqId);
    }
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `内容理解分析失败: ${err.message}`;
    }
  } finally {
    isAnalyzing.value = false;
  }
}

// Plan Preview & Execution
function applyPlanReceipts(updatedPlan, execMetrics = {}) {
  activePlan.value = updatedPlan;
  syncApprovalFlag();
  const items = updatedPlan?.items || [];
  executionReceipts.value = items;

  const movedBytes = execMetrics.moved_to_trash_bytes != null
    ? execMetrics.moved_to_trash_bytes
    : (execMetrics.recycled_bytes != null
        ? execMetrics.recycled_bytes
        : items.filter(i => i.status === 'MOVED_TO_TRASH').reduce((sum, i) => sum + (i.size_bytes || 0), 0));

  executionSummary.value = {
    moved_to_trash_bytes: movedBytes,
    volume_free_before: execMetrics.volume_free_before != null ? execMetrics.volume_free_before : null,
    volume_free_after: execMetrics.volume_free_after != null ? execMetrics.volume_free_after : null,
    items_success: execMetrics.items_success != null
      ? execMetrics.items_success
      : items.filter(i => i.status === 'MOVED_TO_TRASH').length,
    items_failed: execMetrics.items_failed != null
      ? execMetrics.items_failed
      : items.filter(i => i.status === 'FAILED' || i.status === 'STALE').length,
    items_unknown: execMetrics.items_unknown != null
      ? execMetrics.items_unknown
      : items.filter(i => i.status === 'UNKNOWN').length,
    items_cancelled: execMetrics.items_cancelled != null
      ? execMetrics.items_cancelled
      : items.filter(i => i.status === 'CANCELLED').length,
  };
}

async function retryPreviewWithMoreBudget() {
  const retryGib = previewBudgetIssue.value?.retryGib;
  if (retryGib) await createPreviewPlan(retryGib);
}

async function createPreviewPlan(budgetGib = null) {
  if (isPreparingPlan.value || draftItems.value.length === 0 || !session.value) return;

  const existingPreviewPtr = readRecoveryPointer('preview');
  if (existingPreviewPtr) {
    errorMessage.value = '还有待确认的计划核验，请先点击「同步最新结果」。';
    syncUnresolvedPointers();
    return;
  }

  const nodeIds = previewNodeIds.value;
  if (nodeIds.length === 0) {
    errorMessage.value = '待处理清单中的项目均已失效或过期，请清理后重新选择。';
    return;
  }

  isPreparingPlan.value = true;
  lastPreviewBudgetIssue.value = null;
  errorMessage.value = '';
  statusMessage.value = '';
  executionReceipts.value = [];
  executionSummary.value = null;
  executionRecoveryPending.value = false;
  clearInMemoryApproval();

  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  const reqId = `preview_${Date.now()}`;
  const selectionKey = previewSelectionKey.value;
  const pointer = { sessionId: targetSessionId, requestId: reqId, selectionKey };
  let previewJobId = null;

  try {
    const pRev = policyRevision.value || overview.value?.policy_revision || 1;

    saveRecoveryPointer('preview', pointer);

    const prevJob = await spaceApi.createPreviewJob(targetSessionId, {
      requestId: reqId,
      generation: previewGeneration.value,
      nodeIds,
      policyRevision: pRev,
      budgetGib,
      background: true,
    });

    previewJobId = prevJob?.job_id || prevJob?.id;
    if (previewJobId) {
      saveRecoveryPointer('preview', { ...pointer, jobId: previewJobId });
    }

    startTimer();
    const completed = await taskRunner.runJob(Promise.resolve(prevJob));
    await finishPreviewJob(completed, reqId, targetSessionId, scopeToken, selectionKey);
  } catch (err) {
    if (!previewJobId && err.status && err.status >= 400 && err.status < 500 && err.status !== 403) {
      clearMatchingRecoveryPointer('preview', reqId);
    }
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `生成回收计划失败：${err.message}`;
    }
  } finally {
    if (previewJobId && currentJob.value?.id === previewJobId) {
      currentJob.value = null;
      isCancelling.value = false;
      stopTimer();
    }
    isPreparingPlan.value = false;
  }
}

function rememberPreviewBudgetIssue(error, selectionKey) {
  if (error?.code !== 'CONTENT_BYTE_BUDGET_EXCEEDED' || !selectionKey) return false;
  const { limit_bytes: limitBytes, minimum_bytes: minimumBytes } = error;
  if (!Number.isSafeInteger(limitBytes) || !Number.isSafeInteger(minimumBytes) || minimumBytes <= limitBytes) return false;
  const retryGib = [32, 128].find(gib => gib * 1024 ** 3 >= minimumBytes);
  lastPreviewBudgetIssue.value = { selectionKey, limitBytes, minimumBytes, retryGib };
  return true;
}

async function finishPreviewJob(completed, reqId, targetSessionId, scopeToken, selectionKey) {
  if (['FAILED', 'CANCELLED', 'INTERRUPTED'].includes(completed?.status)) {
    clearMatchingRecoveryPointer('preview', reqId);
  }
  if (scopeToken !== activeScopeToken) return;
  if (completed?.status === 'CANCELLED') {
    statusMessage.value = '计划核验已取消。';
    return;
  }
  if (completed?.status !== 'COMPLETED') {
    statusMessage.value = '';
    if (rememberPreviewBudgetIssue(completed?.error, selectionKey)) return;
    throw new Error(completed?.error?.message || '未能确认计划核验结果');
  }
  if (session.value?.id !== targetSessionId) {
    statusMessage.value = '计划核验已完成，可同步最新结果。';
    return;
  }

  const previewMetrics = completed.metrics || completed.result || {};
  let planId = previewMetrics.plan_id || previewMetrics.id || completed.result?.plan_id || completed.payload?.plan_id;

  if (!planId && completed.id) {
    const refreshedJob = await spaceApi.getJob(completed.id);
    if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
    const refMetrics = refreshedJob?.metrics || refreshedJob?.result || {};
    planId = refMetrics.plan_id || refMetrics.id;
  }

  if (!planId) {
    clearMatchingRecoveryPointer('preview', reqId);
    throw new Error('核验任务已完成，但服务没有返回有效的计划编号。');
  }

  const loadedPlan = await spaceApi.getPlan(planId);
  if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;

  if (!loadedPlan) {
    throw new Error(`无法获取回收计划 ${planId} 的详细信息`);
  }
  if (previewMetrics.subsumed_count != null) {
    loadedPlan.subsumed_count = previewMetrics.subsumed_count;
  }

  activePlan.value = loadedPlan;
  syncApprovalFlag();
  showActionReview.value = true;
  clearMatchingRecoveryPointer('preview', reqId);
  statusMessage.value = '';
}

async function finishExecutionFromPlan(planId, targetSessionId, scopeToken, execMetrics = {}) {
  const updatedPlan = await spaceApi.getPlan(planId);
  const items = updatedPlan?.items || [];

  // Deselect ONLY confirmed MOVED_TO_TRASH items on the owning session; retain FAILED, STALE, UNKNOWN
  const successfulNodeIds = items
    .filter(it => it.status === 'MOVED_TO_TRASH')
    .map(it => it.node_id)
    .filter(Boolean);

  if (successfulNodeIds.length > 0) {
    try {
      await spaceApi.saveDecisions(targetSessionId, {
        requestId: `dec_post_${Date.now()}`,
        action: 'deselect',
        nodeIds: successfulNodeIds,
      });
    } catch {
      // Fallback handled by draft reload
    }
  }

  // Only update UI & reload active session views if user is still on that exact owning session/scope
  if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) {
    return;
  }

  saveRecoveryPointer('last_completed_plan', { planId, sessionId: targetSessionId });
  applyPlanReceipts(updatedPlan, execMetrics);

  overview.value = await spaceApi.getOverview(targetSessionId);
  if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
  await Promise.all([
    loadDraft(scopeToken),
    loadUnits({ offset: 0, append: false, scopeToken }),
    loadEntries(null, { scopeToken }),
  ]);
}

async function handleExecutePlan() {
  if (!activePlan.value || !session.value) return;

  const existingExecPtr = readRecoveryPointer('execution');
  if (existingExecPtr || executionRecoveryPending.value) {
    executionRecoveryPending.value = true;
    errorMessage.value = '存在未确认结果的执行请求，请先通过只读查询确认状态，禁止重放执行操作。';
    syncUnresolvedPointers();
    return;
  }

  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  const planId = activePlan.value.id;
  const polRev = activePlan.value.policy_revision || policyRevision.value || 1;
  isExecuting.value = true;
  errorMessage.value = '';

  const reqExec = `exec_${Date.now()}`;

  try {
    // 1. Obtain or reuse memory-only approval token (never re-approve an APPROVED plan!)
    let approvalToken = null;
    if (activePlan.value.status === 'APPROVED') {
      if (inMemoryApproval && inMemoryApproval.planId === planId && inMemoryApproval.token) {
        approvalToken = inMemoryApproval.token;
      } else {
        clearInMemoryApproval();
        throw new Error('该计划处于已批准状态，但一次性批准令牌在内存外无法安全恢复，请作废并重新生成计划。');
      }
    } else {
      const reqApprove = `app_${Date.now()}`;
      let approval;
      try {
        approval = await spaceApi.approvePlan(planId, {
          requestId: reqApprove,
          expectedRevision: polRev,
        });
      } catch (approveErr) {
        // If approval response was lost (timeout/disconnect/403/5xx) or conflicted,
        // query authoritative plan via GET so APPROVED-without-token never stays stuck as local DRAFT.
        clearInMemoryApproval();
        const freshPlan = await spaceApi.getPlan(planId).catch(() => null);
        if (scopeToken === activeScopeToken && session.value?.id === targetSessionId && freshPlan) {
          activePlan.value = freshPlan;
          syncApprovalFlag();
          if (freshPlan.items?.some(i => i.status !== 'PENDING')) {
            applyPlanReceipts(freshPlan);
          }
        }
        throw approveErr;
      }
      if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
      approvalToken = approval?.approval_token;
      if (!approvalToken) {
        throw new Error('服务端未返回有效批准令牌');
      }
      setInMemoryApproval(planId, approvalToken, polRev);
      activePlan.value = {
        ...activePlan.value,
        status: approval.status || 'APPROVED',
        expires_at: approval.expires_at || activePlan.value.expires_at,
      };
    }

    // 2. Submit Execution Job (save non-secret pointer BEFORE POST)
    saveRecoveryPointer('execution', { sessionId: targetSessionId, planId, requestId: reqExec });

    let execJob;
    try {
      execJob = await spaceApi.executePlan(planId, {
        requestId: reqExec,
        approvalToken,
        expectedRevision: polRev,
        background: true,
      });
    } catch (execErr) {
      if (execErr.status === 409) {
        clearMatchingRecoveryPointer('execution', reqExec);
        const freshPlan = await spaceApi.getPlan(planId).catch(() => null);
        if (scopeToken === activeScopeToken && session.value?.id === targetSessionId && freshPlan) {
          activePlan.value = freshPlan;
        }
        const msg = String(execErr.message || '');
        const lockBusy = freshPlan?.status === 'APPROVED' && !/过期|策略|状态/.test(msg);
        if (lockBusy) {
          setInMemoryApproval(planId, approvalToken, polRev);
        } else {
          clearInMemoryApproval();
          if (scopeToken === activeScopeToken && session.value?.id === targetSessionId && freshPlan && freshPlan.items?.some(i => i.status !== 'PENDING')) {
            applyPlanReceipts(freshPlan);
          }
        }
        throw execErr;
      }

      if (execErr.status === 400) {
        clearMatchingRecoveryPointer('execution', reqExec);
        clearInMemoryApproval();
        const freshPlan = await spaceApi.getPlan(planId).catch(() => null);
        if (scopeToken === activeScopeToken && session.value?.id === targetSessionId && freshPlan) {
          activePlan.value = freshPlan;
        }
        throw execErr;
      }

      // Timeout / network disconnect / 403 / 5xx: preserve pointer, withhold token, NEVER replay POST
      clearInMemoryApproval();
      if (scopeToken === activeScopeToken && session.value?.id === targetSessionId) {
        executionRecoveryPending.value = true;
      }
      throw execErr;
    }

    // Execution job accepted — single-use token is now consumed on backend
    clearInMemoryApproval();

    const actualExecJobId = execJob?.job_id || execJob?.id;
    if (actualExecJobId) {
      saveRecoveryPointer('execution', {
        sessionId: targetSessionId,
        planId,
        requestId: reqExec,
        jobId: actualExecJobId,
      });
    }

    const completedExec = await taskRunner.runJob(Promise.resolve(execJob));
    if (completedExec && completedExec.status === 'COMPLETED') {
      clearMatchingRecoveryPointer('execution', reqExec);
      if (scopeToken === activeScopeToken && session.value?.id === targetSessionId) {
        executionRecoveryPending.value = false;
      }
      const execMetrics = completedExec.metrics || completedExec.result || {};
      await finishExecutionFromPlan(planId, targetSessionId, scopeToken, execMetrics);
    } else if (completedExec && (completedExec.status === 'FAILED' || completedExec.status === 'CANCELLED')) {
      clearMatchingRecoveryPointer('execution', reqExec);
      if (scopeToken === activeScopeToken && session.value?.id === targetSessionId) {
        const latestPlan = await spaceApi.getPlan(planId).catch(() => null);
        if (latestPlan && latestPlan.items?.some(i => i.status !== 'PENDING')) {
          applyPlanReceipts(latestPlan);
        }
      }
      throw new Error(completedExec?.error?.message || '移入回收站未完全成功');
    } else {
      if (scopeToken === activeScopeToken && session.value?.id === targetSessionId) {
        executionRecoveryPending.value = true;
      }
      throw new Error(completedExec?.error?.message || '执行状态未确定，保留原请求指针，请使用只读查询确认结果');
    }
  } catch (err) {
    if (scopeToken === activeScopeToken) {
      errorMessage.value = `移入回收站执行失败: ${err.message}`;
    }
  } finally {
    isExecuting.value = false;
  }
}

// Explicit GET-only reconciliation for unresolved pointers (scan / analysis / preview / execution)
async function lookupJobByPointer(ptr, operation) {
  let job = null;
  let readFailed = false;
  let confirmedNotFound = false;

  if (ptr.jobId) {
    try {
      job = await spaceApi.getJob(ptr.jobId);
    } catch (e) {
      if (e.status !== 404) readFailed = true;
    }
  }

  if (!job && ptr.sessionId && ptr.requestId) {
    try {
      job = await spaceApi.getJobByRequest(ptr.sessionId, ptr.requestId, { operation });
    } catch (e) {
      if (e.status === 404) confirmedNotFound = true;
      else if (e.status !== 409) readFailed = true;
    }
  }

  if (!job) {
    try {
      const activeRes = await spaceApi.getActiveJobs();
      job = (activeRes?.jobs || []).find(j =>
        j.session_id === ptr.sessionId &&
        j.operation === operation &&
        ((ptr.jobId && (j.id === ptr.jobId || j.job_id === ptr.jobId)) ||
         (ptr.requestId && j.request_id === ptr.requestId))
      ) || null;
    } catch {
      readFailed = true;
      confirmedNotFound = false;
    }
  }

  if (job) {
    const sessionMatches = job.session_id === ptr.sessionId;
    const operationMatches = job.operation === operation;
    const identityMatches = (ptr.jobId && (job.id === ptr.jobId || job.job_id === ptr.jobId)) ||
                            (ptr.requestId && job.request_id === ptr.requestId);
    if (!sessionMatches || !operationMatches || !identityMatches) {
      job = null;
    }
  }

  return { job, readFailed, confirmedNotFound };
}

async function reconcilePointer(op) {
  const ptr = readRecoveryPointer(op);
  if (!ptr) {
    syncUnresolvedPointers();
    return;
  }
  isReconciling.value = true;
  errorMessage.value = '';
  try {
    const { job, readFailed, confirmedNotFound } = await lookupJobByPointer(ptr, op);
    if (readFailed && !job) {
      statusMessage.value = '查询服务暂不可用，已保留原请求指针，未重放写入。';
      return;
    }

    if (!job && confirmedNotFound) {
      if (op === 'execution' && ptr.planId) {
        const freshPlan = await spaceApi.getPlan(ptr.planId).catch(() => null);
        if (freshPlan && freshPlan.status === 'EXECUTING') {
          statusMessage.value = '计划处于执行中，保留指针等待确认。';
          return;
        }
        if (freshPlan && (freshPlan.status === 'COMPLETED' || freshPlan.items?.some(i => i.status !== 'PENDING'))) {
          clearMatchingRecoveryPointer('execution', ptr.requestId);
          executionRecoveryPending.value = false;
          if (session.value?.id === ptr.sessionId) {
            await finishExecutionFromPlan(ptr.planId, ptr.sessionId, activeScopeToken, {});
          }
          return;
        }
      }
      // Single 404 + empty active list does NOT prove remote request never arrived or won't execute.
      // Preserve pointer and lock; mark as checked-missing so user can explicitly abandon uncertain state if desired.
      const next = new Set(unconfirmedMissingOps.value);
      next.add(op);
      unconfirmedMissingOps.value = next;
      statusMessage.value = '暂未在服务端查到该请求的确认记录（可能仍在队列或请求未送达）。为防重复写入已保留锁定；请稍后再查，或确认原操作未发生后手动放弃。';
      return;
    }

    if (!job) {
      statusMessage.value = '尚未确认远端任务记录，继续保留原请求指针。';
      return;
    }

    if (['RUNNING', 'QUEUED', 'PAUSED', 'PAUSING', 'CANCELLING'].includes(job.status)) {
      if (op === 'scan') {
        await attachToRunningJob(job);
      } else {
        conflictJob.value = job;
        statusMessage.value = '上次任务仍在后台运行，可连入查看进度。';
      }
      return;
    }

    if (job.status === 'COMPLETED') {
      if (op !== 'preview') clearMatchingRecoveryPointer(op, ptr.requestId);
      if (op === 'scan') {
        const targetSess = await spaceApi.getSession(ptr.sessionId).catch(() => ({ id: ptr.sessionId, root_path: ptr.rootPath }));
        await loadExistingSession(targetSess, { preservePointers: true, preserveMessages: true });
        await loadSavedSessions();
        statusMessage.value = '已恢复先前完成的扫描会话。';
      } else if (op === 'analysis') {
        if (ptr.sessionId === session.value?.id && ptr.nodeId) {
          const details = await spaceApi.getNodeDetails(ptr.sessionId, ptr.nodeId);
          selectedNode.value = { id: ptr.nodeId, name: details.name, relative_path: details.relative_path };
          selectedNodeDetails.value = details;
        }
        statusMessage.value = '已恢复先前完成的内容分析结果。';
      } else if (op === 'preview') {
        const pMetrics = job.metrics || job.result || {};
        const pid = pMetrics.plan_id || pMetrics.id;
        if (pid) {
          const loadedPlan = await spaceApi.getPlan(pid);
          if (session.value?.id !== loadedPlan.session_id) {
            const owner = await spaceApi.getSession(loadedPlan.session_id).catch(() => ({ id: loadedPlan.session_id }));
            await loadExistingSession(owner, { preservePointers: true, preserveMessages: true });
          }
          activePlan.value = loadedPlan;
          clearInMemoryApproval();
          showActionReview.value = true;
        }
        clearMatchingRecoveryPointer('preview', ptr.requestId);
      } else if (op === 'execution') {
        executionRecoveryPending.value = false;
        const planId = ptr.planId || job.metrics?.plan_id;
        if (planId) {
          if (session.value?.id !== ptr.sessionId) {
            const owner = await spaceApi.getSession(ptr.sessionId).catch(() => ({ id: ptr.sessionId }));
            await loadExistingSession(owner, { preservePointers: true, preserveMessages: true });
          }
          await finishExecutionFromPlan(planId, ptr.sessionId, activeScopeToken, job.metrics || job.result || {});
          showActionReview.value = true;
        }
      }
      return;
    }

    if (['FAILED', 'CANCELLED', 'INTERRUPTED'].includes(job.status)) {
      clearMatchingRecoveryPointer(op, ptr.requestId);
      if (op === 'execution') executionRecoveryPending.value = false;
      if (op === 'preview' && job.status === 'CANCELLED') {
        statusMessage.value = '计划核验已取消。';
      } else if (op !== 'preview' || !rememberPreviewBudgetIssue(job.error, ptr.selectionKey)) {
        errorMessage.value = `先前任务已结束 (${job.status}): ${job.error?.message || '请查看后重试'}`;
      }
    }
  } catch (err) {
    errorMessage.value = `查询原任务状态失败: ${err.message}`;
  } finally {
    isReconciling.value = false;
  }
}

function abandonUnresolvedPointer(op) {
  const ptr = readRecoveryPointer(op);
  if (!ptr || !unconfirmedMissingOps.value.has(op)) return;
  clearMatchingRecoveryPointer(op, ptr.requestId);
  if (op === 'execution') {
    executionRecoveryPending.value = false;
  }
  statusMessage.value = '已按用户确认放弃未决记录，请注意远端结果仍未经系统确认；现可发起新操作。';
}

async function reconcileExecutionState() {
  if (readRecoveryPointer('execution')) {
    await reconcilePointer('execution');
    return;
  }
  if (!activePlan.value || !session.value) return;
  const planId = activePlan.value.id;
  const targetSessionId = session.value.id;
  const scopeToken = activeScopeToken;
  errorMessage.value = '';
  try {
    const freshPlan = await spaceApi.getPlan(planId);
    if (scopeToken !== activeScopeToken || session.value?.id !== targetSessionId) return;
    activePlan.value = freshPlan;
    syncApprovalFlag();
    if (freshPlan.status === 'COMPLETED' || freshPlan.items?.some(i => i.status !== 'PENDING')) {
      executionRecoveryPending.value = false;
      await finishExecutionFromPlan(planId, targetSessionId, scopeToken, {});
    } else if (freshPlan.status !== 'EXECUTING') {
      executionRecoveryPending.value = false;
    }
  } catch (err) {
    errorMessage.value = `查询执行状态失败: ${err.message}`;
  }
}

async function cancelActivePlan() {
  if (!activePlan.value) return;
  try {
    await spaceApi.cancelPlan(activePlan.value.id);
    clearInMemoryApproval();
    clearRecoveryPointer('execution');
    clearRecoveryPointer('last_completed_plan');
    executionRecoveryPending.value = false;
    activePlan.value = null;
    showActionReview.value = false;
    statusMessage.value = '已作废原回收计划，可重新核验生成新计划。';
  } catch (err) {
    errorMessage.value = `作废计划失败: ${err.message}`;
  }
}

// Mount & Durable GET-Only Recovery
onMounted(async () => {
  syncUnresolvedPointers();
  try {
    await spaceApi.connect();
  } catch {
    // Connect on demand
  }
  await Promise.all([loadVolumes(), checkActiveJobs(), loadSavedSessions()]);

  let recoveredOwningSessionId = null;
  let recoveredPlan = null;
  let recoveredExecPending = false;
  let pendingAnalysisRestore = null;

  // 1. Execution / last completed plan recovery (pure GET, never replay POST)
  try {
    const execRec = readRecoveryPointer('execution');
    const lastRec = readRecoveryPointer('last_completed_plan');
    const targetRec = lastRec || execRec;

    if (execRec && !lastRec && execRec.sessionId && execRec.requestId) {
      const { job: execJob } = await lookupJobByPointer(execRec, 'execution');
      if (execJob && ['RUNNING', 'QUEUED'].includes(execJob.status)) {
        recoveredExecPending = true;
      } else if (execJob && execJob.status === 'COMPLETED') {
        clearMatchingRecoveryPointer('execution', execRec.requestId);
      }
    }

    if (targetRec?.planId) {
      const priorPlan = await spaceApi.getPlan(targetRec.planId);
      if (priorPlan) {
        recoveredPlan = priorPlan;
        recoveredOwningSessionId = priorPlan.session_id || targetRec.sessionId;
        if (execRec && priorPlan.status === 'EXECUTING') {
          recoveredExecPending = true;
        }
      }
    }
  } catch {}

  // 2. Scan recovery pointer reconciliation (GET only, keep pointer on transient errors)
  try {
    const parsedScan = readRecoveryPointer('scan');
    if (parsedScan && !recoveredPlan) {
      const { job: scanJob, readFailed } = await lookupJobByPointer(parsedScan, 'scan');
      if (scanJob) {
        if (scanJob.status === 'COMPLETED') {
          if (!recoveredOwningSessionId) {
            recoveredOwningSessionId = parsedScan.sessionId;
          }
          clearMatchingRecoveryPointer('scan', parsedScan.requestId);
        } else if (['RUNNING', 'QUEUED', 'PAUSED', 'PAUSING'].includes(scanJob.status)) {
          conflictJob.value = scanJob;
        } else if (['FAILED', 'CANCELLED', 'INTERRUPTED'].includes(scanJob.status)) {
          errorMessage.value = scanJob.error?.message || `先前的扫描任务已结束 (${scanJob.status})`;
          clearMatchingRecoveryPointer('scan', parsedScan.requestId);
        }
      } else if (readFailed) {
        statusMessage.value = '正在等待先前扫描任务的响应恢复...';
      }
    }
  } catch {}

  // 3. Preview recovery (GET only, keep pointer on transient errors)
  try {
    const parsed = readRecoveryPointer('preview');
    if (parsed && !recoveredPlan) {
      const { job: prevJob, readFailed } = await lookupJobByPointer(parsed, 'preview');
      if (prevJob) {
        if (prevJob.status === 'COMPLETED') {
          const pMetrics = prevJob.metrics || prevJob.result || {};
          const pid = pMetrics.plan_id || pMetrics.id;
          if (pid) {
            recoveredPlan = await spaceApi.getPlan(pid);
            recoveredOwningSessionId = recoveredPlan?.session_id || parsed.sessionId;
            clearMatchingRecoveryPointer('preview', parsed.requestId);
          }
        } else if (['RUNNING', 'QUEUED', 'CANCELLING'].includes(prevJob.status)) {
          conflictJob.value = prevJob;
        } else if (['FAILED', 'CANCELLED', 'INTERRUPTED'].includes(prevJob.status)) {
          if (prevJob.status === 'CANCELLED') statusMessage.value = '计划核验已取消。';
          else if (!rememberPreviewBudgetIssue(prevJob.error, parsed.selectionKey)) {
            errorMessage.value = prevJob.error?.message || '上次计划核验未完成。';
          }
          clearMatchingRecoveryPointer('preview', parsed.requestId);
        }
      } else if (readFailed) {
        statusMessage.value = '正在等待先前预览任务的响应恢复...';
      }
    }
  } catch {}

  // 4. Analysis recovery (GET only, keep pointer on transient errors, scope-isolated)
  try {
    const parsedAna = readRecoveryPointer('analysis');
    if (parsedAna) {
      const { job: anaJob, readFailed } = await lookupJobByPointer(parsedAna, 'analysis');
      if (anaJob) {
        if (anaJob.status === 'COMPLETED') {
          if (!recoveredOwningSessionId && !session.value) {
            recoveredOwningSessionId = parsedAna.sessionId;
          }
          if (parsedAna.nodeId) {
            try {
              const nodeDetails = await spaceApi.getNodeDetails(parsedAna.sessionId, parsedAna.nodeId);
              if (nodeDetails) {
                pendingAnalysisRestore = { sessionId: parsedAna.sessionId, nodeId: parsedAna.nodeId, details: nodeDetails };
              }
            } catch {}
          }
          clearMatchingRecoveryPointer('analysis', parsedAna.requestId);
        } else if (anaJob.status === 'FAILED') {
          errorMessage.value = `内容理解分析任务失败: ${anaJob.error?.message || '未知错误'}`;
          clearMatchingRecoveryPointer('analysis', parsedAna.requestId);
        }
      } else if (readFailed) {
        statusMessage.value = '正在等待先前分析任务的响应恢复...';
      }
    }
  } catch {}

  // Reconcile owning session (only for active recovery or running background job;
  // normal cold launch stays on the initial scope/history page).
  if (recoveredOwningSessionId) {
    const owningSession = savedSessions.value.find(s => s.id === recoveredOwningSessionId)
      || await spaceApi.getSession(recoveredOwningSessionId).catch(() => null);
    if (owningSession) {
      session.value = owningSession;
      policyRevision.value = owningSession.policy_revision || recoveredPlan?.policy_revision || 1;
      await hydrateSessionWorkspace(owningSession, activeScopeToken);
    }
  } else if (conflictJob.value) {
    await attachToRunningJob(conflictJob.value);
  }

  // Restore matching plan and receipts onto reconciled session
  if (recoveredPlan) {
    activePlan.value = recoveredPlan;
    clearInMemoryApproval();
    executionRecoveryPending.value = recoveredExecPending;
    if (recoveredPlan.items && recoveredPlan.items.some(i => i.status !== 'PENDING')) {
      applyPlanReceipts(recoveredPlan);
    }
    showActionReview.value = true;
  }

  // Restore analysis onto matching session only
  if (pendingAnalysisRestore && session.value?.id === pendingAnalysisRestore.sessionId) {
    const { nodeId, details } = pendingAnalysisRestore;
    selectedNode.value = { id: nodeId, name: details.name, relative_path: details.relative_path };
    selectedNodeDetails.value = details;
  }

  syncUnresolvedPointers();
});

onUnmounted(() => {
  stopTimer();
  abortInFlightQueries();
});
</script>

<template>
  <div class="explorer-shell" :class="{ 'has-workspace': !!overview }">
    <!-- Persistent Header + Scope / History / Cloud Bar -->
    <ScopeBar
      :volumes="volumes"
      :selected-root="selectedRoot"
      :custom-path="customPath"
      :scan-mode="scanMode"
      :cloud-authorized="cloudAuthorized"
      :saved-sessions="savedSessions"
      :session="session"
      :overview="overview"
      :is-scanning="isScanning"
      :is-cancelling="isCancelling"
      :current-job="currentJob"
      :conflict-job="conflictJob"
      :elapsed-seconds="elapsedSeconds"
      :scan-speed="scanSpeed"
      :active-volume="activeVolume"
      :has-overview="!!overview"
      :is-native="native"
      :selector-open="selectorOpen"
      :has-active-plan="!!activePlan"
      :show-action-review="showActionReview"
      :connection-ok="connectionOk"
      :deleting-session-id="deletingSessionId"
      :loading-session-id="loadingSessionId"
      :is-loading-sessions="isLoadingSessions"
      :sessions-error="sessionsError"
      @update:selected-root="selectedRoot = $event"
      @update:custom-path="customPath = $event"
      @update:scan-mode="scanMode = $event"
      @update:cloud-authorized="cloudAuthorized = $event"
      @update:selector-open="selectorOpen = $event"
      @pick-folder="pickWorkspaceFolder"
      @start-scan="startScan"
      @pause-scan="pauseScan"
      @resume-scan="resumeScan"
      @cancel-scan="cancelScan"
      @load-session="loadExistingSession"
      @delete-session="deleteExistingSession"
      @recognize-session="runRecognitionOnExisting"
      @view-session-plans="viewSessionPlans"
      @attach-conflict="attachToRunningJob"
      @terminate-conflict="terminateAllBackgroundJobs"
      @refresh-env="refreshEnvironment"
      @open-plan-review="showActionReview = true"
    />

    <!-- Plan verification and execution recovery -->
    <div v-if="activeUnresolvedList.length > 0" class="top-banner recovery" role="region" aria-label="清理结果同步">
      <AppIcon name="history" :size="14" />
      <div class="recovery-items">
        <span v-for="entry in activeUnresolvedList" :key="entry.op" class="recovery-chip">
          <span>{{ entry.message }}</span>
          <button
            type="button"
            class="sd-btn sd-btn-primary sd-btn-sm"
            :disabled="isReconciling"
            @click="reconcilePointer(entry.op)"
          >
            {{ isReconciling ? '同步中...' : '同步最新结果' }}
          </button>
          <button
            v-if="unconfirmedMissingOps.has(entry.op)"
            type="button"
            class="sd-btn sd-btn-danger sd-btn-sm"
            :disabled="isReconciling"
            @click="abandonUnresolvedPointer(entry.op)"
            title="未查到确认记录，放弃后远端结果仍属未知"
          >
            确认放弃并重置
          </button>
        </span>
      </div>
    </div>

    <!-- Compact Notification Banners -->
    <div v-if="errorMessage" class="top-banner error" role="alert">
      <AppIcon name="alert" :size="14" />
      <span class="banner-msg">{{ errorMessage }}</span>
      <button type="button" class="sd-btn sd-btn-sm" @click="errorMessage = ''">关闭</button>
    </div>

    <div v-else-if="statusMessage && !isScanning" class="top-banner info" role="status">
      <AppIcon name="info" :size="14" />
      <span class="banner-msg">{{ statusMessage }}</span>
      <button type="button" class="banner-dismiss" @click="statusMessage = ''" aria-label="关闭提示">
        <AppIcon name="close" :size="12" />
      </button>
    </div>

    <!-- Single-Row Overview Strip -->
    <SpaceOverview
      v-if="overview"
      :overview="overview"
      :session="session"
      :is-scanning="isScanning"
      @reset-scope="resetScope"
      @recognize-units="runRecognitionOnExisting(session)"
    />

    <!-- Main Split Workspace: Left Table + Right 360px Details -->
    <main v-if="overview" class="split-workspace">
      <section class="table-region">
        <FileTable
          :active-tab="activeTab"
          :units="units"
          :entries="entries"
          :selected-node="selectedNode"
          :draft-node-ids="draftNodeIds"
          :next-cursor="nextCursor"
          :has-more-units="hasMoreUnits"
          :total-units-count="overview?.units_count || 0"
          :filtered-units-total="unitsTotalFiltered"
          :top-level-units-count="unitsTopLevelCount"
          :unit-category-counts="unitsCategoryCounts"
          :server-unit-search="unitsServerFiltered"
          :server-entry-search="true"
          :entry-sort-by="entrySortBy"
          :scope-logical-bytes="overview?.logical_bytes || 0"
          :current-dir-logical-bytes="currentDirLogicalBytes"
          :is-loading-list="isLoadingList"
          :filter-text="filterText"
          :unit-category-filter="unitCategoryFilter"
          :dir-kind-filter="dirKindFilter"
          :breadcrumbs="breadcrumbs"
          :has-draft="draftItems.length > 0 || draftEffectiveCount > 0"
          @update:active-tab="handleTabChange"
          @update:unit-category-filter="handleUnitCategoryChange"
          @update:filter-text="handleFilterTextChange"
          @update:dir-kind-filter="handleDirKindFilterChange"
          @update:entry-sort-by="handleEntrySortChange"
          @select-node="selectNode"
          @toggle-draft="toggleDraft"
          @toggle-derived-group="toggleDerivedGroup"
          @select-all-visible="selectAllVisible"
          @load-more="loadEntries(nextCursor)"
          @load-more-units="loadMoreUnits"
          @drill-down="handleDrillDown"
          @navigate-breadcrumb="handleNavigateBreadcrumb"
        />
      </section>

      <!-- Desktop Adjacent Details OR Narrow Drawer Backdrop -->
      <div
        v-if="selectedNode"
        class="details-drawer-backdrop"
        @click.self="closeDetails"
      >
        <div class="details-region">
          <FileDetails
            :node="selectedNode"
            :node-details="selectedNodeDetails"
            :is-loading-details="isLoadingDetails"
            :is-analyzing="isAnalyzing"
            :cloud-authorized="cloudAuthorized"
            :is-in-draft="draftNodeIds.has(selectedNode.id)"
            :saved-decision="savedDecisionsMap.get(selectedNode.id)"
            @close="closeDetails"
            @toggle-draft="toggleDraft"
            @save-decision="saveDecision"
            @request-analysis="handleRequestAnalysis"
            @enable-cloud="cloudAuthorized = true"
          />
        </div>
      </div>

      <aside v-else class="details-empty-region" aria-label="详情占位">
        <div class="empty-inspector">
          <AppIcon name="file" :size="24" class="empty-ico" />
          <div class="empty-title">未选择对象</div>
          <p class="empty-desc">点击左侧列表中的任意目录或文件，即可查看本地抽样内容、观察事实与处理影响。</p>
        </div>
      </aside>
    </main>

    <!-- Floating Bottom Draft & Verification Bar -->
    <DecisionBar
      :draft-count="draftEffectiveCount"
      :draft-bytes="totalDraftBytes"
      :draft-items="draftItems"
      :has-subsumed="subsumedDraftIds.size > 0"
      :subsumed-count="subsumedDraftIds.size"
      :preview-budget-issue="previewBudgetIssue"
      :is-preparing-plan="isPreparingPlan"
      @create-preview="createPreviewPlan()"
      @retry-preview="retryPreviewWithMoreBudget"
      @clear-draft="clearDraft"
      @remove-item="removeDraftItem"
    />

    <!-- Action Review & Execution Confirmation Dialog -->
    <ActionReview
      :visible="showActionReview"
      :plan="activePlan"
      :root-path="overview?.root_path || session?.root_path || ''"
      :is-executing="isExecuting"
      :receipts="executionReceipts"
      :execution-summary="executionSummary"
      :has-approval-token="hasApprovalToken"
      :execution-recovery-pending="executionRecoveryPending"
      @close="showActionReview = false; clearRecoveryPointer('last_completed_plan')"
      @execute-plan="handleExecutePlan"
      @cancel-plan="cancelActivePlan"
      @reconcile-execution="reconcileExecutionState"
      @open-recycle-bin="handleOpenRecycleBin"
    />
  </div>
</template>

<style scoped>
.explorer-shell {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
  background: var(--bg-canvas);
  color: var(--text-primary);
}

.explorer-shell.has-workspace {
  height: 100vh;
  overflow: hidden;
}

.top-banner {
  padding: 7px 14px;
  border-bottom: 1px solid var(--border-default);
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  flex-shrink: 0;
}

.top-banner.recovery {
  background: var(--tone-amber-bg);
  border-bottom-color: var(--tone-amber-border);
  color: var(--tone-amber-text);
  flex-wrap: wrap;
}

.recovery-items {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  flex: 1;
}

.recovery-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.top-banner.error {
  background: var(--tone-rose-bg);
  border-bottom-color: var(--tone-rose-border);
  color: var(--tone-rose-text);
}

.top-banner.info {
  background: #f8fafc;
  color: var(--text-secondary);
}

.banner-msg {
  flex: 1;
  min-width: 0;
}

.banner-dismiss {
  border: none;
  background: transparent;
  color: var(--text-faint);
  display: inline-flex;
  padding: 2px;
}

.split-workspace {
  flex: 1;
  min-height: 0;
  display: flex;
  overflow: hidden;
  position: relative;
}

.table-region {
  flex: 1;
  min-width: 0;
  min-height: 0;
  border-right: 1px solid var(--border-default);
  display: flex;
  flex-direction: column;
}

.details-drawer-backdrop {
  width: 380px;
  height: 100%;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
}

.details-region {
  flex: 1 1 0%;
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.details-empty-region {
  width: 380px;
  flex-shrink: 0;
  background: var(--bg-surface);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
}

.empty-inspector {
  max-width: 240px;
  text-align: center;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
}

.empty-ico {
  color: var(--border-strong);
}

.empty-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}

.empty-desc {
  margin: 0;
  font-size: 11px;
  color: var(--text-faint);
  line-height: 1.5;
}

/* Narrow Window (< 940px): slide-over details drawer, hide empty placeholder */
@media (max-width: 940px) {
  .explorer-shell.has-workspace {
    height: auto;
    min-height: 100vh;
    overflow: visible;
  }

  .split-workspace {
    overflow: visible;
  }

  .table-region {
    border-right: none;
    min-height: 460px;
  }

  .details-empty-region {
    display: none;
  }

  .details-drawer-backdrop {
    position: fixed;
    inset: 0;
    z-index: 180;
    width: auto;
    height: 100vh;
    background: rgba(15, 23, 42, 0.35);
    align-items: flex-end;
    overflow: hidden;
  }

  .details-region {
    width: min(400px, 100vw);
    height: 100%;
    max-height: 100vh;
    overflow: hidden;
    box-shadow: -8px 0 28px rgba(15, 23, 42, 0.16);
  }
}
</style>
