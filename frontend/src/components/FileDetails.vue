<script setup>
import { ref, computed, watch } from 'vue';
import AppIcon from './AppIcon.vue';
import { formatBytes, formatDateTime, formatNumber } from '../utils/format.js';
import { getCategoryMeta, getCloudStatusMeta, getNodeKindMeta, getRecommendationMeta } from '../utils/labels.js';

const props = defineProps({
  node: { type: Object, required: true },
  nodeDetails: { type: Object, default: null },
  isLoadingDetails: { type: Boolean, default: false },
  isAnalyzing: { type: Boolean, default: false },
  cloudAuthorized: { type: Boolean, default: false },
  isInDraft: { type: Boolean, default: false },
  savedDecision: { type: String, default: null }, // 'keep_once' | 'keep_path' | null
});

const emit = defineEmits([
  'close',
  'toggle-draft',
  'save-decision',
  'request-analysis',
  'enable-cloud',
]);

const customQuestion = ref('');
const detailOpen = ref(false);
const factsOpen = ref(false);
const aiOpen = ref(false);

// Guard against flashing previous object's details when node changes before fetch completes
const effectiveDetails = computed(() => {
  const d = props.nodeDetails;
  if (!d) return null;
  const detailsId = d.node_id ?? d.id;
  const nodeId = props.node?.id;
  if (detailsId != null && nodeId != null && String(detailsId) !== String(nodeId)) {
    return null;
  }
  if (d.relative_path != null && props.node?.relative_path != null && d.relative_path !== props.node.relative_path) {
    return null;
  }
  if (d.session_id && props.node?.session_id && d.session_id !== props.node.session_id) {
    return null;
  }
  return d;
});

let lastScopeSessionId = props.node?.session_id ?? effectiveDetails.value?.session_id ?? null;
let lastScopeGeneration = props.node?.generation ?? effectiveDetails.value?.generation ?? null;

function resetDisclosureState() {
  detailOpen.value = false;
  factsOpen.value = false;
  aiOpen.value = false;
  customQuestion.value = '';
}

watch(
  () => [props.node?.id ?? null, props.node?.relative_path ?? null, props.node?.name ?? null, props.node?.session_id ?? null],
  ([newId, newPath, newName, newSess], [oldId, oldPath, oldName, oldSess]) => {
    if (newId !== oldId || newPath !== oldPath || newName !== oldName || newSess !== oldSess) {
      resetDisclosureState();
      lastScopeSessionId = newSess ?? effectiveDetails.value?.session_id ?? null;
      lastScopeGeneration = props.node?.generation ?? effectiveDetails.value?.generation ?? null;
    }
  }
);

watch(
  () => [effectiveDetails.value?.session_id ?? null, effectiveDetails.value?.generation ?? null],
  ([newSess, newGen]) => {
    let scopeChanged = false;
    if (newSess != null) {
      if (lastScopeSessionId != null && newSess !== lastScopeSessionId) {
        scopeChanged = true;
      }
      lastScopeSessionId = newSess;
    }
    if (newGen != null) {
      if (lastScopeGeneration != null && newGen !== lastScopeGeneration) {
        scopeChanged = true;
      }
      lastScopeGeneration = newGen;
    }
    if (scopeChanged) {
      resetDisclosureState();
    }
  }
);

function buildBriefText(rawText, { maxSentences = 2, maxChars = 96 } = {}) {
  const full = String(rawText || '').replace(/\s+/g, ' ').trim();
  if (!full) return { text: '', truncated: false };

  const ends = [];
  for (let i = 0; i < full.length; i++) {
    const ch = full[i];
    const isSentenceEnd =
      ch === '。' ||
      ch === '！' ||
      ch === '？' ||
      ch === '!' ||
      ch === '?' ||
      (ch === '.' && (i === full.length - 1 || /\s/.test(full[i + 1])));
    if (isSentenceEnd) {
      ends.push(i + 1);
    }
  }
  if (ends.length === 0 || ends[ends.length - 1] < full.length) {
    ends.push(full.length);
  }

  let cutEnd = 0;
  let usedSentences = 0;
  for (const endPos of ends) {
    if (usedSentences >= maxSentences) break;
    if (endPos <= maxChars) {
      cutEnd = endPos;
      usedSentences++;
    } else {
      break;
    }
  }

  if (cutEnd === 0) {
    return {
      text: `${full.slice(0, maxChars).trimEnd()}…`,
      truncated: true,
    };
  }

  const picked = full.slice(0, cutEnd).trimEnd();
  const hasMore = usedSentences < ends.length || picked.length < full.length;
  return {
    text: hasMore && !picked.endsWith('…') ? `${picked}…` : picked,
    truncated: hasMore,
  };
}

