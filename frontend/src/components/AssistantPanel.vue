<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { AssistantTask } from '../assistant-task.js';
import { AssistantHistory } from '../assistant-history.js';
import { sameWorkspace } from '../workspace-selection.js';
const props = defineProps({ api: Object, root: String, capabilities: Object, disabled: Boolean });
const emit = defineEmits(['active', 'start-intent', 'result']);
const task = ref(''), job = ref(null), busy = ref(false), message = ref(''), error = ref('');
const requiredTargets = ref('');
const targetStatuses = { COMPLETE: '完整返回', PARTIAL: '尚未完整检查', NOT_REPORTED: '未列入结果', UNVERIFIED: '尚未核对' };
const evidenceInfo = ref(null), evidenceOpen = ref(false);
let selectionRevision = 0;
function resetEvidence() { evidenceInfo.value = null; evidenceOpen.value = false; }
watch(() => props.root, () => { selectionRevision++; resetEvidence(); }, { flush: 'sync' });
watch(() => job.value?.id + ':' + job.value?.result?.scan_id, resetEvidence, { flush: 'sync' });
const historyOpen = ref(false), historyError = ref('');
const historyState = ref({ root: '', items: [], nextCursor: null, busy: false });
const history = new AssistantHistory({ api: props.api, onChange: value => { historyState.value = value; } });
watch(() => props.root, root => { history.reset(root); historyOpen.value = false; historyError.value = ''; });
const assistant = new AssistantTask({ api: props.api, storage: localStorage,
  onJob: value => { job.value = value; }, onMessage: value => { message.value = value; } });
const running = computed(() => ['RECOVERING', 'QUEUED', 'RUNNING', 'CANCELLING'].includes(job.value?.status));
watch([running, busy], () => emit('active', running.value || busy.value), { immediate: true });
const foreign = computed(() => job.value?.root && !sameWorkspace(job.value.root, props.root));
const names = { RECOVERING: '正在核对原请求', QUEUED: '等待智能检查', RUNNING: '正在智能检查',
  CANCELLING: '正在停止', CANCELLED: '已停止', INTERRUPTED: '上次检查已中断',
  INCOMPLETE: '检查未完成', COMPLETED: '所列候选事实已核对' };
const tools = { start_scan: '发现候选', continue_scan: '继续发现目录', refine_candidate: '深入一个候选',
  get_scan_status: '查询本地检查', list_candidates: '读取候选页', inspect_candidate: '核验本地证据' };
const failureReasons = { REQUIRED_TARGETS_INCOMPLETE: '所列事实已核对，但必查目录未全部完整返回',
  INVALID_REQUIRED_TARGETS: '必查目录格式无效', REQUEST_BUDGET_EXHAUSTED: '已达到本次模型请求上限',
  SCAN_BUDGET_EXHAUSTED: '已达到本次扫描轮数上限', TOOL_BUDGET_EXHAUSTED: '已达到本次工具调用上限',
  CONTEXT_BUDGET_EXHAUSTED: '已达到本次模型上下文上限',
  TOOL_RESULT_BUDGET_EXHAUSTED: '本地结果超出本次模型输入上限', TIME_BUDGET_EXHAUSTED: '已达到本次检查时长上限',
  FINAL_RESPONSE_REQUIRED: '助手在收尾时仍请求了工具，未接受为最终结论',
  INVALID_FINAL_CANDIDATES: '助手返回的候选数量或格式不符合要求，未接受为最终结论' };
