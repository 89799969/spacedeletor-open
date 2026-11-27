<script setup>
import { ref, computed, watch, nextTick } from 'vue';
import AppIcon from './AppIcon.vue';
import { formatBytes, formatExpiryStatus, formatVolumeChange } from '../utils/format.js';
import { getReceiptStatusMeta } from '../utils/labels.js';
import { captureActiveElement, focusDialogContainer, restoreFocus, trapDialogTabKey } from '../utils/focus.js';

const props = defineProps({
  visible: { type: Boolean, default: false },
  plan: { type: Object, default: null },
  rootPath: { type: String, default: '' },
  isExecuting: { type: Boolean, default: false },
  receipts: { type: Array, default: () => [] },
  executionSummary: { type: Object, default: null },
  hasApprovalToken: { type: Boolean, default: false },
  executionRecoveryPending: { type: Boolean, default: false },
});

const emit = defineEmits(['close', 'execute-plan', 'cancel-plan', 'reconcile-execution', 'open-recycle-bin']);

const confirmChecked = ref(false);
const dialogRef = ref(null);
let previousFocusedEl = null;

watch(
  () => [props.plan?.id, props.plan?.policy_revision],
  () => {
    confirmChecked.value = false;
  }
);

watch(
  () => props.visible,
  async (open, prevOpen) => {
    if (open) {
      previousFocusedEl = captureActiveElement();
      await nextTick();
      focusDialogContainer(dialogRef.value);
    } else if (prevOpen) {
      await nextTick();
      restoreFocus(previousFocusedEl);
      previousFocusedEl = null;
    }
  }
);

function handleDialogKeydown(event) {
  if (event.key === 'Escape') {
    handleClose();
  } else if (event.key === 'Tab') {
    trapDialogTabKey(event, dialogRef.value);
  }
}

const expiryInfo = computed(() => formatExpiryStatus(props.plan?.expires_at));

const displayReceipts = computed(() => {
  if (props.receipts && props.receipts.length > 0) {
    return props.receipts;
  }
  if (props.plan && props.plan.items && props.plan.items.some(it => it.status !== 'PENDING')) {
    return props.plan.items;
  }
  return [];
});

const isExecuted = computed(() => {
  return displayReceipts.value.length > 0 || props.plan?.status === 'COMPLETED';
});

const hasUnknownReceipts = computed(() => {
  return displayReceipts.value.some(r => r.status === 'UNKNOWN');
});

const hasFailedReceipts = computed(() => {
  return displayReceipts.value.some(r => r.status === 'FAILED' || r.status === 'STALE');
});

const missingApprovalToken = computed(() => {
  return Boolean(props.plan && props.plan.status === 'APPROVED' && !props.hasApprovalToken);
});

const isPlanInactive = computed(() => {
  if (!props.plan) return true;
  if (expiryInfo.value.expired) return true;
  return ['CANCELLED', 'FAILED', 'EXECUTING'].includes(props.plan.status);
});

const canConfirm = computed(() => {
  if (!props.plan) return false;
  if (props.isExecuting || isExecuted.value) return false;
  if (props.executionRecoveryPending || missingApprovalToken.value || isPlanInactive.value) return false;
  return confirmChecked.value;
});

function handleClose() {
  if (props.isExecuting) return;
  confirmChecked.value = false;
  emit('close');
}

function handleConfirmExecute() {
  if (!canConfirm.value) return;
  emit('execute-plan');
}

function receiptMeta(status) {
  return getReceiptStatusMeta(status);
}
</script>

