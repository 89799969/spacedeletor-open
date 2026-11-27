<script setup>
import { computed, ref, watch, nextTick } from 'vue';
import AppIcon from './AppIcon.vue';
import { formatBytes, formatDateTime, formatNumber } from '../utils/format.js';
import { captureActiveElement, focusDialogContainer, restoreFocus, trapDialogTabKey } from '../utils/focus.js';

const props = defineProps({
  volumes: { type: Array, default: () => [] },
  selectedRoot: { type: String, default: '' },
  customPath: { type: String, default: '' },
  scanMode: { type: String, default: 'full_metadata' },
  cloudAuthorized: { type: Boolean, default: false },
  savedSessions: { type: Array, default: () => [] },
  session: { type: Object, default: null },
  overview: { type: Object, default: null },
  isScanning: { type: Boolean, default: false },
  isCancelling: { type: Boolean, default: false },
  currentJob: { type: Object, default: null },
  conflictJob: { type: Object, default: null },
  elapsedSeconds: { type: Number, default: 0 },
  scanSpeed: { type: Number, default: 0 },
  activeVolume: { type: Object, default: null },
  hasOverview: { type: Boolean, default: false },
  isNative: { type: Boolean, default: false },
  selectorOpen: { type: Boolean, default: false },
  hasActivePlan: { type: Boolean, default: false },
  showActionReview: { type: Boolean, default: false },
  connectionOk: { type: Boolean, default: true },
  deletingSessionId: { type: String, default: null },
  loadingSessionId: { type: String, default: null },
  isLoadingSessions: { type: Boolean, default: false },
  sessionsError: { type: String, default: '' },
});

const emit = defineEmits([
  'update:selectedRoot',
  'update:customPath',
  'update:scanMode',
  'update:cloudAuthorized',
  'update:selectorOpen',
  'pick-folder',
  'start-scan',
  'pause-scan',
  'resume-scan',
  'cancel-scan',
  'load-session',
  'delete-session',
  'recognize-session',
  'view-session-plans',
  'attach-conflict',
  'terminate-conflict',
  'refresh-env',
  'open-plan-review',
]);

const confirmDeleteId = ref(null);
const dialogRef = ref(null);
let previousFocusedEl = null;

const activeRootPath = computed(() => {
  return (props.customPath.trim() || props.selectedRoot || '').trim();
});

const displayScopePath = computed(() => {
  return props.overview?.root_path || props.session?.root_path || activeRootPath.value || '选择分析范围';
});

const existingSessionForPath = computed(() => {
  const cur = activeRootPath.value.replace(/[\\/]+$/, '').toLowerCase();
  if (!cur) return null;
  return props.savedSessions.find(s => (s.root_path || '').replace(/[\\/]+$/, '').toLowerCase() === cur) || null;
});

const recognitionProgress = computed(() => {
  const job = props.currentJob;
  if (!job || job.operation !== 'recognition') return null;
  const total = Number(job.metrics?.dirs_total || 0);
  const inspected = Number(job.metrics?.dirs_inspected || 0);
  if (total > 0 && inspected >= 0) {
    return {
      percent: Math.min(100, Math.max(0, Math.round((inspected / total) * 100))),
      inspected,
      total,
    };
  }
  return null;
});

const scanEstimatedProgress = computed(() => {
  const job = props.currentJob;
  if (!job || job.operation !== 'scan') return null;
  const metrics = job.metrics || {};
  const basis = metrics.estimate_basis;
  const pct = metrics.progress_percent;
  if (!basis || typeof pct !== 'number' || Number.isNaN(pct)) return null;
  const clamped = Math.min(100, Math.max(0, Math.round(pct)));
  let note = `约 ${clamped}%`;
  if (basis === 'history' || basis === 'history_parent') {
    note = `约 ${clamped}%（参考上次扫描）`;
  } else if (basis === 'volume_used') {
    note = `约 ${clamped}%（按卷已用空间估算）`;
  } else if (basis === 'top_level_dirs') {
    const done = Number(metrics.top_level_dirs_done || 0);
    const total = Number(metrics.top_level_dirs_total || 0);
    note = total > 0 ? `约 ${clamped}%（已完成 ${done}/${total} 个顶层目录）` : `约 ${clamped}%（粗略估算）`;
  }
  return { percent: clamped, basis, note };
});

const jobOperationLabel = computed(() => {
  const op = props.currentJob?.operation;
  if (op === 'recognition') return '正在识别用途单元';
  if (op === 'preview') return '正在核验清理计划';
  if (op === 'execution') return '正在执行安全回收';
  return '正在进行元数据扫描';
});

const previewStage = computed(() => {
  const stage = props.currentJob?.metrics?.stage;
  if (stage === 'metadata') return '正在核对文件和目录';
  if (stage === 'estimating') return '正在检查目录大小';
  if (stage === 'hashing') return '正在读取并核验文件内容';
  if (stage === 'saving') return '正在保存清理计划';
  return '正在准备核验目标';
});

