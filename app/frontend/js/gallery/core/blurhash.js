/**
 * BlurHash decoding — THE one decoder.
 *
 * Spec-conformant implementation (verified against the proven
 * `vendor/blurhash-decode.js` decoder). Two common spec traps fixed here
 * after live testing:
 *
 *   1. AC values (2 base83 chars, max 6889) encode THREE quantized values
 *      0–18 in base 19: qR = floor(v / 361), qG = floor(v / 19) % 19,
 *      qB = v % 19. They are NOT a packed 24-bit integer — bit-shifting them
 *      reads zeros and produces the same abstract blob for every hash.
 *   2. Hash length must be exactly 4 + 2 * (nx * ny) after the 6-char header,
 *      or the hash is malformed and must be rejected (never decoded to
 *      garbage).
 *
 * Invalid/empty hashes return null (fail-open: callers paint the plain
 * placeholder gradient instead).
 *
 * @module gallery/core/blurhash
 */

const CHARS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz#$%*+,-.:;=?@[]^_{|}~';

function decode83(str, from, to) {
  let value = 0;
  for (let i = from; i < to; i++) {
    const idx = CHARS.indexOf(str[i]);
    if (idx === -1) throw new Error(`invalid base83 char: ${str[i]}`);
    value = value * 83 + idx;
  }
  return value;
}

function sRGBToLinear(value) {
  const v = value / 255;
  return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
}

function linearToSRGB(value) {
  const v = Math.max(0, Math.min(1, value));
  return v <= 0.0031308
    ? Math.round(v * 12.92 * 255 + 0.5)
    : Math.round((1.055 * Math.pow(v, 1.0 / 2.4) - 0.055) * 255 + 0.5);
}

function signPow(val, exp) {
  return Math.sign(val) * Math.pow(Math.abs(val), exp);
}

/** @type {Map<string, string|null>} data-URL cache keyed by hash+size */
const cache = new Map();
const CACHE_LIMIT = 600;

/**
 * Decode a blurhash into RGBA pixels.
 * @param {string|null} hash
 * @param {number} width
 * @param {number} height
 * @returns {Uint8ClampedArray|null}
 */
export function decodeBlurHash(hash, width, height) {
  const code = String(hash || '').trim();
  if (code.length < 6) return null;
  try {
    const sizeFlag = decode83(code, 0, 1);
    const sizeX = (sizeFlag % 9) + 1;
    const sizeY = Math.floor(sizeFlag / 9) + 1;
    const quantizedMaxValue = decode83(code, 1, 2);
    const maxValue = (quantizedMaxValue + 1) / 166;

    // Malformed hash (wrong length for the declared component grid) → reject
    // instead of decoding garbage.
    if (code.length !== 4 + 2 * (sizeX * sizeY)) return null;

    /** Flat array of [r,g,b] linear colors, row-major (ny rows × nx cols). */
    const colors = [];
    let pos = 2;
    for (let j = 0; j < sizeY; j++) {
      for (let i = 0; i < sizeX; i++) {
        if (i === 0 && j === 0) {
          const dcValue = decode83(code, pos, pos + 4);
          colors.push([
            sRGBToLinear((dcValue >> 16) & 255),
            sRGBToLinear((dcValue >> 8) & 255),
            sRGBToLinear(dcValue & 255),
          ]);
          pos += 4;
        } else {
          const acValue = decode83(code, pos, pos + 2);
          // Spec: 3 quantized values 0–18 in base 19 (NOT a packed int).
          const qR = Math.floor(acValue / (19 * 19));
          const qG = Math.floor(acValue / 19) % 19;
          const qB = acValue % 19;
          colors.push([
            signPow((qR - 9) / 9, 2) * maxValue,
            signPow((qG - 9) / 9, 2) * maxValue,
            signPow((qB - 9) / 9, 2) * maxValue,
          ]);
          pos += 2;
        }
      }
    }

    const pixels = new Uint8ClampedArray(width * height * 4);
    for (let y = 0; y < height; y++) {
      for (let x = 0; x < width; x++) {
        let r = 0;
        let g = 0;
        let b = 0;
        for (let j = 0; j < sizeY; j++) {
          for (let i = 0; i < sizeX; i++) {
            const basis = Math.cos((Math.PI * x * i) / width) * Math.cos((Math.PI * y * j) / height);
            const color = colors[j * sizeX + i];
            r += color[0] * basis;
            g += color[1] * basis;
            b += color[2] * basis;
          }
        }
        const o = (y * width + x) * 4;
        pixels[o] = linearToSRGB(r);
        pixels[o + 1] = linearToSRGB(g);
        pixels[o + 2] = linearToSRGB(b);
        pixels[o + 3] = 255;
      }
    }
    return pixels;
  } catch {
    return null;
  }
}

/**
 * Decode a blurhash to a small data-URL (cached).
 *
 * The canvas is sized to the item's aspect ratio (w/h derived from the
 * longest side = size) so the placeholder matches the thumbnail's
 * object-fit: cover geometry — a square decode of a non-square image
 * squashes the placeholder and it stops resembling the image.
 *
 * @param {string|null} hash
 * @param {number} [size=32] longest-side target
 * @param {{width?: number|null, height?: number|null}} [dims] item dimensions
 * @returns {string|null}
 */
export function blurhashToDataURL(hash, size = 32, dims) {
  const code = String(hash || '').trim();
  if (!code) return null;
  const w = Number(dims?.width) || 0;
  const h = Number(dims?.height) || 0;
  const ratio = w > 0 && h > 0 ? w / h : 1;
  let cw = size;
  let ch = size;
  if (ratio >= 1) ch = Math.max(2, Math.round(size / ratio));
  else cw = Math.max(2, Math.round(size * ratio));
  const cacheKey = `${cw}x${ch}:${code}`;
  if (cache.has(cacheKey)) return cache.get(cacheKey) ?? null;

  const pixels = decodeBlurHash(code, cw, ch);
  if (!pixels) {
    if (cache.size < CACHE_LIMIT) cache.set(cacheKey, null);
    return null;
  }
  const canvas = document.createElement('canvas');
  canvas.width = cw;
  canvas.height = ch;
  const ctx = canvas.getContext('2d');
  if (!ctx) return null;
  const imageData = new ImageData(pixels, cw, ch);
  ctx.putImageData(imageData, 0, 0);
  const url = canvas.toDataURL('image/png');
  if (cache.size < CACHE_LIMIT) cache.set(cacheKey, url);
  return url;
}
