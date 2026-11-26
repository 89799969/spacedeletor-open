<script setup>
import { computed, ref, watch } from 'vue';
import { ReviewTask } from '../review-task.js';

const props = defineProps({ candidate: { type: Object, required: true }, scanId: { type: String, required: true },
  api: { type: Object, required: true }, enabled: Boolean, cloudEnabled: Boolean, durable: Boolean, disabled: Boolean });
const report = ref(null), error = ref(''), busy = ref(false);
const usage = ref('unknown'), manualChanges = ref('unknown'), confirmation = ref(null);
const session = ref(null);
const sessionNames = { READY: '本地检查可继续', RUNNING: '核验进行中', WAITING_CONTEXT: '等待使用背景',
  COMPLETED: '核验完成', INTERRUPTED: '步骤中断，可继续本地检查', STALE: '目录已变化，请重新检查',
  CANCELLED: '核验已结束', EXPIRED: '核验已过期，请重新检查' };
const ended = computed(() => ['STALE', 'CANCELLED', 'EXPIRED'].includes(session.value?.status));
const checking = computed(() => busy.value || session.value?.status === 'RUNNING');
const contextChanged = computed(() => !!session.value &&
  (usage.value !== session.value.context.usage || manualChanges.value !== session.value.context.manual_changes));
const canContinue = computed(() => !session.value || ['READY', 'INTERRUPTED'].includes(session.value.status) || contextChanged.value);
let task;
let revision = 0;
watch(() => [props.scanId, props.candidate.candidate_id, props.candidate.fingerprint, props.durable], () => {
  revision++;
  report.value = null; error.value = ''; usage.value = 'unknown'; manualChanges.value = 'unknown';
  session.value = null;
  const generation = revision;
  task = new ReviewTask({ api: props.api, storage: localStorage, scanId: props.scanId,
    candidateId: props.candidate.candidate_id, onState: value => {
      if (generation !== revision) return;
      session.value = value; report.value = value.report;
      usage.value = value.context.usage; manualChanges.value = value.context.manual_changes;
    } });
  if (props.durable) task.restore().catch(e => { if (generation === revision) error.value = e.message; });
}, { immediate: true });
async function inspect(useCloud = false) {
  if (busy.value || props.disabled) return;
  busy.value = true; error.value = '';
  const requestRevision = revision;
  const current = task;
  const requestedContext = { usage: usage.value, manual_changes: manualChanges.value };
  try {
    if (props.durable) {
      await current.start();
      if (current.state.context.usage !== requestedContext.usage || current.state.context.manual_changes !== requestedContext.manual_changes) {
        await current.command('context', requestedContext);
      }
      await current.collect();
      if (useCloud && current.state.report?.decision === 'REVIEW') await current.command('explain');
      return;
    }
    const result = await props.api.request('/review', 'POST', {
      scan_id: props.scanId, candidate_id: props.candidate.candidate_id,
      usage: usage.value, manual_changes: manualChanges.value, use_cloud: useCloud,
    }, useCloud ? 75000 : 40000);
    if (requestRevision === revision) report.value = result;
  } catch (e) { if (requestRevision === revision) error.value = e.message; }
  finally { busy.value = false; }
}
async function act(action) {
  if (busy.value || props.disabled) return;
  busy.value = true; error.value = '';
  const generation = revision, current = task;
  try {
    if (action === 'refresh') await current.refresh();
    else if (action === 'context') await current.command('context', { usage: usage.value, manual_changes: manualChanges.value });
    else await current.command(action);
  } catch (e) { if (generation === revision) error.value = e.message; }
  finally { busy.value = false; }
}
function confirmCloud() { if (!props.disabled && !busy.value) confirmation.value.showModal(); }
function acceptCloud() { confirmation.value.close(); inspect(true); }
</script>

