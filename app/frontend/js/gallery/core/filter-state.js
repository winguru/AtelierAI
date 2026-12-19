/**
 * FilterState — canonical, serializable filter/sort/grouping state.
 *
 * Serializable to URL params (search-lab persistence pattern) and to the
 * backend's unified filter DSL (included/excluded/hidden/missing terms).
 * Signature() guards stale in-flight responses and prefetch reuse
 * (main.js filter-signature pattern).
 *
 * @module gallery/core/filter-state
 */

import { parseTerms, serializeTerms } from './filter-catalogue.js';

/**
 * Sort options. `value` maps to the backend ImagePageSpec sort literal.
 * - date_added: id insertion order (library add time)
 * - date_created / date_modified: filesystem stat times (import time)
 * - metadata_created: true creation/publication date from image metadata
 *   (envelope retention — populated for civitai images with evidence)
 */
export const SORT_OPTIONS = Object.freeze([
  { value: 'date_added', label: 'Date added' },
  { value: 'metadata_created', label: 'Date created (metadata)' },
  { value: 'date_created', label: 'File created (disk)' },
  { value: 'date_modified', label: 'File modified (disk)' },
  { value: 'file_size', label: 'File size' },
  { value: 'file_hash', label: 'Hash' },
  { value: 'civitai_image_id', label: 'Image ID (CivitAI)' },
  { value: 'civitai_post_id', label: 'Post (grouping)' },
  { value: 'artist', label: 'Artist' },
  { value: 'random', label: 'Random' },
]);

export const GROUPING_MODES = Object.freeze([
  { value: 'none', label: 'Flat' },
  { value: 'variants', label: 'Variants' },
  { value: 'identical', label: 'Identical' },
  { value: 'post', label: 'Same post' },
]);

export class FilterState {
  constructor(initial = {}) {
    /** Free-text search. @type {string} */
    this.search = initial.search ?? '';
    /** Tag terms to include. @type {string[]} */
    this.includedTags = initial.includedTags ?? [];
    /** Tag terms to exclude. @type {string[]} */
    this.excludedTags = initial.excludedTags ?? [];
    /** NSFW max level: 'safe' | 'mature' | 'explicit'. @type {string} */
    this.nsfwMax = initial.nsfwMax ?? 'explicit';
    /** Hide client-side: seen/saved/etc (provider-dependent). @type {Object<string, boolean>} */
    this.hide = { ...(initial.hide ?? {}) };
    /** @type {string} */
    this.sort = initial.sort ?? 'date_added';
    /** @type {'asc'|'desc'} */
    this.order = initial.order ?? 'desc';
    /** @type {string} */
    this.grouping = initial.grouping ?? 'variants';
    /**
     * Advanced Filters: every server-side term, keyed by term type.
     * Each entry may hold `include`, `exclude` and/or `missing` value lists.
     * The toolbar's simple tag/NSFW controls are merged in by the provider.
     * @type {Object<string, {include?: string[], exclude?: string[], missing?: string[]}>}
     */
    this.terms = structuredClone(initial.terms ?? {});
  }

  clone() {
    return new FilterState(this.toJSON());
  }

  /** @returns {Object} plain-serializable state */
  toJSON() {
    return {
      search: this.search,
      includedTags: [...this.includedTags],
      excludedTags: [...this.excludedTags],
      nsfwMax: this.nsfwMax,
      hide: { ...this.hide },
      sort: this.sort,
      order: this.order,
      grouping: this.grouping,
      terms: structuredClone(this.terms),
    };
  }

  /**
   * Canonical signature for stale-response guards.
   * @returns {string}
   */
  signature() {
    const j = this.toJSON();
    return JSON.stringify(j);
  }

  /**
   * Serialize to compact URL params (search-lab saveStateToUrl pattern).
   * @returns {URLSearchParams}
   */
  toURLParams() {
    const p = new URLSearchParams();
    if (this.search) p.set('q', this.search);
    if (this.includedTags.length) p.set('tags', this.includedTags.join(','));
    if (this.excludedTags.length) p.set('exctags', this.excludedTags.join(','));
    if (this.nsfwMax !== 'explicit') p.set('nsfw', this.nsfwMax);
    const hides = Object.entries(this.hide).filter(([, v]) => v).map(([k]) => k);
    if (hides.length) p.set('hid', hides.join(','));
    if (this.sort !== 'date_added') p.set('sort', this.sort);
    if (this.order !== 'desc') p.set('order', this.order);
    if (this.grouping !== 'variants') p.set('group', this.grouping);
    const terms = serializeTerms(this.terms);
    if (terms) p.set('af', terms);
    return p;
  }

  /**
   * Parse from URL params.
   * @param {URLSearchParams} params
   * @returns {FilterState}
   */
  static fromURLParams(params) {
    const s = new FilterState();
    s.search = params.get('q') ?? '';
    s.includedTags = (params.get('tags') || '').split(',').map((t) => t.trim()).filter(Boolean);
    s.excludedTags = (params.get('exctags') || '').split(',').map((t) => t.trim()).filter(Boolean);
    const nsfw = params.get('nsfw');
    if (nsfw && ['safe', 'mature', 'explicit'].includes(nsfw)) s.nsfwMax = nsfw;
    for (const h of (params.get('hid') || '').split(',').filter(Boolean)) s.hide[h] = true;
    const sort = params.get('sort');
    if (sort && SORT_OPTIONS.some((o) => o.value === sort)) s.sort = sort;
    // Legacy 'last_added' maps to date_added+desc (the old default).
    if (sort === 'last_added' || sort === 'first_added') s.sort = 'date_added';
    const order = params.get('order');
    if (order === 'asc' || order === 'desc') s.order = order;
    const group = params.get('group');
    if (group && GROUPING_MODES.some((m) => m.value === group)) s.grouping = group;
    s.terms = parseTerms(params.get('af') || '');
    return s;
  }

  /**
   * Map to the backend unified filter DSL (local-library provider).
   * NSFW is a server-side hidden constraint for the internal library
   * (nsfw-strategy:server-hidden — plan §8).
   *
   * @param {{hideNsfwMax?: boolean}} [options]
   * @returns {{included: string[], excluded: string[], hidden: string[], missing: string[]}}
   */
  toBackendFilter(options = {}) {
    /** @type {string[]} */
    const included = [];
    /** @type {string[]} */
    const excluded = [];
    /** @type {string[]} */
    const hidden = [];
    /** @type {string[]} */
    const missing = [];

    for (const tag of this.includedTags) included.push(`tag:${tag}`);
    for (const tag of this.excludedTags) excluded.push(`tag:${tag}`);

    if (options.hideNsfwMax) {
      const levels = { safe: ['r', 'x', 'xxx'], mature: ['x', 'xxx'], explicit: [] };
      for (const lvl of levels[this.nsfwMax] || []) hidden.push(`nsfw:${lvl}`);
    }
    return { included, excluded, hidden, missing };
  }
}
