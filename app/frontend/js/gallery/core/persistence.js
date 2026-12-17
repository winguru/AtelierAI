/**
 * Persistence — URL/localStorage/sessionStorage/cookie helpers with the
 * unified key namespaces (plan §13).
 *
 * @module gallery/core/persistence
 */

/**
 * @param {string} page
 * @returns {{scrollKey: string, prefix: string}}
 */
export function keysForPage(page) {
  const prefix = `atelier.gallery.${page}.`;
  return { prefix, scrollKey: `${prefix}scrollY` };
}

/**
 * Save full filter state to the URL via history.replaceState.
 * @param {import('./filter-state.js').FilterState} filter
 * @param {{extra?: Object<string, string>}} [options]
 */
export function saveStateToURL(filter, options = {}) {
  const params = filter.toURLParams();
  for (const [k, v] of Object.entries(options.extra || {})) {
    if (v) params.set(k, v);
  }
  const qs = params.toString();
  const url = `${window.location.pathname}${qs ? '?' + qs : ''}`;
  window.history.replaceState({}, '', url);
}

/**
 * Load filter state from the URL.
 * @returns {import('./filter-state.js').FilterState}
 */
export function loadStateFromURL() {
  return import('./filter-state.js').then(({ FilterState: F }) =>
    F.fromURLParams(new URLSearchParams(window.location.search)));
}

/**
 * Navigation-type gate: don't auto-run searches on reload/back
 * (search-lab _navigationType pattern).
 * @returns {'navigate'|'reload'|'back_forward'|'prerender'|'unknown'}
 */
export function navigationType() {
  try {
    const nav = /** @type {any} */ (performance).getEntriesByType?.('navigation')?.[0];
    return nav?.type ?? 'unknown';
  } catch {
    return 'unknown';
  }
}

/**
 * @param {string} key
 * @param {string|null} fallback
 * @returns {string|null}
 */
export function readLocal(key, fallback = null) {
  try {
    const v = localStorage.getItem(key);
    return v !== null ? v : fallback;
  } catch {
    return fallback;
  }
}

/**
 * @param {string} key
 * @param {boolean} fallback
 * @returns {boolean}
 */
export function readLocalBool(key, fallback) {
  const v = readLocal(key, null);
  if (v === null) return fallback;
  return v === 'true';
}

/**
 * @param {string} key
 * @param {number} fallback
 * @returns {number}
 */
export function readLocalNumber(key, fallback) {
  const v = readLocal(key, null);
  if (v === null) return fallback;
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}

/**
 * @param {string} key
 * @param {string} value
 */
export function writeLocal(key, value) {
  try {
    localStorage.setItem(key, String(value));
  } catch {
    /* fail open */
  }
}

/**
 * Session-scoped scroll position save/restore for the grid scroller.
 */
export const scrollRestoration = {
  /**
   * @param {string} key
   * @param {HTMLElement} scroller
   */
  save(key, scroller) {
    try {
      sessionStorage.setItem(key, String(Math.round(scroller.scrollTop)));
    } catch {
      /* ignore */
    }
  },
  /**
   * @param {string} key
   * @returns {number|null}
   */
  read(key) {
    try {
      const v = sessionStorage.getItem(key);
      return v === null ? null : Number(v);
    } catch {
      return null;
    }
  },
};

/**
 * Cookie helpers (theme / NSFW shared cookies already in use).
 * @param {string} name
 * @returns {string|null}
 */
export function readCookie(name) {
  const match = document.cookie.match(new RegExp(`(?:^|;\\s*)${name}=([^;]*)`));
  return match ? decodeURIComponent(match[1]) : null;
}

/**
 * @param {string} name
 * @param {string} value
 * @param {number} [days]
 */
export function writeCookie(name, value, days = 365) {
  const expires = new Date(Date.now() + days * 864e5).toUTCString();
  document.cookie = `${name}=${encodeURIComponent(value)}; expires=${expires}; path=/; samesite=lax`;
}