<template>
  <div v-if="visible" class="action-review-backdrop" @click.self="handleClose">
    <div
      ref="dialogRef"
      class="action-review-section card"
      role="dialog"
      aria-modal="true"
      aria-labelledby="action-review-title"
      tabindex="-1"
      @keydown="handleDialogKeydown"
    >
      <!-- Header -->
      <div class="review-header">
        <div class="header-title">
          <AppIcon name="shield" :size="16" class="hdr-ico" />
          <h3 id="action-review-title">移入 Windows 回收站确认</h3>
        </div>
        <button
          type="button"
          class="btn-close-inline"
          :disabled="isExecuting"
          @click="handleClose"
          title="关闭确认窗口"
        >
          <AppIcon name="close" :size="14" />
          <span>关闭</span>
        </button>
      </div>

      <div class="review-scroll">
        <!-- Safety Information Notice -->
        <div class="safety-alert">
          <AppIcon name="info" :size="14" class="alert-ico" />
          <div class="safety-text">
            <strong>安全执行说明：</strong>
            将通过 Windows 原生回收站接口移入对应磁盘回收站。执行前会复核保护范围，并{{ plan?.verification_mode === 'metadata' ? '核对对象身份、文件元数据和目录子项' : '再次核对内容哈希' }}。回收站不可用时会报错。
          </div>
        </div>

        <!-- Plan Summary Box -->
        <div v-if="plan" class="plan-summary-box">
          <div class="plan-grid">
            <div v-if="plan.root_path || rootPath" class="plan-item plan-item-wide">
              <span class="item-label">目标扫描根目录（所在磁盘）</span>
              <span class="item-val mono">{{ plan.root_path || rootPath }}</span>
            </div>
            <div class="plan-item">
              <span class="item-label">计划条目数</span>
              <span class="item-val mono tabular-nums">{{ plan.total_items != null ? plan.total_items : (plan.items ? plan.items.length : 0) }} 项</span>
            </div>
            <div class="plan-item">
              <span class="item-label">预计回收体积（逻辑）</span>
              <span class="item-val mono tabular-nums">{{ formatBytes(plan.total_bytes) }}</span>
            </div>
            <div class="plan-item">
              <span class="item-label">策略版本</span>
              <span class="item-val mono">版本 {{ plan.policy_revision || 1 }}</span>
            </div>
            <div v-if="plan.verification_mode !== 'metadata'" class="plan-item">
              <span class="item-label">内容核验预算</span>
              <span class="item-val mono tabular-nums">{{ formatBytes(plan.content_budget_bytes || 8589934592) }}</span>
            </div>
            <div class="plan-item plan-item-wide">
              <span class="item-label">计划有效期（30 分钟）</span>
              <span class="item-val mono tabular-nums" :class="{ 'text-danger': expiryInfo.expired }">
                {{ expiryInfo.text }}
              </span>
            </div>
          </div>
          <div v-if="plan.subsumed_count" class="subsumed-note">
            已自动合并父子目录重复项（去重 {{ plan.subsumed_count }} 项）
          </div>
        </div>

        <!-- Recovery / Missing Token / Expired State Alerts (Before Execution) -->
        <div v-if="!isExecuted && executionRecoveryPending" class="callout-warn">
          <AppIcon name="alert" :size="14" class="alert-ico" />
          <div>
            <strong>执行响应丢失，已禁止自动重试</strong>
            <div>为防止重复执行或遗漏不确定状态，请先通过只读查询对账本次计划是否已在后台启动或完成。</div>
          </div>
        </div>

        <div v-else-if="!isExecuted && missingApprovalToken" class="callout-danger">
          <AppIcon name="alert" :size="14" class="alert-ico" />
          <div>
            <strong>无法安全恢复批准状态</strong>
            <div>此计划在先前步骤中已批准，但一次性批准令牌仅保存在内存中，页面刷新或重载后已失效。请作废或关闭后重新生成回收计划。</div>
          </div>
        </div>

        <div v-else-if="!isExecuted && isPlanInactive" class="callout-danger">
          <AppIcon name="alert" :size="14" class="alert-ico" />
          <div>
            <strong v-if="plan?.status === 'EXECUTING'">任务正在执行中</strong>
            <strong v-else>计划不可执行</strong>
            <div>
              <template v-if="plan?.status === 'EXECUTING'">请点击下方刷新状态查询最新执行回执。</template>
              <template v-else-if="expiryInfo.expired">当前计划已超过 30 分钟有效期，请关闭后重新生成计划。</template>
              <template v-else>当前计划状态为 {{ plan?.status }}，请关闭后重新生成计划。</template>
            </div>
          </div>
        </div>

        <div v-else-if="!isExecuted && plan?.status === 'APPROVED' && hasApprovalToken" class="callout-info">
          <AppIcon name="info" :size="14" class="alert-ico" />
          <div>
            <strong>计划已获批准（保留内存令牌）</strong>
            <div>上次执行请求未启动后台作业（例如执行锁忙）。确认后将直接发起执行，不会重复批准。</div>
          </div>
        </div>

        <!-- Plan Items Preview (Before Execution) -->
        <div v-if="plan && plan.items && plan.items.length > 0 && !isExecuted" class="plan-items-table-box">
          <div class="section-subtitle">待移入项目清单 ({{ plan.items.length }})</div>
          <table class="plan-items-table">
            <thead>
              <tr>
                <th>目标路径</th>
                <th width="110">逻辑大小</th>
                <th width="96">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(it, idx) in plan.items" :key="idx">
                <td class="cell-plan-path mono">{{ it.relative_path || '/' }}</td>
                <td class="mono tabular-nums">{{ formatBytes(it.size_bytes) }}</td>
                <td><span class="sd-badge tone-amber">准备移入</span></td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Durable Execution Receipts (After Execution) -->
        <div v-if="isExecuted" class="receipts-container">
          <div class="section-subtitle">执行回执 ({{ displayReceipts.length }} 项)</div>

          <div v-if="hasUnknownReceipts" class="unknown-warning-callout">
            <AppIcon name="alert" :size="14" class="alert-ico" />
            <div>
              <strong>部分项目状态为 UNKNOWN（未确定）：</strong>
              系统已禁止自动重试。请人工核对原路径与系统回收站实际内容后再作处理。
            </div>
          </div>

          <div v-if="hasFailedReceipts" class="failed-warning-callout">
            <AppIcon name="alert" :size="14" class="alert-ico" />
            <div>
              <strong>部分项目未成功移入：</strong>
              核验未通过或执行失败的条目保留在待处理清单中，具体原因见下方回执。
            </div>
          </div>

          <div class="receipt-list">
            <div
              v-for="(rc, idx) in displayReceipts"
              :key="idx"
              class="receipt-item"
              :class="String(rc.status || '').toLowerCase()"
            >
              <div class="rc-header">
                <span class="sd-badge" :class="`tone-${receiptMeta(rc.status).tone}`">
                  {{ receiptMeta(rc.status).label }}
                </span>
                <span class="rc-path mono">{{ rc.relative_path || rc.path }}</span>
                <span class="rc-size mono tabular-nums">{{ formatBytes(rc.size_bytes) }}</span>
              </div>
              <div v-if="rc.error" class="rc-error">{{ rc.error }}</div>
              <div v-if="(rc.receipt && rc.receipt.destination) || rc.receipt_target" class="rc-dest mono">
                回收站目标：{{ (rc.receipt && rc.receipt.destination) || rc.receipt_target }}
              </div>
            </div>
          </div>

          <!-- Execution Metrics Summary -->
          <div v-if="executionSummary" class="receipt-summary">
            <div class="summary-line">
              移入回收站体积（逻辑）：<strong class="mono tabular-nums">{{ formatBytes(executionSummary.moved_to_trash_bytes ?? executionSummary.recycled_bytes) }}</strong>
            </div>
            <div class="summary-line text-muted mono tabular-nums">
              {{ formatVolumeChange(executionSummary.volume_free_before, executionSummary.volume_free_after) }}
            </div>
            <div class="summary-counts">
              <span class="text-success">成功：{{ executionSummary.items_success || 0 }} 项</span>
              <span v-if="executionSummary.items_failed" class="text-danger">失败：{{ executionSummary.items_failed }} 项</span>
              <span v-if="executionSummary.items_unknown" class="text-warning">未确定：{{ executionSummary.items_unknown }} 项</span>
              <span v-if="executionSummary.items_cancelled" class="text-muted">已取消：{{ executionSummary.items_cancelled }} 项</span>
            </div>
          </div>
        </div>

        <!-- Explicit Confirmation Checkbox -->
        <div v-if="!isExecuted && !executionRecoveryPending && !missingApprovalToken && !isPlanInactive" class="confirm-check-row">
          <label class="checkbox-label">
            <input type="checkbox" v-model="confirmChecked" :disabled="isExecuting" />
            <span>我已核对上述目标目录、待移入清单及体积，确认将其移入 Windows 系统回收站。</span>
          </label>
        </div>
      </div>

      <!-- Footer Actions -->
      <div class="review-actions">
        <template v-if="executionRecoveryPending || plan?.status === 'EXECUTING'">
          <button type="button" class="sd-btn" :disabled="isExecuting" @click="handleClose">
            收起
          </button>
          <button type="button" class="sd-btn sd-btn-primary" @click="$emit('reconcile-execution')">
            查询执行状态 (GET)
          </button>
        </template>

        <template v-else-if="!isExecuted && missingApprovalToken">
          <button type="button" class="sd-btn" @click="handleClose">关闭</button>
          <button type="button" class="sd-btn sd-btn-danger" @click="$emit('cancel-plan')">
            作废此计划并重新生成
          </button>
        </template>

        <template v-else-if="!isExecuted && isPlanInactive">
          <button type="button" class="sd-btn sd-btn-primary" @click="handleClose">关闭并重新生成</button>
        </template>

        <template v-else-if="!isExecuted">
          <button type="button" class="sd-btn" :disabled="isExecuting" @click="handleClose">
            取消
          </button>
          <button
            type="button"
            class="sd-btn sd-btn-danger-solid"
            :disabled="!canConfirm"
            @click="handleConfirmExecute"
          >
            {{
              isExecuting
                ? '正在移入系统回收站...'
                : (plan?.status === 'APPROVED' && hasApprovalToken ? '重试移入回收站' : '确认移入回收站')
            }}
          </button>
        </template>

        <template v-else>
          <button
            type="button"
            class="sd-btn"
            @click="$emit('open-recycle-bin')"
            title="打开 Windows 系统回收站查看、还原或手动清空以释放物理磁盘空间"
          >
            打开系统回收站
          </button>
          <button type="button" class="sd-btn sd-btn-primary" @click="handleClose">
            完成并关闭
          </button>
        </template>
      </div>
    </div>
  </div>