// Normalize facts from real backend { id, text } objects or legacy strings/dicts
const facts = computed(() => {
  const f = effectiveDetails.value?.facts;
  if (Array.isArray(f)) {
    return f.map((item, idx) => {
      if (item && typeof item === 'object') {
        return {
          id: item.id || `E${idx + 1}`,
          text: item.text != null ? String(item.text) : JSON.stringify(item),
        };
      }
      return { id: `E${idx + 1}`, text: String(item ?? '') };
    });
  }
  if (typeof f === 'object' && f !== null) {
    return Object.entries(f).map(([k, v], idx) => ({
      id: `E${idx + 1}`,
      text: `${k}: ${v}`,
    }));
  }
  return [];
});

const evidenceRefs = computed(() => {
  const refs = effectiveDetails.value?.evidence_refs || effectiveDetails.value?.analysis_result?.evidence_refs;
  return Array.isArray(refs) ? refs : [];
});

const evidenceRefSet = computed(() => new Set(evidenceRefs.value));

const blockers = computed(() => {
  return Array.isArray(effectiveDetails.value?.blockers) ? effectiveDetails.value.blockers : [];
});

const warnings = computed(() => {
  return Array.isArray(effectiveDetails.value?.warnings) ? effectiveDetails.value.warnings : [];
});

const unknowns = computed(() => {
  const res = effectiveDetails.value?.unknowns || effectiveDetails.value?.analysis_result?.unknowns;
  return Array.isArray(res) ? res : [];
});

const previews = computed(() => effectiveDetails.value?.previews || []);
const children = computed(() => effectiveDetails.value?.children || []);
const archiveEntries = computed(() => effectiveDetails.value?.archive_entries || []);
const project = computed(() => effectiveDetails.value?.project || null);

const summary = computed(() => effectiveDetails.value?.summary || effectiveDetails.value?.analysis_result?.summary || '');
const origin = computed(() => effectiveDetails.value?.origin || effectiveDetails.value?.analysis_result?.origin || '');
const cleanupImpact = computed(() => effectiveDetails.value?.cleanup_impact || effectiveDetails.value?.analysis_result?.cleanup_impact || '');
const recovery = computed(() => effectiveDetails.value?.recovery || effectiveDetails.value?.analysis_result?.recovery || '');
const recommendation = computed(() => effectiveDetails.value?.recommendation || effectiveDetails.value?.analysis_result?.recommendation || '');
const historicalRecommendation = computed(() => effectiveDetails.value?.historical_recommendation || '');

const briefSummary = computed(() => buildBriefText(summary.value, { maxSentences: 2, maxChars: 96 }));
const briefImpact = computed(() => buildBriefText(cleanupImpact.value, { maxSentences: 1, maxChars: 72 }));

const recommendationMeta = computed(() => getRecommendationMeta(recommendation.value));
const historicalRecommendationMeta = computed(() => {
  return historicalRecommendation.value ? getRecommendationMeta(historicalRecommendation.value) : null;
});

const cloudInfo = computed(() => effectiveDetails.value?.cloud || effectiveDetails.value?.analysis_result?.cloud || null);
const cloudStatusMeta = computed(() => (cloudInfo.value ? getCloudStatusMeta(cloudInfo.value.status) : null));
const isStale = computed(() => Boolean(effectiveDetails.value?.analysis_stale));

const aiEntryBadge = computed(() => {
  if (props.isAnalyzing) {
    return { label: '正在分析...', tone: 'blue' };
  }
  const st = cloudInfo.value?.status;
  if (st === 'FAILED') {
    return { label: '云端失败', tone: 'rose' };
  }
  if (st === 'UNAVAILABLE') {
    return { label: '未配置模型', tone: 'amber' };
  }
  if (st === 'COMPLETED') {
    return isStale.value
      ? { label: '历史云端解释', tone: 'amber' }
      : { label: '云端已完成', tone: 'emerald' };
  }
  if (st === 'DISABLED') {
    return { label: '云端未开启', tone: 'muted' };
  }
  return props.cloudAuthorized
    ? { label: '已授权，可生成', tone: 'blue' }
    : { label: '云端未授权', tone: 'muted' };
});

const rawLogicalBytes = computed(() => {
  const sz = effectiveDetails.value?.size_bytes != null ? effectiveDetails.value.size_bytes : props.node?.size_bytes;
  return typeof sz === 'number' ? sz : null;
});

const rawAllocatedBytes = computed(() => {
  const alloc = effectiveDetails.value?.allocated_bytes != null
    ? effectiveDetails.value.allocated_bytes
    : props.node?.allocated_bytes;
  return typeof alloc === 'number' ? alloc : null;
});

const displaySize = computed(() => {
  return formatBytes(rawLogicalBytes.value);
});

const displayAllocatedSize = computed(() => {
  return rawAllocatedBytes.value != null ? formatBytes(rawAllocatedBytes.value) : null;
});