const cancellingJob = computed(() => props.isCancelling || props.currentJob?.status === 'CANCELLING');

function operationText(op) {
  const map = {
    scan: '目录扫描',
    recognition: '用途识别',
    preview: '计划核验',
    execution: '回收执行',
    analysis: '内容分析',
  };
  return map[op] || op || '后台任务';
}

watch(
  () => props.selectorOpen,
  async (open, prevOpen) => {
    confirmDeleteId.value = null;
    if (open && props.hasOverview) {
      previousFocusedEl = captureActiveElement();
      await nextTick();
      focusDialogContainer(dialogRef.value);
    } else if (!open && prevOpen) {
      await nextTick();
      restoreFocus(previousFocusedEl);
      previousFocusedEl = null;
    }
  }
);

function handleDialogKeydown(event) {
  if (!props.hasOverview) return;
  if (event.key === 'Escape') {
    closeSelector();
  } else if (event.key === 'Tab') {
    trapDialogTabKey(event, dialogRef.value);
  }
}

function closeSelector() {
  confirmDeleteId.value = null;
  emit('update:selectorOpen', false);
}

function handleStartScan() {
  emit('start-scan');
  if (props.hasOverview) {
    closeSelector();
  }
}

function handleLoadSession(s) {
  emit('load-session', s);
  closeSelector();
}

function handleRecognizeSession(s) {
  emit('recognize-session', s);
  closeSelector();
}

function requestDeleteSession(id) {
  confirmDeleteId.value = id;
}

function confirmDeleteSession(s) {
  confirmDeleteId.value = null;
  emit('delete-session', s);
}
</script>

