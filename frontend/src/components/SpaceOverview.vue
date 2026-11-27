<script setup>
import AppIcon from './AppIcon.vue';
import { formatBytes, formatDateTime, formatNumber } from '../utils/format.js';

defineProps({
  overview: { type: Object, required: true },
  session: { type: Object, default: null },
  isScanning: { type: Boolean, default: false },
});

defineEmits(['reset-scope', 'recognize-units']);
</script>

<template>
  <section class="overview-strip">
    <div class="kpi-bar">
      <div
        class="kpi-item"
        title="文件逻辑大小之和；与实际磁盘物理分配量（如压缩或稀疏文件）可能不同；部分覆盖时为已观察下界"
      >
        <span class="kpi-label">
          {{ overview.coverage_status === 'COMPLETE' ? '逻辑体积合计' : '已观察逻辑体积' }}
        </span>
        <span class="kpi-value mono tabular-nums">{{ formatBytes(overview.logical_bytes) }}</span>
      </div>

      <template v-if="overview.allocated_bytes != null">
        <div class="kpi-sep"></div>

        <div
          class="kpi-item"
          title="已观察文件的系统实际磁盘分配字节和（识别稀疏文件、NTFS/WOF 压缩与未驻留占位符；跨范围硬链接仍可能共享簇）"
        >
          <span class="kpi-label">实际分配量</span>
          <span class="kpi-value mono tabular-nums">{{ formatBytes(overview.allocated_bytes) }}</span>
        </div>
      </template>

      <div class="kpi-sep"></div>

      <div class="kpi-item">
        <span class="kpi-label">文件总数</span>
        <span class="kpi-value mono tabular-nums">{{ formatNumber(overview.total_files || 0) }}</span>
      </div>

      <div class="kpi-sep"></div>

      <div class="kpi-item">
        <span class="kpi-label">目录总数</span>
        <span class="kpi-value mono tabular-nums">{{ formatNumber(overview.total_dirs || 0) }}</span>
      </div>

      <div class="kpi-sep"></div>

      <div class="kpi-item">
        <span class="kpi-label">已识别单元</span>
        <span class="kpi-value mono tabular-nums">{{ formatNumber(overview.units_count || 0) }} 个</span>
      </div>

      <div class="kpi-note">
        <AppIcon name="info" :size="13" />
        <span v-if="overview.coverage_status === 'COMPLETE'">
          已跳过链接点 · 扫描于 {{ formatDateTime(session?.created_at) }}
        </span>
        <span v-else class="note-partial">
          部分覆盖（已观察下界）<template v-if="overview.metadata_errors_count"> · {{ overview.metadata_errors_count }} 项读取受限</template>
        </span>
      </div>
    </div>

    <div v-if="overview.units_count === 0 && overview.recognition_completed === false" class="unrecognized-strip">
      <div class="unrecognized-text">
        <AppIcon name="layers" :size="13" />
        <span>当前会话已发现 {{ formatNumber(overview.total_files || 0) }} 个文件，尚未识别项目、依赖与缓存用途单元。</span>
      </div>
      <button
        type="button"
        class="sd-btn sd-btn-sm"
        :disabled="isScanning"
        @click="$emit('recognize-units')"
      >
        立即聚合用途单元
      </button>
    </div>
  </section>
</template>

<style scoped>
.overview-strip {
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-default);
  flex-shrink: 0;
}

.kpi-bar {
  min-height: 40px;
  padding: 6px 16px;
  display: flex;
  align-items: center;
  gap: 18px;
  flex-wrap: wrap;
}

.kpi-item {
  display: flex;
  align-items: baseline;
  gap: 7px;
}

.kpi-label {
  font-size: 12px;
  color: var(--text-muted);
}

.kpi-value {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.kpi-sep {
  width: 1px;
  height: 14px;
  background: var(--border-default);
}

.kpi-note {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  color: var(--text-faint);
}

.note-partial {
  color: var(--tone-amber-text);
}

.unrecognized-strip {
  padding: 6px 16px;
  background: var(--tone-amber-bg);
  border-top: 1px solid var(--tone-amber-border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.unrecognized-text {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--tone-amber-text);
}
</style>