const isSparseOrLowAlloc = computed(() => {
  if (rawLogicalBytes.value == null || rawAllocatedBytes.value == null) return false;
  return rawLogicalBytes.value >= 1048576 && rawAllocatedBytes.value * 4 < rawLogicalBytes.value;
});

const kindMeta = computed(() => getNodeKindMeta(effectiveDetails.value?.kind || props.node?.kind));
const categoryMeta = computed(() => {
  const cat = effectiveDetails.value?.category || props.node?.category;
  return cat ? getCategoryMeta(cat) : null;
});

const bytesRead = computed(() => effectiveDetails.value?.bytes_read);
const coverageLabel = computed(() => {
  const cov = effectiveDetails.value?.coverage;
  if (!cov) return '';
  return cov === 'COMPLETE' ? '完整元数据' : '局部/抽样观察';
});

const sampleCount = computed(() => {
  let count = previews.value.length + children.value.length + archiveEntries.value.length;
  if (project.value) count += 1;
  return count;
});

const hasDetailedContent = computed(() => {
  if (!effectiveDetails.value) return false;
  return Boolean(
    summary.value ||
    origin.value ||
    cleanupImpact.value ||
    recovery.value ||
    evidenceRefs.value.length > 0 ||
    blockers.value.length > 0 ||
    warnings.value.length > 0 ||
    unknowns.value.length > 0 ||
    isStale.value
  );
});

const hasFactsOrSamples = computed(() => {
  if (!effectiveDetails.value) return false;
  return Boolean(
    facts.value.length > 0 ||
    sampleCount.value > 0 ||
    bytesRead.value != null ||
    coverageLabel.value
  );
});

const unconfirmedSummaryText = computed(() => {
  const uCount = unknowns.value.length;
  const wCount = warnings.value.length;
  if (uCount > 0 && wCount > 0) {
    return `仍有 ${uCount} 项未确认事项及 ${wCount} 条提醒（请勿默认视作安全可删），详情可展开`;
  }
  if (uCount > 0) {
    return `仍有 ${uCount} 项未确认事项（请勿默认视作安全可删），详情可展开`;
  }
  if (wCount > 0) {
    return `有 ${wCount} 条待核对提醒，详情可展开`;
  }
  return '';
});

function handleDetailToggle(section, event) {
  const nextOpen = Boolean(event?.target?.open);
  if (section === 'detail') {
    detailOpen.value = nextOpen;
  } else if (section === 'facts') {
    factsOpen.value = nextOpen;
  } else if (section === 'ai') {
    aiOpen.value = nextOpen;
  }
}

function handleAskQuestion() {
  const q = customQuestion.value.trim();
  if (!q || !props.cloudAuthorized || props.isAnalyzing) return;
  emit('request-analysis', {
    nodeId: props.node.id,
    question: q,
    cloudMode: 'content',
  });
  customQuestion.value = '';
}

function handleStartCloudAnalysis() {
  if (!props.cloudAuthorized || props.isAnalyzing) return;
  emit('request-analysis', {
    nodeId: props.node.id,
    question: '',
    cloudMode: 'content',
  });
}

function handleLocalRefresh() {
  if (props.isAnalyzing) return;
  emit('request-analysis', {
    nodeId: props.node.id,
    question: '',
    cloudMode: 'disabled',
  });
}
</script>

