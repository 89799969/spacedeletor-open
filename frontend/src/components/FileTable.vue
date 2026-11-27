<script setup>
import { ref, computed, watch, onUnmounted } from 'vue';
import AppIcon from './AppIcon.vue';
import { basenameFromPath, formatBytes, formatNumber } from '../utils/format.js';
import { getCategoryMeta, getNodeKindMeta } from '../utils/labels.js';

const props = defineProps({
  activeTab: { type: String, default: 'units' }, // 'units' | 'large_files' | 'dirs'
  units: { type: Array, default: () => [] },
  entries: { type: Array, default: () => [] },
  selectedNode: { type: Object, default: null },
  draftNodeIds: { type: Object, default: () => new Set() },
  nextCursor: { type: String, default: null },
  hasMoreUnits: { type: Boolean, default: false },
  totalUnitsCount: { type: Number, default: 0 },
  filteredUnitsTotal: { type: Number, default: null },
  topLevelUnitsCount: { type: Number, default: null },
  unitCategoryCounts: { type: Object, default: null },
  serverUnitSearch: { type: Boolean, default: false },
  serverEntrySearch: { type: Boolean, default: false },
  entrySortBy: { type: String, default: 'size_desc' }, // 'size_desc' | 'mtime_asc'
  scopeLogicalBytes: { type: Number, default: 0 },
  currentDirLogicalBytes: { type: Number, default: null },
  isLoadingList: { type: Boolean, default: false },
  filterText: { type: String, default: '' },
  unitCategoryFilter: { type: String, default: 'all' },
  dirKindFilter: { type: String, default: 'all' }, // 'all' | 'dir'
  breadcrumbs: { type: Array, default: () => [] },
  hasDraft: { type: Boolean, default: false },
});

const emit = defineEmits([
  'update:activeTab',
  'update:unitCategoryFilter',
  'update:filterText',
  'update:dirKindFilter',
  'update:entrySortBy',
  'select-node',
  'toggle-draft',
  'toggle-derived-group',
  'select-all-visible',
  'load-more',
  'load-more-units',
  'drill-down',
  'navigate-breadcrumb',
]);

const expandedProjects = ref(new Set());

// Use full-session server category counts when available; fall back to currently loaded units
const unitCategories = computed(() => {
  const counts = new Map();
  if (props.unitCategoryCounts && typeof props.unitCategoryCounts === 'object' && Object.keys(props.unitCategoryCounts).length > 0) {
    for (const [cat, cnt] of Object.entries(props.unitCategoryCounts)) {
      if (cnt > 0) counts.set(cat, cnt);
    }
  } else {
    for (const u of props.units) {
      const cat = u.category || 'unknown';
      counts.set(cat, (counts.get(cat) || 0) + 1);
    }
  }
  return Array.from(counts.entries())
    .map(([key, count]) => {
      const meta = getCategoryMeta(key);
      return { key, count, label: meta.label, order: meta.order };
    })
    .sort((a, b) => a.order - b.order || a.key.localeCompare(b.key));
});

const allUnitsPillCount = computed(() => {
  if (props.topLevelUnitsCount != null) return props.topLevelUnitsCount;
  return props.units.length;
});

const isServerUnitSearch = computed(() => Boolean(props.serverUnitSearch));
const isServerEntrySearch = computed(() => Boolean(props.serverEntrySearch));
const activeEntrySort = computed(() => props.entrySortBy || 'size_desc');
const effectiveFilteredUnitsTotal = computed(() => (
  props.filteredUnitsTotal != null ? props.filteredUnitsTotal : null
));

const isInSubdir = computed(() => props.activeTab === 'dirs' && props.breadcrumbs.length > 1);

const localFilterText = ref(props.filterText || '');
let searchDebounceTimer = null;

watch(
  () => props.filterText,
  (val) => {
    const next = String(val ?? '');
    if (next !== localFilterText.value) {
      localFilterText.value = next;
    }
  }
);

function handleSearchInput(event) {
  const val = String(event?.target?.value ?? '');
  localFilterText.value = val;
  if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
  searchDebounceTimer = setTimeout(() => {
    searchDebounceTimer = null;
    emit('update:filterText', val);
  }, 250);
}

function handleSearchClear() {
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = null;
  }
  localFilterText.value = '';
  emit('update:filterText', '');
}

