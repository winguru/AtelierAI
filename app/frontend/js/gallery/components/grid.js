/**
 * Grid — the tiled grid component (append-only rendering, key-addressed).
 *
 * Uses CSS grid (auto-fill/minmax) like both existing galleries; tiles are
 * keyed and appended in page order. Replace mode clears for filter resets.
 *
 * @module gallery/components/grid
 */

import { createTile } from './tile.js';

/**
 * @param {HTMLElement} mount grid container
 * @param {{
 *   onSelect?: (key: string, modifiers: {ctrl: boolean, meta: boolean, shift: boolean}) => void,
 *   onActivate?: (key: string) => void,
 * }} [options]
 */
export function createGrid(mount, options = {}) {
  const { onSelect = () => {}, onActivate = () => {} } = options;
  /** @type {Map<string, any>} */
  const tiles = new Map();

  function ensureTile(item) {
    let t = tiles.get(item.key);
    if (t) {
      t.updateMedia(item);
      return t;
    }
    t = createTile(item, { onSelect, onActivate });
    tiles.set(item.key, t);
    mount.appendChild(t);
    return t;
  }

  return {
    /**
     * @param {import('../core/model.js').GalleryItem[]} items
     */
    append(items) {
      const frag = document.createDocumentFragment();
      for (const item of items) {
        if (!item || tiles.has(item.key)) continue;
        const t = createTile(item, { onSelect, onActivate });
        tiles.set(item.key, t);
        frag.appendChild(t);
      }
      mount.appendChild(frag);
    },
    /**
     * @param {import('../core/model.js').GalleryItem[]} items
     */
    replace(items) {
      for (const t of tiles.values()) t.destroy?.();
      tiles.clear();
      mount.replaceChildren();
      this.append(items);
    },
    /**
     * @param {Set<string>} selectedKeys
     * @param {string|null} activeKey
     */
    syncSelection(selectedKeys, activeKey) {
      for (const [key, t] of tiles) {
        const isSel = selectedKeys.has(key);
        t.classList.toggle('selected', isSel);
        t.classList.toggle('active', key === activeKey);
        t.setAttribute('aria-pressed', isSel ? 'true' : 'false');
      }
      // The active item is one end of any Shift-range, so a move invalidates
      // whatever range was being previewed.
      this.clearRangePreview();
    },
    /**
     * Paint the range a Shift+click would select: every tile from the active
     * item to the hovered one. CSS colours it orange (body.mod-range).
     * No-op (and clears) when there is no active item to range from.
     * @param {string|null} hoveredKey
     * @param {string|null} activeKey
     */
    showRangePreview(hoveredKey, activeKey) {
      this.clearRangePreview();
      const keys = this.visibleKeys();
      const a = keys.indexOf(/** @type {string} */ (activeKey));
      const h = keys.indexOf(/** @type {string} */ (hoveredKey));
      if (a === -1 || h === -1) return;
      const [lo, hi] = a <= h ? [a, h] : [h, a];
      for (let i = lo; i <= hi; i++) tiles.get(keys[i])?.classList.add('range-preview');
    },
    clearRangePreview() {
      for (const t of mount.querySelectorAll('.gtile.range-preview')) {
        t.classList.remove('range-preview');
      }
    },
    /**
     * Re-run the media load for one tile (debug thumbnails toggle, variant
     * switch). No-ops when the tile is absent.
     * @param {import('../core/model.js').GalleryItem} item
     */
    updateTileMedia(item) {
      const t = tiles.get(item?.key);
      if (t) t.updateMedia(item);
    },
    /** @param {string} key */
    scrollToKey(key) {
      const t = tiles.get(key);
      if (t) t.scrollIntoView({ block: 'nearest' });
    },
    /** Ordered keys currently in the grid. @returns {string[]} */
    visibleKeys() {
      return [...mount.querySelectorAll('.gtile')].map((el) => /** @type {any} */ (el).dataset.key);
    },
    /**
     * Key of the tile one ROW above (-1) or below (+1) the tile at `fromKey`,
     * choosing the horizontally nearest tile in that row. Rows are not in the
     * data (the grid is CSS auto-fill, so the count changes with width), so
     * they are derived from the tiles' rendered positions.
     * @param {string} fromKey
     * @param {-1|1} rowDelta
     * @returns {string|null} null when there is no such row
     */
    keyAtRowOffset(fromKey, rowDelta) {
      const els = [...mount.querySelectorAll('.gtile')];
      const from = els.find((el) => /** @type {any} */ (el).dataset.key === fromKey);
      if (!from) return null;
      // Bucket tiles into rows by their vertical centre; tolerate a few px
      // of sub-pixel drift so a row never splits in two.
      const ROW_EPS = 4;
      const rows = /** @type {HTMLElement[][]} */ ([]);
      for (const el of els) {
        const r = /** @type {HTMLElement} */ (el).getBoundingClientRect();
        const cy = r.top + r.height / 2;
        const row = rows.find((g) => Math.abs(g.cy - cy) < ROW_EPS);
        if (row) row.els.push(/** @type {HTMLElement} */ (el));
        else rows.push({ cy, els: [/** @type {HTMLElement} */ (el)] });
      }
      rows.sort((a, b) => a.cy - b.cy);
      const fr = from.getBoundingClientRect();
      const myCy = fr.top + fr.height / 2;
      const idx = rows.findIndex((g) => Math.abs(g.cy - myCy) < ROW_EPS);
      const target = rows[idx + rowDelta];
      if (!target) return null;
      const cx = fr.left + fr.width / 2;
      // Nearest horizontal centre; ties resolve to the first in DOM order.
      let best = null, bestDist = Infinity;
      for (const el of target.els) {
        const r = el.getBoundingClientRect();
        const d = Math.abs(r.left + r.width / 2 - cx);
        if (d < bestDist) { bestDist = d; best = el; }
      }
      return best ? /** @type {any} */ (best).dataset.key : null;
    },
    /** @returns {number} */
    get tileCount() {
      return tiles.size;
    },
    destroy() {
      for (const t of tiles.values()) t.destroy?.();
      tiles.clear();
      mount.replaceChildren();
    },
  };
}
