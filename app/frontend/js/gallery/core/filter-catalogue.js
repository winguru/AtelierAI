/**
 * Filter catalogue — every server-side filter element the backend supports,
 * grouped into display categories for the Advanced Filters panel.
 *
 * This is the single source of truth for "what can I filter on". Each category
 * names the backend *term type* (the `type:` prefix of the unified filter DSL,
 * see `services/gallery_filter_service.py`) and how the UI offers its values:
 *
 * - `facet`   — a `/api/filters/facets` attribute whose values+counts populate
 *               the pills. Omit for categories with a hand-authored value list.
 * - `fixed`   — static value list (no facet): small enums and tri-state keys.
 * - `search`  — a text input with server-narrowed suggestions (large vocabularies
 *               such as artists, tags, checkpoints, LoRAs, collections).
 * - `prompt`  — free text (substring match on the generation prompt).
 * - `triState`— value cycles include → exclude → absent (the original gallery's
 *               tag/artist/collection interaction). `absent` is encoded as a
 *               `missing` key.
 *
 * @module gallery/core/filter-catalogue
 */

/**
 * @typedef {'pill'|'search'|'prompt'} ValueMode
 * @typedef {{label: string, value: string}} CatalogueValue
 * @typedef {{
 *   id: string,
 *   label: string,
 *   hint?: string,
 *   type: string,
 *   mode: ValueMode,
 *   facet?: string,
 *   fixed?: CatalogueValue[],
 *   triState?: boolean,
 *   missingKey?: string,
 *   placeholder?: string,
 * }} FilterCategory
 */

/** Term types the backend compiles from `included` / `excluded`. */
export const INCLUDED_TYPES = Object.freeze([
  'tag', 'artist', 'collection', 'model', 'source', 'software', 'mimetype',
  'feature', 'status', 'base_model', 'checkpoint', 'lora', 'prompt',
]);

const PG = { label: 'PG', value: 'pg' };
const PG13 = { label: 'PG13', value: 'pg13' };
const R = { label: 'R', value: 'r' };
const X = { label: 'X', value: 'x' };
const XXX = { label: 'XXX', value: 'xxx' };
const SAFE = { label: 'Safe', value: 'safe' };
const MATURE = { label: 'Mature', value: 'mature' };
const EXPLICIT = { label: 'Explicit', value: 'explicit' };

const STATUS_VALUES = Object.freeze([
  { label: 'CivitAI Deleted', value: 'civitai_deleted' },
  { label: 'No CivitAI Link', value: 'no_civitai_link' },
  { label: 'Duplicate Hash', value: 'duplicate_hash' },
  { label: 'Multi Resource', value: 'multi_resource' },
  { label: 'Corrupt Image', value: 'corrupt' },
  { label: 'Size Mismatch', value: 'size_mismatch' },
]);

/**
 * Data-extraction presence filters. Each is a tri-state (present / absent / off)
 * control. `present` compiles to the listed include term; `absent` to the
 * `missing` key. Only entries the backend actually supports are listed.
 */
const DATA_EXTRACTION = Object.freeze([
  { label: 'Artist', missingKey: 'artist', presentType: 'artist', presentValue: '*' },
  { label: 'Prompt', missingKey: 'prompt', presentType: 'prompt', presentValue: '*' },
  { label: 'Checkpoint', missingKey: 'checkpoint', presentType: 'resource_type', presentValue: 'checkpoint' },
  { label: 'LoRA', missingKey: 'lora', presentType: 'resource_type', presentValue: 'lora' },
  { label: 'NSFW Rating', missingKey: 'nsfw' },
  { label: 'Source URL', missingKey: 'source' },
  { label: 'EXIF Data', missingKey: 'exif' },
  { label: 'CivitAI Meta', missingKey: 'civitai_meta' },
  { label: 'A1111 Hires Upscale', missingKey: 'a1111_hires', feature: 'a1111_hires' },
  { label: 'A1111 Regional Prompter', missingKey: 'a1111_regional_prompter', feature: 'a1111_regional_prompter' },
  { label: 'A1111 ADetailer', missingKey: 'a1111_adetailer', feature: 'a1111_adetailer' },
]);