<template>
  <aside class="details-panel" aria-label="对象详情" tabindex="-1" @keydown.esc="$emit('close')">
    <!-- Sticky Header -->
    <div class="details-header">
      <div class="header-main">
        <div class="title-line">
          <h2 class="mono" :title="node.name || node.relative_path || '根目录'">
            {{ node.name || node.relative_path || '根目录' }}
          </h2>
          <span class="sd-badge" :class="`tone-${kindMeta.tone}`">{{ kindMeta.label }}</span>
          <span v-if="categoryMeta" class="sd-badge" :class="`tone-${categoryMeta.tone}`">
            {{ categoryMeta.label }}
          </span>
        </div>
        <p class="mono path-line" :title="node.relative_path || '/'">{{ node.relative_path || '/' }}</p>
        <div class="meta-line mono tabular-nums">
          <span title="文件或目录的逻辑大小之和，不代表物理分配量">逻辑大小 {{ displaySize }}</span>
          <template v-if="displayAllocatedSize">
            <span>·</span>
            <span
              :class="{ 'alloc-sparse-hint': isSparseOrLowAlloc }"
              title="系统报告的实际磁盘分配字节（反映稀疏文件、压缩或云端占位状态）"
            >
              磁盘分配 {{ displayAllocatedSize }}<template v-if="isSparseOrLowAlloc"> (低实占)</template>
            </span>
          </template>
          <template v-if="effectiveDetails?.file_count != null">
            <span>·</span>
            <span>{{ formatNumber(effectiveDetails.file_count) }} 文件</span>
          </template>
          <template v-if="effectiveDetails?.observed_at">
            <span>·</span>
            <span>{{ formatDateTime(effectiveDetails.observed_at) }}</span>
          </template>
        </div>
      </div>

      <button type="button" class="close-btn" @click="$emit('close')" aria-label="关闭详情面板" title="关闭详情">
        <AppIcon name="close" :size="15" />
      </button>
    </div>

    <!-- Loading Indicator -->
    <div v-if="isLoadingDetails" class="loading-box">
      <span class="spinner"></span>
      <span>正在读取受限本地样本与元数据...</span>
    </div>

    <!-- Scrollable Content -->
    <div v-else class="details-scroll">
      <!-- Brief Summary First -->
      <section class="detail-section summary-card" aria-label="简要总结">
        <div class="section-header">
          <span class="section-title">简要总结</span>
          <span
            v-if="effectiveDetails"
            class="sd-badge"
            :class="`tone-${recommendationMeta.tone}`"
          >
            {{ recommendationMeta.label }}
          </span>
          <span v-else class="sd-badge tone-muted">未读取</span>
        </div>

        <p v-if="!effectiveDetails" class="summary-empty">
          暂未获取到该对象的分析摘要（可能尚未加载或读取失败），可按需展开下方“AI 解释与追问”刷新本地分析。
        </p>

        <template v-else>
          <div class="summary-item">
            <span class="summary-k">这是什么</span>
            <p v-if="briefSummary.text" class="prose-summary">{{ briefSummary.text }}</p>
            <p v-else class="summary-empty">暂无用途摘要（依据当前观察尚无法概括），可展开事实与样本核对。</p>
          </div>

          <div v-if="briefImpact.text" class="summary-item">
            <span class="summary-k">处理影响</span>
            <p class="brief-impact-text">{{ briefImpact.text }}</p>
          </div>
          <div v-else-if="!briefSummary.text" class="summary-item">
            <span class="summary-k">处理影响</span>
            <p class="summary-empty">暂无明确处理影响说明。</p>
          </div>

          <div v-if="briefSummary.truncated || briefImpact.truncated" class="summary-more-hint">
            已优先展示简短摘要，原文见下方「详细说明」。
          </div>
        </template>
      </section>

      <!-- Critical Safety Alerts Up Front (concise, never hidden) -->
      <div v-if="blockers.length > 0" class="callout callout-rose" role="alert">
        <AppIcon name="shield" :size="14" class="callout-ico" />
        <div class="callout-body">
          <div class="callout-title">受保护，不能移入回收站</div>
          <div class="callout-sub">命中 {{ blockers.length }} 条保护限制，详细理由见下方「详细说明」。</div>
        </div>
      </div>

      <div v-if="isStale" class="callout callout-amber">
        <AppIcon name="alert" :size="14" class="callout-ico" />
        <div class="callout-body">
          <div class="callout-title">历史解释已过期，需复核</div>
        </div>
      </div>

      <div v-if="unconfirmedSummaryText" class="callout callout-amber">
        <AppIcon name="alert" :size="13" class="callout-ico" />
        <div class="callout-body">
          <span>{{ unconfirmedSummaryText }}</span>
        </div>
      </div>

      <!-- Primary Actions -->
      <div class="actions-row">
        <button
          type="button"
          class="sd-btn flex-grow-btn"
          :class="isInDraft ? 'btn-in-draft' : 'sd-btn-primary'"
          @click="$emit('toggle-draft', node)"
        >
          <AppIcon :name="isInDraft ? 'check' : 'trash'" :size="13" />
          <span>{{ isInDraft ? '已加入待清理（移除）' : '加入待清理' }}</span>
        </button>

        <button
          type="button"
          class="sd-btn"
          :class="{ 'btn-keep-active': savedDecision === 'keep_once' }"
          @click="$emit('save-decision', { action: 'keep_once', node })"
        >
          本次保留
        </button>

        <button
          type="button"
          class="sd-btn"
          :class="{ 'btn-keep-active': savedDecision === 'keep_path' }"
          @click="$emit('save-decision', { action: 'keep_path', node })"
        >
          持续保留
        </button>
      </div>

      <!-- Saved Decision Note -->
      <div v-if="savedDecision" class="callout callout-emerald">
        <AppIcon name="check" :size="13" class="callout-ico" />
        <span>
          {{
            savedDecision === 'keep_path'
              ? '已写入当前会话持续保留策略（本页面暂不提供策略读取列表，刷新后请以策略生效为准）。'
              : '已记录本次保留，已从待清理清单移出。'
          }}
        </span>
      </div>

      <!-- Collapsible 1: Detailed Explanation -->
      <details
        v-if="hasDetailedContent"
        class="detail-disclosure"
        :open="detailOpen"
        @toggle="handleDetailToggle('detail', $event)"
      >
        <summary class="disclosure-summary" :aria-expanded="detailOpen ? 'true' : 'false'">
          <span class="disclosure-left">
            <AppIcon :name="detailOpen ? 'chevron-down' : 'chevron-right'" :size="13" class="disclosure-chev" />
            <span>详细说明</span>
          </span>
          <span class="disclosure-meta">
            <template v-if="briefSummary.truncated || briefImpact.truncated">含完整原文</template>
            <template v-else>来源 · 影响 · 恢复</template>
          </span>
        </summary>

        <div class="disclosure-body">
          <dl v-if="summary || origin || cleanupImpact || recovery" class="prose-kv">
            <div v-if="summary" class="kv-row">
              <dt>完整说明</dt>
              <dd class="prose-full-summary">{{ summary }}</dd>
            </div>
            <div v-if="origin" class="kv-row">
              <dt>来源线索</dt>
              <dd>{{ origin }}</dd>
            </div>
            <div v-if="cleanupImpact" class="kv-row">
              <dt>清理影响</dt>
              <dd>{{ cleanupImpact }}</dd>
            </div>
            <div v-if="recovery" class="kv-row">
              <dt>恢复前提</dt>
              <dd>{{ recovery }}</dd>
            </div>
          </dl>

          <div v-if="blockers.length > 0" class="callout callout-rose">
            <AppIcon name="shield" :size="13" class="callout-ico" />
            <div class="callout-body">
              <div class="callout-title">保护限制详细理由</div>
              <ul class="callout-list">
                <li v-for="(b, bIdx) in blockers" :key="bIdx">{{ b }}</li>
              </ul>
            </div>
          </div>

          <div v-if="isStale" class="callout callout-amber">
            <AppIcon name="alert" :size="13" class="callout-ico" />
            <div class="callout-body">
              <div class="callout-title">历史解释已过期（待复核）</div>
              <div>
                对象在上次分析后扫描代际或内容特征已发生变动，当前结论已自动降级。
                <template v-if="historicalRecommendationMeta">
                  原历史建议为「{{ historicalRecommendationMeta.label }}」（已失效）。
                </template>
              </div>
            </div>
          </div>

          <div v-if="warnings.length > 0" class="callout callout-amber">
            <AppIcon name="alert" :size="13" class="callout-ico" />
            <ul class="callout-list">
              <li v-for="(w, wIdx) in warnings" :key="wIdx">{{ w }}</li>
            </ul>
          </div>

          <div v-if="evidenceRefs.length > 0" class="refs-row">
            <span class="refs-lbl">引用依据</span>
            <span v-for="refId in evidenceRefs" :key="refId" class="sd-badge tone-blue mono">
              {{ refId }}
            </span>
          </div>

          <div v-if="unknowns.length > 0" class="unknowns-box">
            <div class="unknowns-title">尚待核对与未知项（请勿默认视作安全可删）</div>
            <ul class="unknowns-list">
              <li v-for="(u, uIdx) in unknowns" :key="uIdx">{{ u }}</li>
            </ul>
          </div>
        </div>
      </details>

      <!-- Collapsible 2: Observed Facts & Sample Previews -->
      <details
        v-if="hasFactsOrSamples"
        class="detail-disclosure"
        :open="factsOpen"
        @toggle="handleDetailToggle('facts', $event)"
      >
        <summary class="disclosure-summary" :aria-expanded="factsOpen ? 'true' : 'false'">
          <span class="disclosure-left">
            <AppIcon :name="factsOpen ? 'chevron-down' : 'chevron-right'" :size="13" class="disclosure-chev" />
            <span>观察事实与样本</span>
          </span>
          <span class="disclosure-meta tabular-nums">
            <template v-if="facts.length > 0">{{ facts.length }} 条事实</template>
            <template v-if="facts.length > 0 && sampleCount > 0"> · </template>
            <template v-if="sampleCount > 0">{{ sampleCount }} 项样本</template>
          </span>
        </summary>

        <div class="disclosure-body">
          <div v-if="facts.length > 0" class="facts-section">
            <div class="section-header">
              <span class="section-title">观察事实</span>
              <span v-if="bytesRead != null" class="section-meta mono tabular-nums">
                已读样本 {{ formatBytes(bytesRead) }}
              </span>
            </div>

            <div class="facts-list">
              <div
                v-for="fact in facts"
                :key="fact.id"
                class="fact-card"
                :class="{ cited: evidenceRefSet.has(fact.id) }"
              >
                <span class="fact-id mono">{{ fact.id }}</span>
                <span class="fact-text">{{ fact.text }}</span>
              </div>
            </div>

            <div v-if="coverageLabel" class="facts-footer">
              <span>{{ coverageLabel }}</span>
              <span v-if="bytesRead != null" class="mono tabular-nums">· 本次受限读取 {{ formatBytes(bytesRead) }}</span>
            </div>
          </div>

          <div v-if="sampleCount > 0" class="samples-section">
            <div class="section-header">
              <span class="section-title">样本预览</span>
              <span class="section-meta">受限只读提取</span>
            </div>

            <div v-if="project" class="sample-block">
              <div class="sample-head">项目工程清单</div>
              <div class="manifest-grid">
                <div v-if="project.name"><span class="m-lbl">名称：</span><span class="mono">{{ project.name }}</span></div>
                <div v-if="project.description"><span class="m-lbl">描述：</span><span>{{ project.description }}</span></div>
                <div v-if="project.scripts">
                  <span class="m-lbl">脚本：</span>
                  <span class="mono m-scripts">{{ Object.keys(project.scripts).join(', ') }}</span>
                </div>
              </div>
            </div>

            <div v-if="children.length > 0" class="sample-block">
              <div class="sample-head">直接子项（前 {{ children.length }} 项）</div>
              <div class="sample-tree mono">
                <div v-for="(c, cIdx) in children" :key="cIdx" class="sample-row">
                  <span class="sample-name" :title="c.name">
                    <AppIcon :name="c.kind === 'dir' ? 'folder' : 'file'" :size="12" class="sample-ico" />
                    <span>{{ c.name }}</span>
                  </span>
                  <span class="sample-size tabular-nums">{{ formatBytes(c.size_bytes) }}</span>
                </div>
              </div>
            </div>

            <div v-if="archiveEntries.length > 0" class="sample-block">
              <div class="sample-head">压缩包目录条目（前 {{ archiveEntries.length }} 项）</div>
              <div class="sample-tree mono">
                <div v-for="(ae, aIdx) in archiveEntries" :key="aIdx" class="sample-row">
                  <span class="sample-name" :title="ae.name">{{ ae.name }}</span>
                  <span class="sample-size tabular-nums">{{ formatBytes(ae.size_bytes) }}</span>
                </div>
              </div>
            </div>

            <div v-for="(prev, pIdx) in previews" :key="pIdx" class="sample-block">
              <div class="sample-head">
                <span class="mono">{{ prev.name }}</span>
                <span class="sample-scope">
                  {{ prev.scope || '样本' }}
                  <template v-if="prev.bytes_read != null"> · {{ formatBytes(prev.bytes_read) }}</template>
                  <template v-if="prev.truncated"> · 已截断</template>
                </span>
              </div>
              <pre class="code-sample mono">{{ prev.text }}</pre>
            </div>
          </div>
        </div>
      </details>

      <!-- Collapsible 3: AI Content Understanding & Follow-up -->
      <details
        class="ai-box detail-disclosure"
        :open="aiOpen"
        @toggle="handleDetailToggle('ai', $event)"
      >
        <summary class="disclosure-summary ai-head" :aria-expanded="aiOpen ? 'true' : 'false'">
          <span class="ai-title">
            <AppIcon :name="aiOpen ? 'chevron-down' : 'chevron-right'" :size="13" class="disclosure-chev" />
            <AppIcon name="sparkles" :size="13" />
            <span>AI 解释与追问</span>
          </span>
          <span class="sd-badge" :class="`tone-${aiEntryBadge.tone}`">
            {{ aiEntryBadge.label }}
          </span>
        </summary>

        <div class="disclosure-body ai-body">
          <div class="ai-auth-row">
            <span class="sd-badge" :class="cloudAuthorized ? 'tone-blue' : 'tone-muted'">
              {{ cloudAuthorized ? '云端已授权' : '云端授权未开启' }}
            </span>
          </div>

          <div v-if="cloudInfo" class="cloud-meta-line">
            <span>状态：{{ cloudStatusMeta?.label || cloudInfo.status }}</span>
            <span v-if="cloudInfo.model">· 模型：<code class="mono">{{ cloudInfo.model }}</code></span>
            <span>· Token：{{ cloudInfo.total_tokens != null ? formatNumber(cloudInfo.total_tokens) : '未返回' }}</span>
            <span v-if="cloudInfo.http_status != null">· HTTP：{{ cloudInfo.http_status }}</span>
            <span v-if="cloudInfo.latency_ms != null">· 耗时：{{ formatNumber(cloudInfo.latency_ms) }} ms</span>
            <div v-if="cloudInfo.error" class="cloud-err">{{ cloudInfo.error }}</div>
          </div>

          <template v-if="!cloudAuthorized">
            <input
              type="text"
              disabled
              placeholder="开启顶部或下方「云端理解」后可追问该对象用途..."
              class="qa-input disabled"
            />
            <div class="ai-footer">
              <span class="ai-privacy">仅本地规则与抽样 · 绝不外传文件</span>
              <div class="ai-footer-btns">
                <button type="button" class="sd-btn sd-btn-sm" :disabled="isAnalyzing" @click="handleLocalRefresh">
                  刷新本地分析
                </button>
                <button type="button" class="sd-btn sd-btn-sm" @click="$emit('enable-cloud')">
                  开启云端理解
                </button>
              </div>
            </div>
          </template>

          <template v-else>
            <div class="qa-row">
              <input
                v-model="customQuestion"
                type="text"
                placeholder="针对该对象追问，如：删除后能否重新生成？"
                class="qa-input"
                :disabled="isAnalyzing"
                @keyup.enter="handleAskQuestion"
              />
              <button
                type="button"
                class="sd-btn sd-btn-primary sd-btn-sm"
                :disabled="!customQuestion.trim() || isAnalyzing"
                @click="handleAskQuestion"
              >
                提问
              </button>
            </div>
            <div class="ai-footer">
              <span class="ai-privacy">仅发送截断样本与结构，不含执行权</span>
              <button
                type="button"
                class="sd-btn sd-btn-sm"
                :disabled="isAnalyzing"
                @click="handleStartCloudAnalysis"
              >
                {{ isAnalyzing ? '正在分析...' : (cloudInfo?.status === 'COMPLETED' ? '重新云端解释' : '生成云端解释') }}
              </button>
            </div>
          </template>
        </div>
      </details>
    </div>
  </aside>
