<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { PackageTask } from '../package-task.js';
const props = defineProps({ api: Object, root: String, scanId: String, candidateId: String, disabled: Boolean });
const emit = defineEmits(['active']);
const state = ref({ job: null, inventory: null, evidence: {}, message: '' });
const busy = ref(false), error = ref('');
const task = new PackageTask({ api: props.api, storage: localStorage,
  scope: { root: props.root, scan_id: props.scanId, candidate_id: props.candidateId },
  onChange: value => { state.value = value; emit('active', task.active || busy.value); } });
const active = computed(() => !!state.value.job && task.active);
const names = { RECOVERING: '正在核对原请求', QUEUED: '等待分析', RUNNING: '正在只读分析',
  CANCELLING: '正在停止', COMPLETED: '本次分析已返回', CANCELLED: '已停止', INTERRUPTED: '已中断', FAILED: '分析未完成' };
const statuses = { MATCHED_CACHE_ARCHIVE: '与本地原包内容一致', INSTALLED_CONTENT_DIFFERS: '内容发生变化，保留',
  BLOCKED: '证据不足，保留', PARTIAL: '本轮未检查完整，保留' };
const reasons = { CACHE_MISS: '缺少本地原包缓存', NODE_UNAVAILABLE: '需要已安装的 Node.js',
  CACHE_CONFIGURATION_REQUIRED: '无法读取本机 npm 缓存配置', CACHE_READER_UNAVAILABLE: '本机 Node 未附带可用的 npm 缓存读取器',
  REGISTRY_PACKAGE_REQUIRED: '锁文件未提供受支持的注册表包记录', PACKAGE_ENTRY_LIMIT: '本包达到本轮检查额度',
  INPUT_CHANGED_DURING_CHECK: '检查期间内容发生变化', PACKAGE_IDENTITY_MISMATCH: '安装包身份与锁文件不一致',
  IO_FORMAT_OR_BUDGET_FAILURE: '文件不可读、格式不支持或读取达到上限' };
async function perform(operation) {
  if (busy.value) return;
  busy.value = true; error.value = ''; emit('active', true);
  try { await operation(); } catch (e) { error.value = e.message; }
  finally { busy.value = false; emit('active', task.active); }
}
function evidence(row) { return state.value.evidence[row.unit_id]?.result; }
let timer, polling = false, disposed = false;
onMounted(async () => {
  await perform(() => task.restore());
  if (disposed) return;
  timer = setInterval(async () => {
    if (!task.active || busy.value || polling) return;
    polling = true;
    try { await task.refresh(); } catch { state.value = { ...state.value, message: '连接暂未恢复，保留原请求，可稍后查询。' }; }
    finally { polling = false; }
  }, 1000);
});
onUnmounted(() => { disposed = true; clearInterval(timer); task.dispose(); emit('active', false); });
</script>

<template>
  <section class="packages" aria-labelledby="package-title">
    <h3 id="package-title">按包分析依赖目录</h3>
    <p>先发现顶层包，再选择一个包与本机已有 npm 归档比对。无需查完整个父目录，不下载、不安装，也不运行包脚本。</p>
    <p class="hint">内容一致仅是本次观察证据，不代表可删除、未来能重装或整个依赖目录已核验。</p>
    <button type="button" :disabled="disabled || busy || active" @click="perform(() => task.start())">发现包目录</button>
    <button v-if="state.job" type="button" :disabled="busy" @click="perform(() => task.refresh())">查询原记录</button>
    <button v-if="active" type="button" :disabled="busy || state.job.status === 'RECOVERING'" @click="perform(() => task.cancel())">停止后续分析</button>
    <p v-if="state.job" role="status">{{ names[state.job.status] || '记录需核对' }}。单包缓存读取最多等待 20 秒，停止后不发布取消的结果。</p>
    <p v-if="state.message" role="status">{{ state.message }}</p>
    <p v-if="error || state.job?.error" role="alert">{{ error || state.job.error }}</p>
    <div v-if="state.inventory">
      <p>已发现 {{ state.inventory.observed_units }} 个可分析包；{{ state.inventory.discovery_complete ? '本次顶层包枚举完整' : '发现尚未完整，总包数未知' }}，跳过 {{ state.inventory.skipped_entries }} 个不支持的条目。{{ state.inventory.parent_size_exact ? '' : '父目录仍未完整核验。' }}</p>
      <p class="hint">包列表完整不等于内容完整。每次只核验一个包，共享本次包核验的读取与条目额度。</p>
      <ul><li v-for="row in state.inventory.units" :key="row.unit_id">
        <strong>{{ row.relative_path }}</strong>
        <span>{{ evidence(row) ? statuses[evidence(row).status] || '证据需核对' : '尚未核验' }}</span>
        <button type="button" :disabled="disabled || busy || active" @click="perform(() => task.start(row))">核对本地包内容</button>
        <p v-if="evidence(row)?.code" class="hint">{{ reasons[evidence(row).code] || '当前证据不支持完成核验，已保留。' }}</p>
        <p v-if="evidence(row)?.status === 'INSTALLED_CONTENT_DIFFERS'" class="hint">改动 {{ evidence(row).changed_files }}，额外文件 {{ evidence(row).extra_files }}，缺失文件 {{ evidence(row).missing_files }}，额外目录 {{ evidence(row).extra_directories }}。</p>
      </li></ul>
      <button type="button" :disabled="disabled || busy || active || !state.inventory.offset" @click="perform(() => task.page(Math.max(0, state.inventory.offset - 20)))">上一页</button>
      <button type="button" :disabled="disabled || busy || active || state.inventory.next_offset == null" @click="perform(() => task.page(state.inventory.next_offset))">下一页</button>
    </div>
  </section>
</template>

<style scoped>
.packages { padding: 16px; margin: 16px 0; border: 1px solid #c7d9cf; border-radius: 10px; background: #f6faf7; }
p { line-height: 1.6; } .hint { color: #5f7067; font-size: 13px; }
button { padding: 8px 12px; margin: 4px 8px 4px 0; cursor: pointer; }
button:disabled { opacity: .5; cursor: default; }
li { padding: 10px 0; overflow-wrap: anywhere; } li span { margin: 0 10px; }
</style>