/**
 * The catalogue, in display order. Mirrors the original gallery's sections
 * (Generation Source, Hosting Source, MIME Type, NSFW Rating/Safety, Artist,
 * Tags, Collections, Data Extraction, Status) plus the CivitAI generation
 * attributes the backend indexed in 2026-12.
 *
 * @type {readonly FilterCategory[]}
 */
export const FILTER_CATEGORIES = Object.freeze([
  {
    id: 'base_model', label: 'Base Model', type: 'base_model', mode: 'search',
    facet: 'base_model', placeholder: 'Add base model filter',
    hint: 'SDXL, Pony, Illustrious, Flux…',
  },
  {
    id: 'checkpoint', label: 'Checkpoint', type: 'checkpoint', mode: 'search',
    facet: 'checkpoint', placeholder: 'Add checkpoint filter',
    hint: 'The main model used to generate the image.',
  },
  {
    id: 'lora', label: 'LoRA', type: 'lora', mode: 'search',
    facet: 'lora', placeholder: 'Add LoRA filter',
    hint: 'Any LoRA applied during generation.',
  },
  {
    id: 'resource_type', label: 'Resource Type', type: 'resource_type', mode: 'pill',
    facet: 'resource_type', hint: 'Kind of generation resource referenced.',
  },
  {
    id: 'prompt', label: 'Generation Prompt', type: 'prompt', mode: 'prompt',
    placeholder: 'Prompt contains…', hint: 'Case-insensitive substring of the prompt.',
  },
  {
    id: 'software', label: 'Generation Source', type: 'software', mode: 'pill',
    facet: 'software', hint: 'Best for a small fixed set like ComfyUI or A1111.',
  },
  {
    id: 'source', label: 'Hosting Source', type: 'source', mode: 'pill',
    facet: 'source', hint: 'Select one or more hosting sites.',
  },
  {
    id: 'mimetype', label: 'MIME Type', type: 'mimetype', mode: 'pill',
    facet: 'mimetype', hint: 'Useful for splitting stills from video assets.',
  },
  {
    id: 'nsfw_rating', label: 'NSFW Rating', type: 'nsfw', mode: 'pill',
    fixed: [PG, PG13, R, X, XXX], hidden: true, hint: 'Filter by granular rating labels.',
  },
  {
    id: 'nsfw_safety', label: 'NSFW Safety Level', type: 'nsfw_safety', mode: 'pill',
    fixed: [SAFE, MATURE, EXPLICIT], hidden: true, hint: 'Safe, mature, or explicit.',
  },
  {
    id: 'artist', label: 'Artist', type: 'artist', mode: 'search', triState: true,
    facet: 'artist', placeholder: 'Add artist filter', hint: 'Add one or more artists.',
  },
  {
    id: 'tag', label: 'Tags', type: 'tag', mode: 'search', triState: true,
    facet: 'tag', placeholder: 'Add tag filter', hint: 'Selected tags are combined together.',
  },
  {
    id: 'collection', label: 'Collections', type: 'collection', mode: 'search', triState: true,
    facet: 'collection', placeholder: 'Add collection filter', hint: 'Add one or more collection names.',
  },
  { id: 'data', label: 'Data Extraction', type: 'data', mode: 'fixed', hint: 'Filter by data presence or absence.' },
  { id: 'status', label: 'Status', type: 'status', mode: 'pill', fixed: STATUS_VALUES, hint: 'Filter by image status conditions.' },
]);

/** @returns {readonly CatalogueValue[]} */
export function dataExtractionEntries() {
  return DATA_EXTRACTION;
}

/** @type {readonly string[]} */
export const ALL_TERM_TYPES = Object.freeze([
  ...INCLUDED_TYPES, 'resource_type', 'nsfw', 'nsfw_safety',
]);

/**
 * Compile the catalogue's generic `terms` state into the backend's nested
 * filter dicts (`{included: {type: [values]}}`). Pure function; used by the
 * local-library provider.
 *
 * @param {Object<string, {include?: string[], exclude?: string[], missing?: string[]}>} terms
 * @param {Object<string, {include?: string[], exclude?: string[], missing?: string[]}>} [extra]
 * @returns {{included: Object<string, string[]>, excluded: Object<string, string[]>, hidden: Object<string, string[]>, missing: string[]}}
 */
