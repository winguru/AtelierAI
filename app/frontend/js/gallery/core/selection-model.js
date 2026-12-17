/**
 * SelectionModel — key-based multi-select with anchor semantics.
 *
 * Key-based (Set<string>), never DOM-index, so selection survives
 * reordering and refreshes (main.js model). Persisted across reloads
 * under `atelier.gallery.<page>.selection` (decision 2026-12-03).
 *
 * @module gallery/core/selection-model
 */

/** @returns {Set<string>} */
function loadPersisted(storageKey) {
  try {
    const raw = localStorage.getItem(storageKey);
    if (!raw) return new Set();
    const arr = JSON.parse(raw);
    return Array.isArray(arr) ? new Set(arr.map(String)) : new Set();
  } catch {
    return new Set();
  }
}

export class SelectionModel extends EventTarget {
  /**
   * @param {{storageKey?: string, maxPersist?: number}} [options]
   */
  constructor(options = {}) {
    super();
    this.storageKey = options.storageKey || null;
    this.maxPersist = options.maxPersist ?? 5000;
    /** @type {Set<string>} */
    this.selected = this.storageKey ? loadPersisted(this.storageKey) : new Set();
    /** @type {string|null} */
    this.activeKey = null;
    /** @type {string|null} */
    this.anchorKey = null;
  }

  _emit() {
    this.dispatchEvent(new CustomEvent('selection:changed', {
      detail: {
        selected: this.selected,
        count: this.selected.size,
        activeKey: this.activeKey,
      },
    }));
    this._persist();
  }

  _persist() {
    if (!this.storageKey) return;
    try {
      if (this.selected.size === 0) {
        localStorage.removeItem(this.storageKey);
      } else if (this.selected.size <= this.maxPersist) {
        localStorage.setItem(this.storageKey, JSON.stringify([...this.selected].slice(0, this.maxPersist)));
      }
    } catch {
      /* storage full or unavailable — fail open */
    }
  }

  /**
   * Plain click: single selection, anchor updates.
   * @param {string} key
   */
  selectSingle(key) {
    this.selected = new Set([key]);
    this.activeKey = key;
    this.anchorKey = key;
    this._emit();
  }

  /**
   * Ctrl/cmd click: toggle membership.
   * @param {string} key
   */
  toggle(key) {
    if (this.selected.has(key)) {
      this.selected.delete(key);
      if (this.activeKey === key) this.activeKey = null;
    } else {
      this.selected.add(key);
      this.activeKey = key;
      this.anchorKey = key;
    }
    this._emit();
  }

  /**
   * Shift click: range from anchor over the visible order.
   * @param {string} key
   * @param {string[]} visibleKeys ordered keys currently rendered
   */
  selectRange(key, visibleKeys) {
    const anchor = this.anchorKey ?? this.activeKey ?? key;
    const start = visibleKeys.indexOf(anchor);
    const end = visibleKeys.indexOf(key);
    if (start === -1 || end === -1) {
      this.selectSingle(key);
      return;
    }
    const [lo, hi] = start <= end ? [start, end] : [end, start];
    for (let i = lo; i <= hi; i++) this.selected.add(visibleKeys[i]);
    this.activeKey = key;
    this._emit();
  }

  /**
   * Click entrypoint with modifier detection.
   * @param {string} key
   * @param {{ctrl?: boolean, shift?: boolean}} modifiers
   * @param {string[]} visibleKeys
   */
  click(key, modifiers, visibleKeys) {
    if (modifiers.shift) this.selectRange(key, visibleKeys);
    else if (modifiers.ctrl || modifiers.meta) this.toggle(key);
    else this.selectSingle(key);
  }

  /** @param {string} key */
  setActive(key) {
    if (this.activeKey !== key) {
      this.activeKey = key;
      if (key) this.selected.add(key);
      this._emit();
    }
  }

  clear() {
    if (this.selected.size === 0 && this.activeKey === null) return;
    this.selected = new Set();
    this.activeKey = null;
    this.anchorKey = null;
    this._emit();
  }

  /**
   * @param {string[]} keys
   */
  addAll(keys) {
    let changed = false;
    for (const k of keys) {
      if (!this.selected.has(k)) {
        this.selected.add(k);
        changed = true;
      }
    }
    if (changed) this._emit();
  }

  /**
   * Select-all semantics: replace with keys.
   * @param {string[]} keys
   */
  setAll(keys) {
    this.selected = new Set(keys);
    if (this.activeKey && !this.selected.has(this.activeKey)) this.activeKey = null;
    this._emit();
  }

  /**
   * Prune keys that are not in the loaded set (stale-key cleanup when
   * filters change; matches main.js syncSelectionState).
   * @param {Set<string>|Iterable<string>} knownKeys
   */
  pruneTo(knownKeys) {
    const known = knownKeys instanceof Set ? knownKeys : new Set(knownKeys);
    let changed = false;
    for (const k of [...this.selected]) {
      if (!known.has(k)) {
        this.selected.delete(k);
        changed = true;
      }
    }
    if (this.activeKey && !known.has(this.activeKey)) this.activeKey = null;
    if (this.anchorKey && !known.has(this.anchorKey)) this.anchorKey = null;
    if (changed) this._emit();
  }

  /** @param {string} key @returns {boolean} */
  has(key) {
    return this.selected.has(key);
  }

  /** @returns {string[]} */
  keys() {
    return [...this.selected];
  }
}
