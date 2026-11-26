/**
 * Lightweight accessible focus management helpers for modal dialogs and drawers.
 * Safe in SSR/Node environments where `document` is undefined.
 */

const FOCUSABLE_SELECTOR = [
  'button:not(:disabled)',
  'a[href]',
  'input:not(:disabled)',
  'select:not(:disabled)',
  'textarea:not(:disabled)',
  '[tabindex]:not([tabindex="-1"])',
].join(', ');

export function captureActiveElement() {
  if (typeof document === 'undefined') return null;
  return document.activeElement || null;
}

export function restoreFocus(element) {
  if (element && typeof element.focus === 'function') {
    element.focus();
  }
}

export function getFocusableElements(container) {
  if (!container || typeof container.querySelectorAll !== 'function') return [];
  return Array.from(container.querySelectorAll(FOCUSABLE_SELECTOR)).filter(
    el => el.offsetParent !== null || el.getClientRects?.().length > 0
  );
}

export function focusDialogContainer(container) {
  if (!container) return;
  const focusables = getFocusableElements(container);
  if (focusables.length > 0 && typeof focusables[0].focus === 'function') {
    focusables[0].focus();
    return;
  }
  if (typeof container.focus === 'function') {
    container.focus();
  }
}

export function trapDialogTabKey(event, container) {
  if (!event || event.key !== 'Tab' || !container) return;
  const focusables = getFocusableElements(container);
  if (focusables.length === 0) {
    event.preventDefault();
    container.focus?.();
    return;
  }
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  const active = typeof document !== 'undefined' ? document.activeElement : null;

  if (event.shiftKey) {
    if (active === first || active === container || !container.contains?.(active)) {
      event.preventDefault();
      last.focus?.();
    }
  } else if (active === last || !container.contains?.(active)) {
    event.preventDefault();
    first.focus?.();
  }
}