<template>
  <div class="scope-shell">
    <!-- Brand Bar -->
    <div class="brand-bar">
      <div class="brand-left">
        <AppIcon name="logo" :size="15" class="brand-icon" />
        <span class="brand-name">SpaceDeletor</span>
        <span class="brand-sub">磁盘空间分析与安全清理工作台</span>
      </div>
      <div class="brand-right">
        <span class="conn-indicator" :class="{ offline: !connectionOk }">
          <span class="conn-dot"></span>
          <span>{{ connectionOk ? '本地服务已连接' : '连接待确认' }}</span>
        </span>
        <button
          v-if="hasOverview"
          type="button"
          class="sd-btn sd-btn-sm"
          @click="$emit('update:selectorOpen', !selectorOpen)"
        >
          <AppIcon name="history" :size="12" />
          <span>历史会话 ({{ savedSessions.length }})</span>
        </button>
        <button
          type="button"
          class="sd-btn sd-btn-sm"
          @click="$emit('refresh-env')"
          title="刷新本地磁盘卷与会话记录"
        >
          <AppIcon name="refresh" :size="12" />
          <span>刷新环境</span>
        </button>
      </div>
    </div>

    <!-- Persistent Scope & Cloud Consent Bar -->
    <header class="scope-bar">
      <div class="scope-left">
        <template v-if="hasOverview || session">
          <button
            type="button"
            class="scope-capsule"
            @click="$emit('update:selectorOpen', true)"
            title="点击切换磁盘、目录或加载历史会话"
          >
            <AppIcon name="folder" :size="13" />
            <span class="mono scope-path-text">{{ displayScopePath }}</span>
            <AppIcon name="chevron-down" :size="12" class="capsule-caret" />
          </button>

          <span
            v-if="overview"
            class="coverage-pill"
            :class="overview.coverage_status === 'COMPLETE' ? 'complete' : 'partial'"
          >
            <span class="coverage-dot"></span>
            <span>{{ overview.coverage_status === 'COMPLETE' ? '完整扫描' : '部分覆盖' }}</span>
            <span v-if="overview.metadata_errors_count">· {{ overview.metadata_errors_count }} 项受限</span>
          </span>

          <button
            v-if="overview && overview.units_count === 0 && overview.recognition_completed === false && !isScanning"
            type="button"
            class="sd-btn sd-btn-sm"
            @click="$emit('recognize-session', session)"
          >
            <AppIcon name="layers" :size="12" />
            <span>聚合用途单元</span>
          </button>
        </template>
        <template v-else>
          <div class="scope-init-label">
            <AppIcon name="drive" :size="13" />
            <span>选择待分析的本地磁盘或目录</span>
            <span v-if="activeRootPath" class="mono init-path-chip">{{ activeRootPath }}</span>
          </div>
        </template>
      </div>

      <div class="scope-right">
        <button
          v-if="hasActivePlan && !showActionReview"
          type="button"
          class="sd-btn sd-btn-sm plan-reopen-btn"
          @click="$emit('open-plan-review')"
        >
          <AppIcon name="shield" :size="12" />
          <span>查看待确认计划 / 回执</span>
        </button>

        <!-- Persistent Cloud Content Understanding Switch (always accessible, including history sessions) -->
        <div
          class="cloud-switch-pill"
          :class="{ authorized: cloudAuthorized }"
          title="默认关闭；开启后允许将当前范围对象的截断样本与结构发送至云端解释"
        >
          <AppIcon name="cloud" :size="13" />
          <span class="cloud-lbl">云端理解</span>
          <span class="cloud-state-txt">{{ cloudAuthorized ? '已授权' : '已关闭' }}</span>
          <button
            type="button"
            role="switch"
            :aria-checked="cloudAuthorized"
            :aria-label="cloudAuthorized ? '关闭云端内容理解授权' : '开启云端内容理解授权'"
            class="switch-track"
            :class="{ on: cloudAuthorized }"
            @click="$emit('update:cloudAuthorized', !cloudAuthorized)"
          >
            <span class="switch-thumb"></span>
          </button>
        </div>

        <template v-if="hasOverview">
          <div class="toolbar-divider"></div>
          <button
            type="button"
            class="sd-btn sd-btn-sm"
            @click="$emit('update:selectorOpen', !selectorOpen)"
          >
            <span>切换范围</span>
          </button>
        </template>
      </div>
    </header>

    <!-- Conflict Background Job Banner -->
    <div v-if="conflictJob" class="conflict-bar">
      <div class="conflict-info">
        <span class="sd-badge tone-amber">后台任务运行中</span>
        <span class="conflict-text">
          检测到有后台{{ operationText(conflictJob.operation) }}任务正在运行<template v-if="conflictJob.metrics?.current_path">（<span class="mono">{{ conflictJob.metrics.current_path }}</span>）</template>。
        </span>
      </div>
      <div class="conflict-actions">
        <button type="button" class="sd-btn sd-btn-primary sd-btn-sm" @click="$emit('attach-conflict', conflictJob)">
          连入查看进度
        </button>
        <button type="button" class="sd-btn sd-btn-danger sd-btn-sm" @click="$emit('terminate-conflict', conflictJob)">
          停止此任务
        </button>
      </div>
    </div>

    <!-- Active Scanning / Recognition Progress HUD -->
    <section v-if="isScanning" class="progress-hud">
      <div class="hud-top">
        <div class="hud-status">
          <span
            class="pulse-dot"
            :class="{ paused: currentJob?.status === 'PAUSED', cancelling: isCancelling }"
          ></span>
          <span class="hud-phase">
            {{
              cancellingJob
                ? '正在取消任务并收尾...'
                : currentJob?.status === 'PAUSED'
                  ? '任务已暂停'
                  : jobOperationLabel
            }}
          </span>
          <span class="sd-badge mono tabular-nums">{{ elapsedSeconds }}s</span>
          <span v-if="scanSpeed > 0 && !isCancelling && currentJob?.operation === 'scan'" class="sd-badge tone-blue mono tabular-nums">
            {{ formatNumber(scanSpeed) }} 项/秒
          </span>
        </div>

        <div class="hud-controls">
          <button
            v-if="currentJob?.operation === 'scan' && currentJob?.status === 'RUNNING' && !isCancelling"
            type="button"
            class="sd-btn sd-btn-sm"
            @click="$emit('pause-scan')"
          >
            <AppIcon name="pause" :size="12" />
            <span>暂停</span>
          </button>
          <button
            v-else-if="currentJob?.operation === 'scan' && currentJob?.status === 'PAUSED' && !isCancelling"
            type="button"
            class="sd-btn sd-btn-sm"
            @click="$emit('resume-scan')"
          >
            <AppIcon name="play" :size="12" />
            <span>继续</span>
          </button>
          <button
            type="button"
            class="sd-btn sd-btn-danger sd-btn-sm"
            :disabled="cancellingJob"
            @click="$emit('cancel-scan')"
          >
            <AppIcon name="stop" :size="12" />
            <span>{{ cancellingJob ? '取消中...' : '取消' }}</span>
          </button>
        </div>
      </div>

      <!-- Honest Progress Track: Determinate when recognition reports dirs_total or backend supplies credible scan estimate -->
      <div class="hud-progress-track">
        <div
          v-if="recognitionProgress"
          class="hud-progress-fill"
          :style="{ width: `${recognitionProgress.percent}%` }"
        ></div>
        <div
          v-else-if="scanEstimatedProgress"
          class="hud-progress-fill"
          :class="{ paused: currentJob?.status === 'PAUSED', cancelling: isCancelling }"
          :style="{ width: `${Math.max(2, scanEstimatedProgress.percent)}%` }"
        ></div>
        <div
          v-else
          class="hud-progress-fill indeterminate"
          :class="{ paused: currentJob?.status === 'PAUSED', cancelling: isCancelling }"
        ></div>
      </div>

      <div class="hud-meta-row">
        <div class="hud-metrics-inline mono tabular-nums">
          <template v-if="currentJob?.operation === 'recognition'">
            <span>已检查目录: <strong>{{ formatNumber(currentJob?.metrics?.dirs_inspected || 0) }}</strong><template v-if="currentJob?.metrics?.dirs_total"> / {{ formatNumber(currentJob.metrics.dirs_total) }}</template></span>
            <span class="meta-sep">·</span>
            <span>已识别单元: <strong>{{ formatNumber(currentJob?.metrics?.units_found || 0) }}</strong></span>
          </template>
          <template v-else-if="currentJob?.operation === 'preview'">
            <template v-if="currentJob.metrics?.target_index">
              <span>目标 <strong>{{ currentJob.metrics.target_index }} / {{ currentJob.metrics.targets_total }}</strong></span>
              <span class="meta-sep">·</span>
            </template>
            <template v-if="currentJob.metrics?.stage === 'estimating'">
              <span>已检查 <strong>{{ formatNumber(currentJob.metrics.entries_estimated) }}</strong> 项</span>
              <span class="meta-sep">·</span>
              <span>已统计 <strong>{{ formatBytes(currentJob.metrics.estimated_bytes) }}</strong></span>
            </template>
            <template v-else-if="currentJob.metrics?.stage === 'metadata'">
              <span>已检查 <strong>{{ formatNumber(currentJob.metrics.entries_checked) }}</strong> 项</span>
            </template>
            <template v-else-if="currentJob.metrics?.bytes_read != null">
              <span>已读取 <strong>{{ formatBytes(currentJob.metrics.bytes_read) }}</strong></span>
              <span class="meta-sep">·</span>
              <span>已检查 <strong>{{ formatNumber(currentJob.metrics.entries_checked) }}</strong> 项</span>
            </template>
          </template>
          <template v-else>
            <span>文件: <strong>{{ formatNumber(currentJob?.metrics?.files_count || 0) }}</strong></span>
            <span class="meta-sep">·</span>
            <span>目录: <strong>{{ formatNumber(currentJob?.metrics?.dirs_count || 0) }}</strong></span>
            <span class="meta-sep">·</span>
            <span>已枚举: <strong>{{ formatNumber(currentJob?.metrics?.entries_enumerated || 0) }}</strong></span>
            <span class="meta-sep">·</span>
            <span title="扫描过程中已发现文件的逻辑大小之和，不代表物理分配量或固定总量">
              已观察逻辑体积: <strong>{{ formatBytes(currentJob?.metrics?.logical_bytes || 0) }}</strong>
            </span>
          </template>
        </div>
        <div class="hud-progress-note">
          <template v-if="currentJob?.status === 'CANCELLING'">已请求取消，等待当前操作返回</template>
          <template v-else-if="isCancelling">正在发送取消请求</template>
          <template v-else-if="recognitionProgress">{{ recognitionProgress.percent }}%</template>
          <template v-else-if="currentJob?.operation === 'preview'">{{ previewStage }}</template>
          <template v-else-if="scanEstimatedProgress">{{ scanEstimatedProgress.note }}</template>
          <template v-else>总量未知 · 持续流式入库</template>
        </div>
      </div>

      <div v-if="currentJob?.operation === 'scan' || currentJob?.metrics?.current_path" class="hud-path-ticker">
        <span class="ticker-lbl">当前路径</span>
        <span class="mono ticker-path" :title="currentJob?.metrics?.current_path || ''">
          {{ currentJob?.metrics?.current_path || '正在初始化扫描队列...' }}
        </span>
      </div>
    </section>

    <!-- Initial Scope Selector OR Modal Drawer when Overview Exists -->
    <div
      v-if="!isScanning && (!hasOverview || selectorOpen)"
      :class="hasOverview ? 'selector-backdrop' : 'selector-inline-wrap'"
      @click.self="hasOverview ? closeSelector() : null"
    >
      <section
        ref="dialogRef"
        class="selector-panel"
        :class="{ 'is-dialog': hasOverview }"
        :role="hasOverview ? 'dialog' : undefined"
        :aria-modal="hasOverview ? 'true' : undefined"
        :aria-labelledby="hasOverview ? 'scope-selector-title' : undefined"
        tabindex="-1"
        @keydown="handleDialogKeydown"
      >
        <div v-if="hasOverview" class="dialog-header">
          <div>
            <h3 id="scope-selector-title">切换分析范围或加载历史会话</h3>
            <p class="dialog-sub">切换范围或会话将自动重置云端理解授权，并隔离旧上下文</p>
          </div>
          <button type="button" class="icon-close-btn" @click="closeSelector" aria-label="关闭范围切换">
            <AppIcon name="close" :size="15" />
          </button>
        </div>

        <div class="selector-body">
          <!-- 1. Volume Cards & Custom Directory -->
          <div class="section-block">
            <div class="block-header">
              <span class="block-title">1. 选择本地磁盘或目录</span>
              <span class="block-hint">支持整盘或任意目录，默认排除符号链接与重解析点</span>
            </div>

            <div v-if="volumes.length > 0" class="drive-grid">
              <button
                v-for="v in volumes"
                :key="v.drive"
                type="button"
                class="drive-card"
                :class="{ selected: selectedRoot === v.drive && !customPath.trim() }"
                @click="$emit('update:selectedRoot', v.drive); $emit('update:customPath', '')"
              >
                <div class="drive-top">
                  <div class="drive-id-group">
                    <AppIcon name="drive" :size="14" class="drive-ico" />
                    <span class="mono drive-letter">{{ v.drive }}</span>
                    <span class="drive-label">{{ v.label }}</span>
                  </div>
                  <AppIcon
                    v-if="selectedRoot === v.drive && !customPath.trim()"
                    name="check"
                    :size="13"
                    class="drive-checked"
                  />
                </div>
                <div class="drive-bar">
                  <div
                    class="drive-bar-used"
                    :style="{ width: `${v.total_bytes > 0 ? Math.min(100, Math.round(((v.total_bytes - v.free_bytes) / v.total_bytes) * 100)) : 0}%` }"
                  ></div>
                </div>
                <div class="drive-usage mono tabular-nums">
                  <span>可用 {{ formatBytes(v.free_bytes) }}</span>
                  <span>共 {{ formatBytes(v.total_bytes) }}</span>
                </div>
              </button>
            </div>

            <div class="custom-path-box">
              <label class="custom-path-label" for="sd-custom-path-input">自定义分析目录路径</label>
              <div class="custom-path-controls">
                <div class="path-input-wrap">
                  <input
                    id="sd-custom-path-input"
                    :value="customPath"
                    @input="$emit('update:customPath', $event.target.value)"
                    placeholder="输入本地目录路径，例如 D:\Workspace"
                    class="sd-input mono"
                  />
                  <button
                    v-if="customPath"
                    type="button"
                    class="input-clear-btn"
                    @click="$emit('update:customPath', '')"
                    aria-label="清空自定义路径"
                  >
                    <AppIcon name="close" :size="12" />
                  </button>
                </div>
                <button
                  v-if="isNative"
                  type="button"
                  class="sd-btn"
                  @click="$emit('pick-folder')"
                >
                  <AppIcon name="folder" :size="13" />
                  <span>浏览文件夹...</span>
                </button>
              </div>
            </div>

            <!-- Existing Session Quick Reuse -->
            <div v-if="existingSessionForPath" class="reuse-banner">
              <div class="reuse-info">
                <div class="reuse-title">
                  <span class="sd-badge tone-emerald">已有本地记录</span>
                  <span class="mono reuse-path">{{ existingSessionForPath.root_path }}</span>
                </div>
                <div class="reuse-meta mono tabular-nums">
                  <span>扫描于 {{ formatDateTime(existingSessionForPath.created_at) }}</span>
                  <span>·</span>
                  <span>{{ formatNumber(existingSessionForPath.total_files) }} 文件</span>
                  <span>·</span>
                  <span>{{ formatBytes(existingSessionForPath.logical_bytes) }}（逻辑）</span>
                  <span>·</span>
                  <span>{{ existingSessionForPath.units_count > 0 ? `已识别 ${existingSessionForPath.units_count} 单元` : '未识别用途' }}</span>
                </div>
              </div>
              <div class="reuse-actions">
                <button type="button" class="sd-btn sd-btn-primary" @click="handleLoadSession(existingSessionForPath)">
                  载入已有结果
                </button>
                <button
                  v-if="existingSessionForPath.units_count === 0"
                  type="button"
                  class="sd-btn"
                  @click="handleRecognizeSession(existingSessionForPath)"
                >
                  补全用途识别
                </button>
              </div>
            </div>
          </div>

          <!-- 2. Scan Mode & Cloud Consent -->
          <div class="section-block">
            <div class="block-header">
              <span class="block-title">2. 扫描策略与隐私边界</span>
              <span class="block-hint">先统计文件大小，再在本机读取少量项目标记判断用途；云端解释默认关闭，绝不自动执行删除</span>
            </div>

            <div class="modes-grid">
              <button
                type="button"
                class="mode-card"
                :class="{ selected: scanMode === 'full_metadata' }"
                @click="$emit('update:scanMode', 'full_metadata')"
              >
                <div class="mode-top">
                  <span class="mode-name">完整元数据扫描</span>
                  <span class="sd-badge tone-blue">推荐</span>
                </div>
                <p class="mode-desc">完整枚举选定目录与文件，随后自动聚合项目、依赖、虚拟环境与缓存边界。</p>
              </button>

              <button
                type="button"
                class="mode-card"
                :class="{ selected: scanMode === 'experiment_pruned' }"
                @click="$emit('update:scanMode', 'experiment_pruned')"
              >
                <div class="mode-top">
                  <span class="mode-name">快速剪枝模式</span>
                  <span class="sd-badge tone-amber">部分覆盖</span>
                </div>
                <p class="mode-desc">遇到已知大型依赖或缓存目录时跳过深层递归遍历，速度更快，结果为部分覆盖。</p>
              </button>
            </div>

            <div class="launch-footer">
              <span class="block-hint">云端内容理解默认关闭，扫描后如有需要可在右上角或详情页按需开启</span>

              <div class="launch-buttons">
                <button v-if="hasOverview" type="button" class="sd-btn" @click="closeSelector">
                  取消
                </button>
                <button
                  type="button"
                  class="sd-btn sd-btn-primary sd-btn-lg"
                  :disabled="!activeRootPath"
                  @click="handleStartScan"
                >
                  <AppIcon name="play" :size="12" />
                  <span>{{ existingSessionForPath ? '重新全量扫描' : '开始扫描分析' }}</span>
                </button>
              </div>
            </div>
          </div>

          <!-- 3. History Sessions -->
          <div v-if="savedSessions.length > 0 || sessionsError" class="section-block">
            <div class="block-header">
              <span class="block-title">历史扫描记录 ({{ savedSessions.length }})</span>
              <span class="block-hint">数据保留在本地 SQLite 中，载入后不会自动重新扫盘或启用云端授权</span>
            </div>

            <div v-if="sessionsError && savedSessions.length === 0" class="reuse-banner">
              <div class="reuse-info">
                <div class="reuse-title">
                  <span class="sd-badge tone-amber">加载失败</span>
                  <span>{{ sessionsError }}</span>
                </div>
              </div>
              <div class="reuse-actions">
                <button type="button" class="sd-btn sd-btn-sm" :disabled="isLoadingSessions" @click="$emit('refresh-env')">
                  {{ isLoadingSessions ? '重试中...' : '重试加载' }}
                </button>
              </div>
            </div>

            <div v-if="savedSessions.length > 0" class="history-list">
              <div
                v-for="s in savedSessions"
                :key="s.id"
                class="history-row"
                :class="{ current: session?.id === s.id }"
              >
                <div class="history-main">
                  <div class="history-path-line">
                    <AppIcon name="folder" :size="13" class="hist-ico" />
                    <span class="mono history-path">{{ s.root_path }}</span>
                    <span class="sd-badge" :class="s.coverage_status === 'COMPLETE' ? 'tone-emerald' : 'tone-amber'">
                      {{ s.coverage_status === 'COMPLETE' ? '完整' : '部分' }}
                    </span>
                    <span class="sd-badge" :class="s.units_count > 0 ? 'tone-blue' : 'tone-muted'">
                      {{ s.units_count > 0 ? `${s.units_count} 单元` : '未识别单元' }}
                    </span>
                    <span v-if="session?.id === s.id" class="sd-badge tone-slate">当前</span>
                  </div>
                  <div class="history-stats mono tabular-nums">
                    <span>{{ formatBytes(s.logical_bytes) }}（逻辑）</span>
                    <span>·</span>
                    <span>{{ formatNumber(s.total_files) }} 文件</span>
                    <span>·</span>
                    <span>{{ formatNumber(s.total_dirs) }} 目录</span>
                    <span>·</span>
                    <span>{{ formatDateTime(s.created_at) }}</span>
                  </div>
                </div>

                <div class="history-actions">
                  <button
                    type="button"
                    class="sd-btn sd-btn-sm"
                    :disabled="deletingSessionId === s.id || loadingSessionId === s.id"
                    @click="handleLoadSession(s)"
                  >
                    {{ loadingSessionId === s.id ? '载入中...' : '载入' }}
                  </button>
                  <button
                    v-if="s.plans_count > 0"
                    type="button"
                    class="sd-btn sd-btn-sm"
                    :disabled="deletingSessionId === s.id || loadingSessionId === s.id"
                    @click="$emit('view-session-plans', s); closeSelector()"
                    title="查看该会话的历史移入回收站处理回执"
                  >
                    处理记录 ({{ s.plans_count }})
                  </button>
                  <button
                    v-if="s.units_count === 0"
                    type="button"
                    class="sd-btn sd-btn-sm"
                    :disabled="deletingSessionId === s.id || loadingSessionId === s.id"
                    @click="handleRecognizeSession(s)"
                  >
                    识别用途
                  </button>
                  <template v-if="confirmDeleteId === s.id">
                    <button
                      type="button"
                      class="sd-btn sd-btn-danger-solid sd-btn-sm"
                      :disabled="deletingSessionId === s.id"
                      @click="confirmDeleteSession(s)"
                    >
                      {{ deletingSessionId === s.id ? '删除中...' : '确认删除' }}
                    </button>
                    <button type="button" class="sd-btn sd-btn-sm" :disabled="deletingSessionId === s.id" @click="confirmDeleteId = null">
                      取消
                    </button>
                  </template>
                  <button
                    v-else
                    type="button"
                    class="sd-btn sd-btn-danger sd-btn-sm"
                    :disabled="deletingSessionId === s.id || loadingSessionId === s.id"
                    @click="requestDeleteSession(s.id)"
                    title="删除该历史扫描记录（不删除磁盘文件）"
                  >
                    {{ deletingSessionId === s.id ? '删除中...' : '删除' }}
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.scope-shell {
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
}