function handleSearchEnter() {
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = null;
  }
  emit('update:filterText', localFilterText.value);
}

onUnmounted(() => {
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = null;
  }
});

const searchPlaceholder = computed(() => {
  if (props.activeTab === 'units' && isServerUnitSearch.value) return '搜索全部用途单元...';
  if (props.activeTab !== 'units' && isServerEntrySearch.value) {
    return isInSubdir.value ? '搜索当前目录及子目录...' : '搜索整个扫描范围...';
  }
  return '筛选当前已加载项...';
});

const searchBoxTitle = computed(() => {
  if (props.activeTab === 'units' && isServerUnitSearch.value) return '在全部已识别用途单元中按路径或规则检索';
  if (props.activeTab !== 'units' && isServerEntrySearch.value) {
    return isInSubdir.value
      ? '在当前目录及其子目录中服务端检索路径或文件名'
      : '在整个扫描范围内服务端检索路径或文件名（支持扩展名如 .iso / .zip）';
  }
  return '仅在前端筛选当前已加载条目，非全盘服务端搜索';
});

const emptySearchScopeLabel = computed(() => {
  if (props.activeTab === 'units' && isServerUnitSearch.value) return '全部用途单元中';
  if (props.activeTab !== 'units' && isServerEntrySearch.value) {
    return isInSubdir.value ? '当前目录及子目录中' : '整个扫描范围中';
  }
  return '当前已加载项中';
});

const filteredUnits = computed(() => {
  if (props.serverUnitSearch) {
    return props.units;
  }
  let list = props.units;
  if (props.unitCategoryFilter !== 'all') {
    list = list.filter(u => (u.category || 'unknown') === props.unitCategoryFilter);
  }
  const q = props.filterText.trim().toLowerCase();
  if (q) {
    list = list.filter(u =>
      (u.relative_path || '').toLowerCase().includes(q)
      || (u.rule_id || '').toLowerCase().includes(q)
      || getCategoryMeta(u.category).label.toLowerCase().includes(q)
    );
  }
  return list;
});

const filteredEntries = computed(() => {
  let list = props.entries;
  if (props.activeTab === 'large_files') {
    list = list.filter(e => e.kind === 'file');
  } else if (props.activeTab === 'dirs' && props.dirKindFilter === 'dir') {
    list = list.filter(e => e.kind === 'dir');
  }
  if (isServerEntrySearch.value) {
    return list;
  }
  const q = props.filterText.trim().toLowerCase();
  if (q) {
    list = list.filter(e =>
      (e.relative_path || '').toLowerCase().includes(q)
      || (e.name || '').toLowerCase().includes(q)
    );
  }
  return list;
});

const currentRows = computed(() => {
  return props.activeTab === 'units' ? filteredUnits.value : filteredEntries.value;
});

// Same-basis denominator for subtle visual ratio bar (logical bytes only, never physical volume usage)
const ratioDenominator = computed(() => {
  const maxItem = currentRows.value.reduce((max, item) => {
    const sz = Number(item.logical_bytes != null ? item.logical_bytes : item.size_bytes) || 0;
    return sz > max ? sz : max;
  }, 0);
  if (props.activeTab === 'dirs' && props.currentDirLogicalBytes > 0) {
    return Math.max(props.currentDirLogicalBytes, maxItem);
  }
  if (props.scopeLogicalBytes > 0) {
    return Math.max(props.scopeLogicalBytes, maxItem);
  }
  return maxItem;
});

const allVisibleInDraft = computed(() => {
  if (currentRows.value.length === 0) return false;
  return currentRows.value.every(it => props.draftNodeIds?.has(it.node_id || it.id));
});

const remainingUnitsCount = computed(() => {
  const effectiveTotal = props.filteredUnitsTotal != null ? props.filteredUnitsTotal : props.totalUnitsCount;
  if (effectiveTotal > props.units.length) {
    return effectiveTotal - props.units.length;
  }
  return 0;
});

function itemId(item) {
  return item.node_id || item.id;
}

function itemBytes(item) {
  return Number(item.logical_bytes != null ? item.logical_bytes : item.size_bytes) || 0;
}

function showAllocSubline(item) {
  if (item.allocated_bytes == null) return false;
  return Math.abs(Number(item.allocated_bytes) - itemBytes(item)) >= 4096;
}

