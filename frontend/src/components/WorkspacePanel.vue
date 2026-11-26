<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { invoke, isTauri } from '@tauri-apps/api/core';
import { WorkspaceApi } from '../workspace-api.js';
import { ScanTask } from '../scan-task.js';
import { WorkspaceSelection, sameWorkspace } from '../workspace-selection.js';
import EvidenceReview from './EvidenceReview.vue';
import AssistantPanel from './AssistantPanel.vue';
import PackageAnalysis from './PackageAnalysis.vue';

const native = isTauri();
const selection = new WorkspaceSelection({ storage: localStorage, href: window.location.href,
  replaceUrl: url => window.history.replaceState(window.history.state, '', url) });
const root = ref(selection.root);
const scan = ref(null), plan = ref(null), history = ref([]), selected = ref([]);
const busy = ref(''), executing = ref(false), error = ref(''), notice = ref('');
const connected = ref(false), capabilities = ref({}), now = ref(Date.now());
const filter = ref('all'), search = ref(''), sort = ref('size');
const assistantCandidateIds = ref(null), assistantOnly = ref(false);
const page = ref(1), pageSize = 50, scanJob = ref(null), cancellingScan = ref(false);
const dialog = ref(null), confirmation = ref(null), planSection = ref(null);
const awaitingReceipt = ref(false), controlling = ref(false);
const assistantActive = ref(false);
const packageCandidate = ref(null), packageActive = ref(false), packageSection = ref(null);
const api = new WorkspaceApi({
  onConnection: value => { connected.value = value; },
  ...(native ? { resolveBase: () => invoke('workspace_backend').catch(message => { throw new Error(String(message)); }) }
    : { base: '/api/v1/workspace' }),
});
const executionActive = computed(() => executing.value || awaitingReceipt.value || plan.value?.status === 'EXECUTING');
const scanActive = computed(() => ['RECOVERING', 'QUEUED', 'RUNNING', 'CANCELLING'].includes(scanJob.value?.status) || !!scanJob.value?.result_pending);
const active = computed(() => executionActive.value || scanActive.value || assistantActive.value || packageActive.value);
const foreignTask = computed(() => scanJob.value?.root && !sameWorkspace(scanJob.value.root, root.value));
const foreignPlan = computed(() => plan.value?.root && !sameWorkspace(plan.value.root, root.value));
const scanPhase = computed(() => scanJob.value?.result_pending ? '正在读取检查结果' : ({
  RECOVERING: '正在恢复检查任务', QUEUED: '正在等待检查', RUNNING: '正在检查工作区',
  CANCELLING: '正在停止检查', COMPLETED: '检查完成', CANCELLED: '检查已取消',
  FAILED: '检查失败', INTERRUPTED: '上次检查已中断',
})[scanJob.value?.status]);
const scanSeconds = computed(() => Math.max(0, Math.floor(now.value / 1000 - (scanJob.value?.created_at || now.value / 1000))));
const scanTask = new ScanTask({
  api, storage: localStorage,
  onJob: job => {
    scanJob.value = job;
    const canonical = selection.observeJob(job);
    if (canonical) root.value = canonical;
  },
  onMessage: message => { notice.value = message; },
  onResult: result => {
    if (!selection.acceptSnapshot(result, scanJob.value)) {
      notice.value = '旧工作区的检查已完成，当前选择保留。要查看该工作区，请重新选择它。';
      return;
    }
    scan.value = result; root.value = result.root;
    packageCandidate.value = null;
    assistantCandidateIds.value = null; assistantOnly.value = false;
    selected.value = []; filter.value = 'all'; search.value = ''; page.value = 1;
    notice.value = result.coverage?.status === 'PARTIAL' ? '本轮检查已完成，仍有范围未深入。可继续发现目录，或只深入检查关心的候选。未完整核验的目录不可清理。'
      : !result.candidates.length ? '检查完成，未发现匹配的缓存或构建目录。'
      : result.candidates.some(c => c.eligible) ? '检查完成。请选择有重建证据的目录，预览后再确认。'
        : '检查完成。当前目录都缺少清理证据，可以展开查看本地证据与需要确认的事项。';
  },
});
const candidates = computed(() => scan.value?.candidates || []);
const eligible = computed(() => candidates.value.filter(c => c.eligible));
const candidateBytes = computed(() => candidates.value.reduce((sum, c) => sum + c.size_bytes, 0));
const assistantIds = computed(() => new Set(assistantCandidateIds.value || []));
const visible = computed(() => candidates.value.filter(c =>
  (!assistantOnly.value || assistantIds.value.has(c.candidate_id)) &&
  (filter.value === 'all' || (filter.value === 'eligible' ? c.eligible : !c.eligible)) &&
  c.path.toLowerCase().includes(search.value.toLowerCase())
).slice().sort((a, b) => sort.value === 'size' ? b.size_bytes - a.size_bytes : a.path.localeCompare(b.path)));
const pageCount = computed(() => Math.max(1, Math.ceil(visible.value.length / pageSize)));
const pageCandidates = computed(() => visible.value.slice((page.value - 1) * pageSize, page.value * pageSize));
watch([filter, search, sort, assistantOnly], () => { page.value = 1; });
const visibleEligible = computed(() => pageCandidates.value.filter(c => c.eligible));
const allVisibleSelected = computed(() => visibleEligible.value.length > 0 && visibleEligible.value.every(c => selected.value.includes(c.candidate_id)));
const selectedBytes = computed(() => candidates.value.filter(c => selected.value.includes(c.candidate_id)).reduce((sum, c) => sum + c.size_bytes, 0));
const pending = computed(() => plan.value?.items.filter(i => i.status === 'PENDING') || []);
const expired = computed(() => plan.value && now.value / 1000 >= plan.value.expires_at);
const minutesLeft = computed(() => Math.max(0, Math.ceil((plan.value?.expires_at * 1000 - now.value) / 60000)));
const moved = computed(() => plan.value?.items.filter(i => i.status === 'MOVED_TO_TRASH') || []);
const handled = computed(() => plan.value?.items.filter(i => ['MOVED_TO_TRASH', 'UNKNOWN', 'STALE', 'RETAINED_LIMIT'].includes(i.status)).length || 0);
const legacyPlan = computed(() => capabilities.value.content_bound_plans && pending.value.some(i => !i.content_binding));
const canExecute = computed(() => plan.value && ['DRAFT', 'APPROVED', 'PAUSED'].includes(plan.value.status) && !expired.value && pending.value.length && !legacyPlan.value && !active.value);
const statusNames = { DRAFT: '待确认', APPROVED: '已确认', EXECUTING: '执行中', PAUSED: '已暂停', CANCELLED: '已取消', REJECTED: '已拒绝', COMPLETED: '完成', COMPLETED_WITH_ISSUES: '已结束，部分项目需核验', PENDING: '待执行', MOVING: '正在移入回收站', MOVED_TO_TRASH: '已移入回收站', UNKNOWN: '结果不确定，需核验回收站', RETAINED_LIMIT: '证据读取超限，已保留', STALE: '文件或证据已变化，已跳过' };
function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
}
function formatDate(seconds) { return new Date(seconds * 1000).toLocaleString('zh-CN'); }
async function perform(label, operation) {
  if (busy.value) return;
  error.value = ''; notice.value = ''; busy.value = label;
  try { await operation(); } catch (e) { error.value = e.message; }
  finally { busy.value = ''; }
}
function rememberPlan(value) {
  if (plan.value?.id === value.id && plan.value.updated_at > value.updated_at) return;
  plan.value = value;
  localStorage.setItem('workspacePlanId', value.id);
}
async function loadHistory() { history.value = (await api.request('/plans')).plans; }
async function refreshReceipt() {
  if (!plan.value) return;
  rememberPlan(await api.request(`/plans/${plan.value.id}`));
  if (plan.value.status !== 'EXECUTING') awaitingReceipt.value = false;
}
async function manualRefresh() {
  try { error.value = ''; await refreshReceipt(); }
  catch (e) { error.value = e.message; }
}
async function reconnect() {
  await perform('正在连接', async () => {
    capabilities.value = (await api.connect()).capabilities || {};
    await scanTask.refresh();
    await refreshReceipt();
    await loadHistory();
    notice.value = '已连接本地服务，计划状态已更新。';
  });
}
async function pickFolder() {
  if (!native) return;
  await perform('选择目录', async () => {
    const path = await invoke('pick_workspace_folder');
    if (path) chooseWorkspace(path);
  });
}
function chooseWorkspace(path) {
  root.value = selection.choose(path);
  if (scan.value && !sameWorkspace(scan.value.root, root.value)) {
    scan.value = null;
    packageCandidate.value = null;
    assistantCandidateIds.value = null; assistantOnly.value = false;
    selected.value = [];
  }
  if (plan.value && !executionActive.value && !sameWorkspace(plan.value.root, root.value)) plan.value = null;
}
function loadAssistantResult(snapshot, candidateIds = null) {
  chooseWorkspace(snapshot.root);
  if (!selection.acceptSnapshot(snapshot)) return;
  scan.value = snapshot;
  packageCandidate.value = null;
  assistantCandidateIds.value = candidateIds;
  assistantOnly.value = Array.isArray(candidateIds);
  selected.value = []; filter.value = 'all'; search.value = ''; page.value = 1;
}
async function openPackages(candidate) {
  if (busy.value || active.value) return;
  packageCandidate.value = candidate;
  await nextTick();
  packageSection.value?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}