</template>

<style scoped>
.action-review-backdrop {
  position: fixed;
  inset: 0;
  z-index: 260;
  background: rgba(15, 23, 42, 0.42);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px 16px;
}

.action-review-section {
  width: 100%;
  max-width: 760px;
  max-height: calc(100vh - 48px);
  background: var(--bg-surface);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-dialog);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  outline: none;
}

.review-header {
  padding: 12px 16px;
  border-bottom: 1px solid var(--border-default);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-shrink: 0;
}

.header-title {
  display: flex;
  align-items: center;
  gap: 8px;
}

.hdr-ico {
  color: var(--accent-primary);
}

.header-title h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}

.btn-close-inline {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 9px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-default);
  background: var(--bg-surface);
  color: var(--text-secondary);
  font-size: 12px;
}

.btn-close-inline:hover:not(:disabled) {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.review-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.safety-alert {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 9px 12px;
  border-radius: var(--radius-md);
  background: var(--tone-emerald-bg);
  border: 1px solid var(--tone-emerald-border);
  color: var(--tone-emerald-text);
  font-size: 12px;
  line-height: 1.5;
}

.alert-ico {
  margin-top: 2px;
  flex-shrink: 0;
}

.plan-summary-box {
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-lg);
  padding: 12px;
}

.plan-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}