function candidateStatus(row) {
  if (row.size_exact !== true) {
    if (row.detail_limit === 'EVIDENCE_FILE_LIMIT') return '单份证据过大，保留；重复深入无法绕过，需人工核验';
    if (row.detail_limit === 'EVIDENCE_TOTAL_LIMIT') return '本轮证据读取额度已用完，保留；载入后可只深入这个目录';
    return '未完整检查，保留；载入后可按需深入';
  }
  return row.eligible === true ? '符合程序规则，可预览' : '尚未符合清理规则，保留';
}
function evidenceFor(row) {
  return evidenceInfo.value?.rows.find(item => item.candidate_id === row.candidate_id)?.evidence || [];
}
async function perform(operation) {
  busy.value = true; error.value = ''; message.value = '';
  try { await operation(); } catch (e) { error.value = e.message; }
  finally { busy.value = false; }
}
async function start() {
  if (props.disabled || busy.value || running.value || !props.root.trim() || !task.value.trim()) return;
  emit('start-intent', props.root);
  await perform(() => assistant.start(props.root.trim(), task.value.trim(),
    props.capabilities.assistant_target_coverage ? requiredTargets.value.split(/\r?\n/).filter(value => value !== '') : []));
}
async function refresh() { await perform(() => assistant.refresh()); }
async function cancel() { await perform(() => assistant.cancel()); }
async function loadHistory(more = false) {
  if (props.disabled || historyState.value.busy || !props.root.trim()) return;
  const root = props.root; historyOpen.value = true; historyError.value = '';
  try { await history.load(root, more); }
  catch (e) { if (sameWorkspace(root, props.root)) historyError.value = e.message; }
}
async function openHistory(entry) {
  if (props.disabled || busy.value || running.value || historyState.value.busy) return;
  const root = props.root;
  await perform(() => assistant.open(entry.id, root, () => sameWorkspace(root, props.root)));
}
function historyDate(value) { return new Date(value * 1000).toLocaleString('zh-CN'); }
async function readSnapshot(saved, revision) {
  const scanId = saved?.result?.scan_id || saved?.saved_scan?.scan_id;
  const snapshot = await props.api.request('/snapshots/' + scanId);
  const currentScanId = job.value?.result?.scan_id || job.value?.saved_scan?.scan_id;
  if (revision !== selectionRevision || job.value?.id !== saved.id || currentScanId !== scanId
      || !sameWorkspace(job.value?.root, saved.root)) {
    message.value = '当前选择已变化，未载入之前请求的快照。';
    return null;
  }
  if (snapshot.id !== scanId || !sameWorkspace(snapshot.root, saved.root) || !Array.isArray(snapshot.candidates)) {
    throw new Error('结果与任务工作区不匹配，请保留记录并重新核对。');
  }
  const observed = new Map(snapshot.candidates.map(row => [row.candidate_id, row]));
  if (observed.size !== snapshot.candidates.length || (saved.result?.candidates || []).some(row => {
    const source = observed.get(row.candidate_id);
    return !source || (source.size_exact ?? true) !== row.size_exact || source.eligible !== row.eligible
      || ['kind', 'size_bytes', 'file_count'].some(key => key in row && source[key] !== row[key]);
  })) throw new Error('所列候选与原快照事实不匹配，未载入；请保留记录并重新核对。');
  return snapshot;
}
async function viewEvidence() {
  if (props.disabled || busy.value || running.value || !job.value?.result?.candidates?.length) return;
  if (evidenceInfo.value) { evidenceOpen.value = !evidenceOpen.value; return; }
  const saved = job.value, revision = selectionRevision;
  await perform(async () => {
    const snapshot = await readSnapshot(saved, revision);
    if (!snapshot) return;
    const selected = new Set(saved.result.candidates.map(row => row.candidate_id));
    evidenceInfo.value = { candidateCount: snapshot.candidates.length,
      rows: snapshot.candidates.filter(row => selected.has(row.candidate_id)).map(row => ({
        candidate_id: row.candidate_id, evidence: Array.isArray(row.evidence)
          ? row.evidence.filter(value => typeof value === 'string') : [] })) };
    evidenceOpen.value = true;
  });
}
async function load() {
  if (props.disabled || busy.value || running.value) return;
  const saved = job.value;
  const scanId = saved?.result?.scan_id || saved?.saved_scan?.scan_id;
  if (!scanId) return;
  const revision = selectionRevision;
  await perform(async () => {
    const snapshot = await readSnapshot(saved, revision);
    if (!snapshot) return;
    if (saved.result) emit('result', snapshot, saved.result.candidates.map(row => row.candidate_id));
    else emit('result', snapshot);
    message.value = '已载入本地检查快照，请核对覆盖范围后选择和预览。';
  });
}
let timer, polling = false;
onMounted(async () => {
  await perform(() => assistant.restore());
  timer = setInterval(async () => {
    if (!running.value || polling || busy.value) return;
    polling = true;
    try { await assistant.refresh(); }
    catch { message.value = '暂时无法更新进度，保留原请求，恢复连接后继续查询。'; }
    finally { polling = false; }
  }, 1000);
});
onUnmounted(() => { clearInterval(timer); emit('active', false); });
</script>

