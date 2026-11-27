<script setup>
import { ref, computed } from 'vue';
import AppIcon from './AppIcon.vue';
import { formatBytes } from '../utils/format.js';
import { getDraftStatusMeta } from '../utils/labels.js';

const props = defineProps({
  draftCount: { type: Number, default: 0 },
  draftBytes: { type: Number, default: 0 },
  draftItems: { type: Array, default: () => [] },
  hasSubsumed: { type: Boolean, default: false },
  subsumedCount: { type: Number, default: 0 },
  previewBudgetIssue: { type: Object, default: null },
  isPreparingPlan: { type: Boolean, default: false },
});

const emit = defineEmits([
  'create-preview',
  'retry-preview',
  'clear-draft',
  'remove-item',
]);

const listExpanded = ref(false);

const totalSelectedCount = computed(() => {
  return props.draftItems.length > 0 ? props.draftItems.length : props.draftCount;
});

const invalidItemsCount = computed(() => {
  return props.draftItems.filter(it => it.status && it.status !== 'VALID').length;
});

function itemStatusInfo(item) {
  if (!item.effective && item.subsumed_by != null) {
    return { label: '已被父项合并', tone: 'blue' };
  }
  return getDraftStatusMeta(item.status || 'VALID');
}
</script>

<template>
  <div v-if="totalSelectedCount > 0 || draftCount > 0" class="decision-dock">
    <div v-if="previewBudgetIssue && !isPreparingPlan" class="budget-notice">
      <p role="status">
        本次核验上限为 {{ formatBytes(previewBudgetIssue.limitBytes) }}，
        所选内容至少需要读取 {{ formatBytes(previewBudgetIssue.minimumBytes) }}。
      </p>
      <div class="budget-actions">
        <button v-if="!listExpanded" type="button" class="sd-btn sd-btn-sm" @click="listExpanded = true">
          缩小范围
        </button>
        <button
          v-if="previewBudgetIssue.retryGib"
          type="button"
          class="sd-btn sd-btn-sm"
          @click="$emit('retry-preview')"
        >
          本次提高到 {{ previewBudgetIssue.retryGib }} GiB 并重试
        </button>
      </div>
    </div>
    <!-- Expandable Pending Items Drawer -->
    <div v-if="listExpanded && draftItems.length > 0" class="draft-popover" role="region" aria-label="待处理对象明细">
      <div class="popover-head">
        <span>待处理对象明细（共 {{ draftItems.length }} 项 · 去重有效 {{ draftCount }} 项）</span>
        <button type="button" class="popover-close" @click="listExpanded = false" aria-label="收起清单">
          <AppIcon name="close" :size="13" />
        </button>
      </div>

      <div class="popover-list">
        <div
          v-for="it in draftItems"
          :key="it.node_id || it.id"
          class="popover-row"
          :class="{ stale: it.status && it.status !== 'VALID', subsumed: !it.effective && it.subsumed_by != null }"
        >
          <div class="pop-main">
            <div class="pop-path-line">
              <span class="mono pop-path" :title="it.relative_path || '/'">{{ it.relative_path || '/' }}</span>
              <span class="sd-badge" :class="`tone-${itemStatusInfo(it).tone}`">
                {{ itemStatusInfo(it).label }}
              </span>
            </div>
            <div v-if="it.warning || it.dedup_note" class="pop-note">
              {{ it.warning || it.dedup_note }}
            </div>
          </div>
          <span class="mono tabular-nums pop-size">{{ formatBytes(it.size_bytes) }}</span>
          <button
            type="button"
            class="sd-btn sd-btn-sm"
            :disabled="isPreparingPlan"
            @click="$emit('remove-item', it)"
            title="从待处理清单移除"
          >
            移除
          </button>
        </div>
      </div>
    </div>

    <!-- Floating Compact Bar -->
    <div class="floating-bar">
      <div class="bar-left">
        <span class="count-pill mono tabular-nums">{{ draftCount }}</span>
        <div class="summary-text">
          <div class="summary-main">
            <span>有效待处理 <strong>{{ draftCount }}</strong> 项</span>
            <span v-if="totalSelectedCount !== draftCount" class="muted-total">（已选 {{ totalSelectedCount }} 项）</span>
            <span class="sep">·</span>
            <span title="后端父子去重后的逻辑体积之和，移入回收站不等同于立即释放卷物理空间">
              待处理逻辑体积 <strong class="mono tabular-nums">{{ formatBytes(draftBytes) }}</strong>
            </span>
          </div>
          <div v-if="hasSubsumed || invalidItemsCount > 0" class="summary-warnings">
            <span v-if="hasSubsumed">含 {{ subsumedCount }} 个父子重叠项（已自动合并计容）</span>
            <span v-if="hasSubsumed && invalidItemsCount > 0"> · </span>
            <span v-if="invalidItemsCount > 0">含 {{ invalidItemsCount }} 项过期/失效条目</span>
          </div>
        </div>
      </div>

      <div class="bar-right">
        <button
          v-if="draftItems.length > 0"
          type="button"
          class="bar-btn"
          @click="listExpanded = !listExpanded"
        >
          <span>{{ listExpanded ? '收起清单' : '展开清单' }}</span>
        </button>

        <button
          type="button"
          class="bar-btn"
          :disabled="isPreparingPlan"
          @click="$emit('clear-draft')"
        >
          清空
        </button>

        <button
          type="button"
          class="bar-btn-primary"
          :disabled="isPreparingPlan || draftCount === 0"
          @click="$emit('create-preview')"
        >
          <span>{{ isPreparingPlan ? '正在核验...' : '生成回收计划' }}</span>
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.decision-dock {
  position: fixed;
  bottom: 14px;
  left: 50%;
  transform: translateX(-50%);
  width: calc(100% - 28px);
  max-width: 880px;
  z-index: 120;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.draft-popover {
  background: var(--bg-surface);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-dialog);
  overflow: hidden;
}

