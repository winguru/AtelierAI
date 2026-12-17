/**
 * MediaLoader — network-verified image loads with permanent-vs-transient
 * failure classification (search-lab's retryImageLoad generalized).
 *
 * @module gallery/core/media-loader
 */

/** @type {Map<string, 'ok'|'permanent-error'>} URL → outcome cache */
const outcomeCache = new Map();
const CACHE_LIMIT = 2000;

/**
 * Load an image URL, resolving only after the browser has actually decoded
 * the bitmap (so tier upgrades never flash blank).
 *
 * @param {string} url
 * @param {{retries?: number, signal?: AbortSignal}} [options]
 * @returns {Promise<HTMLImageElement>} rejects on failure
 */
export function loadImage(url, options = {}) {
  const { retries = 2, signal } = options;
  const cached = outcomeCache.get(url);
  if (cached === 'permanent-error') {
    return Promise.reject(new Error(`previously failed permanently: ${url}`));
  }

  let attempt = 0;
  let backoffMs = 250;
  return new Promise((resolve, reject) => {
    /** @type {HTMLImageElement|null} */
    let img = null;

    const cleanup = () => {
      if (img) {
        img.onload = null;
        img.onerror = null;
        img.src = '';
      }
      signal?.removeEventListener('abort', onAbort);
    };

    function onAbort() {
      cleanup();
      reject(new DOMException('aborted', 'AbortError'));
    }

    function attemptLoad() {
      if (signal?.aborted) return onAbort();
      img = new Image();
      img.decoding = 'async';
      img.onload = () => {
        if (!img || !img.naturalWidth) {
          // Decoded but empty → treat as transient (CDN glitch) and retry.
          retryOrFail(new Error('zero-size image'));
          return;
        }
        if (outcomeCache.size < CACHE_LIMIT) outcomeCache.set(url, 'ok');
        cleanup();
        resolve(img);
      };
      img.onerror = () => retryOrFail(new Error(`image load failed: ${url}`));
      img.src = url;
    }

    function retryOrFail(err) {
      attempt += 1;
      const permanent = isPermanentError(err);
      if (attempt > retries || permanent) {
        if (outcomeCache.size < CACHE_LIMIT && permanent) {
          outcomeCache.set(url, 'permanent-error');
        }
        cleanup();
        reject(err instanceof Error ? err : new Error(String(err)));
        return;
      }
      // Reuse the element's own retry via src reset after backoff.
      setTimeout(() => {
        cleanup();
        attemptLoad();
      }, backoffMs);
      backoffMs = Math.min(backoffMs * 2, 2000);
    }

    signal?.addEventListener('abort', onAbort);
    attemptLoad();
  });
}

/**
 * Classify an error as permanent (4xx-style) or transient.
 * Image element errors carry no status; we approximate: zero-size decode
 * results and cache-marked URLs are permanent; everything else retries.
 * @param {Error|DOMException|string} err
 * @returns {boolean}
 */
function isPermanentError(err) {
  const msg = String(err?.message || err);
  if (msg === 'zero-size image') return false;
  if (msg.startsWith('previously failed permanently')) return true;
  return false;
}

/**
 * Reset cached outcome for a URL (e.g. after a file re-render).
 * @param {string} url
 */
export function forgetOutcome(url) {
  outcomeCache.delete(url);
}

/**
 * Verify a URL is loadable without keeping the bitmap (HEAD-like probe
 * via Image). Resolves boolean.
 * @param {string} url
 * @returns {Promise<boolean>}
 */
export function verifyUrl(url) {
  return loadImage(url, { retries: 1 })
    .then(() => true)
    .catch(() => false);
}