.brand-bar {
  height: 36px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-default);
  padding: 0 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.brand-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.brand-icon {
  color: var(--accent-primary);
}

.brand-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  letter-spacing: -0.01em;
}

.brand-sub {
  font-size: 11px;
  color: var(--text-faint);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.brand-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.conn-indicator {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  color: var(--text-muted);
  padding-right: 4px;
}

.conn-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #10b981;
}

.conn-indicator.offline .conn-dot {
  background: #f59e0b;
}

.scope-bar {
  min-height: 44px;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-default);
  padding: 6px 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.scope-left,
.scope-right {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex-wrap: wrap;
}

.scope-capsule {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 420px;
  height: 28px;
  padding: 0 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-default);
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 12px;
  transition: background-color 0.14s ease, border-color 0.14s ease;
}

.scope-capsule:hover {
  background: var(--bg-hover);
  border-color: var(--border-strong);
}

.scope-path-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.capsule-caret {
  color: var(--text-faint);
}

.coverage-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border-radius: 9999px;
  font-size: 11px;
  font-weight: 500;
  border: 1px solid transparent;
}

.coverage-pill.complete {
  background: var(--tone-emerald-bg);
  color: var(--tone-emerald-text);
  border-color: var(--tone-emerald-border);
}

.coverage-pill.partial {
  background: var(--tone-amber-bg);
  color: var(--tone-amber-text);
  border-color: var(--tone-amber-border);
}