<template>
  <section class="assistant-panel" aria-labelledby="assistant-title">
    <h2 id="assistant-title">让助手按需检查</h2>
    <p>说明你想检查的范围，DeepSeek 会选择发现、分页或深入。清理仍需你核对并确认。</p>
    <form @submit.prevent="start">
      <label for="assistant-task">检查需求</label>
      <textarea id="assistant-task" v-model="task" maxlength="2000" rows="2" :disabled="disabled || running || busy"
        placeholder="例如：只深入 .ruff_cache，其他未完成目录先保留" />
      <p class="muted">将需求及候选相对路径、体积和核验证据发送给 DeepSeek。每次最多 6 次模型请求、2 轮本地扫描。</p>
      <template v-if="capabilities.assistant_target_coverage">
        <label for="assistant-targets">必查缓存或构建目录（可选）</label>
        <textarea id="assistant-targets" v-model="requiredTargets" maxlength="5130" rows="2"
          :disabled="disabled || running || busy" placeholder="每行一个相对路径，例如 frontend/dist" />
        <p class="muted">最多 10 项。只有完整检查并列入最终结果才算完成；不代表可以清理。未填时仅核对所列事实。</p>
      </template>
      <button type="submit" :disabled="disabled || running || busy || !root.trim() || !task.trim() || !capabilities.assistant_cloud">发送需求并检查</button>
      <span v-if="!capabilities.assistant_cloud" class="muted">需要有效的 DeepSeek Flash 配置</span>
    </form>
    <div v-if="capabilities.assistant_history" class="assistant-history">
      <button type="button" :disabled="disabled || historyState.busy || !root.trim()" @click="loadHistory(false)">查看本工作区的历史检查</button>
      <p class="muted">每页 10 条。读取原记录，不重新调用模型；打开后仍需主动载入检查结果。</p>
      <p v-if="historyError" role="alert">{{ historyError }}</p>
      <div v-if="historyOpen" :aria-busy="historyState.busy">
        <p v-if="!historyState.busy && !historyError && !historyState.items.length">本工作区暂无助手记录。</p>
        <button v-for="entry in historyState.items" :key="entry.id" type="button" class="history-entry"
          :disabled="disabled || busy || running || historyState.busy" @click="openHistory(entry)">
          <strong>{{ names[entry.status] || '记录需核对' }}</strong> · {{ historyDate(entry.created_at) }}<br />{{ entry.task_preview }}
        </button>
        <button v-if="historyState.nextCursor" type="button" :disabled="disabled || historyState.busy" @click="loadHistory(true)">更早一页</button>
      </div>
    </div>
    <p v-if="error" role="alert">{{ error }}</p><p v-if="message" role="status">{{ message }}</p>
    <div v-if="job" class="assistant-status" :aria-busy="running">
      <strong>{{ names[job.status] || job.status }}</strong>
      <p v-if="foreign">正在显示其他工作区的记录；当前选择保留。</p>
      <p class="path">{{ job.root }}</p><p>{{ job.task }}</p>
      <progress v-if="running" aria-label="智能检查进行中，结果范围待核对" />
      <p v-if="job.last_tool">最近步骤：{{ tools[job.last_tool] || '核对结果' }}</p>
      <p v-if="job.request_count">模型请求 {{ job.request_count }} / {{ job.request_limit || 6 }}；
        {{ job.total_tokens == null ? '已知用量 ' + (job.known_total_tokens || 0) + ' Token，仍有用量待核对' : '用量 ' + job.total_tokens + ' Token' }}</p>
      <p v-else>尚未发送模型请求</p>
      <p v-if="job.error" role="status">{{ job.error }}</p>
      <p v-if="failureReasons[job.failure_code]">{{ failureReasons[job.failure_code] }}。不会自动加大预算或重发请求。</p>
      <div v-if="job.task_coverage?.required_count">
        <p>必查目录完整返回 {{ job.task_coverage.complete_count }} / {{ job.task_coverage.required_count }} 项。此项只核对明确填写的路径。</p>
        <ul><li v-for="target in job.task_coverage.targets" :key="target.relative_path">
          {{ target.relative_path }}：{{ targetStatuses[target.status] || '需要核对' }}
        </li></ul>
      </div>
      <button type="button" :disabled="busy" @click="refresh">查询原记录</button>
      <button v-if="running" type="button" :disabled="busy || ['RECOVERING','CANCELLING'].includes(job.status)" @click="cancel">停止后续检查</button>
      <div v-if="job.result">
        <p>{{ job.result.coverage.status === 'PARTIAL' ? '整体仍有未完成范围' : '本轮范围已检查完整' }}。所列事实与快照一致，不保证已找全需求涉及的目录。</p>
        <p class="muted">助手列出 {{ job.result.candidates.length }} 项。载入后先显示所列项，可切换查看原快照的全部候选；文件变化后需重新检查。</p>
        <button v-if="job.result.candidates.length" type="button" :disabled="busy || disabled" @click="viewEvidence">{{ evidenceOpen ? '收起本地证据' : '查看本地证据（不调用模型）' }}</button>
        <p v-if="evidenceOpen && evidenceInfo" class="muted">原快照共有 {{ evidenceInfo.candidateCount }} 个候选。以下只展示助手所列项在检查时保存的本地证据。</p>
        <ul><li v-for="row in job.result.candidates" :key="row.candidate_id"><strong>{{ row.relative_path }}</strong>：{{ candidateStatus(row) }}
          <ul v-if="evidenceOpen && evidenceFor(row).length" class="candidate-evidence"><li v-for="(item, index) in evidenceFor(row)" :key="index">{{ item }}</li></ul>
          <p v-else-if="evidenceOpen" class="muted">原快照未记录逐项证据；可载入后查看完整结果。</p>
        </li></ul>
        <button type="button" :disabled="busy || disabled" @click="load">载入检查结果，再选择和预览</button>
      </div>
      <div v-else-if="!running && job.saved_scan">
        <p>这是已保存的本地检查结果，助手未通过本次完整验收。载入已有结果无需再次调用模型。</p>
        <p>此快照包含 {{ job.saved_scan.candidate_count }} 个候选，{{ job.saved_scan.partial_candidate_count }} 个尚未完整检查。
          {{ job.saved_scan.coverage.status === 'PARTIAL' ? '整体仍有未完成范围，可载入后继续发现或只深入目标。' : '本轮检查范围完整，仍需核对是否符合你的需求。' }}</p>
        <button type="button" :disabled="busy || disabled" @click="load">载入已有检查结果并继续</button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.assistant-panel { margin-top: 22px; padding-top: 18px; border-top: 1px solid #dce5e0; }
h2 { font-size: 17px; } p { line-height: 1.6; } label { display: block; margin: 12px 0 6px; }
textarea { display: block; box-sizing: border-box; width: 100%; padding: 12px; border: 1px solid #bdccc3; border-radius: 8px; font: inherit; }
button { padding: 9px 14px; margin: 4px 10px 4px 0; border: 1px solid #bccbc1; border-radius: 7px; background: #fff; cursor: pointer; }
button[type=submit] { background: #176346; color: #fff; } button:disabled { opacity: .5; cursor: default; }
.muted { color: #5f7067; font-size: 13px; }.path { overflow-wrap: anywhere; }.assistant-status { margin-top: 16px; padding: 14px; background: #f2f6f3; border-radius: 9px; }
.assistant-history { margin-top: 16px; }.history-entry { display: block; width: 100%; text-align: left; overflow-wrap: anywhere; line-height: 1.6; }
li { overflow-wrap: anywhere; margin-bottom: 6px; } progress { width: 100%; }
</style>
