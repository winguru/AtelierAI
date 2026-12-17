/**
 * ResourceResolver — progressive tier resolution for one item.
 *
 * Order: placeholder → blurhash → thumb → preview → original, with
 * network-verified upgrades (MediaLoader) so swaps never flash blank.
 * Generalizes search-lab's `_setFullscreenImage` rank-gating.
 *
 * @module gallery/core/resource-resolver
 */

import { blurhashToDataURL } from './blurhash.js';
import { loadImage } from './media-loader.js';
import { debugState } from './debug.js';

/** Tier ranks (higher = later in progression). */
export const TIERS = Object.freeze({
  PLACEHOLDER: 0,
  BLURHASH: 1,
  THUMB: 2,
  PREVIEW: 3,
  ORIGINAL: 4,
});

/**
 * Effective stop tier for tile loading: when debug mode is on and
 * thumbnails are toggled off, tiles resolve to the blurhash/placeholder
 * tier only (no network requests at all).
 *
 * @returns {number}
 */
export function effectiveTileStopAt() {
  return debugState.enabled && !debugState.thumbnailsEnabled
    ? TIERS.BLURHASH
    : TIERS.THUMB;
}

/**
 * Resolve the placeholder tier: blurhash data-URL when available, else a
 * neutral CSS gradient data-URL (1×1 px, painted over by CSS background).
 *
 * The decode is sized to the item's aspect ratio so the placeholder
 * cover-fits the tile exactly like the loaded thumbnail (a square decode
 * of a portrait/landscape image squashes the preview).
 *
 * @param {import('./model.js').GalleryItem} item
 * @returns {string|null} data-URL or null (caller paints gradient)
 */
export function resolvePlaceholder(item) {
  const code = item.blurhash || item.resources?.blurhash || null;
  if (code) {
    const url = blurhashToDataURL(code, 32, item.media);
    if (url) return url;
  }
  return null;
}

/**
 * Build the ordered candidate list of upgrade tiers for an item, best-first
 * within each tier. Returns [{ tier, url }].
 *
 * @param {import('./model.js').GalleryItem} item
 * @param {{stopAt?: number}} [options] stopAt = TIERS.THUMB for tiles
 * @returns {Array<{tier: number, url: string}>}
 */
export function resolveTiers(item, options = {}) {
  const stopAt = options.stopAt ?? TIERS.ORIGINAL;
  /** @type {Array<{tier: number, url: string}>} */
  const tiers = [];
  const r = item.resources || {};

  if (r.thumb && stopAt >= TIERS.THUMB) tiers.push({ tier: TIERS.THUMB, url: r.thumb });
  if (r.preview && stopAt >= TIERS.PREVIEW) tiers.push({ tier: TIERS.PREVIEW, url: r.preview });
  if (stopAt >= TIERS.ORIGINAL) {
    for (const url of r.originals || []) tiers.push({ tier: TIERS.ORIGINAL, url });
  }
  return tiers;
}

/**
 * Resolve the best available display URL synchronously (for tiles: the
 * blurhash/placeholder is painted immediately; this picks the first
 * network tier to attempt).
 *
 * @param {import('./model.js').GalleryItem} item
 * @param {{stopAt?: number}} [options]
 * @returns {string|null}
 */
export function bestUrl(item, options = {}) {
  const tiers = resolveTiers(item, options);
  return tiers.length ? tiers[0].url : (item.resources?.transientRemote || null);
}

/**
 * Progressive loader: paints placeholder immediately, then upgrades through
 * tiers with network verification. Each accepted upgrade invokes
 * `onUpgrade(tier, url, img)`. Returns a controller with cancel().
 *
 * Generation counters prevent cross-navigation races (fullscreen pattern).
 *
 * @param {import('./model.js').GalleryItem} item
 * @param {{
 *   stopAt?: number,
 *   onUpgrade?: (tier: number, url: string, img: HTMLImageElement) => void,
 *   onSettled?: (finalTier: number|null, failed: boolean) => void,
 * }} [options]
 * @returns {{cancel: () => void, promise: Promise<void>}}
 */
export function progressiveLoad(item, options = {}) {
  const { stopAt = TIERS.ORIGINAL, onUpgrade = () => {}, onSettled = () => {} } = options;
  let cancelled = false;
  const controller = { abort: null };

  const promise = (async () => {
    // Rank 0/1: synchronous placeholder paint.
    const placeholder = resolvePlaceholder(item);
    if (placeholder) onUpgrade(TIERS.BLURHASH, placeholder, null);

    const tiers = resolveTiers(item, { stopAt });
    let lastOkTier = placeholder ? TIERS.BLURHASH : TIERS.PLACEHOLDER;
    let anyOk = Boolean(placeholder);

    for (const { tier, url } of tiers) {
      if (cancelled) break;
      try {
        const img = await loadImage(url, { signal: controller.abort?.signal });
        if (cancelled) break;
        onUpgrade(tier, url, img);
        lastOkTier = tier;
        anyOk = true;
      } catch {
        if (cancelled) break;
        // Tier failed; continue to the next candidate rather than aborting
        // the whole progression (fail-open).
      }
    }
    if (!cancelled) onSettled(lastOkTier, !anyOk);
  })();

  return {
    cancel() {
      cancelled = true;
      controller.abort?.abort();
    },
    promise,
  };
}