.plan-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.plan-item-wide {
  grid-column: span 2;
}

.item-label {
  font-size: 11px;
  color: var(--text-muted);
}

.item-val {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.subsumed-note {
  margin-top: 8px;
  font-size: 11px;
  color: var(--tone-blue-text);
}

.callout-warn,
.callout-danger,
.callout-info,
.unknown-warning-callout,
.failed-warning-callout {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 9px 12px;
  border-radius: var(--radius-md);
  font-size: 12px;
  line-height: 1.45;
  border: 1px solid transparent;
}

.callout-warn,
.unknown-warning-callout {
  background: var(--tone-amber-bg);
  border-color: var(--tone-amber-border);
  color: var(--tone-amber-text);
}

.callout-danger,
.failed-warning-callout {
  background: var(--tone-rose-bg);
  border-color: var(--tone-rose-border);
  color: var(--tone-rose-text);
}

.callout-info {
  background: var(--tone-blue-bg);
  border-color: var(--tone-blue-border);
  color: var(--tone-blue-text);
}

.section-subtitle {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 6px;
}

.plan-items-table-box {
  max-height: 210px;
  overflow-y: auto;
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
}

.plan-items-table-box .section-subtitle {
  padding: 8px 10px 0;
}

.plan-items-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}

.plan-items-table th,
.plan-items-table td {
  padding: 6px 10px;
  text-align: left;
  border-bottom: 1px solid var(--border-light);
}

.plan-items-table th {
  font-size: 11px;
  font-weight: 500;
  color: var(--text-muted);
  background: var(--bg-subtle);
}

.cell-plan-path {
  word-break: break-all;
}

.receipts-container {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.receipt-list {
  max-height: 220px;
  overflow-y: auto;
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
}

.receipt-item {
  padding: 8px 10px;
  border-bottom: 1px solid var(--border-light);
  font-size: 12px;
}

.receipt-item:last-child {
  border-bottom: none;
}

.rc-header {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.rc-path {
  flex: 1;
  min-width: 160px;
  word-break: break-all;
}

.rc-size {
  color: var(--text-muted);
  font-size: 11px;
}

.rc-error {
  margin-top: 4px;
  font-size: 11px;
  color: var(--tone-rose-text);
}

.rc-dest {
  margin-top: 2px;
  font-size: 11px;
  color: var(--text-muted);
  word-break: break-all;
}

.receipt-summary {
  padding: 10px 12px;
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
  font-size: 12px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.summary-counts {
  display: flex;
  gap: 14px;
  margin-top: 2px;
  font-size: 12px;
  font-weight: 500;
}

.text-success { color: var(--tone-emerald-text); }
.text-danger { color: var(--tone-rose-text); }
.text-warning { color: var(--tone-amber-text); }
.text-muted { color: var(--text-muted); font-size: 11px; }

.confirm-check-row {
  padding: 9px 12px;
  background: var(--tone-amber-bg);
  border: 1px solid var(--tone-amber-border);
  border-radius: var(--radius-md);
}

.checkbox-label {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--tone-amber-text);
  cursor: pointer;
}

.review-actions {
  padding: 10px 16px;
  border-top: 1px solid var(--border-default);
  background: var(--bg-subtle);
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  flex-shrink: 0;
}
</style>
