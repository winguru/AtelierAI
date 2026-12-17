/**
 * DebugState — opt-in debug mode for the gallery framework (plan §11).
 *
 * Master toggle (gates all debug features):
 *   - URL param `?debug=1` (arms debug for the tab session; `?debug=0` disarms)
 *   - Ctrl+Alt+D hotkey (works even while debug is off)
 *   - The status-bar "Debug" chip (rendered by index.js)
 * State persists in sessionStorage for the tab session (survives reloads,
 * dies with the tab — debug never leaks into normal sessions).
 *
 * Features (active only while debug mode is enabled):
 *   - thumbnails toggle — Alt+T (macOS/Windows compatible: Alt is not
 *     reserved by browsers, unlike Ctrl+T) or the HUD chip.
 *     Off: blurhash placeholders only (network tiers are skipped entirely,
 *     including for tiles appended later). On: thumbnails reload.
 *
 * Disabling the master toggle restores the normal view (thumbnails back on).
 *
 * @module gallery/core/debug
 */

const SESSION_KEY = 'atelier.gallery.debug';

class DebugState extends EventTarget {
  constructor() {
    super();
    /** @type {boolean|null} */
    let enabled = null;
    try {
      const params = new URLSearchParams(window.location.search);
      const fromURL = params.get('debug');
      if (fromURL === '1') enabled = true;
      else if (fromURL === '0') enabled = false;
    } catch {
      /* non-browser context — default off */
    }
    if (enabled === null) {
      try {
        enabled = window.sessionStorage.getItem(SESSION_KEY) === '1';
      } catch {
        enabled = false;
      }
    }
    /** @type {boolean} */
    this._enabled = Boolean(enabled);
    this._persist();
    /** @type {boolean} */
    this._thumbnailsEnabled = true;
  }

  /** @returns {boolean} */
  get enabled() {
    return this._enabled;
  }

  /** @returns {boolean} */
  get thumbnailsEnabled() {
    return this._thumbnailsEnabled;
  }

  toggleMaster() {
    this._enabled = !this._enabled;
    if (!this._enabled && !this._thumbnailsEnabled) {
      // Leaving debug mode restores the normal view.
      this._thumbnailsEnabled = true;
      this._emit('features:changed', { thumbnailsEnabled: true });
    }
    this._persist();
    this._emit('debug:changed', { enabled: this._enabled });
  }

  toggleThumbnails() {
    if (!this._enabled) return;
    this._thumbnailsEnabled = !this._thumbnailsEnabled;
    this._emit('features:changed', { thumbnailsEnabled: this._thumbnailsEnabled });
  }

  _persist() {
    try {
      if (this._enabled) window.sessionStorage.setItem(SESSION_KEY, '1');
      else window.sessionStorage.removeItem(SESSION_KEY);
    } catch {
      /* storage unavailable — debug just won't persist across reloads */
    }
  }

  /**
   * @param {string} name
   * @param {Object} detail
   */
  _emit(name, detail) {
    this.dispatchEvent(new CustomEvent(name, { detail }));
  }
}

/** Singleton — one debug state per page. */
export const debugState = new DebugState();