</template>

<style scoped>
.details-panel {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--bg-surface);
}

.details-header {
  padding: 12px 14px;
  border-bottom: 1px solid var(--border-default);
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  flex-shrink: 0;
}

.header-main {
  min-width: 0;
  flex: 1;
}

.alloc-sparse-hint {
  color: var(--tone-amber-text);
  font-weight: 600;
}

.title-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.title-line h2 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 210px;
}

.path-line {
  margin: 3px 0 0;
  font-size: 11px;
  color: var(--text-muted);
  word-break: break-all;
}

.meta-line {
  margin-top: 4px;
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
  font-size: 11px;
  color: var(--text-faint);
}

.close-btn {
  border: 1px solid transparent;
  background: transparent;
  color: var(--text-faint);
  width: 24px;
  height: 24px;
  border-radius: var(--radius-md);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.close-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.loading-box {
  padding: 36px 16px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  color: var(--text-muted);
  font-size: 12px;
}

.spinner {
  width: 20px;
  height: 20px;
  border: 2px solid var(--border-default);
  border-top-color: var(--accent-blue);
  border-radius: 50%;
  animation: sd-spin 0.8s linear infinite;
}

@keyframes sd-spin {
  to { transform: rotate(360deg); }
}

.details-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 14px 86px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.actions-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.flex-grow-btn {
  flex: 1;
}

.btn-in-draft {
  background: var(--tone-emerald-bg);
  border-color: var(--tone-emerald-border);
  color: var(--tone-emerald-text);
}

.btn-keep-active {
  background: var(--accent-blue-soft);
  border-color: var(--accent-blue);
  color: var(--tone-blue-text);
}

/* Callouts */
.callout {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  padding: 7px 10px;
  border-radius: var(--radius-md);
  border: 1px solid transparent;
  font-size: 11px;
  line-height: 1.45;
}

.callout-ico {
  margin-top: 1px;
  flex-shrink: 0;
}

.callout-body {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.callout-title {
  font-weight: 600;
}

.callout-sub {
  font-size: 11px;
  opacity: 0.9;
}

.callout-list {
  margin: 0;
  padding-left: 15px;
}

.callout-emerald {
  background: var(--tone-emerald-bg);
  border-color: var(--tone-emerald-border);
  color: var(--tone-emerald-text);
}

.callout-amber {
  background: var(--tone-amber-bg);
  border-color: var(--tone-amber-border);
  color: var(--tone-amber-text);
}

.callout-rose {
  background: var(--tone-rose-bg);
  border-color: var(--tone-rose-border);
  color: var(--tone-rose-text);
}

/* Summary Card (First Screen) */
.detail-section {
  border-top: 1px solid var(--border-default);
  padding-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.summary-card {
  border: 1px solid var(--border-default);
  border-radius: var(--radius-lg);
  background: var(--bg-surface);
  padding: 10px 11px;
  gap: 7px;
}

.section-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.section-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-muted);
  letter-spacing: 0.03em;
}

.section-meta {
  font-size: 11px;
  color: var(--text-faint);
}

.summary-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.summary-k {
  font-size: 10px;
  font-weight: 600;
  color: var(--text-faint);
}

.prose-summary {
  margin: 0;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-primary);
  line-height: 1.5;
  word-break: break-word;
}