export function compileTerms(terms, extra = {}) {
  /** @type {Object<string, string[]>} */
  const included = {};
  /** @type {Object<string, string[]>} */
  const excluded = {};
  /** @type {Object<string, string[]>} */
  const hidden = {};
  /** @type {string[]} */
  const missing = [];

  /**
   * @param {string} type
   * @param {string[]} values
   * @param {'include'|'exclude'|'hidden'} bucket
   */
  const add = (type, values, bucket) => {
    if (!values || !values.length) return;
    const target = bucket === 'include' ? included : bucket === 'exclude' ? excluded : hidden;
    const list = target[type] || (target[type] = []);
    for (const v of values) if (v && !list.includes(v)) list.push(v);
  };

  for (const [type, entry] of Object.entries(terms || {})) {
    add(type, entry.include, 'include');
    add(type, entry.exclude, 'exclude');
    // Advanced Filters NSFW pills write `hidden` (server-hidden strategy).
    add(type, entry.hidden, 'hidden');
    for (const m of entry.missing || []) if (!missing.includes(m)) missing.push(m);
  }
  for (const [type, entry] of Object.entries(extra || {})) {
    add(type, entry.include, 'include');
    add(type, entry.exclude, 'exclude');
    add(type, entry.hidden, 'hidden');
    for (const m of entry.missing || []) if (!missing.includes(m)) missing.push(m);
  }
  return { included, excluded, hidden, missing };
}

/**
 * Count active filter values (for the "N active filters" summary pill).
 * @param {Object<string, {include?: string[], exclude?: string[], missing?: string[]}>} terms
 * @returns {number}
 */
export function countActiveTerms(terms) {
  let n = 0;
  for (const entry of Object.values(terms || {})) {
    n += (entry.include || []).length + (entry.exclude || []).length
      + (entry.hidden || []).length + (entry.missing || []).length;
  }
  return n;
}

/**
 * Serialize `terms` to a compact URL string: `type:mode:value;type:mode:value`.
 * Values may contain commas/colons/spaces, so they are individually
 * `encodeURIComponent`d; `;` and `=` never appear unencoded in a value.
 *
 * @param {Object<string, {include?: string[], exclude?: string[], hidden?: string[], missing?: string[]}>} terms
 * @returns {string}
 */
export function serializeTerms(terms) {
  /** @type {string[]} */
  const parts = [];
  for (const [type, entry] of Object.entries(terms || {})) {
    for (const v of entry.include || []) parts.push(`${type}=i:${encodeURIComponent(v)}`);
    for (const v of entry.exclude || []) parts.push(`${type}=x:${encodeURIComponent(v)}`);
    for (const v of entry.hidden || []) parts.push(`${type}=h:${encodeURIComponent(v)}`);
    for (const v of entry.missing || []) parts.push(`${type}=m:${encodeURIComponent(v)}`);
  }
  return parts.join(';');
}

/**
 * Inverse of {@link serializeTerms}. Malformed parts are skipped.
 * @param {string} raw
 * @returns {Object<string, {include?: string[], exclude?: string[], hidden?: string[], missing?: string[]}>}
 */
export function parseTerms(raw) {
  /** @type {Object<string, {include?: string[], exclude?: string[], hidden?: string[], missing?: string[]}>} */
  const terms = {};
  if (!raw) return terms;
  for (const part of String(raw).split(';')) {
    const eq = part.indexOf('=');
    if (eq < 0) continue;
    const type = part.slice(0, eq).trim();
    const rest = part.slice(eq + 1);
    const mode = rest.slice(0, 2);
    const value = decodeURIComponent(rest.slice(2));
    if (!type || !value) continue;
    const entry = terms[type] || (terms[type] = {});
    if (mode === 'i:') (entry.include || (entry.include = [])).push(value);
    else if (mode === 'x:') (entry.exclude || (entry.exclude = [])).push(value);
    else if (mode === 'h:') (entry.hidden || (entry.hidden = [])).push(value);
    else if (mode === 'm:') (entry.missing || (entry.missing = [])).push(value);
  }
  return terms;
}