function isLowAllocItem(item) {
  if (item.allocated_bytes == null) return false;
  const logical = itemBytes(item);
  return logical >= 1048576 && Number(item.allocated_bytes) * 4 < logical;
}

function ratioPercent(item) {
  const denom = ratioDenominator.value;
  const bytes = itemBytes(item);
  if (!denom || bytes <= 0) return 0;
  return Math.min(100, Math.max(0.6, (bytes / denom) * 100));
}

function ratioTitle(item) {
  const denom = ratioDenominator.value;
  const bytes = itemBytes(item);
  const allocHint = item.allocated_bytes != null ? `；实际磁盘分配 ${formatBytes(item.allocated_bytes)}` : '';
  if (!denom || bytes <= 0) return `相对逻辑体积比例（仅作同口径视觉比较，非磁盘物理分配量${allocHint}）`;
  const pct = ((bytes / denom) * 100).toFixed(1);
  return `相对当前范围已观察逻辑体积约 ${pct}%（同口径逻辑比例${allocHint}）`;
}

function itemDisplayName(item) {
  return item.name || basenameFromPath(item.relative_path, '根目录');
}

function derivedRelLabel(projectItem, derivedItem) {
  const p = (projectItem.relative_path || '').replace(/\/+$/, '');
  const d = derivedItem.relative_path || '';
  if (p && d.toLowerCase().startsWith((p + '/').toLowerCase())) {
    return d.slice(p.length + 1);
  }
  return d || itemDisplayName(derivedItem);
}

function isProjectExpanded(item) {
  return expandedProjects.value.has(itemId(item));
}

function toggleProjectExpand(item, event) {
  event?.stopPropagation();
  const id = itemId(item);
  const next = new Set(expandedProjects.value);
  if (next.has(id)) {
    next.delete(id);
  } else {
    next.add(id);
  }
  expandedProjects.value = next;
}

function areAllDerivedInDraft(item) {
  const list = item.derived_units || [];
  if (list.length === 0) return false;
  return list.every(d => props.draftNodeIds && props.draftNodeIds.has(itemId(d)));
}

function handleToggleDerivedGroup(item, event) {
  event?.stopPropagation();
  const list = (item.derived_units || []).map(normalizeNode);
  if (list.length === 0) return;
  emit('toggle-derived-group', list);
}

function itemIconName(item) {
  if (item.kind === 'symlink' || item.kind === 'junction') return 'link';
  if (props.activeTab === 'units' || item.kind === 'dir') return 'folder';
  return 'file';
}

function itemBadge(item) {
  if (props.activeTab === 'units') {
    return getCategoryMeta(item.category);
  }
  return getNodeKindMeta(item.kind);
}

function isItemInDraft(item) {
  return Boolean(props.draftNodeIds && props.draftNodeIds.has(itemId(item)));
}

function isItemSelected(item) {
  return Boolean(props.selectedNode && props.selectedNode.id === itemId(item));
}

function normalizeNode(item) {
  return {
    id: itemId(item),
    relative_path: item.relative_path,
    name: itemDisplayName(item),
    kind: item.kind || 'dir',
    size_bytes: itemBytes(item),
    allocated_bytes: item.allocated_bytes ?? null,
    file_count: item.file_count ?? null,
    category: item.category || null,
    rule_id: item.rule_id || null,
  };
}

function handleSelectAllVisible() {
  emit('select-all-visible', currentRows.value.map(normalizeNode));
}

function handleRowClick(item) {
  emit('select-node', normalizeNode(item));
}

function handleRowDblClick(item) {
  if (props.activeTab === 'dirs' && item.kind === 'dir') {
    emit('drill-down', normalizeNode(item));
  }
}

function handleToggleDraft(item, event) {
  event?.stopPropagation();
  emit('toggle-draft', normalizeNode(item));
}
</script>

