/**
 * Memory provider — in-memory fixture provider.
 *
 * Doubles as (a) the test fixture / spec for future providers and
 * (b) the "no backend needed" demo source for gallery-lab.
 *
 * Features: cursor pagination, tag include/exclude filtering, NSFW
 * gating, sort orders (date_added/last_added/file_size/random), grouping
 * mode `variants` (collapses generated duplicate-hash groups), and a
 * `facets()` stub with tag counts.
 *
 * @module gallery/providers/memory
 */

import { normalizeItem } from '../core/model.js';

/**
 * @typedef {Object} QueryPage
 * @property {import('../core/model.js').GalleryItem[]} items
 * @property {string|null} [nextCursor]
 * @property {boolean} [hasMore]
 * @property {number|null} [total]
 */

let _seq = 0;

/** Deterministic pseudo-random generator (seeded). */
function makeRng(seed = 42) {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 4294967296;
  };
}

/** Generate a fake-but-valid blurhash (decodable: 'L' flag → 4x3 grid,
 *  28 chars = 6 header + 11 AC × 2 chars). */
function fakeBlurhash(rng) {
  const chars = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz#$%*+,-.:;=?@[]^_{|}~';
  let h = 'L';
  for (let i = 0; i < 27; i++) h += chars[Math.floor(rng() * chars.length)];
  return h;
}

/**
 * Create N synthetic items, some sharing fileHash groups (variant-like),
 * spread across 3 tags and 3 NSFW ratings.
 *
 * @param {number} count
 * @param {{seed?: number, collectionId?: string}} [options]
 * @returns {import('../core/model.js').GalleryItem[]}
 */
export function makeItems(count, options = {}) {
  const rng = makeRng(options.seed ?? 42);
  const collectionId = options.collectionId ?? 'memory-demo';
  const tagPool = ['landscape', 'portrait', 'abstract', 'noir', 'golden'];
  const nsfwPool = ['safe', 'mature', 'explicit'];
  /** @type {import('../core/model.js').GalleryItem[]} */
  const items = [];
  for (let i = 0; i < count; i++) {
    const groupOf = i > 0 && i % 17 === 0 ? 3 : 1; // every 17th item is a group of 3
    const baseHash = `memhash${String(i).padStart(6, '0')}`;
    for (let g = 0; g < groupOf; g++) {
      _seq += 1;
      const id = `m${_seq}`;
      const width = 400 + Math.floor(rng() * 1200);
      const height = 400 + Math.floor(rng() * 1200);
      items.push(normalizeItem({
        key: groupOf > 1 ? `group:${baseHash}` : id,
        collectionId,
        identity: {
          fileHash: baseHash,
          fileName: `${baseHash}${g > 0 ? `_v${g}` : ''}.jpg`,
          originalName: `${baseHash}.jpg`,
          sourceSite: 'memory',
          sourceUrl: null,
        },
        media: { width, height, mimetype: 'image/jpeg', fileSize: 50000 + Math.floor(rng() * 5000000) },
        blurhash: fakeBlurhash(rng),
        dates: { added: new Date(Date.now() - i * 3600_000).toISOString() },
        nsfw: { rating: nsfwPool[Math.floor(rng() * 3)] },
        tags: { civitai: [tagPool[i % tagPool.length], tagPool[(i + 2) % tagPool.length]], danbooru: [], prompt: [], user: [], negative: [] },
        attributes: { memoryIndex: i, variantOrdinal: g, memberCount: groupOf },
        grouping: groupOf > 1 ? { groupKey: baseHash, memberCount: groupOf, role: g === 0 ? 'primary' : 'variant', label: `Group ${i}` } : undefined,
        variants: undefined,
        // Paint placeholder colors via generated SVG data-URLs as stand-in
        // resources (keeps the demo fully offline).
        resources: {
          placeholder: null,
          blurhash: fakeBlurhash(rng),
          thumb: svgDataURL(width, height, rng),
          preview: null,
          originals: [svgDataURL(width * 2, height * 2, rng)],
        },
      }));
      if (groupOf > 1) break; // only push the group cover (collapsed)
    }
  }
  return items;
}