.coverage-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.scope-init-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-secondary);
  font-weight: 500;
}

.init-path-chip {
  padding: 2px 7px;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  color: var(--text-primary);
  font-size: 11px;
}

.plan-reopen-btn {
  border-color: var(--accent-blue-border);
  background: var(--accent-blue-soft);
  color: var(--accent-blue);
}

.cloud-switch-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 28px;
  padding: 0 8px;
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  color: var(--text-muted);
  font-size: 12px;
}

.cloud-switch-pill.authorized {
  background: var(--accent-blue-soft);
  border-color: var(--accent-blue-border);
  color: var(--tone-blue-text);
}

.cloud-lbl {
  font-weight: 500;
}

.cloud-state-txt {
  font-size: 11px;
  opacity: 0.85;
}

.switch-track {
  width: 28px;
  height: 16px;
  border-radius: 9999px;
  border: none;
  padding: 2px;
  background: #d1d5db;
  display: inline-flex;
  align-items: center;
  transition: background-color 0.16s ease;
}

.switch-track.on {
  background: var(--accent-blue);
}

.switch-thumb {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  background: #ffffff;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.16);
  transition: transform 0.16s ease;
}

.switch-track.on .switch-thumb {
  transform: translateX(12px);
}

.toolbar-divider {
  width: 1px;
  height: 16px;
  background: var(--border-default);
}