<template>
  <div class="table-pane">
    <!-- Tabs + Filter Toolbar -->
    <div class="table-toolbar">
      <div class="tabs-row" role="tablist" aria-label="浏览视图">
        <button
          type="button"
          role="tab"
          :aria-selected="activeTab === 'units'"
          class="tab-btn"
          :class="{ active: activeTab === 'units' }"
          @click="$emit('update:activeTab', 'units')"
        >
          <span>用途单元</span>
          <span class="tab-count mono tabular-nums">{{ totalUnitsCount || units.length }}</span>
        </button>

        <button
          type="button"
          role="tab"
          :aria-selected="activeTab === 'large_files'"
          class="tab-btn"
          :class="{ active: activeTab === 'large_files' }"
          @click="$emit('update:activeTab', 'large_files')"
        >
          <span>大文件排行</span>
        </button>

        <button
          type="button"
          role="tab"
          :aria-selected="activeTab === 'dirs'"
          class="tab-btn"
          :class="{ active: activeTab === 'dirs' }"
          @click="$emit('update:activeTab', 'dirs')"
        >
          <span>目录浏览</span>
        </button>
      </div>

      <div class="toolbar-actions">
        <div
          class="filter-input-box"
          :title="searchBoxTitle"
        >
          <AppIcon name="search" :size="13" class="search-ico" />
          <input
            :value="localFilterText"
            @input="handleSearchInput"
            @keydown.enter="handleSearchEnter"
            :placeholder="searchPlaceholder"
            class="filter-input"
            :aria-label="searchPlaceholder"
          />
          <button
            v-if="localFilterText"
            type="button"
            class="filter-clear-btn"
            @click="handleSearchClear"
            aria-label="清除筛选"
          >
            <AppIcon name="close" :size="11" />
          </button>
        </div>

        <button
          type="button"
          class="sd-btn sd-btn-sm"
          :disabled="currentRows.length === 0 || allVisibleInDraft"
          @click="handleSelectAllVisible"
          title="将当前筛选结果中的已加载项加入待处理清单"
        >
          全选已加载
        </button>
      </div>
    </div>

    <!-- Context Sub-bar -->
    <div class="context-subbar">
      <!-- Units Tab: Data-driven Categories -->
      <template v-if="activeTab === 'units'">
        <div class="pills-group">
          <button
            type="button"
            class="filter-pill"
            :class="{ active: unitCategoryFilter === 'all' }"
            @click="$emit('update:unitCategoryFilter', 'all')"
          >
            全部 ({{ allUnitsPillCount }})
          </button>
          <button
            v-for="cat in unitCategories"
            :key="cat.key"
            type="button"
            class="filter-pill"
            :class="{ active: unitCategoryFilter === cat.key }"
            @click="$emit('update:unitCategoryFilter', cat.key)"
          >
            {{ cat.label }} ({{ cat.count }})
          </button>
        </div>
        <span class="scope-hint">
          <template v-if="isServerUnitSearch && effectiveFilteredUnitsTotal != null">
            按聚合体积降序 · 匹配 {{ formatNumber(effectiveFilteredUnitsTotal) }} 项（已显示 {{ units.length }} 项）
          </template>
          <template v-else-if="filterText.trim()">仅筛选已加载的 {{ units.length }} 项（非全局搜索）</template>
          <template v-else-if="hasMoreUnits">已加载 {{ units.length }} 项</template>
        </span>
      </template>

      <!-- Large Files Tab: Explicit Scope Indicator & Sort Mode -->
      <template v-else-if="activeTab === 'large_files'">
        <div class="pills-group">
          <button
            type="button"
            class="filter-pill"
            :class="{ active: activeEntrySort === 'size_desc' }"
            @click="$emit('update:entrySortBy', 'size_desc')"
          >
            按体积降序
          </button>
          <button
            type="button"
            class="filter-pill"
            :class="{ active: activeEntrySort === 'mtime_asc' }"
            @click="$emit('update:entrySortBy', 'mtime_asc')"
            title="优先列出最久未修改的陈旧文件"
          >
            最久未修改 (冷数据)
          </button>
        </div>
        <span class="scope-hint">
          <template v-if="isServerEntrySearch">
            全范围服务端检索 · 已显示 {{ entries.length }} 项
          </template>
          <template v-else>
            全扫描范围文件按逻辑大小降序 · 仅筛选当前已加载 {{ entries.length }} 项
          </template>
        </span>
      </template>

      <!-- Dirs Tab: Breadcrumbs & Kind Sub-filter -->
      <template v-else>
        <nav class="breadcrumbs" aria-label="目录位置">
          <span v-for="(crumb, idx) in breadcrumbs" :key="`${crumb.id ?? 'root'}-${idx}`" class="crumb-item">
            <button
              type="button"
              class="crumb-btn"
              :class="{ current: idx === breadcrumbs.length - 1 }"
              @click="$emit('navigate-breadcrumb', crumb)"
            >
              {{ crumb.name || '根目录' }}
            </button>
            <AppIcon v-if="idx < breadcrumbs.length - 1" name="chevron-right" :size="11" class="crumb-sep" />
          </span>
        </nav>

        <div class="pills-group">
          <button
            type="button"
            class="filter-pill"
            :class="{ active: dirKindFilter === 'all' }"
            @click="$emit('update:dirKindFilter', 'all')"
          >
            全部子项
          </button>
          <button
            type="button"
            class="filter-pill"
            :class="{ active: dirKindFilter === 'dir' }"
            @click="$emit('update:dirKindFilter', 'dir')"
          >
            仅目录
          </button>
          <button
            type="button"
            class="filter-pill"
            :class="{ active: activeEntrySort === 'mtime_asc' }"
            @click="$emit('update:entrySortBy', activeEntrySort === 'mtime_asc' ? 'size_desc' : 'mtime_asc')"
            title="切换按最久未修改优先或按体积降序"
          >
            {{ activeEntrySort === 'mtime_asc' ? '冷数据优先 ✓' : '冷数据优先' }}
          </button>
        </div>
      </template>
    </div>

    <!-- Fixed Table Column Header -->
    <div class="list-header">
      <div class="col-check"></div>
      <div class="col-name">名称与路径</div>
      <div class="col-tag">{{ activeTab === 'units' ? '用途分类' : '类型' }}</div>
      <div
        class="col-size"
        title="显示文件逻辑大小或目录逻辑聚合体积；背景条仅作同口径视觉比例，不代表实际物理分配量"
      >
        占用体积 (逻辑)
      </div>
      <div v-if="activeTab === 'dirs'" class="col-nav"></div>
    </div>

    <!-- Scrollable Rows -->
    <div class="list-scroll" :class="{ 'has-float-bar': hasDraft }">
      <div v-if="isLoadingList && currentRows.length === 0" class="empty-state">
        正在加载列表数据...
      </div>

      <div v-else-if="currentRows.length === 0" class="empty-state">
        <template v-if="filterText.trim()">
          <span>{{ emptySearchScopeLabel }}未找到匹配 "{{ filterText.trim() }}" 的记录</span>
          <button
            v-if="isInSubdir && breadcrumbs.length > 0"
            type="button"
            class="sd-btn sd-btn-sm"
            style="margin-left: 8px;"
            @click="$emit('navigate-breadcrumb', breadcrumbs[0])"
          >
            改搜整个范围
          </button>
        </template>
        <template v-else-if="activeTab === 'units'">
          当前扫描暂无识别出的用途单元，可切换到「目录浏览」或「大文件排行」查看全部文件。
        </template>
        <template v-else>
          当前目录下暂无可展示的条目。
        </template>
      </div>

      <div v-else class="list-rows">
        <template v-for="item in currentRows" :key="itemId(item)">
          <div
            class="list-row"
            :class="{ selected: isItemSelected(item), 'in-draft': isItemInDraft(item) }"
            @click="handleRowClick(item)"
            @dblclick="handleRowDblClick(item)"
          >
            <!-- Subtle relative visual bar using same-basis logical bytes -->
            <div
              class="row-ratio-bar"
              aria-hidden="true"
              :style="{ width: `${ratioPercent(item)}%` }"
            ></div>

            <div class="col-check row-cell" @click.stop>
              <input
                type="checkbox"
                :checked="isItemInDraft(item)"
                @change="handleToggleDraft(item, $event)"
                :aria-label="`选择 ${itemDisplayName(item)} 加入待处理清单`"
              />
            </div>

            <div class="col-name row-cell">
              <AppIcon
                :name="itemIconName(item)"
                :size="15"
                class="row-type-icon"
                :class="item.kind || (activeTab === 'units' ? 'dir' : 'file')"
              />
              <div class="name-stack">
                <div class="row-name-line">
                  <button
                    type="button"
                    class="row-name-btn mono"
                    :title="`查看 ${itemDisplayName(item)} 详情`"
                    @click.stop="handleRowClick(item)"
                  >
                    {{ itemDisplayName(item) }}
                  </button>
                  <template v-if="activeTab === 'units' && item.derived_units && item.derived_units.length > 0">
                    <button
                      type="button"
                      class="derived-toggle-pill"
                      @click="toggleProjectExpand(item, $event)"
                      :title="isProjectExpanded(item) ? '收起项目内部派生目录' : '展开项目内部顶层大块派生目录（依赖/虚拟环境/构建产物）'"
                    >
                      <span>派生项 {{ item.derived_units.length }} · {{ formatBytes(item.derived_logical_bytes || 0) }}</span>
                      <AppIcon :name="isProjectExpanded(item) ? 'chevron-down' : 'chevron-right'" :size="11" />
                    </button>
                    <button
                      type="button"
                      class="derived-select-btn"
                      :class="{ active: areAllDerivedInDraft(item) }"
                      @click="handleToggleDerivedGroup(item, $event)"
                      title="保留项目源码，仅将内部派生目录加入或移出待处理清单"
                    >
                      {{ areAllDerivedInDraft(item) ? '已选派生项' : '仅选派生项' }}
                    </button>
                  </template>
                </div>
                <div class="row-sub mono" :title="item.relative_path || '/'">
                  {{ item.relative_path || '/' }}
                  <template v-if="item.file_count != null"> · {{ formatNumber(item.file_count) }} 文件</template>
                </div>
              </div>
            </div>

            <div class="col-tag row-cell">
              <span class="sd-badge" :class="`tone-${itemBadge(item).tone}`">
                {{ itemBadge(item).label }}
              </span>
            </div>

            <div class="col-size row-cell mono tabular-nums" :title="ratioTitle(item)">
              <div>{{ formatBytes(itemBytes(item)) }}</div>
              <div
                v-if="showAllocSubline(item)"
                class="alloc-subline"
                :class="{ 'alloc-low': isLowAllocItem(item) }"
              >
                实占 {{ formatBytes(item.allocated_bytes) }}
              </div>
            </div>

            <div v-if="activeTab === 'dirs'" class="col-nav row-cell" @click.stop>
              <button
                v-if="item.kind === 'dir'"
                type="button"
                class="btn-enter-dir"
                @click="$emit('drill-down', normalizeNode(item))"
                title="进入此目录"
              >
                <span>进入</span>
                <AppIcon name="chevron-right" :size="12" />
              </button>
            </div>
          </div>

          <!-- Expanded internal top-level derived directories under a converged project -->
          <template v-if="activeTab === 'units' && item.derived_units && item.derived_units.length > 0 && isProjectExpanded(item)">
            <div
              v-for="dItem in item.derived_units"
              :key="`derived-${itemId(item)}-${itemId(dItem)}`"
              class="list-row derived-subrow"
              :class="{ selected: isItemSelected(dItem), 'in-draft': isItemInDraft(dItem) || isItemInDraft(item) }"
              @click="handleRowClick(dItem)"
            >
              <div class="col-check row-cell" @click.stop>
                <input
                  type="checkbox"
                  :checked="isItemInDraft(dItem) || isItemInDraft(item)"
                  :disabled="isItemInDraft(item)"
                  @change="handleToggleDraft(dItem, $event)"
                  :aria-label="`选择派生目录 ${derivedRelLabel(item, dItem)} 加入待处理清单`"
                />
              </div>

              <div class="col-name row-cell derived-indent">
                <span class="derived-branch" aria-hidden="true">└</span>
                <AppIcon name="folder" :size="14" class="row-type-icon dir" />
                <div class="name-stack">
                  <div class="row-name mono" :title="dItem.relative_path">
                    {{ derivedRelLabel(item, dItem) }}
                  </div>
                  <div class="row-sub mono" :title="dItem.relative_path">
                    {{ dItem.relative_path }}
                    <template v-if="dItem.file_count != null"> · {{ formatNumber(dItem.file_count) }} 文件</template>
                  </div>
                </div>
              </div>

              <div class="col-tag row-cell">
                <span class="sd-badge" :class="`tone-${getCategoryMeta(dItem.category).tone}`">
                  {{ getCategoryMeta(dItem.category).label }}
                </span>
              </div>

              <div class="col-size row-cell mono tabular-nums">
                <div>{{ formatBytes(itemBytes(dItem)) }}</div>
                <div
                  v-if="showAllocSubline(dItem)"
                  class="alloc-subline"
                  :class="{ 'alloc-low': isLowAllocItem(dItem) }"
                >
                  实占 {{ formatBytes(dItem.allocated_bytes) }}
                </div>
              </div>
            </div>
          </template>
        </template>
      </div>

      <!-- Load More Footer -->
      <div
        v-if="(activeTab === 'units' && hasMoreUnits) || (activeTab !== 'units' && nextCursor)"
        class="load-more-footer"
      >
        <button
          v-if="activeTab === 'units'"
          type="button"
          class="sd-btn"
          :disabled="isLoadingList"
          @click="$emit('load-more-units')"
        >
          <AppIcon name="chevron-down" :size="13" />
          <span>加载更多单元</span>
          <span v-if="remainingUnitsCount > 0" class="muted-count mono tabular-nums">
            (剩余 {{ formatNumber(remainingUnitsCount) }} 项)
          </span>
        </button>
        <button
          v-else
          type="button"
          class="sd-btn"
          :disabled="isLoadingList"
          @click="$emit('load-more')"
        >
          <AppIcon name="chevron-down" :size="13" />
          <span>加载更多条目</span>
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.table-pane {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--bg-surface);
}

