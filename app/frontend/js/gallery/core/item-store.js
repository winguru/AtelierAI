/**
 * ItemStore — key → item map with ordered keys (append/replace/prune).
 *
 * DOM-free. Maintains insertion order of loaded pages so visible-key
 * ranges (shift-select) match the grid's render order.
 *
 * @module gallery/core/item-store
 */

export class ItemStore extends EventTarget {
  constructor() {
    super();
    /** @type {Map<string, import('./model.js').GalleryItem>} */
    this._items = new Map();
    /** @type {string[]} ordered keys */
    this._order = [];
  }

  /**
   * Replace the entire store (fresh query / filter change).
   * @param {import('./model.js').GalleryItem[]} items
   */
  replace(items) {
    this._items = new Map();
    this._order = [];
    this.append(items);
    this.dispatchEvent(new CustomEvent('store:replaced', { detail: { count: this._items.size } }));
  }

  /**
   * Append items (next page). Duplicates by key are skipped (main.js
   * defense-in-depth dedupe).
   * @param {import('./model.js').GalleryItem[]} items
   * @returns {number} number actually appended
   */
  append(items) {
    let added = 0;
    for (const item of items) {
      if (!item || !item.key) continue;
      if (this._items.has(item.key)) continue;
      this._items.set(item.key, item);
      this._order.push(item.key);
      added += 1;
    }
    if (added > 0) {
      this.dispatchEvent(new CustomEvent('store:appended', { detail: { added, count: this._items.size } }));
    }
    return added;
  }

  /**
   * Update a single item in place (variant switch, metadata refresh).
   * @param {string} key
   * @param {Partial<import('./model.js').GalleryItem>} patch
   */
  update(key, patch) {
    const existing = this._items.get(key);
    if (!existing) return;
    this._items.set(key, { ...existing, ...patch });
    this.dispatchEvent(new CustomEvent('store:updated', { detail: { key } }));
  }

  /** @param {string} key @returns {import('./model.js').GalleryItem|null} */
  get(key) {
    return this._items.get(key) ?? null;
  }

  /** @returns {import('./model.js').GalleryItem[]} in load order */
  all() {
    return this._order.map((k) => this._items.get(k));
  }

  /** @returns {string[]} ordered keys */
  keys() {
    return [...this._order];
  }

  /** @returns {number} */
  get size() {
    return this._items.size;
  }

  /**
   * Index of a key in load order (-1 when absent).
   * @param {string} key
   * @returns {number}
   */
  indexOf(key) {
    return this._order.indexOf(key);
  }
}
