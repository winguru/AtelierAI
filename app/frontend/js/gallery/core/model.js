/**
 * GalleryItem model + normalization helpers (JSDoc-typed, DOM-free).
 *
 * The canonical shape every provider normalizes into. See
 * app/docs/plans/UNIFIED_GALLERY_FRAMEWORK_PLAN.md §4.
 *
 * @module gallery/core/model
 */

/**
 * @typedef {Object} ResourceSet
 * @property {string}  [placeholder]      1–4px data-URL or CSS gradient; always first paint
 * @property {string}  [blurhash]         blurhash code (decoded to data-URL by the resolver)
 * @property {string}  [thumb]            256px local WebP or CDN 450px tier
 * @property {string}  [preview]          intermediate-quality render (optional)
 * @property {string[]} originals         full-quality resources
 * @property {string}  [transientRemote]  remote URL for progressive preview only; never authoritative
 */

/**
 * @typedef {Object} GalleryItem
 * @property {string} key               stable unique key within collection
 * @property {string} collectionId       owning collection
 * @property {'image'|'video'} type
 * @property {Object} identity           { fileHash, fileName, originalName, sourceSite, sourceUrl, civitaiImageId?, civitaiPostId? }
 * @property {Object} media              { width, height, aspectRatio, mimetype, fileSize, duration? }
 * @property {ResourceSet} resources
 * @property {string} [blurhash]
 * @property {Object} [video]            { posterUrl?, animatedThumbUrl?, duration?, hasAudio? }
 * @property {string} status             'available'|'remote'|'archived'|'placeholder'|'deleted'|'corrupt'
 * @property {Object} provenance         { origin, originDetail?, importedAt?, capturedAt? }
 * @property {Object} dates              { created?, modified?, added?, published? }
 * @property {Object} nsfw               { rating?, safetyClass?, userRating?, userSafetyClass? }
 * @property {Object} tags               { civitai: [], danbooru: [], prompt: [], user: [], negative: [] }
 * @property {Object} attributes         provider-declared rich extension namespace
 * @property {Object} [grouping]         { groupKey, groupId?, role?, label?, memberCount }
 * @property {Array<Object>} [variants]  variant sub-items (same shape minus variants)
 */

/** Video mime prefixes and file suffixes for type detection. */
const VIDEO_MIME_PREFIXES = ['video/'];
const VIDEO_SUFFIXES = new Set(['.mp4', '.webm', '.mov', '.mkv']);

/**
 * Detect whether a mime type or filename indicates a video asset.
 * @param {string|null} [mimetype]
 * @param {string|null} [fileName]
 * @returns {'image'|'video'}
 */
export function detectType(mimetype, fileName) {
  const mime = String(mimetype || '').toLowerCase();
  if (VIDEO_MIME_PREFIXES.some((p) => mime.startsWith(p))) return 'video';
  const name = String(fileName || '').toLowerCase();
  const dot = name.lastIndexOf('.');
  if (dot >= 0 && VIDEO_SUFFIXES.has(name.slice(dot))) return 'video';
  return 'image';
}

/**
 * Compute aspect ratio from dimensions (0 when unknown).
 * @param {number|null|undefined} width
 * @param {number|null|undefined} height
 * @returns {number}
 */
export function aspectRatio(width, height) {
  const w = Number(width) || 0;
  const h = Number(height) || 0;
  return w > 0 && h > 0 ? w / h : 0;
}

/**
 * Create an empty-but-valid ResourceSet.
 * @returns {ResourceSet}
 */
export function emptyResources() {
  return { originals: [] };
}

/**
 * Build a GalleryItem from a loose provider payload, filling defaults so
 * every item in the framework carries the full standard base set.
 *
 * @param {Partial<GalleryItem> & Record<string, any>} raw
 * @returns {GalleryItem}
 */
export function normalizeItem(raw) {
  const item = {
    key: String(raw.key ?? ''),
    collectionId: String(raw.collectionId ?? ''),
    type: raw.type === 'video' ? 'video' : detectType(raw.mimetype ?? raw.media?.mimetype, raw.identity?.fileName ?? raw.fileName),
    identity: {
      fileHash: raw.identity?.fileHash ?? raw.fileHash ?? null,
      fileName: raw.identity?.fileName ?? raw.fileName ?? null,
      originalName: raw.identity?.originalName ?? raw.originalFileName ?? null,
      sourceSite: raw.identity?.sourceSite ?? raw.sourceSite ?? null,
      sourceUrl: raw.identity?.sourceUrl ?? raw.sourceUrl ?? null,
      civitaiImageId: raw.identity?.civitaiImageId ?? raw.civitaiImageId ?? null,
      civitaiPostId: raw.identity?.civitaiPostId ?? raw.civitaiPostId ?? null,
    },
    media: {
      width: Number(raw.media?.width ?? raw.width) || 0,
      height: Number(raw.media?.height ?? raw.height) || 0,
      aspectRatio: 0,
      mimetype: raw.media?.mimetype ?? raw.mimetype ?? null,
      fileSize: Number(raw.media?.fileSize ?? raw.fileSize) || 0,
      duration: raw.media?.duration ?? raw.duration ?? null,
    },
    resources: raw.resources ?? emptyResources(),
    blurhash: raw.blurhash ?? null,
    video: raw.video ?? null,
    status: raw.status ?? 'available',
    provenance: raw.provenance ?? { origin: raw.origin ?? 'library' },
    dates: raw.dates ?? {
      created: raw.dateCreated ?? null,
      modified: raw.dateModified ?? null,
      added: raw.dateAdded ?? null,
    },
    nsfw: raw.nsfw ?? { rating: raw.nsfwRating ?? null },
    tags: raw.tags ?? {
      civitai: [],
      danbooru: [],
      prompt: [],
      user: [],
      negative: [],
    },
    attributes: raw.attributes ?? {},
  };
  item.media.aspectRatio = raw.media?.aspectRatio || aspectRatio(item.media.width, item.media.height);
  if (raw.grouping) item.grouping = raw.grouping;
  if (raw.variants) item.variants = raw.variants;
  if (item.resources.originals === undefined) item.resources.originals = [];
  return item;
}