.popover-head {
  padding: 8px 12px;
  background: var(--bg-subtle);
  border-bottom: 1px solid var(--border-default);
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
}

.popover-close {
  border: none;
  background: transparent;
  color: var(--text-muted);
  display: inline-flex;
  padding: 2px;
}

.popover-list {
  max-height: 240px;
  overflow-y: auto;
}

.popover-row {
  padding: 7px 12px;
  border-bottom: 1px solid var(--border-light);
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
}

.popover-row:last-child {
  border-bottom: none;
}

.popover-row.subsumed {
  background: #f8fafc;
  opacity: 0.85;
}

.popover-row.stale {
  background: #fffbeb;
}

.pop-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.pop-path-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.pop-path {
  font-size: 11px;
  color: var(--text-primary);
  word-break: break-all;
}

.pop-note {
  font-size: 11px;
  color: var(--tone-amber-text);
}

.pop-size {
  font-size: 11px;
  color: var(--text-muted);
  flex-shrink: 0;
}

.floating-bar {
  background: #111827;
  color: #f9fafb;
  border-radius: var(--radius-xl);
  padding: 9px 14px;
  box-shadow: var(--shadow-float);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.bar-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.count-pill {
  min-width: 22px;
  height: 22px;
  padding: 0 7px;
  border-radius: 9999px;
  background: var(--accent-blue);
  color: #ffffff;
  font-size: 11px;
  font-weight: 600;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.summary-text {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.summary-main {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  flex-wrap: wrap;
}

.muted-total {
  font-size: 11px;
  color: #9ca3af;
}

.sep {
  color: #4b5563;
}

.summary-warnings {
  font-size: 11px;
  color: #fbbf24;
}

.bar-right {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  margin-left: auto;
}

.budget-notice {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 12px;
  background: var(--bg-surface);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-xl);
  box-shadow: var(--shadow-dialog);
}

.budget-notice p {
  margin: 0;
  font-size: 12px;
}

.budget-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}

.bar-btn {
  height: 28px;
  padding: 0 10px;
  border-radius: var(--radius-md);
  border: 1px solid #374151;
  background: transparent;
  color: #e5e7eb;
  font-size: 12px;
  font-weight: 500;
}

.bar-btn:hover:not(:disabled) {
  background: #1f2937;
}

.bar-btn-primary {
  height: 28px;
  padding: 0 12px;
  border-radius: var(--radius-md);
  border: none;
  background: #2563eb;
  color: #ffffff;
  font-size: 12px;
  font-weight: 500;
}

.bar-btn-primary:hover:not(:disabled) {
  background: #1d4ed8;
}
</style>
