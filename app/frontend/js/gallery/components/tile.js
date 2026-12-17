/**
 * Tile — one gallery tile with progressive rendering.
 *
 * Structure: <button class="gtile" data-key> [blurhash canvas] [img] [badges]
 * Paint order: blurhash/placeholder → thumb (verified load). Videos get a
 * poster + hover-play element.
 *
 * @module gallery/components/tile
 */

import { progressiveLoad, TIERS, effectiveTileStopAt } from '../core/resource-resolver.js';
import { debugState } from '../core/debug.js';

/**
 * @param {import('../core/model.js').GalleryItem} item
 * @param {{
 *   onSelect?: (key: string, modifiers: {ctrl: boolean, meta: boolean, shift: boolean}) => void,
 *   onActivate?: (key: string) => void,
 *   thumbStopAt?: number,
 * }} [options]
 * @returns {HTMLButtonElement & {gkey: string, updateMedia: (item) => void, destroy: () => void}}
 */
export function createTile(item, options = {}) {
  const { onSelect = () => {}, onActivate = () => {} } = options;
  // thumbStopAt is resolved at LOAD TIME per tile (debug thumbnails toggle
  // may change between tile creation and load).

  const el = /** @type {HTMLButtonElement} */ (document.createElement('button'));
  el.type = 'button';
  el.className = 'gtile' + (item.type === 'video' ? ' gtile-video' : '');
  el.dataset.key = item.key;
  el.setAttribute('aria-label', item.identity?.fileName || item.key);

  // Blurhash/placeholder layer. Always given a neutral base fill so a tile is
  // visible from the first frame even when no blurhash exists (large videos,
  // providers without one). Previously it stayed transparent until a blurhash
  // decoded, leaving an invisible — or on dark themes, black — tile.
  // The canvas takes the item's aspect ratio (capped at 32px) so whatever is
  // drawn into it — blurhash or a video poster — is not squashed before CSS
  // cover-fits it to the square tile.
  const ph = document.createElement('canvas');
  ph.className = 'gtile-placeholder';
  {
    const mw = item.media?.width, mh = item.media?.height;
    const ar = (mw && mh) ? mw / mh : 1;
    if (ar >= 1) { ph.width = 32; ph.height = Math.max(1, Math.round(32 / ar)); }
    else { ph.height = 32; ph.width = Math.max(1, Math.round(32 * ar)); }
  }
  el.appendChild(ph);

  /**
   * Neutral base fill for the placeholder canvas, read from the theme so it
   * is neither white-on-white nor black-on-black. Painted synchronously so
   * the tile occupies its slot from the first frame.
   */
  function paintPlaceholderBase() {
    const ctx = ph.getContext('2d');
    if (!ctx) return;
    const panel = getComputedStyle(document.documentElement).getPropertyValue('--glab-panel-muted').trim();
    ctx.clearRect(0, 0, ph.width, ph.height);
    ctx.fillStyle = panel || '#888';
    ctx.fillRect(0, 0, ph.width, ph.height);
    ph.classList.add('painted');
  }
  paintPlaceholderBase();

  // Main image
  const img = document.createElement('img');
  img.className = 'gtile-img';
  img.alt = '';
  img.loading = 'lazy';
  img.decoding = 'async';
  el.appendChild(img);

  // Video hover element (poster-only for Phase 1)
  /** @type {HTMLVideoElement|null} */
  let video = null;
  if (item.type === 'video') {
    video = document.createElement('video');
    video.className = 'gtile-video-el';
    video.preload = 'none';
    video.muted = true;
    video.loop = true;
    video.playsInline = true;
    const src = item.resources?.originals?.[0] || null;
    if (src) video.src = src;
    el.appendChild(video);
    el.addEventListener('mouseenter', () => video?.play().catch(() => {}));
    el.addEventListener('mouseleave', () => {
      if (video) {
        video.pause();
        video.currentTime = 0;
      }
    });
  }

  // Badges
  const badges = document.createElement('div');
  badges.className = 'gtile-badges';
  if (item.grouping?.memberCount && item.grouping.memberCount > 1) {
    const b = document.createElement('span');
    b.className = 'gtile-badge gtile-badge-variants';
    b.textContent = `1/${item.grouping.memberCount}`;
    badges.appendChild(b);
  }
  if (item.type === 'video') {
    const b = document.createElement('span');
    b.className = 'gtile-badge gtile-badge-video';
    b.textContent = '▶';
    badges.appendChild(b);
  }
  const err = document.createElement('span');
  err.className = 'gtile-badge gtile-badge-error';
  err.textContent = '⚠';
  badges.appendChild(err);
  el.appendChild(badges);

  // Selection indicator
  const sel = document.createElement('span');
  sel.className = 'gtile-selection';
  el.appendChild(sel);

  // Progressive load
  let loader = null;
  function startLoad(current) {
    loader?.cancel();
    img.classList.remove('loaded', 'error');
    el.classList.remove('gtile-error');
    // No blurhash but a poster exists (typical for video): the poster IS the
    // placeholder. Without this a video tile sat on the neutral base until its
    // thumbnail arrived, which for a large video reads as a black tile.
    if (!current.blurhash && current.video?.posterUrl) {
      paintPlaceholderImage(current.video.posterUrl);
    }
    loader = progressiveLoad(current, {
      stopAt: effectiveTileStopAt(),
      onUpgrade(tier, url, loadedImg) {
        if (tier === TIERS.BLURHASH && url) {
          paintBlurhash(url);
        } else if (tier >= TIERS.THUMB && loadedImg) {
          if (img.src !== url) img.src = url;
          img.classList.add('loaded');
          if (video && !video.poster && item.video?.posterUrl) video.poster = item.video.posterUrl;
        }
      },
      onSettled(finalTier, failed) {
        if (failed && finalTier === null) {
          img.classList.add('error');
          el.classList.add('gtile-error');
        }
      },
    });
  }

  function paintBlurhash(dataUrl) {
    const ctx = ph.getContext('2d');
    if (!ctx) return;
    const tmp = new Image();
    tmp.onload = () => {
      ctx.clearRect(0, 0, ph.width, ph.height);
      ctx.drawImage(tmp, 0, 0, ph.width, ph.height);
      ph.classList.add('painted');
    };
    tmp.src = dataUrl;
  }

  /** Draw an image URL (e.g. a video poster) into the placeholder layer. */
  function paintPlaceholderImage(url) {
    const tmp = new Image();
    tmp.onload = () => {
      const ctx = ph.getContext('2d');
      if (!ctx) return;
      ctx.clearRect(0, 0, ph.width, ph.height);
      ctx.drawImage(tmp, 0, 0, ph.width, ph.height);
      ph.classList.add('painted');
    };
    tmp.src = url;
  }

  startLoad(item);

  el.addEventListener('click', (ev) => {
    onSelect(item.key, { ctrl: ev.ctrlKey, meta: ev.metaKey, shift: ev.shiftKey });
  });
  el.addEventListener('dblclick', () => onActivate(item.key));

  /** @type {any} */
  const ext = el;
  ext.gkey = item.key;
  ext.updateMedia = startLoad;
  ext.destroy = () => loader?.cancel();
  return ext;
}