/* Conflict Bar */
.conflict-bar {
  background: var(--tone-amber-bg);
  border-bottom: 1px solid var(--tone-amber-border);
  padding: 8px 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.conflict-info {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--tone-amber-text);
}

.conflict-actions {
  display: flex;
  gap: 8px;
}

/* Progress HUD */
.progress-hud {
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-default);
  padding: 12px 16px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.hud-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.hud-status {
  display: flex;
  align-items: center;
  gap: 8px;
}

.pulse-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #10b981;
  animation: sd-pulse 1.5s infinite;
}

.pulse-dot.paused {
  background: #f59e0b;
  animation: none;
}

.pulse-dot.cancelling {
  background: #ef4444;
  animation: sd-pulse 0.7s infinite;
}

@keyframes sd-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.4; }
}

.hud-phase {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.hud-controls {
  display: flex;
  gap: 6px;
}

.hud-progress-track {
  height: 6px;
  background: #e5e7eb;
  border-radius: 9999px;
  overflow: hidden;
}

.hud-progress-fill {
  height: 100%;
  background: var(--accent-blue);
  border-radius: 9999px;
  transition: width 0.25s ease;
}

.hud-progress-fill.indeterminate {
  width: 40%;
  background: linear-gradient(90deg, #93c5fd 0%, #2563eb 50%, #93c5fd 100%);
  animation: sd-indeterminate 1.4s infinite ease-in-out;
}

.hud-progress-fill.paused {
  background: #f59e0b;
  animation: none;
  width: 100%;
  opacity: 0.45;
}

.hud-progress-fill.cancelling {
  background: #ef4444;
}

@keyframes sd-indeterminate {
  0% { transform: translateX(-100%); }
  100% { transform: translateX(260%); }
}

.hud-meta-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--text-secondary);
}

