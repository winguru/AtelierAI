/**
 * Fullscreen — lightbox with tiered progressive loading.
 *
 * Generalizes search-lab's `_setFullscreenImage`: placeholder → thumb →
 * original with network-verified upgrades and generation counters
 * preventing cross-navigation races.
 *
 * @module gallery/components/fullscreen
 */

import { progressiveLoad, TIERS } from '../core/resource-resolver.js';

/**
 * @param {HTMLElement} [mount] host for the overlay (creates its own
 *   element appended to body when omitted — never wipes the host)
 * @param {{
 *   onNavigate?: (delta: number) => void,
 *   onClose?: () => void,
 *   onToggleSelect?: () => void,
 * }} [options]
 */
export function createFullscreen(mount, options = {}) {
  const { onNavigate = () => {}, onClose = () => {}, onToggleSelect = () => {} } = options;

  // Own element, appended to document.body (position: fixed overlay).
  // Never write innerHTML on a page-provided host.
  const host = document.createElement('div');
  host.innerHTML = `
    <div class="gfullscreen hidden" id="gfullscreen">
      <div class="gfullscreen-media">
        <img class="gfullscreen-img" alt="">
        <video class="gfullscreen-video hidden" controls muted loop playsinline></video>
        <div class="gfullscreen-placeholder"></div>
      </div>
      <div class="gfullscreen-info">
        <span class="gfullscreen-counter"></span>
        <span class="gfullscreen-tier"></span>
        <span class="gfullscreen-name"></span>
      </div>
      <button class="gfullscreen-close" type="button" aria-label="Close">✕</button>
      <button class="gfullscreen-nav gfullscreen-nav-prev" type="button" aria-label="Previous">❮</button>
      <button class="gfullscreen-nav gfullscreen-nav-next" type="button" aria-label="Next">❯</button>
    </div>
  `;
  const mountEl = mount ?? document.body;
  mountEl.appendChild(host);

  const overlay = /** @type {HTMLElement} */ (host.querySelector('.gfullscreen'));
  const img = /** @type {HTMLImageElement} */ (host.querySelector('.gfullscreen-img'));
  const video = /** @type {HTMLVideoElement} */ (host.querySelector('.gfullscreen-video'));
  const placeholder = /** @type {HTMLElement} */ (host.querySelector('.gfullscreen-placeholder'));
  const counterEl = /** @type {HTMLElement} */ (host.querySelector('.gfullscreen-counter'));
  const tierEl = /** @type {HTMLElement} */ (host.querySelector('.gfullscreen-tier'));
  const nameEl = /** @type {HTMLElement} */ (host.querySelector('.gfullscreen-name'));

  let open = false;
  let loader = null;
  /** Generation counter: navigation bumps it; stale upgrades dropped. */
  let generation = 0;

  overlay.querySelector('.gfullscreen-close')?.addEventListener('click', close);
  overlay.querySelector('.gfullscreen-nav-prev')?.addEventListener('click', () => onNavigate(-1));
  overlay.querySelector('.gfullscreen-nav-next')?.addEventListener('click', () => onNavigate(1));

  /**
   * Show an item with tiered progression.
   * @param {import('../core/model.js').GalleryItem} item
   * @param {{index: number, total: number, selected: boolean}} position
   */
  function show(item, position) {
    generation += 1;
    const gen = generation;
    open = true;
    overlay.classList.remove('hidden');
    document.body.classList.add('gfullscreen-open');

    counterEl.textContent = `${position.index + 1} / ${position.total}${position.selected ? ' ✓' : ''}`;
    nameEl.textContent = item.identity?.fileName || item.key;

    loader?.cancel();
    img.classList.remove('loaded');
    placeholder.style.backgroundImage = '';
    tierEl.textContent = 'placeholder';

    if (item.type === 'video') {
      img.classList.add('hidden');
      video.classList.remove('hidden');
      const src = item.resources?.originals?.[0] || null;
      if (src && video.src !== new URL(src, location.href).href) video.src = src;
      if (item.video?.posterUrl) video.poster = item.video.posterUrl;
      tierEl.textContent = 'video';
      return;
    }

    video.classList.add('hidden');
    video.pause?.();
    img.classList.remove('hidden');

    loader = progressiveLoad(item, {
      stopAt: TIERS.ORIGINAL,
      onUpgrade(tier, url, loadedImg) {
        if (gen !== generation) return; // stale navigation — drop
        if (tier === TIERS.BLURHASH && url) {
          placeholder.style.backgroundImage = `url("${url}")`;
        } else if (tier >= TIERS.THUMB) {
          if (img.src !== url) img.src = url;
          img.classList.add('loaded');
          tierEl.textContent = tierName(tier);
        }
      },
      onSettled(finalTier, failed) {
        if (gen !== generation) return;
        if (failed && finalTier === null) tierEl.textContent = 'load failed';
        else if (finalTier) tierEl.textContent = tierName(finalTier);
      },
    });
  }

  function close() {
    if (!open) return;
    open = false;
    generation += 1;
    loader?.cancel();
    overlay.classList.add('hidden');
    document.body.classList.remove('gfullscreen-open');
    video.pause?.();
    video.removeAttribute('src');
    img.removeAttribute('src');
    onClose();
  }

  function isOpen() {
    return open;
  }

  return { show, close, isOpen };
}

/**
 * @param {number} tier
 */
function tierName(tier) {
  switch (tier) {
    case TIERS.BLURHASH: return 'blurhash';
    case TIERS.THUMB: return 'thumb';
    case TIERS.PREVIEW: return 'preview';
    case TIERS.ORIGINAL: return 'original';
    default: return 'placeholder';
  }
}
