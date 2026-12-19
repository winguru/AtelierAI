/**
 * QueryEngine — pagination, cursor management, prefetch, stale-response
 * guards, and auto-load-when-all-hidden.
 *
 * Emits:
 *   page:loading   { loading: boolean }
 *   items:updated  { items, total, replaced }
 *   items:appended { items, total }
 *   page:error     { error, phase }
 *   total:updated  { total }
 *
 * @module gallery/core/query-engine
 */

import { FilterState } from './filter-state.js';
import { ItemStore } from './item-store.js';

export class QueryEngine extends EventTarget {
  /**
   * @param {{
   *   provider: import('../providers/memory.js').ProviderImplementation,
   *   store?: ItemStore,
   *   pageSize?: number,
   *   maxPrefetchPages?: number,
   * }} options
   */
  constructor(options) {
    super();
    this.provider = options.provider;
    this.store = options.store ?? new ItemStore();
    this.pageSize = options.pageSize ?? 120;
    /** @type {number|null} */
    this._cursor = null;
    this.hasMore = true;
    this.loading = false;
    this._filter = new FilterState();
    /** Signature of the last COMPLETED page load (stale-guard). */
    this._loadedSignature = '';
    /** In-flight request signature. */
    this._inFlight = null;
    this._requestSerial = 0;
    /** @type {AbortController|null} */
    this._abort = null;
    /** @type {{page: Promise|null, signature: string}} prefetch state */
    this._prefetch = { page: null, signature: '' };
  }

  /** @returns {FilterState} */
  get filter() {
    return this._filter;
  }

  /**
   * Apply a new filter state: resets pagination and re-queries.
   * @param {FilterState} filter
   * @returns {Promise<void>}
   */
  async applyFilter(filter) {
    this._filter = filter.clone();
    return this.reset();
  }

  /** Reset to first page with the current filter. */
  async reset() {
    this._cancelInFlight();
    this._cursor = null;
    this.hasMore = true;
    this._prefetch = { page: null, signature: '' };
    return this._loadPageInternal({ replace: true });
  }

  destroy() {
    this._cancelInFlight();
    this._prefetch = { page: null, signature: '' };
  }

  /** Load the next page (returns immediately when exhausted). */
  async loadNextPage() {
    if (!this.hasMore) return;
    if (this.loading) return;
    return this._loadPageInternal({ replace: false });
  }

  /**
   * @param {{replace: boolean}} param0
   */
  async _loadPageInternal({ replace }) {
    const signature = this._filter.signature();
    const requestId = ++this._requestSerial;
    this._inFlight = requestId;
    this.loading = true;
    this._emit('page:loading', { loading: true });

    try {
      let pagePromise;
      // Consume a matching prefetch instantly (main.js pattern).
      if (!replace && this._prefetch.page && this._prefetch.signature === signature) {
        pagePromise = this._prefetch.page;
        this._prefetch = { page: null, signature: '' };
      } else {
        this._prefetch = { page: null, signature: '' };
        pagePromise = this.provider.query({
          filter: this._filter.toJSON(),
          cursor: this._cursor,
          limit: this.pageSize,
        });
      }
      const page = await pagePromise;

      // Stale-response guard: a newer filter reset superseded this load.
      if (this._inFlight !== requestId) return;
      this._loadedSignature = signature;

      if (replace) this.store.replace(page.items);
      else this.store.append(page.items);

      this._cursor = page.nextCursor ?? null;
      this.hasMore = Boolean(page.hasMore);
      this._emit('total:updated', { total: page.total ?? this.store.size });
      this._emit(replace ? 'items:updated' : 'items:appended', {
        items: page.items,
        total: page.total ?? this.store.size,
        replaced: replace,
      });
      this._maybeSchedulePrefetch(signature);
    } catch (err) {
      if (this._inFlight === requestId) {
        this.hasMore = false;
        this._emit('page:error', { error: err, phase: replace ? 'reset' : 'next' });
      }
    } finally {
      if (this._inFlight === requestId) {
        this.loading = false;
        this._inFlight = null;
        this._emit('page:loading', { loading: false });
      }
    }
  }

  _maybeSchedulePrefetch(signature) {
    if (!this.hasMore || this._prefetch.page) return;
    this._prefetch = {
      signature,
      page: this.provider.query({
        filter: this._filter.toJSON(),
        cursor: this._cursor,
        limit: this.pageSize,
      }).catch(() => null),
    };
  }

  _cancelInFlight() {
    this._abort?.abort();
    this._abort = null;
    this._inFlight = null;
    this.loading = false;
  }

  /**
   * Auto-load-when-all-hidden (search-lab pattern): when client-side hide
   * filters leave zero visible tiles, keep loading pages until at least
   * one tile is visible or exhaustion.
   *
   * @param {() => number} visibleCountFn
   * @returns {Promise<void>}
   */
  async ensureVisibleContent(visibleCountFn) {
    let guard = 0;
    while (visibleCountFn() === 0 && this.hasMore && guard < 50) {
      await this.loadNextPage();
      guard += 1;
    }
  }

  /**
   * @param {string} name
   * @param {Object} detail
   */
  _emit(name, detail) {
    this.dispatchEvent(new CustomEvent(name, { detail }));
  }
}
