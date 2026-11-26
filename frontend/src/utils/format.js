/**
 * Shared formatting and path utilities for SpaceDeletor.
 */

export function formatBytes(bytes) {
  if (bytes == null || Number.isNaN(Number(bytes))) return '0 B';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let n = Number(bytes);
  const sign = n < 0 ? '-' : '';
  n = Math.abs(n);
  let idx = 0;
  while (n >= 1024 && idx < units.length - 1) {
    n /= 1024;
    idx++;
  }
  if (idx === 0) {
    return `${sign}${Math.round(n)} B`;
  }
  return `${sign}${n.toFixed(2)} ${units[idx]}`;
}

export function formatNumber(value) {
  if (value == null || Number.isNaN(Number(value))) return '0';
  return Number(value).toLocaleString();
}

export function formatDateTime(isoOrSec) {
  if (!isoOrSec) return '未知时间';
  try {
    const d = typeof isoOrSec === 'number' ? new Date(isoOrSec * 1000) : new Date(isoOrSec);
    if (Number.isNaN(d.getTime())) return String(isoOrSec);
    return d.toLocaleString('zh-CN', { hour12: false });
  } catch {
    return String(isoOrSec);
  }
}

export function formatVolumeChange(before, after) {
  if (before == null || after == null || Number.isNaN(Number(before)) || Number.isNaN(Number(after))) {
    return '卷可用空间变化：未测量或未知';
  }
  const diff = Number(after) - Number(before);
  const sign = diff > 0 ? '+' : '';
  return `卷可用空间变化：${sign}${formatBytes(diff)}（${formatBytes(before)} → ${formatBytes(after)}）`;
}

export function formatExpiryStatus(expiresAt, nowMs = Date.now()) {
  if (!expiresAt) return { text: '未返回有效期', expired: false };
  const ts = Date.parse(expiresAt);
  if (Number.isNaN(ts)) return { text: String(expiresAt), expired: false };
  const diffMin = Math.ceil((ts - nowMs) / 60000);
  if (diffMin <= 0) {
    return { text: `${formatDateTime(expiresAt)}（已过期）`, expired: true };
  }
  return { text: `${formatDateTime(expiresAt)}（约剩 ${diffMin} 分钟）`, expired: false };
}

export function normalizeRelativePath(relPath) {
  return String(relPath || '')
    .replace(/\\/g, '/')
    .replace(/^\/+|\/+$/g, '');
}

export function isDescendantPath(parentRel, childRel) {
  const p = normalizeRelativePath(parentRel);
  const c = normalizeRelativePath(childRel);
  if (!c) return false;
  if (!p) return c !== '';
  return c.startsWith(`${p}/`) && c !== p;
}

export function basenameFromPath(relPath, fallback = '根目录') {
  const norm = normalizeRelativePath(relPath);
  if (!norm) return fallback;
  const parts = norm.split('/');
  return parts[parts.length - 1] || fallback;
}
