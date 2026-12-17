/**
 * createGallery — assembles a GalleryView from a provider + components.
 *
 * The view layer wires core → components and owns keyboard handling and
 * page-level state (URL persistence, scroll restoration).
 *
 * @module gallery/index
 */

import { FilterState, SORT_OPTIONS, GROUPING_MODES } from './core/filter-state.js';
import { QueryEngine } from './core/query-engine.js';
import { SelectionModel } from './core/selection-model.js';
import { keysForPage, saveStateToURL, loadStateFromURL, scrollRestoration, readLocalNumber, writeLocal } from './core/persistence.js';
import { debugState } from './core/debug.js';
import { createGrid } from './components/grid.js';
import { createSidebar } from './components/sidebar.js';
import { createFullscreen } from './components/fullscreen.js';

/**
 * @param {{
 *   provider: import('./providers/types.js').ProviderImplementation,
 *   page: string,
 *   mounts: {grid: HTMLElement, sidebar: HTMLElement, fullscreen: HTMLElement, toolbar: HTMLElement},
 *   pageSize?: number,
 *   debug?: boolean,
 * }} config
 */
export async function createGallery(config) {
  const { provider, page, mounts, pageSize = 120, debug = false } = config;
  const { prefix, scrollKey } = keysForPage(page);

  // ── State ──
  const filter = await loadStateFromURL();
  const selection = new SelectionModel({ storageKey: `${prefix}selection` });
  const engine = new QueryEngine({ provider, pageSize });
  const grid = createGrid(mounts.grid, {
    onSelect: handleTileSelect,
    onActivate: (key) => openFullscreenAt(key),
  });
  const sidebar = createSidebar(mounts.sidebar);
  const fullscreen = createFullscreen(document.body, {
    onNavigate: navigateFullscreen,
    onClose: () => renderSidebar(),
    onToggleSelect: () => {},
  });

  // ── Filter changes ──
  let filterApplyToken = 0;
  async function onFilterChanged(persist = true) {
    if (persist) saveStateToURL(filter);
    const token = ++filterApplyToken;
    await engine.applyFilter(filter);
    if (token !== filterApplyToken) return; // superseded
    selection.pruneTo(new Set(engine.store.keys()));
    renderAll();
  }

  // ── Selection ──
  function handleTileSelect(key, modifiers) {
    selection.click(key, modifiers, grid.visibleKeys());
    renderSidebar();
  }

  // ── Sidebar ──
  function renderSidebar() {
    const items = selection.keys().map((k) => engine.store.get(k)).filter(Boolean);
    sidebar.render(items.length ? items : (selection.activeKey ? [engine.store.get(selection.activeKey)].filter(Boolean) : []));
  }

  // ── Fullscreen ──
  function orderedItems() {
    return engine.store.all();
  }

  function openFullscreenAt(key) {
    const items = orderedItems();
    const idx = items.findIndex((i) => i.key === key);
    if (idx === -1) return;
    fullscreen.show(items[idx], {
      index: idx,
      total: items.length,
      selected: selection.has(key),
    });
    if (!selection.activeKey) selection.setActive(key);
  }

  async function navigateFullscreen(delta) {
    const items = orderedItems();
    if (!items.length) return;
    let idx = items.findIndex((i) => i.key === selection.activeKey);
    if (idx === -1) idx = 0;
    let next = idx + delta;
    if (next < 0) next = 0;
    if (next >= items.length) {
      if (engine.hasMore) {
        await engine.loadNextPage();
      }
      next = Math.min(next, items.length - 1);
    }
    const item = orderedItems()[next];
    if (item) {
      selection.setActive(item.key);
      fullscreen.show(item, {
        index: next,
        total: orderedItems().length,
        selected: selection.has(item.key),
      });
    }
  }

  // ── Events → UI ──
  engine.addEventListener('items:updated', (/** @type {CustomEvent} */ e) => {
    grid.replace(e.detail.items);
    if (scrollHost !== mountGrid) scrollHost.scrollTop = 0;
    renderSidebar();
  });
  engine.addEventListener('items:appended', (/** @type {CustomEvent} */ e) => {
    grid.append(e.detail.items);
  });
  engine.addEventListener('total:updated', (/** @type {CustomEvent} */ e) => {
    totalEl.textContent = formatTotal(e.detail.total);
  });
  engine.addEventListener('page:error', (/** @type {CustomEvent} */ e) => {
    console.error('[gallery] page error', e.detail.error);
    statusEl.textContent = 'Load error — see console';
  });
  selection.addEventListener('selection:changed', () => {
    grid.syncSelection(selection.selected, selection.activeKey);
    renderSidebar();
    countEl.textContent = selection.selected.size ? `${selection.selected.size} selected` : '';
    if (fullscreen.isOpen() && selection.activeKey) {
      const items = orderedItems();
      const idx = items.findIndex((i) => i.key === selection.activeKey);
      if (idx !== -1) fullscreen.show(items[idx], { index: idx, total: items.length, selected: selection.has(items[idx].key) });
    }
  });

  // ── Infinite scroll (shared module — classic script, may load after ES
  // modules execute; wire it defensively) ──
  // The scroller: explicit gridScroll mount when provided (scroll events fire
  // on the scroll container, not the inner grid); fall back to the grid mount.
  const mountGrid = mounts.grid;
  const scrollHost = mounts.gridScroll ?? mounts.grid;
  function wireInfiniteScroll() {
    if (!window.InfiniteScroll) return false;
    window.InfiniteScroll.create({
      scrollContainer: scrollHost,
      hasMore: () => engine.hasMore,
      isLoading: () => engine.loading,
      onLoadMore: () => {
        engine.loadNextPage();
      },
    });
    return true;
  }
  if (!wireInfiniteScroll()) {
    window.addEventListener('load', wireInfiniteScroll);
    // Retry on next tick as well (classic scripts usually land before load).
    setTimeout(wireInfiniteScroll, 0);
  }

  // Scroll save (session) + restore after first paint
  scrollHost.addEventListener('scroll', () => scrollRestoration.save(scrollKey, scrollHost), { passive: true });

  // ── Debug hotkeys (master: Ctrl+Alt+D; thumbnails: Alt+T) ──
  // Match ev.code (physical key) — on macOS, Option+T produces '†' as ev.key,
  // so ev.key comparisons never fire. ev.code is layout/modifier-independent.
  document.addEventListener('keydown', (ev) => {
    const code = ev.code;
    // Master toggle: Ctrl+Alt+D — available even when debug is off.
    if (code === 'KeyD' && ev.ctrlKey && ev.altKey) {
      ev.preventDefault();
      debugState.toggleMaster();
      return;
    }
    // Thumbnails toggle: Alt+T — macOS/Windows compatible. Only in debug mode.
    if (debugState.enabled && code === 'KeyT' && ev.altKey && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey) {
      ev.preventDefault();
      debugState.toggleThumbnails();
    }
  });

  // Thumbnails toggle → reload all tiles at the new stop tier. DebugState
  // resets thumbnails when debug mode is disabled and emits features:changed,
  // so this handler covers both toggles.
  debugState.addEventListener('features:changed', () => {
    for (const item of engine.store.all()) {
      grid.updateTileMedia(item);
    }
  });

  // ── Keyboard ──
  document.addEventListener('keydown', (ev) => {
    if (fullscreen.isOpen()) {
      switch (ev.key) {
        case 'Escape': fullscreen.close(); break;
        case 'ArrowLeft': navigateFullscreen(-1); break;
        case 'ArrowRight': navigateFullscreen(1); break;
        case ' ': ev.preventDefault(); if (selection.activeKey) selection.toggle(selection.activeKey); break;
        default: break;
      }
      return;
    }
    const target = /** @type {HTMLElement} */ (ev.target);
    if (target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) return;
    switch (ev.key) {
      case 'ArrowRight':
      case 'ArrowDown': nudgeActive(1); break;
      case 'ArrowLeft':
      case 'ArrowUp': nudgeActive(-1); break;
      case 'Home': nudgeActiveTo(0); break;
      case 'End': nudgeActiveTo(engine.store.size - 1); break;
      case 'Enter': if (selection.activeKey) openFullscreenAt(selection.activeKey); break;
      case 'f': if (selection.activeKey) openFullscreenAt(selection.activeKey); break;
      case 'Escape': selection.clear(); break;
      default: break;
    }
  });

  function nudgeActive(delta) {
    const keys = grid.visibleKeys();
    if (!keys.length) return;
    let idx = selection.activeKey ? keys.indexOf(selection.activeKey) : -1;
    idx = Math.max(0, Math.min(keys.length - 1, idx + delta));
    selection.setActive(keys[idx]);
    grid.scrollToKey(keys[idx]);
  }

  async function nudgeActiveTo(idx) {
    while ((idx === engine.store.size - 1) && engine.hasMore && engine.store.size <= idx) {
      await engine.loadNextPage();
    }
    const keys = grid.visibleKeys();
    const clamped = Math.max(0, Math.min(keys.length - 1, idx));
    if (keys[clamped]) {
      selection.setActive(keys[clamped]);
      grid.scrollToKey(keys[clamped]);
    }
  }

  // ── Toolbar (simple, page-local for Phase 1; GalleryToolbar integration
  //    lands with the shared-visual pass) ──
  const totalEl = document.createElement('span');
  totalEl.className = 'gstatus-total';
  const countEl = document.createElement('span');
  countEl.className = 'gstatus-count';
  const statusEl = document.createElement('span');
  statusEl.className = 'gstatus-msg';
  mounts.toolbar.replaceChildren(buildToolbar(), buildStatusBar());

  function buildToolbar() {
    const bar = document.createElement('div');
    bar.className = 'gtoolbar';

    // Search
    const search = document.createElement('input');
    search.type = 'search';
    search.className = 'gsearch';
    search.placeholder = 'Search…';
    search.value = filter.search;
    search.addEventListener('change', () => {
      filter.search = search.value.trim();
      onFilterChanged();
    });

    // Sort
    const sort = document.createElement('select');
    sort.className = 'gsort';
    for (const o of SORT_OPTIONS) {
      const opt = document.createElement('option');
      opt.value = o.value;
      opt.textContent = o.label;
      if (filter.sort === o.value) opt.selected = true;
      sort.appendChild(opt);
    }
    sort.addEventListener('change', () => {
      filter.sort = sort.value;
      onFilterChanged();
    });

    // Order
    const order = document.createElement('select');
    order.className = 'gorder';
    for (const [v, l] of [['desc', 'Desc'], ['asc', 'Asc']]) {
      const opt = document.createElement('option');
      opt.value = v;
      opt.textContent = l;
      if (filter.order === v) opt.selected = true;
      order.appendChild(opt);
    }
    order.addEventListener('change', () => {
      filter.order = order.value;
      onFilterChanged();
    });

    // Grouping
    const group = document.createElement('select');
    group.className = 'ggroup';
    for (const m of GROUPING_MODES) {
      const opt = document.createElement('option');
      opt.value = m.value;
      opt.textContent = m.label;
      if (filter.grouping === m.value) opt.selected = true;
      group.appendChild(opt);
    }
    group.addEventListener('change', () => {
      filter.grouping = group.value;
      onFilterChanged();
    });

    // NSFW
    const nsfw = document.createElement('select');
    nsfw.className = 'gnsfw';
    for (const [v, l] of [['safe', 'Safe'], ['mature', 'Mature'], ['explicit', 'Explicit']]) {
      const opt = document.createElement('option');
      opt.value = v;
      opt.textContent = l;
      if (filter.nsfwMax === v) opt.selected = true;
      nsfw.appendChild(opt);
    }
    nsfw.addEventListener('change', () => {
      filter.nsfwMax = nsfw.value;
      onFilterChanged();
    });

    // Tags include/exclude
    const tags = document.createElement('input');
    tags.type = 'text';
    tags.className = 'gtags';
    tags.placeholder = 'Include tags (comma-sep)';
    tags.value = filter.includedTags.join(',');
    tags.addEventListener('change', () => {
      filter.includedTags = tags.value.split(',').map((t) => t.trim()).filter(Boolean);
      onFilterChanged();
    });

    const excl = document.createElement('input');
    excl.type = 'text';
    excl.className = 'gtags';
    excl.placeholder = 'Exclude tags';
    excl.value = filter.excludedTags.join(',');
    excl.addEventListener('change', () => {
      filter.excludedTags = excl.value.split(',').map((t) => t.trim()).filter(Boolean);
      onFilterChanged();
    });

    const clear = document.createElement('button');
    clear.type = 'button';
    clear.className = 'btn ghost';
    clear.textContent = 'Clear';
    clear.addEventListener('click', () => {
      const fresh = new FilterState();
      Object.assign(filter, fresh.toJSON());
      onFilterChanged().then(() => {
        search.value = '';
        tags.value = '';
        excl.value = '';
        sort.value = filter.sort;
        order.value = filter.order;
        group.value = filter.grouping;
        nsfw.value = filter.nsfwMax;
      });
    });

    bar.append(search, tags, excl, sort, order, group, nsfw, clear);
    return bar;
  }

  function buildStatusBar() {
    const bar = document.createElement('div');
    bar.className = 'gstatus';
    // Debug chips (master toggle + thumbnails toggle when debug is on).
    const debugChip = document.createElement('button');
    debugChip.type = 'button';
    debugChip.className = 'gdebug-chip gdebug-master';
    debugChip.textContent = 'Debug';
    debugChip.title = 'Toggle debug mode (Ctrl+Alt+D)';
    debugChip.addEventListener('click', () => debugState.toggleMaster());
    const thumbsChip = document.createElement('button');
    thumbsChip.type = 'button';
    thumbsChip.className = 'gdebug-chip gdebug-thumbs hidden';
    thumbsChip.textContent = 'Thumbs: ON';
    thumbsChip.title = 'Toggle thumbnails (Alt+T) — off shows blurhash placeholders only';
    thumbsChip.addEventListener('click', () => debugState.toggleThumbnails());
    bar.append(totalEl, countEl, statusEl, debugChip, thumbsChip);
    function syncDebugChips() {
      debugChip.classList.toggle('active', debugState.enabled);
      thumbsChip.classList.toggle('hidden', !debugState.enabled);
      thumbsChip.textContent = `Thumbs: ${debugState.thumbnailsEnabled ? 'ON' : 'OFF'}`;
      thumbsChip.classList.toggle('active', !debugState.thumbnailsEnabled);
    }
    syncDebugChips();
    debugState.addEventListener('debug:changed', syncDebugChips);
    debugState.addEventListener('features:changed', syncDebugChips);
    return bar;
  }

  function renderAll() {
    grid.replace(engine.store.all());
    grid.syncSelection(selection.selected, selection.activeKey);
    renderSidebar();
    // NOTE: total display is owned by the 'total:updated' event (filtered total
    // from the provider), not the store size — do not overwrite it here.
  }

  function formatTotal(n) {
    return typeof n === 'number' && n >= 0 ? `${n.toLocaleString()} items` : '';
  }

  // ── Boot: restore scroll after first paint ──
  await onFilterChanged(false);
  const savedScroll = scrollRestoration.read(scrollKey);
  if (savedScroll && savedScroll > 0) {
    // Defer until tiles have laid out (best-effort, non-blocking).
    requestAnimationFrame(() => {
      scrollHost.scrollTop = savedScroll;
    });
  }

  return {
    engine,
    selection,
    filter,
    grid,
    sidebar,
    fullscreen,
    refresh: () => onFilterChanged(false),
  };
}