.hud-metrics-inline {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.meta-sep {
  color: var(--border-strong);
}

.hud-progress-note {
  font-size: 11px;
  color: var(--text-muted);
}

.hud-path-ticker {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 10px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
  font-size: 11px;
}

.ticker-lbl {
  color: var(--text-muted);
  flex-shrink: 0;
}

.ticker-path {
  color: var(--text-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Inline Selector & Dialog Overlay */
.selector-inline-wrap {
  padding: 18px 16px 40px;
  max-width: 980px;
  width: 100%;
  margin: 0 auto;
}

.selector-backdrop {
  position: fixed;
  inset: 0;
  z-index: 200;
  background: rgba(15, 23, 42, 0.36);
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 48px 16px 24px;
  overflow-y: auto;
}

.selector-panel {
  background: var(--bg-surface);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-sm);
  width: 100%;
}

.selector-panel.is-dialog {
  max-width: 880px;
  max-height: calc(100vh - 80px);
  display: flex;
  flex-direction: column;
  box-shadow: var(--shadow-dialog);
  outline: none;
}

.dialog-header {
  padding: 12px 16px;
  border-bottom: 1px solid var(--border-default);
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-shrink: 0;
}

.dialog-header h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}

.dialog-sub {
  margin: 2px 0 0;
  font-size: 11px;
  color: var(--text-muted);
}

.icon-close-btn {
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-muted);
  width: 26px;
  height: 26px;
  border-radius: var(--radius-md);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.icon-close-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.selector-body {
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 18px;
  overflow-y: auto;
}

.section-block {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.block-header {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.block-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.block-hint {
  font-size: 11px;
  color: var(--text-muted);
}

.drive-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  gap: 10px;
}

.drive-card {
  text-align: left;
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-lg);
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 7px;
  transition: border-color 0.14s ease, background-color 0.14s ease;
}

.drive-card:hover {
  background: var(--bg-surface);
  border-color: var(--border-strong);
}

.drive-card.selected {
  background: var(--accent-blue-soft);
  border-color: var(--accent-blue);
  box-shadow: 0 0 0 1px var(--accent-blue);
}

.drive-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.drive-id-group {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.drive-ico {
  color: var(--text-secondary);
}

.drive-letter {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.drive-label {
  font-size: 11px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.drive-checked {
  color: var(--accent-blue);
}

.drive-bar {
  height: 4px;
  background: #e5e7eb;
  border-radius: 9999px;
  overflow: hidden;
}

.drive-bar-used {
  height: 100%;
  background: var(--accent-blue);
}

.drive-usage {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  color: var(--text-muted);
}

.custom-path-box {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.custom-path-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}

.custom-path-controls {
  display: flex;
  gap: 8px;
  align-items: center;
}

.path-input-wrap {
  position: relative;
  flex: 1;
  display: flex;
  align-items: center;
}

.sd-input {
  width: 100%;
  height: 30px;
  padding: 0 28px 0 10px;
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 12px;
  outline: none;
}

.sd-input:focus {
  border-color: var(--accent-blue);
  box-shadow: 0 0 0 1px var(--accent-blue);
}

.input-clear-btn {
  position: absolute;
  right: 6px;
  border: none;
  background: transparent;
  color: var(--text-faint);
  padding: 2px;
  display: inline-flex;
}

.input-clear-btn:hover {
  color: var(--text-primary);
}

.reuse-banner {
  background: var(--tone-emerald-bg);
  border: 1px solid var(--tone-emerald-border);
  border-radius: var(--radius-lg);
  padding: 10px 12px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.reuse-info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.reuse-title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.reuse-path {
  font-weight: 600;
  color: var(--text-primary);
}

.reuse-meta {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--tone-emerald-text);
}

.reuse-actions {
  display: flex;
  gap: 8px;
  flex-shrink: 0;
}

.modes-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

@media (max-width: 680px) {
  .modes-grid {
    grid-template-columns: 1fr;
  }
}

.mode-card {
  text-align: left;
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-lg);
  padding: 10px 12px;
  transition: border-color 0.14s ease, background-color 0.14s ease;
}

.mode-card:hover {
  background: var(--bg-surface);
  border-color: var(--border-strong);
}

.mode-card.selected {
  background: var(--accent-blue-soft);
  border-color: var(--accent-blue);
  box-shadow: 0 0 0 1px var(--accent-blue);
}

.mode-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 4px;
}

.mode-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.mode-desc {
  margin: 0;
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.45;
}

.launch-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-top: 6px;
  flex-wrap: wrap;
}

.inline-cloud-check {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--text-secondary);
  cursor: pointer;
}

.launch-buttons {
  display: flex;
  gap: 8px;
  margin-left: auto;
}

.history-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 220px;
  overflow-y: auto;
}

.history-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 10px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
  flex-wrap: wrap;
}

.history-row.current {
  border-color: var(--accent-blue);
  background: var(--accent-blue-soft);
}

.history-main {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.history-path-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.hist-ico {
  color: var(--text-muted);
}

.history-path {
  font-weight: 600;
  color: var(--text-primary);
  word-break: break-all;
}

.history-stats {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-muted);
}

.history-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
</style>