<template>
  <details class="review">
    <summary>查看重建证据与需要确认的事项</summary>
    <p v-if="!enabled">当前服务尚未支持证据检查，请更新并重启本地服务。</p>
    <template v-else>
      <p class="hint">先检查本地清单与源码对应关系，不运行构建或安装。使用背景可以留空。</p>
      <div class="context">
        <label>近期是否仍在使用
          <select v-model="usage" :disabled="checking || disabled || ended"><option value="unknown">不确定</option><option value="active">仍在使用，保留</option><option value="inactive">近期不用</option></select>
        </label>
        <label>是否手工改动或保存过文件
          <select v-model="manualChanges" :disabled="checking || disabled || ended"><option value="unknown">不确定</option><option value="yes">有，保留</option><option value="no">据我了解没有</option></select>
        </label>
      </div>
      <div class="buttons"><button type="button" @click="inspect(false)" :disabled="checking || disabled || ended || !canContinue">{{ checking ? '正在检查…' : session ? '继续核验' : '检查本地证据' }}</button>
        <button v-if="session" type="button" @click="act('context')" :disabled="checking || disabled || ended || !contextChanged">保存使用背景</button>
        <button v-if="cloudEnabled" type="button" @click="confirmCloud" :disabled="checking || disabled || ended || !!session?.cloud_reserved_requests">让 AI 补充分析…</button>
        <button v-if="session" type="button" @click="act('refresh')" :disabled="busy || disabled">刷新已保存进度</button>
        <button v-if="session && !ended" type="button" @click="act('cancel')" :disabled="busy || disabled">结束核验</button></div>
      <p v-if="session" class="hint" role="status">{{ sessionNames[session.status] }} · 已保存 {{ session.completed_tools.length }} 项证据。刷新页面后可恢复。</p>
      <p v-if="contextChanged" class="hint">使用背景已修改，保存后更新核验；下方结果仍对应上次保存的背景。</p>
      <p v-if="session?.cloud_reserved_requests" class="hint">本条核验累计记录 {{ session.cloud_calls }} 次模型请求尝试 · {{ session.total_tokens === null ? '用量回执不完整' : session.total_tokens + ' tokens' }}{{ session.cloud_status === 'UNKNOWN' ? '；中断请求的远端结果未知，不会重发' : '' }}。</p>
      <details v-if="session?.events.length" class="timeline"><summary>查看核验过程 · {{ session.events.length }} 条记录</summary><ol><li v-for="event in session.events" :key="event.sequence">{{ event.message }}</li></ol></details>
      <p v-if="error" role="alert" class="error">{{ error }}</p>
      <div v-if="report" aria-live="polite">
        <p><strong>{{ report.reason }}</strong></p>
        <ul><li v-for="fact in report.facts" :key="fact.id"><span class="fact-id">{{ fact.id }}</span> {{ fact.text }}</li></ul>
        <template v-if="report.questions.length"><p><strong>还需要你的使用背景</strong></p><ul><li v-for="item in report.questions" :key="item.id">{{ item.text }}</li></ul></template>
        <template v-if="report.follow_up.length"><p><strong>尚未完成的验证</strong></p><ul><li v-for="item in report.follow_up" :key="item.id">{{ item.text }}</li></ul></template>
        <div v-if="report.model_explanation?.schema_version === 2" class="model">
          <p><strong>{{ report.model_explanation.origin === 'scripted_demo' ? '模拟结果 · 已核对的证据结论' : 'AI 选取的证据结论' }}</strong></p>
          <p v-if="report.model_explanation.origin === 'scripted_demo'" class="hint">这是固定回复的模拟演示，未调用真实模型，也不用于模型效果评测。</p>
          <ul><li v-for="claim in report.model_explanation.claims" :key="claim.fact_id + ':' + claim.field"><span class="fact-id">{{ claim.fact_id }}</span> {{ claim.text }}</li></ul>
          <template v-if="report.explanation_coverage">
            <p :class="report.explanation_coverage.status === 'PARTIAL' ? 'coverage-gap' : 'hint'">{{ report.explanation_coverage.status === 'COMPLETE' ? '解释已提及本次关键证据点' : '解释尚未覆盖全部关键问题' }} · {{ report.explanation_coverage.covered_count }} / {{ report.explanation_coverage.required_count }}</p>
            <ul v-if="report.explanation_coverage.status === 'PARTIAL'" class="coverage-gap"><li v-for="item in report.explanation_coverage.checks.filter(item => !item.covered)" :key="item.id">尚未说明：{{ item.text }}。请核对上方本地证据。</li></ul>
            <p class="hint">覆盖完整仅表示提及了这些证据点，不代表重建验证已通过。</p>
          </template>
          <p v-else class="hint">这条历史解释尚未评估关键问题覆盖，请核对上方本地证据。</p>
          <p class="hint">逐项与工具记录核对，文字由程序生成；检查范围外的事实仍未知，清理资格不受影响。</p>
        </div>
        <p v-else-if="report.legacy_model_explanation_hidden || report.model_explanation" class="hint">旧版模型解释没有逐项事实声明，已隐藏；请核对本地事实。</p>
        <p v-if="report.error" class="error">{{ report.error }}</p>
        <p v-if="report.model_explanation?.origin === 'scripted_demo'" class="hint">本次读取 {{ report.tool_trace.length }} 项证据 · 模拟模型步骤 {{ report.cloud_calls }} 次；没有真实模型请求。建议不会改变清理资格。</p>
        <p v-else class="hint">本次读取 {{ report.tool_trace.length }} 项证据 · 模型请求 {{ report.cloud_calls }} 次<span v-if="report.cloud_calls"> · {{ report.total_tokens === null ? '未取得完整用量回执' : report.total_tokens + ' tokens' }}</span>。建议不会改变清理资格。</p>
      </div>
    </template>
    <dialog ref="confirmation" aria-label="确认发送证据">
      <h3>确认让 AI 补充分析</h3>
      <p>发送目录类型、大小、文件数、已观察事实，以及你选择的使用背景。模型可请求只读证据工具，最多两次请求；不发送绝对路径、源码内容或构建命令。每条核验只允许一次云端分析，中断的请求不会自动重发。</p>
      <p>构建和安装不会运行，清理仍需另行预览与确认。</p>
      <div class="buttons"><button type="button" autofocus @click="confirmation.close()">返回</button><button type="button" @click="acceptCloud">确认发送</button></div>
    </dialog>
  </details>
</template>

<style scoped>
.review { margin-top: 14px; padding: 12px; background: #f7f9fc; border-radius: 8px; font-size: 13px; }
summary { cursor: pointer; color: #244579; } p,li { line-height: 1.7; } ul { padding-left: 20px; }
.hint { color: #64748b; } .error { color: #b91c1c; } .fact-id { color: #244579; font-weight: 600; }
.context,.buttons { display: flex; flex-wrap: wrap; gap: 12px; margin: 12px 0; }
label { flex: 1; min-width: 175px; } select { display: block; width: 100%; margin-top: 5px; padding: 8px; border: 1px solid #cbd5e1; border-radius: 6px; font: inherit; }
button { padding: 8px 12px; border: 1px solid #cbd5e1; background: white; border-radius: 7px; color: #244579; }
.model { border-left: 3px solid #93b4ff; padding-left: 12px; }
.coverage-gap { color: #92400e; }
dialog { max-width: 550px; border: 1px solid #dfe5ed; border-radius: 12px; padding: 24px; color: #203047; }
dialog::backdrop { background: #0f172a66; }
</style>
