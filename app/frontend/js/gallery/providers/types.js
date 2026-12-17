/**
 * Shared provider typedefs (JSDoc).
 *
 * @module gallery/providers/types
 */

/**
 * @typedef {Object} ProviderImplementation
 * @property {string} id
 * @property {string} label
 * @property {(req: {filter: Object, cursor: string|null, limit: number}) => Promise<QueryPage>} query
 * @property {() => Promise<{tags: Array<{name: string, count: number}>}>} [facets]
 * @property {(key: string) => Promise<import('../core/model.js').GalleryItem|null>} [get]
 * @property {() => Promise<string|null>} [stateSignature]
 */

/**
 * @typedef {Object} QueryPage
 * @property {import('../core/model.js').GalleryItem[]} items
 * @property {string|null} [nextCursor]
 * @property {boolean} [hasMore]
 * @property {number|null} [total]
 */