.table-toolbar {
  min-height: 42px;
  padding: 0 14px;
  border-bottom: 1px solid var(--border-default);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  flex-shrink: 0;
}

.tabs-row {
  display: flex;
  align-items: stretch;
  gap: 18px;
  height: 42px;
}

.tab-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: none;
  border-bottom: 2px solid transparent;
  background: transparent;
  padding: 0 2px;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-muted);
  transition: color 0.14s ease, border-color 0.14s ease;
}

.tab-btn:hover {
  color: var(--text-primary);
}

.tab-btn.active {
  color: var(--text-primary);
  font-weight: 600;
  border-bottom-color: var(--accent-primary);
}

.tab-count {
  font-size: 11px;
  padding: 0 5px;
  border-radius: var(--radius-sm);
  background: #f3f4f6;
  color: var(--text-secondary);
}

.toolbar-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 0;
}

.filter-input-box {
  position: relative;
  width: 205px;
  display: flex;
  align-items: center;
}

.search-ico {
  position: absolute;
  left: 8px;
  color: var(--text-faint);
  pointer-events: none;
}

.filter-input {
  width: 100%;
  height: 26px;
  padding: 0 24px 0 26px;
  border: 1px solid var(--border-default);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
  color: var(--text-primary);
  font-size: 12px;
  outline: none;
  transition: background-color 0.14s ease, border-color 0.14s ease;
}

