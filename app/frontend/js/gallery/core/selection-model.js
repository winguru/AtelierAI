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
    /** Keys covered by the current Shift-range, so it can be redrawn.
     *  @type {string[]} */
    this._rangeKeys = [];
  }

  /**
   * Forget the current range. Call whenever the selection is replaced
   * wholesale (single select, clear, setAll) so a later Shift-range can only
   * ever retract what the range itself selected, never a hand-picked item.
   */
  _resetRange() {
    this._rangeKeys = [];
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
    this._resetRange();
    this._emit();
  }

  /**
   * Ctrl/cmd click: toggle membership. The clicked item becomes active
   * whichever way the toggle goes — "active" means "the item being worked
   * on" and is independent of whether it is selected.
   * @param {string} key
   */
  toggle(key) {
    if (this.selected.has(key)) {
      this.selected.delete(key);
      // The anchor was deselected: a later Shift-range has nothing to extend.
      if (this.anchorKey === key) this.anchorKey = null;
    } else {
      this.selected.add(key);
      this.anchorKey = key;
    }
    this.activeKey = key;
    this._emit();
  }

  /**
   * Shift click: range from anchor over the visible order.
   * @param {string} key
   * @param {string[]} visibleKeys ordered keys currently rendered
   */
  selectRange(key, visibleKeys) {
    // The anchor is the ONE end of every Shift-range. Deliberately no
    // fallback to activeKey: that made a "range" from a cursor that had never
    // been selected, so Shift picked up items the user never chose. With no
    // anchor there is nothing to extend, so it is a plain selection.
    const anchor = this.anchorKey;
    const start = anchor === null ? -1 : visibleKeys.indexOf(anchor);
    const end = visibleKeys.indexOf(key);
    if (start === -1 || end === -1) {
      this.selectSingle(key);
      return;
    }
    const [lo, hi] = start <= end ? [start, end] : [end, start];
    // A range is ONE adjustable selection. Drop what the previous range
    // covered (so Shift+Left shrinks it) but keep anything selected
    // individually via Space / Ctrl+click.
    for (const k of this._rangeKeys ?? []) this.selected.delete(k);
    this._rangeKeys = [];
    for (let i = lo; i <= hi; i++) {
      this.selected.add(visibleKeys[i]);
      this._rangeKeys.push(visibleKeys[i]);
    }
    this.activeKey = key;
    this._emit();
  }

  /**
   * Click entrypoint with modifier detection.
   *
   * Every click makes the clicked item ACTIVE, whatever the modifier; the
   * modifier only decides what happens to the selection:
   *   plain      -> select ONLY this item. Always replaces the previous
   *                 selection, with no exceptions. Preserving the selection
   *                 is what the modifier is for.
   *   ctrl/cmd   -> toggle this one item, leaving the rest untouched.
   *   shift      -> range from the anchor.
   * @param {string} key
   * @param {{ctrl?: boolean, shift?: boolean}} modifiers
   * @param {string[]} visibleKeys
   */
  click(key, modifiers, visibleKeys) {
    if (modifiers.shift) this.selectRange(key, visibleKeys);
    else if (modifiers.ctrl || modifiers.meta) this.toggle(key);
    else this.selectSingle(key);
  }

  /**
   * Move the active (highlighted) item WITHOUT touching the selection.
   * Arrow-key navigation is cursor movement only; selecting is a separate,
   * explicit act (Space to toggle, Shift+Arrow for a range). Adding the key
   * here made every visited item silently selected, so Space then *deselected*
   * it and the next move re-added it.
   * @param {string} key
   */
  setActive(key) {
    if (this.activeKey !== key) {
      this.activeKey = key;
      this._emit();
    }
  }

  clear() {
    if (this.selected.size === 0 && this.activeKey === null) return;
    this.selected = new Set();
    this.activeKey = null;
    this.anchorKey = null;
    this._resetRange();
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
    this._resetRange();
    // The cursor is not a selection: replacing the selection (select-all,
    // bulk operations) must not move or clear it.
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
    // Keep the range bookkeeping in step with the pruned selection.
    if (this._rangeKeys?.some((k) => !known.has(k))) {
      this._rangeKeys = this._rangeKeys.filter((k) => known.has(k));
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
