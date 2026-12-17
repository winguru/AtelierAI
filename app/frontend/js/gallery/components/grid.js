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