.filter-input:focus {
  background: var(--bg-surface);
  border-color: var(--accent-blue);
}

.filter-clear-btn {
  position: absolute;
  right: 5px;
  border: none;
  background: transparent;
  color: var(--text-faint);
  padding: 2px;
  display: inline-flex;
}

.context-subbar {
  min-height: 32px;
  padding: 5px 14px;
  border-bottom: 1px solid var(--border-default);
  background: #fcfcfd;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  flex-shrink: 0;
}

.pills-group {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.filter-pill {
  height: 22px;
  padding: 0 8px;
  border-radius: 9999px;
  border: 1px solid var(--border-default);
  background: var(--bg-surface);
  color: var(--text-muted);
  font-size: 11px;
}

.filter-pill:hover {
  color: var(--text-primary);
  border-color: var(--border-strong);
}

.filter-pill.active {
  background: var(--accent-blue-soft);
  border-color: var(--accent-blue-border);
  color: var(--tone-blue-text);
  font-weight: 500;
}

.scope-hint {
  font-size: 11px;
  color: var(--text-faint);
}

.breadcrumbs {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}

.crumb-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.crumb-btn {
  border: none;
  background: transparent;
  padding: 2px 5px;
  border-radius: var(--radius-sm);
  font-size: 11px;
  color: var(--text-muted);
}

.crumb-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
}

