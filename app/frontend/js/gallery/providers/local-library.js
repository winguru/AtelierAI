/**
 * local-library provider — internal curated library via POST /api/query.
 *
 * Normalizes the backend's display-item dicts into GalleryItem
 * (resource tier URLs: thumb endpoint + /image_library originals).
 *
 * NSFW strategy: server-hidden (hidden.nsfw constraint in the request —
 * main-gallery semantics).
 *
 * @module gallery/providers/local-library
 */

import { normalizeItem, detectType } from '../core/model.js';
import { compileTerms } from '../core/filter-catalogue.js';

/**
 * Map an /api/query display item (or its variant sub-dict) to a
 * GalleryItem-ish payload.
 *
 * @param {Object} d backend display item
 * @param {string} collectionId
 * @param {number} index load order (fallback added-date)
 * @returns {import('../core/model.js').GalleryItem}
 */
/**
 * CivitAI returns one constant hash for every video ("U00000fQfQ…"), which is
 * not a real blurhash: it decodes to solid black. Treating it as one made
 * video tiles show a black placeholder whenever the thumbnail was not shown.
 * Recognise it (and any obviously degenerate value) and report "no blurhash"
 * so the normal fallbacks — the video's poster, else a neutral base — apply.
 * @param {unknown} h
 * @returns {boolean}
 */
function isRealBlurhash(h) {
  if (typeof h !== 'string' || h.length < 6) return false;
  if (/^U00+fQfQfQfQfQfQfQ/.test(h)) return false; // CivitAI's video placeholder
  return true;
}

function fromDisplayItem(d, collectionId, index) {
  const v = (d.variants && d.variants[0]) || {};
  const fileHash = d.editable_file_hash || d.file_hash || d.group_primary_file_hash || null;
  const type = detectType(d.mimetype || v.mimetype, d.file_name || v.file_name);
  const filePath = d.file_path || v.file_path || null;
  const poster = v.poster_url || v.video_poster_url || null;

  /** @type {import('../core/model.js').ResourceSet} */
  const resources = {
    thumb: fileHash ? `/api/images/${fileHash}/thumb` : null,
    preview: null,
    originals: [
      d.display_url || v.display_url || (filePath ? `/image_library/${filePath}` : null),
    ].filter(Boolean),
    transientRemote: null,
  };

  const item = normalizeItem({
    key: d.gallery_item_key || (fileHash ? `hash:${fileHash}` : `id:${d.base_image_id}`),
    collectionId,
    type,
    identity: {
      fileHash,
      fileName: d.file_name || v.file_name || null,
      originalName: d.original_file_name || v.original_file_name || null,
      sourceSite: d.source_site || null,
      sourceUrl: d.source_url || v.source_url || null,
      civitaiImageId: d.civitai_image_id || null,
      civitaiPostId: d.civitai_post_id || d.civitai_post_id_0 || null,
    },
    media: {
      width: d.width || v.width || 0,
      height: d.height || v.height || 0,
      mimetype: d.mimetype || v.mimetype || null,
      fileSize: d.file_size || v.file_size || 0,
    },
    resources,
    blurhash: isRealBlurhash(d.blurhash) ? d.blurhash : (isRealBlurhash(d.civitai_hash) ? d.civitai_hash : null),
    status: d.resource_status === 'remote' ? 'remote' : (d.resource_status || 'available'),
    provenance: { origin: 'library', originDetail: d.resource_origin || null },
    dates: {
      created: d.date_created || null,
      modified: d.date_modified || null,
      added: d.date_added || (d.base_image_id ? new Date(Date.now() - d.base_image_id * 1000).toISOString() : null),
    },
    nsfw: {
      rating: (d.nsfw_rating || (d.nsfw_ratings && d.nsfw_ratings[0]) || null),
    },
    tags: {
      civitai: d.civitai_tags || v.civitai_tags || [],
      danbooru: d.danboorbo_tags || v.danbooru_tags || [],
      prompt: d.prompt_tags || v.prompt_tags || [],
      user: d.user_tags || v.user_tags || [],
      negative: [],
    },
    attributes: {
      variantCount: d.variant_count || 1,
      displayMode: d.display_mode || null,
      collectionNames: d.collection_names || [],
      artistName: d.artist_name || null,
      nsfwRatings: d.nsfw_ratings || [],
    },
  });

  if (type === 'video' || poster) {
    item.video = {
      posterUrl: poster,
      animatedThumbUrl: v.video_thumbnail_url || null,
    };
  }
  if (d.variants && d.variants.length) {
    item.variants = d.variants;
  }
  if (d.grouping) item.grouping = d.grouping;
  return item;
}