.brief-impact-text {
  margin: 0;
  font-size: 11px;
  color: var(--text-secondary);
  line-height: 1.45;
  word-break: break-word;
}

.summary-empty {
  margin: 0;
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.45;
}

.summary-more-hint {
  font-size: 10px;
  color: var(--text-faint);
  line-height: 1.35;
}

/* Progressive Disclosure Cards */
.detail-disclosure {
  border: 1px solid var(--border-default);
  border-radius: var(--radius-lg);
  background: var(--bg-surface);
}

.disclosure-summary {
  list-style: none;
  cursor: pointer;
  padding: 8px 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-primary);
  user-select: none;
  border-radius: var(--radius-lg);
}

.disclosure-summary::-webkit-details-marker {
  display: none;
}

.disclosure-summary:hover {
  background: var(--bg-hover);
}

.disclosure-summary:focus-visible {
  outline: 2px solid var(--accent-blue);
  outline-offset: -2px;
}

.disclosure-left {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
}

.disclosure-chev {
  color: var(--text-faint);
}

.disclosure-meta {
  font-size: 11px;
  font-weight: 400;
  color: var(--text-faint);
  flex-shrink: 0;
}

.disclosure-body {
  border-top: 1px solid var(--border-light);
  padding: 9px 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.prose-kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.kv-row {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.kv-row dt {
  font-size: 11px;
  font-weight: 500;
  color: var(--text-muted);
}

.kv-row dd {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.45;
  word-break: break-word;
}

.prose-full-summary {
  color: var(--text-primary);
}

.refs-row {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}

.refs-lbl {
  font-size: 11px;
  color: var(--text-muted);
}

.unknowns-box {
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
  padding: 7px 9px;
}

.unknowns-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 3px;
}

.unknowns-list {
  margin: 0;
  padding-left: 16px;
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.45;
}

/* Facts & Samples inside Disclosure */
.facts-section,
.samples-section {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.facts-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.fact-card {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  padding: 7px 8px;
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  font-size: 12px;
}

.fact-card.cited {
  border-color: var(--accent-blue-border);
  background: var(--accent-blue-soft);
}

.fact-id {
  font-size: 10px;
  font-weight: 600;
  color: var(--text-secondary);
  background: var(--bg-surface);
  border: 1px solid var(--border-default);
  padding: 1px 5px;
  border-radius: var(--radius-sm);
  flex-shrink: 0;
}

.fact-text {
  color: var(--text-secondary);
  line-height: 1.45;
  word-break: break-word;
}

.facts-footer {
  font-size: 11px;
  color: var(--text-faint);
}

/* Samples */
.sample-block {
  background: var(--bg-subtle);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
  padding: 8px 9px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.sample-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 11px;
  font-weight: 500;
  color: var(--text-secondary);
}

.sample-scope {
  font-size: 10px;
  color: var(--text-faint);
}

.sample-tree {
  display: flex;
  flex-direction: column;
  gap: 3px;
  max-height: 150px;
  overflow-y: auto;
  font-size: 11px;
}

.sample-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.sample-name {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-secondary);
}

.sample-ico {
  color: var(--text-faint);
}

.sample-size {
  color: var(--text-faint);
  flex-shrink: 0;
}

.manifest-grid {
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
  color: var(--text-secondary);
}

.m-lbl {
  color: var(--text-muted);
}

.m-scripts {
  color: var(--accent-blue);
}

.code-sample {
  margin: 0;
  padding: 6px 8px;
  background: var(--bg-surface);
  border: 1px solid var(--border-default);
  border-radius: var(--radius-sm);
  font-size: 11px;
  color: var(--text-primary);
  max-height: 130px;
  overflow-y: auto;
  white-space: pre-wrap;
  word-break: break-all;
}

/* AI Box */
.ai-box {
  border-radius: var(--radius-lg);
  border: 1px solid var(--border-default);
  background: var(--bg-surface);
}

.ai-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.ai-title {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.ai-body {
  background: var(--bg-subtle);
  border-bottom-left-radius: var(--radius-lg);
  border-bottom-right-radius: var(--radius-lg);
}

.ai-auth-row {
  display: flex;
  align-items: center;
}

.cloud-meta-line {
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.4;
}

.cloud-err {
  margin-top: 2px;
  color: var(--tone-rose-text);
}

.qa-row {
  display: flex;
  gap: 6px;
}

.qa-input {
  flex: 1;
  min-width: 0;
  height: 28px;
  padding: 0 9px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-default);
  background: var(--bg-surface);
  color: var(--text-primary);
  font-size: 11px;
  outline: none;
}

.qa-input:focus {
  border-color: var(--accent-blue);
}

.qa-input.disabled {
  color: var(--text-faint);
  cursor: not-allowed;
}

.ai-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.ai-privacy {
  font-size: 10px;
  color: var(--text-faint);
}

.ai-footer-btns {
  display: flex;
  gap: 6px;
}
</style>