.crumb-btn.current {
  font-weight: 600;
  color: var(--text-primary);
}

.crumb-sep {
  color: var(--text-faint);
}

/* Table Header & Rows */
.list-header {
  height: 30px;
  padding: 0 14px;
  background: var(--bg-subtle);
  border-bottom: 1px solid var(--border-default);
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  font-weight: 500;
  color: var(--text-muted);
  flex-shrink: 0;
}

.list-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}

.list-scroll.has-float-bar {
  padding-bottom: 76px;
}

.list-rows {
  display: flex;
  flex-direction: column;
}

.list-row {
  position: relative;
  min-height: 44px;
  padding: 5px 14px;
  border-bottom: 1px solid var(--border-light);
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  border-left: 2px solid transparent;
  transition: background-color 0.12s ease;
}

.list-row:hover {
  background: #f9fafb;
}

.list-row.selected {
  background: rgba(239, 246, 255, 0.72);
  border-left-color: var(--accent-blue);
}

.list-row.in-draft:not(.selected) {
  background: rgba(236, 253, 245, 0.36);
}

.row-ratio-bar {
  position: absolute;
  right: 0;
  top: 0;
  bottom: 0;
  background: rgba(37, 99, 235, 0.05);
  pointer-events: none;
  z-index: 0;
}