/**
 * @param {{collectionId?: string, pageSize?: number, fetchImpl?: typeof fetch}} [options]
 * @returns {import('./types.js').ProviderImplementation}
 */
export function createLocalLibraryProvider(options = {}) {
  const collectionId = options.collectionId ?? 'local-library';
  const pageSize = options.pageSize ?? 120;
  const doFetch = options.fetchImpl ?? ((...a) => fetch(...a));

  /** @type {string|null} */
  let lastSignature = null;

  /**
   * @param {{filter: Object, cursor: string|null, limit: number}} req
   * @returns {Promise<import('./memory.js').QueryPage>}
   */
  async function query(req) {
    const f = req.filter;
    // NSFW → server-side hidden constraint (nsfw-strategy:server-hidden).
    const levels = { safe: ['r', 'x', 'xxx'], mature: ['x', 'xxx'], explicit: [] };
    const hiddenNsfw = levels[f.nsfwMax] || [];

    // GalleryFilter body: nested dicts keyed by term type
    // (filter.included.tag = [...]), NOT flat term strings.
    //
    // Advanced Filters (`f.terms`, every server-side term type) is compiled
    // first; the toolbar's simple tag / NSFW controls are layered on top.
    const extra = {};
    if ((f.includedTags || []).length) extra.tag = { include: [...f.includedTags] };
    if ((f.excludedTags || []).length) {
      extra.tag = { ...(extra.tag || {}), exclude: [...f.excludedTags] };
    }
    if (hiddenNsfw.length) extra.nsfw = { hidden: hiddenNsfw };
    const compiled = compileTerms(f.terms, extra);

    const body = {
      search: f.search || undefined,
      filter: {
        included: compiled.included,
        excluded: compiled.excluded,
        hidden: compiled.hidden,
        missing: compiled.missing,
      },
      images: {
        limit: req.limit || pageSize,
        cursor: req.cursor || undefined,
        // Sort literals map 1:1 to backend ImagePageSpec (date_added uses id
        // insertion order as stable proxy; artist/post sorts are validated
        // server-side and fall back to date_added if unsupported).
        sort: f.sort,
        order: f.order === 'asc' ? 'asc' : 'desc',
        group_variants: (f.grouping !== 'none'),
      },
    };

    const resp = await doFetch('/api/query', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!resp.ok) throw new Error(`gallery query failed: ${resp.status}`);
    const data = await resp.json();
    const items = (data.images || []).map((d, i) => fromDisplayItem(d, collectionId, i));
    return {
      items,
      nextCursor: data.page?.next_cursor ?? null,
      hasMore: Boolean(data.page?.has_more),
      total: data.page?.total ?? null,
    };
  }

  return {
    id: 'local-library',
    label: 'Internal library',
    query,
    facets: async () => ({ tags: [] }),
    get: async (key) => {
      // Detail fetch via base_image_id embedded in the key is not
      // available; keys are hash-based. Phase-2 will add a key→detail
      // endpoint. For now return null (callers use the list payload).
      return null;
    },
    stateSignature: async () => {
      try {
        const resp = await doFetch('/api/images/state', { cache: 'no-store' });
        if (!resp.ok) return null;
        const s = await resp.json();
        return `count:${s.count}:latest:${s.latest_id}:change:${s.change_instance ?? ''}:${s.change_revision ?? ''}`;
      } catch {
        return null;
      }
    },
  };
}
