/**
 * Fullscreen — lightbox with tiered progressive loading.
 *
 * Generalizes search-lab's `_setFullscreenImage`: placeholder → thumb →
 * original with network-verified upgrades and generation counters
 * preventing cross-navigation races.
 *
 * @module gallery/components/fullscreen
 */

import { progressiveLoad, bestUrl, TIERS } from '../core/resource-resolver.js';
import { loadImage } from '../core/media-loader.js';

/**
 * Grace window for lower-tier reveals in fullscreen (ms). A thumb that
 * immediately upgrades reads as a double-flash, so it is held this long;
 * originals bypass the window entirely (see onUpgrade). With the neighbor
 * prefetch the original is usually cache-served and paints in ~10-25ms,
 * so this only ever gates genuinely slow resources.
 */
const FULLSCREEN_REVEAL_DELAY_MS = 150;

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
  /** In-flight neighbor prefetch (AbortController); only the latest lives. */
  let prefetchImage = null;
  /**
   * Reveal grace window state. `revealTimer` holds the hidden-period timer;
   * `pendingReveal` is the newest tier URL that arrived inside the window —
   * the timer reveals whichever upgrade landed last (the original normally
   * beats the timer, so the thumb is never shown at all).
   */
  let revealTimer = null;
  let pendingReveal = null;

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

    // Selected state drives the orange outline around the media (the small ✓
    // in the counter alone is easy to miss when the grid is hidden).
    overlay.classList.toggle('is-selected', !!position.selected);
    counterEl.textContent = `${position.index + 1} / ${position.total}${position.selected ? ' ✓' : ''}`;
    nameEl.textContent = item.identity?.fileName || item.key;

    loader?.cancel();
    if (revealTimer) { clearTimeout(revealTimer); revealTimer = null; }
    pendingReveal = null;
    img.classList.remove('loaded');
    placeholder.style.backgroundImage = '';
    tierEl.textContent = 'placeholder';

    if (item.type === 'video') {
      img.classList.add('hidden');
      // Release any previously shown image so it cannot flash back.
      img.removeAttribute('src');
      img.classList.remove('loaded');
      video.classList.remove('hidden');
      const src = item.resources?.originals?.[0] || null;
      if (src && video.src !== new URL(src, location.href).href) video.src = src;
      // Clear first: a video without a poster must not inherit the last one.
      video.removeAttribute('poster');
      if (item.video?.posterUrl) video.poster = item.video.posterUrl;
      tierEl.textContent = 'video';
      // Autoplay. `muted` is deliberately NOT touched: it lives on this one
      // persistent element, so the user's choice via the native controls
      // carries from video to video. If the browser refuses unmuted autoplay
      // (no prior interaction / strict policy), fall back to muted playback
      // rather than showing a frozen first frame.
      autoplay(gen);
      return;
    }

    // Image branch: tear the video down fully. Hiding it alone left a paused,
    // source-bearing <video> in the DOM that stayed laid out next to the image.
    video.classList.add('hidden');
    video.pause?.();
    video.removeAttribute('src');
    video.removeAttribute('poster');
    // load() flushes the detached source so the element releases its decoder.
    try { video.load(); } catch { /* not critical */ }
    img.classList.remove('hidden');

    loader = progressiveLoad(item, {
      stopAt: TIERS.ORIGINAL,
      onUpgrade(tier, url, loadedImg) {
        if (gen !== generation) return; // stale navigation — drop
        if (tier === TIERS.BLURHASH && url) {
          placeholder.style.backgroundImage = `url("${url}")`;
        } else if (tier >= TIERS.THUMB) {
          // Flash suppression gates only the LOWER tiers: a thumb that
          // immediately upgrades reads as a double-flash, so it waits out a
          // short grace window (slower resources keep progressive behavior
          // when the window elapses first). The ORIGINAL paints immediately
          // — with the neighbor prefetch it is usually already in cache, so
          // the reveal is instant rather than timer-bound.
          if (tier >= TIERS.ORIGINAL) {
            if (revealTimer) { clearTimeout(revealTimer); revealTimer = null; }
            pendingReveal = null;
            if (img.src !== url) img.src = url;
            img.classList.add('loaded');
            tierEl.textContent = tierName(tier);
            return;
          }
          // A later-but-worse tier never displaces an already-received
          // better one (e.g. cached original arriving before the thumb).
          if (pendingReveal && pendingReveal.tier > tier) {
            tierEl.textContent = tierName(pendingReveal.tier);
            return;
          }
          pendingReveal = { tier, url };
          if (!revealTimer) {
            revealTimer = setTimeout(() => {
              revealTimer = null;
              const current = pendingReveal;
              pendingReveal = null;
              if (gen !== generation || !current) return; // navigated away
              if (img.src !== current.url) img.src = current.url;
              img.classList.add('loaded');
              tierEl.textContent = tierName(current.tier);
            }, FULLSCREEN_REVEAL_DELAY_MS);
          }
        }
      },
      onSettled(finalTier, failed) {
        if (gen !== generation) return;
        if (failed && finalTier === null) tierEl.textContent = 'load failed';
        else if (finalTier) tierEl.textContent = tierName(finalTier);
      },
    });
  }

  /**
   * Start playback of the current video.
   *
   * Tries to honour the user's current mute state. Browsers block autoplay
   * with sound until the page has been interacted with (and some block it
   * outright), in which case we mute and retry so the video still plays.
   * On success nothing about `muted` is changed, so an unmuted video stays
   * unmuted for the next one — the user's setting persists across items.
   *
   * @param {number} gen generation this play belongs to
   */
  function autoplay(gen) {
    const start = () => {
      if (gen !== generation || !open) return; // navigated away meanwhile
      const wasMuted = video.muted;
      const attempt = video.play();
      if (!attempt || typeof attempt.catch !== 'function') return;
      attempt.catch((err) => {
        if (gen !== generation || !open) return;
        // Not an autoplay-policy rejection (e.g. aborted by navigation).
        if (err?.name !== 'NotAllowedError') return;
        if (wasMuted) return; // already muted and still refused — leave it
        video.muted = true;
        video.play().catch(() => {});
      });
    };
    // A source that is still loading will reject play(); wait for it.
    if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) { start(); return; }
    // Otherwise wait for the first frame. An AbortController lets both
    // listeners expire together, whichever fires first.
    const waiter = new AbortController();
    const opts = { once: true, signal: waiter.signal };
    video.addEventListener('loadeddata', () => { waiter.abort(); start(); }, opts);
    // Without this, a source that fails to load would leave the listener pending.
    video.addEventListener('error', () => waiter.abort(), opts);
  }

  function close() {
    if (!open) return;
    open = false;
    generation += 1;
    loader?.cancel();
    if (revealTimer) { clearTimeout(revealTimer); revealTimer = null; }
    pendingReveal = null;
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

  /**
   * Warm the HTTP cache for an item's best display URL (triple-buffer style).
   * Called for the neighbor in the travel direction right after a show(), so
   * the next show() finds its original already in cache and its grace-window
   * reveal paints instantly. Purely opportunistic: failures are ignored, the
   * next show() simply loads normally. Bounded: only the most recent
   * prefetch is kept alive.
   */
  function prefetch(item) {
    if (!item || item.type === 'video') return;
    prefetchImage?.abort?.();
    const url = bestUrl(item, { stopAt: TIERS.ORIGINAL });
    if (!url) return;
    const controller = new AbortController();
    prefetchImage = controller;
    loadImage(url, { signal: controller.signal, retries: 0 })
      .catch(() => {}) // prefetch is best-effort; show() re-loads on demand
      .finally(() => {
        if (prefetchImage === controller) prefetchImage = null;
      });
  }

  function updateMetadata(item, position) {
    if (!open) return;
    overlay.classList.toggle('is-selected', !!position.selected);
    counterEl.textContent = `${position.index + 1} / ${position.total}${position.selected ? ' ✓' : ''}`;
    nameEl.textContent = item.identity?.fileName || item.key;
  }

  return { show, close, isOpen, updateMetadata, prefetch };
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