async function startScan() {
  if (active.value || !root.value.trim()) return;
  await perform('正在检查工作区', async () => {
    chooseWorkspace(root.value);
    if (!connected.value || !api.capabilities.scan_jobs) {
      capabilities.value = (await api.connect()).capabilities || {};
    }
    if (!api.capabilities.scan_jobs) throw new Error('当前服务尚未支持后台检查，请重启本地服务。');
    await scanTask.start(root.value.trim());
  });
}
async function cancelScan() {
  if (cancellingScan.value) return;
  cancellingScan.value = true;
  try { error.value = ''; await scanTask.cancel(); }
  catch (e) { error.value = e.message; }
  finally { cancellingScan.value = false; }
}
async function inspectMore(candidate = null) {
  if (!scan.value || active.value) return;
  if (candidate?.scan_detail?.reason === 'EVIDENCE_FILE_LIMIT') {
    notice.value = '单份项目证据超过读取上限，保留并需人工核验。修改证据后请重新检查工作区。';
    return;
  }
  await perform(candidate ? '正在深入检查' : '正在继续发现目录', async () => {
    chooseWorkspace(scan.value.root);
    await scanTask.start(scan.value.root, { source_scan_id: scan.value.id,
      ...(candidate ? { candidate_id: candidate.candidate_id } : {}) });
  });
}
function selectVisible() {
  if (allVisibleSelected.value) {
    const ids = new Set(visibleEligible.value.map(c => c.candidate_id));
    selected.value = selected.value.filter(id => !ids.has(id));
  } else {
    selected.value = [...new Set([...selected.value, ...visibleEligible.value.map(c => c.candidate_id)])];
  }
}
async function createPlan() {
  if (active.value || !selected.value.length) return;
  await perform('正在复核所选内容', async () => {
    try {
      rememberPlan(await api.request('/plans', 'POST', { scan_id: scan.value.id, candidate_ids: selected.value }, 120000));
    } catch (e) {
      await loadHistory().catch(() => {});
      throw e;
    }
    await loadHistory();
    await nextTick();
    planSection.value?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
}
async function openConfirmation(type, candidate = null) {
  if (busy.value || (type === 'execute' && !canExecute.value)) return;
  confirmation.value = { type, candidate, planId: plan.value?.id };
  await nextTick();
  dialog.value.showModal();
}
function closeConfirmation() { dialog.value?.close(); confirmation.value = null; }
async function acceptConfirmation() {
  const action = confirmation.value;
  if (!action) return;
  closeConfirmation();
  if (action.type === 'advice') {
    await perform('正在获取建议', async () => {
      const result = await api.request('/advice', 'POST', { scan_id: scan.value.id, candidate_ids: [action.candidate.candidate_id] }, 40000);
      action.candidate.advice = result.results[0];
    });
    return;
  }
  if (!canExecute.value || plan.value.id !== action.planId) return;
  await perform('正在执行计划', async () => {
    const approval = await api.request(`/plans/${plan.value.id}/approval`, 'POST', { approved: true });
    rememberPlan(approval.plan);
    executing.value = true;
    try {
      rememberPlan(await api.request(`/plans/${plan.value.id}/execute`, 'POST', { approval_token: approval.approval_token }, 120000));
    } catch (e) {
      // Query the ledger instead of replaying an execution after a lost response.
      awaitingReceipt.value = true;
      try { await refreshReceipt(); } catch { /* Preserve receipt and poll/reconnect. */ }
      throw new Error(`${e.message} 执行请求不会自动重发，请核对下方回执。`);
    } finally { executing.value = false; }
    await loadHistory();
  });
}
async function control(action) {
  if (controlling.value) return;
  controlling.value = true;
  try { error.value = ''; rememberPlan(await api.request(`/plans/${plan.value.id}/${action}`, 'POST')); }
  catch (e) { error.value = e.message; }
  finally { controlling.value = false; }
}
async function openPlan(id) {
  if (active.value) return;
  await perform('正在恢复计划', async () => {
    rememberPlan(await api.request(`/plans/${id}`));
    await nextTick();
    planSection.value?.scrollIntoView({ behavior: 'smooth' });
  });
}
let poll, ticker, polling = false;
onMounted(async () => {
  ticker = setInterval(() => { now.value = Date.now(); }, 1000);
  await perform('正在连接', async () => {
    await scanTask.restore();
    capabilities.value = (await api.connect()).capabilities || {};
    const savedScan = selection.cachedScanId();
    if (!scan.value && savedScan && capabilities.value.review_sessions) {
      try {
        const restored = await api.request(`/snapshots/${savedScan}`);
        if (selection.acceptSnapshot(restored)) {
          scan.value = restored; root.value = restored.root;
        }
      }
      catch (e) {
        if (e.status !== 404) throw e;
        localStorage.removeItem('workspaceScanResultId');
      }
    }
    const saved = localStorage.getItem('workspacePlanId');
    if (saved) {
      try {
        const restored = await api.request(`/plans/${saved}`);
        if (!selection.root || sameWorkspace(restored.root, selection.root) || restored.status === 'EXECUTING') {
          rememberPlan(restored);
        }
      }
      catch (e) {
        if (e.status !== 404) throw e;
        localStorage.removeItem('workspacePlanId');
        notice.value = '上次计划记录已不存在，可以重新检查工作区。';
      }
    }
    await loadHistory();
  });
  poll = setInterval(async () => {
    if (!active.value || polling) return;
    polling = true;
    try {
      if (scanActive.value) await scanTask.refresh();
      if (executionActive.value) await refreshReceipt();
    }
    catch { notice.value = scanActive.value ? '暂时无法更新检查进度。重新连接后会恢复已保存的任务。' : '暂时无法更新执行回执。请恢复连接后核验结果。'; }
    finally { polling = false; }
  }, 1000);
});
onUnmounted(() => { clearInterval(poll); clearInterval(ticker); });
</script>

<template>
  <div class="workspace">
    <header>
      <div><p class="eyebrow">SpaceDeletor / 本地工作区</p><h1>让工作区轻一点</h1><p>检查重建证据，预览清理计划，再移入回收站。</p></div>
      <div class="connection-box"><span class="connection" :class="{ online: connected }">{{ connected ? '本地服务已连接' : '本地服务未连接' }}</span><button :disabled="!!busy" @click="reconnect">重新连接</button></div>
    </header>
    <div v-if="error" role="alert" class="banner error">{{ error }}</div>
    <div v-if="notice" role="status" class="banner notice">{{ notice }}</div>
    <section class="panel" :aria-busy="!!busy || scanActive">
      <div class="section-head"><h2><span class="step">1</span> 检查工作区</h2><span>文件检查在本机完成</span></div>
      <label for="workspace-root">项目或工作区的完整路径</label>
      <form class="path-row" @submit.prevent="startScan">
        <input id="workspace-root" v-model="root" placeholder="例如 D:\\projects\\my-app" :disabled="!!busy || active" autocomplete="off" />
        <button v-if="native" type="button" @click="pickFolder" :disabled="!!busy || active">选择目录</button>
        <button class="primary" :disabled="!!busy || active || !root.trim()">{{ scanActive || busy === '正在检查工作区' ? '检查进行中…' : '检查工作区' }}</button>
      </form>
      <p class="muted">{{ native ? '支持原生目录选择。' : '浏览器版请粘贴路径；桌面版支持目录选择。' }} 不扫描整盘、系统目录或链接，跳过虚拟环境和 Git 数据。</p>
      <div v-if="scanJob" class="scan-progress" :aria-busy="scanActive">
        <p v-if="foreignTask" class="banner notice">正在恢复其他工作区的检查：{{ scanJob.root }}。当前选择保留，结果不会混入。</p>
        <div class="section-head"><strong role="status">{{ scanPhase }}{{ scanActive ? ' · ' + scanSeconds + ' 秒' : '' }}</strong><button v-if="scanActive" type="button" @click="cancelScan" :disabled="cancellingScan || ['RECOVERING', 'CANCELLING'].includes(scanJob.status) || scanJob.result_pending">{{ scanJob.status === 'CANCELLING' ? '正在取消…' : '取消检查' }}</button></div>
        <progress v-if="scanActive" aria-label="正在检查，工作区总量未知" />
        <p class="muted">已处理 {{ (scanJob.progress?.entries_checked || 0).toLocaleString() }} 个条目 · 已发现 {{ scanJob.progress?.candidate_count || 0 }} 个候选目录</p>
        <p v-if="scanJob.progress?.bytes_hashed" class="muted">已核验构建产物内容 {{ formatSize(scanJob.progress.bytes_hashed) }}。逐文件读取可发现改动，大缓存检查会更慢。</p>
        <p v-if="scanActive && scanJob.progress?.current_path" class="muted path-text">{{ scanJob.progress.current_path }}</p>
        <p v-if="scanJob.status === 'CANCELLING'" class="muted">会在当前文件读取返回后停止。取消的检查不会生成新结果。</p>
        <p v-if="scanJob.error" class="error">{{ scanJob.error }}</p>
      </div>
      <AssistantPanel v-if="capabilities.assistant_jobs" :api="api" :root="root" :capabilities="capabilities"
        :disabled="!!busy || scanActive || executionActive" @active="assistantActive = $event"
        @start-intent="chooseWorkspace" @result="loadAssistantResult" />
    </section>
    <section v-if="scan" class="panel">
      <div class="section-head"><h2><span class="step">2</span> {{ scanActive ? '上次完成的检查结果' : '检查结果' }}</h2><span>{{ scan.latency_ms >= 1000 ? (scan.latency_ms / 1000).toFixed(1) + ' 秒' : scan.latency_ms + ' ms' }}</span></div>
      <p class="muted path-text">{{ scan.root }}</p>
      <div v-if="scan.coverage?.status === 'PARTIAL'" class="banner notice" role="status">
        <p>仍有 {{ scan.coverage.pending_directories }} 处目录待发现，{{ scan.coverage.deferred_candidates }} 个候选尚未完整核验。已显示的体积可能只是下界。</p>
        <button v-if="scan.coverage.can_continue_discovery" :disabled="!!busy || active" @click="inspectMore()">继续发现目录</button>
        <p v-else-if="scan.coverage.pending_directories">单个目录的条目过多，继续枚举也会达到本轮上限。可选择更具体的项目子目录检查，已核验结果保留。</p>
      </div>
      <p v-if="assistantOnly" class="muted">以下统计覆盖原快照全部候选；助手筛选只影响目录列表。</p>
      <div class="stats"><div><strong>{{ formatSize(scan.eligible_bytes) }}</strong><span>有证据可清理</span></div><div><strong>{{ eligible.length }}</strong><span>可选择目录</span></div><div><strong>{{ candidates.length - eligible.length }}</strong><span>保留待核验</span></div><div><strong>{{ formatSize(candidateBytes) }}</strong><span>已观察候选体积</span></div></div>
      <p class="muted">字节码、有标准标识的工具缓存，以及有受管理产出记录并通过内容核验的构建缓存可生成计划。其他依赖、构建目录仍保留。</p>
      <div v-if="assistantCandidateIds !== null" class="banner notice">
        <p>助手列出 {{ assistantCandidateIds.length }} 项，原快照共有 {{ candidates.length }} 项。{{ assistantOnly ? '当前只显示助手所列项。' : '当前显示原快照全部候选。' }}仍需手动选择并预览。</p>
        <button type="button" @click="assistantOnly = !assistantOnly">{{ assistantOnly ? '显示全部候选' : '只看助手所列项' }}</button>
      </div>
      <div v-if="candidates.length" class="toolbar">
        <label for="candidate-filter" class="sr-only">筛选目录</label><select id="candidate-filter" v-model="filter"><option value="all">全部目录</option><option value="eligible">可清理</option><option value="review">待核验</option></select>
        <label for="candidate-search" class="sr-only">搜索路径</label><input id="candidate-search" v-model="search" placeholder="搜索目录路径" />
        <label for="candidate-sort" class="sr-only">排序</label><select id="candidate-sort" v-model="sort"><option value="size">体积从大到小</option><option value="path">路径排序</option></select>
        <button @click="selectVisible" :disabled="!!busy || active || !visibleEligible.length">{{ allVisibleSelected ? '取消本页全选' : '全选本页可清理项' }}</button>
      </div>
      <p v-if="!candidates.length" class="empty">{{ scan.coverage?.status === 'PARTIAL' ? '本轮已检查范围内尚未发现候选；还有目录待发现。' : '这个工作区暂时没有匹配的缓存或构建目录。' }}</p>
      <p v-else-if="!visible.length" class="empty">没有匹配的目录，请调整筛选条件。</p>
      <div v-if="packageCandidate" ref="packageSection">
        <PackageAnalysis :key="scan.id + ':' + packageCandidate.candidate_id" :api="api" :root="scan.root"
          :scan-id="scan.id" :candidate-id="packageCandidate.candidate_id"
          :disabled="!!busy || scanActive || executionActive || assistantActive" @active="packageActive = $event" />
      </div>
      <div v-for="candidate in pageCandidates" :key="candidate.candidate_id" class="candidate">
        <input type="checkbox" v-model="selected" :value="candidate.candidate_id" :disabled="!!busy || active || !candidate.eligible" :aria-label="'选择 ' + candidate.path" />
        <div class="candidate-body"><strong>{{ candidate.path }}</strong><ul><li v-for="evidence in candidate.evidence" :key="evidence">{{ evidence }}</li></ul>
          <button v-if="candidate.kind === 'node_modules' && candidate.project && capabilities.package_analysis" type="button" :disabled="!!busy || active" @click="openPackages(candidate)">按包分析（只读）</button>
          <button v-if="candidate.size_exact === false" :disabled="!!busy || active || candidate.scan_detail?.reason === 'EVIDENCE_FILE_LIMIT'" @click="inspectMore(candidate)">{{ candidate.scan_detail?.reason === 'EVIDENCE_FILE_LIMIT' ? '单份证据过大，需人工核验' : '深入检查这个目录' }}</button>
          <EvidenceReview v-else-if="!candidate.eligible" :candidate="candidate" :scan-id="scan.id" :api="api" :enabled="capabilities.evidence_review" :durable="capabilities.review_sessions" :cloud-enabled="capabilities.cloud_advice" :disabled="!!busy || active" />
        </div>
        <div class="candidate-meta"><strong>{{ candidate.size_exact === false ? (candidate.size_bytes ? '至少 ' + formatSize(candidate.size_bytes) : '尚未测得体积') : formatSize(candidate.size_bytes) }}</strong><span class="badge" :class="{ eligible: candidate.eligible }">{{ candidate.size_exact === false ? '尚未完整检查' : candidate.eligible ? '可生成计划' : '保留，需核验' }}</span></div>
      </div>
      <nav v-if="visible.length > pageSize" class="pagination" aria-label="候选目录分页">
        <span>共 {{ visible.length }} 项 · 第 {{ page }} / {{ pageCount }} 页 · 每页 {{ pageSize }} 项</span>
        <button :disabled="page === 1" @click="page--">上一页</button><button :disabled="page === pageCount" @click="page++">下一页</button>
      </nav>
      <details v-if="scan.skipped.length"><summary>{{ scan.skipped.length }} 个目录跳过检查，展开查看原因</summary><p v-for="item in scan.skipped" :key="item.path" class="path-text">{{ item.path }}：{{ item.reason }}</p></details>
      <div v-if="candidates.length" class="actions"><span>已选择 {{ selected.length }} 项 · {{ formatSize(selectedBytes) }}{{ selected.length > 500 ? ' · 每次计划最多 500 项，请减少选择' : '' }}</span><button class="primary" :disabled="!!busy || active || !selected.length || selected.length > 500" @click="createPlan">预览清理计划</button></div>
    </section>
    <section v-if="plan" ref="planSection" class="panel">
      <p v-if="foreignPlan" class="banner notice">这份计划属于其他工作区，请核对下方路径与回执；当前工作区选择保留。</p>
      <div class="section-head"><h2><span class="step">3</span> 清理计划</h2><span class="badge">{{ statusNames[plan.status] || plan.status }}</span></div>
      <p class="muted path-text">{{ plan.root }}</p>
      <p v-if="['DRAFT', 'APPROVED', 'PAUSED'].includes(plan.status)" class="muted">{{ expired ? '计划已过期，请重新检查并生成计划。' : '计划有效期还剩约 ' + minutesLeft + ' 分钟。执行前会重新检查文件和项目证据。' }}</p>
      <p v-if="legacyPlan" class="banner notice">这份旧预览缺少文件内容核验，请重新选择候选并生成计划。原有回执保留。</p>
      <p v-else-if="pending.length && capabilities.content_bound_plans" class="muted">已固定预览时的文件内容；执行前再次核对，内容变化的项目会保留。</p>
      <p v-if="awaitingReceipt" role="status" class="notice">正在核对上次请求的执行回执，请勿重复操作。</p>
      <div v-if="active" class="progress-row"><progress :value="handled" :max="plan.items.length" :aria-label="'已处理 ' + handled + ' 项'" /><span>{{ handled }} / {{ plan.items.length }} 项已处理</span></div>
      <p v-if="['COMPLETED', 'COMPLETED_WITH_ISSUES'].includes(plan.status)" role="status" class="receipt">已移入回收站 {{ moved.length }} 项 · {{ formatSize(moved.reduce((sum, item) => sum + item.size_bytes, 0)) }}。{{ plan.status === 'COMPLETED_WITH_ISSUES' ? '请查看跳过或待核验项目。' : '可在系统回收站恢复。' }}</p>
      <div v-for="item in plan.items" :key="item.candidate_id" class="plan-item"><div><strong>{{ item.path }}</strong><p class="muted">{{ formatSize(item.size_bytes) }}</p><p v-if="item.error" class="error">{{ item.error }}</p></div><span>{{ statusNames[item.status] || item.status }}</span></div>
      <p v-if="plan.error" class="error">{{ plan.error }}</p>
      <p class="muted">已完成项不会重复执行；结果不确定的项目需核验回收站。移入回收站不代表磁盘空间已立即释放。</p>
      <div class="actions">
        <button @click="manualRefresh" :disabled="!!busy && !active">刷新回执</button>
        <button v-if="plan.status === 'EXECUTING'" @click="control('pause')" :disabled="controlling || plan.pause_requested">{{ plan.pause_requested ? '当前项结束后暂停' : '请求暂停' }}</button>
        <button v-if="['DRAFT', 'APPROVED', 'PAUSED'].includes(plan.status)" @click="control('cancel')" :disabled="!!busy || active || controlling">取消计划</button>
        <button v-if="['DRAFT', 'APPROVED', 'PAUSED'].includes(plan.status)" class="primary" @click="openConfirmation('execute')" :disabled="!!busy || !canExecute">{{ plan.status === 'PAUSED' ? '确认并继续剩余项' : '确认清理…' }}</button>
      </div>
    </section>
    <details v-if="history.length" class="panel history"><summary>最近清理计划 · {{ history.length }}</summary><button v-for="entry in history" :key="entry.id" class="history-entry" :disabled="!!busy || active" @click="openPlan(entry.id)"><span class="path-text">{{ entry.root }}<small>{{ formatDate(entry.created_at) }} · {{ entry.items.length }} 项</small></span><span>{{ statusNames[entry.status] || entry.status }}</span></button></details>
    <footer>本地检查无需模型或 API Key。云端建议 {{ capabilities.cloud_advice ? '已配置，按需请求' : '未启用' }}。</footer>
    <dialog ref="dialog" @cancel="confirmation = null" @close="confirmation = null" aria-labelledby="confirmation-title">
      <template v-if="confirmation">
        <h2 id="confirmation-title">{{ confirmation.type === 'execute' ? '确认移入回收站' : '确认获取云端建议' }}</h2>
        <template v-if="confirmation.type === 'execute'">
          <p>将以下 {{ pending.length }} 个目录移入系统回收站，共 {{ formatSize(pending.reduce((sum, i) => sum + i.size_bytes, 0)) }}。</p>
          <ul class="confirmation-paths"><li v-for="item in pending" :key="item.candidate_id">{{ item.path }}</li></ul>
          <p class="muted">执行前重新核验；发生变化的项目会跳过。建议先关闭正在写入这些缓存的工具。</p>
        </template>
        <p v-else>发送目录类型、大小、清单名称和重建证据，最多请求一次云端模型；不发送绝对路径或文件内容。建议不会使目录获得清理资格。</p>
        <div class="actions"><button autofocus @click="closeConfirmation">返回检查</button><button class="primary" :disabled="confirmation.type === 'execute' && !canExecute" @click="acceptConfirmation">{{ confirmation.type === 'execute' ? '确认移入回收站' : '确认发送' }}</button></div>
      </template>
    </dialog>
  </div>
</template>

<style scoped>
.workspace { max-width: 1120px; margin: 0 auto; padding: 40px 24px; }
header, .section-head, .path-row, .actions, .candidate, .plan-item, .toolbar { display: flex; align-items: center; gap: 14px; }
header, .section-head, .plan-item { justify-content: space-between; }
header { margin-bottom: 28px; } h1 { margin: 6px 0 12px; font-size: 32px; letter-spacing: -.03em; } h2 { font-size: 19px; margin: 0; }
header p { margin: 0; color: #64748b; line-height: 1.6; } .eyebrow { font-size: 12px; letter-spacing: .06em; font-weight: 700; }
.panel { background: white; border: 1px solid #dfe5ed; border-radius: 16px; padding: 24px; margin-bottom: 20px; }
.section-head { margin-bottom: 18px; } .step { display: inline-flex; width: 27px; height: 27px; align-items: center; justify-content: center; margin-right: 5px; border-radius: 50%; background: #eff4ff; color: #1e40af; font-size: 14px; }
label { display: block; margin-bottom: 10px; font-size: 14px; font-weight: 600; }
input:not([type=checkbox]), select { padding: 11px 12px; border: 1px solid #cbd5e1; border-radius: 8px; background: #fff; color: #334155; }
input:not([type=checkbox]) { flex: 1; min-width: 100px; } input[type=checkbox] { width: 17px; height: 17px; accent-color: #1e40af; flex-shrink: 0; }
button { border: 1px solid #cbd5e1; border-radius: 8px; background: white; padding: 10px 14px; color: #334155; white-space: nowrap; }
button.primary { background: #1e40af; color: white; border-color: #1e40af; }
button:hover:not(:disabled) { filter: brightness(.95); } :focus-visible { outline: 3px solid #93b4ff; outline-offset: 3px; }
.muted, .section-head > span, .actions > span, footer { font-size: 13px; color: #64748b; line-height: 1.7; }
.stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; padding: 18px; background: #f7f9fc; border-radius: 10px; }
.stats div { display: flex; flex-direction: column; gap: 6px; } .stats strong { font-size: 22px; } .stats span { font-size: 12px; color: #64748b; }
.toolbar { flex-wrap: wrap; margin: 20px 0 6px; } .candidate { align-items: flex-start; padding: 20px 0; border-bottom: 1px solid #edf0f5; } .candidate input { margin-top: 3px; }
.candidate-body { flex: 1; min-width: 0; } strong, .path-text { overflow-wrap: anywhere; } .candidate strong, .plan-item strong { font-size: 14px; }
ul { padding-left: 18px; font-size: 13px; color: #64748b; line-height: 1.8; margin-bottom: 0; }
.candidate-meta, .connection-box { display: flex; flex-direction: column; align-items: flex-end; gap: 10px; font-size: 13px; }
.badge, .connection { padding: 6px 10px; border-radius: 7px; background: #f1f5f9; color: #64748b; font-size: 12px; }
.badge.eligible, .connection.online { background: #e8f5ed; color: #166534; }
.actions { margin-top: 20px; justify-content: flex-end; flex-wrap: wrap; } .actions > span { margin-right: auto; }
.plan-item { padding: 16px 0; border-bottom: 1px solid #edf0f5; font-size: 13px; } .plan-item > div { min-width: 0; } .plan-item > span { min-width: 100px; text-align: right; } .plan-item p { margin: 7px 0 0; }
.error { color: #b91c1c; font-size: 13px; line-height: 1.7; } .banner { padding: 14px 18px; border-radius: 9px; margin-bottom: 16px; } .banner.error { background: #fef2f2; }
.notice, .busy-line { font-size: 13px; color: #1e40af; line-height: 1.7; } .banner.notice { background: #eff4ff; }
.empty { padding: 20px 0; color: #64748b; } details { font-size: 13px; color: #64748b; } summary { cursor: pointer; line-height: 1.7; }
.progress-row { display: flex; align-items: center; gap: 16px; font-size: 13px; color: #64748b; } progress { flex: 1; accent-color: #1e40af; }
.scan-progress { margin-top: 20px; padding: 16px; border-radius: 10px; background: #f7f9fc; }
.scan-progress .section-head { margin-bottom: 10px; font-size: 14px; } .scan-progress progress { width: 100%; height: 8px; } .scan-progress p { margin: 10px 0 0; }
.pagination { display: flex; justify-content: flex-end; align-items: center; gap: 12px; margin-top: 18px; flex-wrap: wrap; font-size: 13px; color: #64748b; } .pagination span { margin-right: auto; }
.receipt { padding: 14px; border-radius: 8px; background: #e8f5ed; color: #166534; font-size: 14px; line-height: 1.7; }
.history-entry { margin-top: 14px; width: 100%; display: flex; justify-content: space-between; gap: 16px; text-align: left; white-space: normal; }
.history-entry small { display: block; margin-top: 5px; color: #64748b; } footer { text-align: center; margin: 24px 0; }
dialog { border: 1px solid #dfe5ed; border-radius: 16px; padding: 28px; max-width: 620px; width: calc(100% - 32px); color: #203047; box-shadow: 0 24px 70px #0f172a33; }
dialog::backdrop { background: #0f172a66; } dialog p { line-height: 1.7; font-size: 14px; } .confirmation-paths { max-height: 240px; overflow: auto; overflow-wrap: anywhere; padding: 14px 14px 14px 32px; background: #f7f9fc; border-radius: 8px; }
.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; }
@media (max-width: 700px) { header, .path-row, .section-head { align-items: stretch; flex-direction: column; } h1 { font-size: 28px; } .connection-box { flex-direction: row; align-items: center; justify-content: space-between; } .stats { grid-template-columns: repeat(2, 1fr); } .candidate { flex-wrap: wrap; } .candidate-meta { align-items: flex-start; margin-left: 31px; } .workspace { padding: 24px 16px; } .panel { padding: 20px; } .plan-item { align-items: flex-start; flex-direction: column; gap: 10px; } .plan-item > span { text-align: left; } .toolbar input { flex-basis: 100%; } }
</style>