.row-cell {
  position: relative;
  z-index: 1;
}

.col-check {
  width: 24px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.col-check input {
  width: 14px;
  height: 14px;
  accent-color: var(--accent-primary);
  cursor: pointer;
}

.col-name {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 9px;
}

.row-type-icon {
  color: var(--text-faint);
  flex-shrink: 0;
}

.row-type-icon.dir {
  color: #d97706;
}

.row-type-icon.symlink,
.row-type-icon.junction {
  color: var(--accent-blue);
}

.name-stack {
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.row-name,
.row-name-btn {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.row-name-btn {
  border: none;
  background: transparent;
  padding: 0;
  margin: 0;
  text-align: left;
  cursor: pointer;
  border-radius: 3px;
}

.row-name-btn:hover {
  text-decoration: underline;
  color: var(--accent-blue);
}

.row-name-btn:focus-visible {
  outline: 2px solid var(--accent-blue);
  outline-offset: 2px;
}

.row-sub {
  font-size: 11px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.col-tag {
  width: 98px;
  flex-shrink: 0;
}

.col-size {
  width: 112px;
  flex-shrink: 0;
  text-align: right;
  font-size: 12px;
  font-weight: 500;
  color: var(--text-primary);
}

.alloc-subline {
  font-size: 10px;
  font-weight: 400;
  color: var(--text-muted);
  margin-top: 1px;
}

.alloc-subline.alloc-low {
  color: var(--tone-amber-text);
  font-weight: 600;
}

.row-name-line {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex-wrap: wrap;
}

.derived-toggle-pill {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 19px;
  padding: 0 6px;
  border-radius: 9999px;
  border: 1px solid var(--accent-blue-border);
  background: var(--accent-blue-soft);
  color: var(--tone-blue-text);
  font-size: 10.5px;
  font-weight: 500;
  cursor: pointer;
  flex-shrink: 0;
}

.derived-toggle-pill:hover {
  border-color: var(--accent-blue);
}

.derived-select-btn {
  height: 19px;
  padding: 0 6px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-default);
  background: var(--bg-surface);
  color: var(--text-secondary);
  font-size: 10.5px;
  cursor: pointer;
  flex-shrink: 0;
}

.derived-select-btn:hover {
  border-color: var(--accent-primary);
  color: var(--text-primary);
}

.derived-select-btn.active {
  background: rgba(16, 185, 129, 0.12);
  border-color: rgba(16, 185, 129, 0.35);
  color: #047857;
  font-weight: 500;
}

.derived-subrow {
  background: #fafbfc;
  min-height: 38px;
}

.derived-indent {
  padding-left: 16px;
}

.derived-branch {
  color: var(--text-faint);
  font-size: 12px;
  flex-shrink: 0;
}

.col-nav {
  width: 60px;
  flex-shrink: 0;
  display: flex;
  justify-content: flex-end;
}

.btn-enter-dir {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  height: 22px;
  padding: 0 7px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-default);
  background: var(--bg-surface);
  color: var(--text-secondary);
  font-size: 11px;
}

.btn-enter-dir:hover {
  border-color: var(--accent-blue);
  color: var(--accent-blue);
  background: var(--accent-blue-soft);
}

.empty-state {
  padding: 40px 20px;
  text-align: center;
  font-size: 12px;
  color: var(--text-faint);
}

.load-more-footer {
  padding: 12px 14px;
  display: flex;
  justify-content: center;
  background: #fafafa;
  border-top: 1px solid var(--border-light);
}

.muted-count {
  color: var(--text-faint);
  font-size: 11px;
}
</style>