/** Small generated SVG data-URL as a stand-in media resource. */
function svgDataURL(width, height, rng) {
  const hue = Math.floor(rng() * 360);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}">` +
    `<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">` +
    `<stop offset="0%" stop-color="hsl(${hue},70%,55%)"/><stop offset="100%" stop-color="hsl(${(hue + 60) % 360},60%,30%)"/>` +
    `</linearGradient></defs><rect width="100%" height="100%" fill="url(#g)"/>` +
    `<text x="12" y="24" font-size="14" fill="rgba(255,255,255,.85)" font-family="monospace">${width}×${height}</text></svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

const NSFW_ORDER = { safe: 0, mature: 1, explicit: 2 };

/**
 * Create the provider implementation over a fixed item set.
 *
 * @param {import('../core/model.js').GalleryItem[]} items
 * @param {{collectionId?: string, pageSize?: number}} [options]
 * @returns {import('./types.js').ProviderImplementation}
 */
export function createMemoryProvider(items, options = {}) {
  const collectionId = options.collectionId ?? 'memory-demo';
  let itemsById = items;

  function applyFilter(filter) {
    const nsfwMax = NSFW_ORDER[filter.nsfwMax] ?? 2;
    const inc = (filter.includedTags || []).map((t) => t.toLowerCase());
    const exc = (filter.excludedTags || []).map((t) => t.toLowerCase());
    const search = String(filter.search || '').toLowerCase();
    return itemsById.filter((it) => {
      const rating = NSFW_ORDER[it.nsfw?.rating ?? 'safe'] ?? 0;
      if (rating > nsfwMax) return false;
      const tags = [...(it.tags?.civitai || []), ...(it.tags?.user || [])].map((t) => t.toLowerCase());
      if (inc.length && !inc.every((t) => tags.includes(t))) return false;
      if (exc.length && exc.some((t) => tags.includes(t))) return false;
      if (search) {
        const hay = `${it.identity?.fileName || ''} ${tags.join(' ')}`.toLowerCase();
        if (!hay.includes(search)) return false;
      }
      return true;
    });
  }

  function sortItems(list, sort, order) {
    const dir = order === 'asc' ? 1 : -1;
    const sorted = [...list];
    if (sort === 'random') {
      const rng = makeRng(Date.now() & 0xffff);
      sorted.sort(() => rng() - 0.5);
      return sorted;
    }
    sorted.sort((a, b) => {
      if (sort === 'file_size') return ((a.media?.fileSize || 0) - (b.media?.fileSize || 0)) * dir;
      if (sort === 'file_hash') {
        const left = a.identity?.fileHash;
        const right = b.identity?.fileHash;
        if (left == null || right == null) return left == null ? (right == null ? 0 : 1) : -1;
        return (left < right ? -1 : left > right ? 1 : a.key < b.key ? -1 : a.key > b.key ? 1 : 0) * dir;
      }
      const da = Date.parse(a.dates?.added || '') || 0;
      const db = Date.parse(b.dates?.added || '') || 0;
      // date_added/date_created/date_modified + civitai/post/artist sorts
      // all fall back to the added-date ordering in the fixture (only
      // date_added is meaningful in synthetic data).
      return (da - db) * dir;
    });
    return sorted;
  }

  /**
   * @param {{filter: Object, cursor: string|null, limit: number}} req
   * @returns {Promise<QueryPage>}
   */
  async function query(req) {
    const filtered = applyFilter(req.filter);
    const sorted = sortItems(filtered, req.filter.sort, req.filter.order);
    // cursor is the index of the last served item.
    const start = req.cursor ? Number(req.cursor) + 1 : 0;
    const slice = sorted.slice(start, start + req.limit);
    const nextIdx = start + slice.length - 1;
    return {
      items: slice,
      nextCursor: slice.length === req.limit && nextIdx < sorted.length - 1 ? String(nextIdx) : null,
      hasMore: nextIdx < sorted.length - 1,
      total: sorted.length,
    };
  }

  async function facets() {
    const counts = new Map();
    for (const it of itemsById) {
      for (const t of it.tags?.civai?.tags || it.tags?.civitai || []) {
        counts.set(t, (counts.get(t) || 0) + 1);
      }
    }
    return { tags: [...counts.entries()].map(([name, count]) => ({ name, count })) };
  }

  async function get(key) {
    return itemsById.find((it) => it.key === key) ?? null;
  }

  return {
    id: 'memory',
    label: 'Memory fixture',
    query,
    facets,
    get,
    stateSignature: () => `memory:${itemsById.length}`,
    setItems(newItems) {
      itemsById = newItems;
    },
  };
}
