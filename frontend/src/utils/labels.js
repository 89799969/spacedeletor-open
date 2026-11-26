/**
 * Domain label mappings for SpaceDeletor UI.
 * Avoids hardcoding English backend constants directly in the interface.
 */

export const RECOMMENDATION_META = {
  CONSIDER_CLEANUP: { label: '可考虑清理', tone: 'amber' },
  ARCHIVE_FIRST: { label: '建议先归档', tone: 'blue' },
  KEEP: { label: '建议保留', tone: 'emerald' },
  NEEDS_REVIEW: { label: '需人工复核', tone: 'neutral' },
};

export function getRecommendationMeta(code) {
  if (!code) return { label: '待核对', tone: 'neutral' };
  return RECOMMENDATION_META[code] || { label: String(code), tone: 'neutral' };
}

export const CATEGORY_META = {
  dependency: { label: '依赖目录', tone: 'amber', order: 1 },
  cache: { label: '构建缓存', tone: 'blue', order: 2 },
  build_cache: { label: '构建缓存', tone: 'blue', order: 2 },
  venv: { label: '虚拟环境', tone: 'emerald', order: 3 },
  project: { label: '开发工程', tone: 'slate', order: 4 },
  log: { label: '日志文件', tone: 'neutral', order: 5 },
  archive: { label: '压缩归档', tone: 'neutral', order: 6 },
  text: { label: '文本文件', tone: 'neutral', order: 7 },
  binary: { label: '二进制文件', tone: 'neutral', order: 8 },
  unknown: { label: '未分类', tone: 'muted', order: 99 },
};

export function getCategoryMeta(category) {
  if (!category) return CATEGORY_META.unknown;
  return CATEGORY_META[category] || { label: String(category), tone: 'neutral', order: 50 };
}

export const NODE_KIND_META = {
  dir: { label: '目录', tone: 'slate' },
  file: { label: '文件', tone: 'neutral' },
  symlink: { label: '符号链接', tone: 'amber' },
  junction: { label: '目录联接', tone: 'amber' },
  other: { label: '其他', tone: 'muted' },
};

export function getNodeKindMeta(kind) {
  return NODE_KIND_META[kind] || { label: kind || '未知', tone: 'muted' };
}

export const DRAFT_STATUS_META = {
  VALID: { label: '待核验', tone: 'neutral' },
  STALE_REPLACED: { label: '目标已替换', tone: 'rose' },
  STALE_GENERATION: { label: '扫描已更新', tone: 'amber' },
  MISSING: { label: '目标已消失', tone: 'rose' },
};

export function getDraftStatusMeta(status) {
  return DRAFT_STATUS_META[status] || { label: status || '未知状态', tone: 'neutral' };
}

export const RECEIPT_STATUS_META = {
  MOVED_TO_TRASH: { label: '已移入回收站', tone: 'emerald' },
  PENDING: { label: '等待执行', tone: 'amber' },
  MOVING: { label: '移动中', tone: 'blue' },
  FAILED: { label: '执行失败', tone: 'rose' },
  STALE: { label: '内容已变化', tone: 'rose' },
  UNKNOWN: { label: '结果不确定 (UNKNOWN)', tone: 'amber' },
  CANCELLED: { label: '已取消', tone: 'muted' },
};

export function getReceiptStatusMeta(status) {
  return RECEIPT_STATUS_META[status] || { label: status || '未知', tone: 'neutral' };
}

export const CLOUD_STATUS_META = {
  COMPLETED: { label: '已完成', tone: 'emerald' },
  DISABLED: { label: '未开启', tone: 'muted' },
  UNAVAILABLE: { label: '未配置模型', tone: 'amber' },
  FAILED: { label: '请求失败', tone: 'rose' },
};

export function getCloudStatusMeta(status) {
  return CLOUD_STATUS_META[status] || { label: status || '未知', tone: 'neutral' };
}
