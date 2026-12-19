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
import { createAdvancedFilters } from './components/advanced-filters.js';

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
  const autoRefreshKey = `${prefix}autoRefresh`;
  let autoRefreshEnabled = true;
  try { autoRefreshEnabled = localStorage.getItem(autoRefreshKey) !== 'false'; } catch { /* unavailable */ }
  let refreshTimer = null;
  let refreshInFlight = false;
  let backgroundRefreshToken = null;
  let backgroundRefreshFailed = false;
  let lastStateSignature = null;
  let destroyed = false;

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
  // A MULTI-selection (2+) shows its summary. Otherwise the ACTIVE item drives
  // the panel, so the cursor keys move the preview even when a different item
  // happens to be selected (arrows no longer change the selection).
  function renderSidebar() {
    const selected = selection.keys().map((k) => engine.store.get(k)).filter(Boolean);
    if (selected.length >= 2) {
      sidebar.render(selected);
      return;
    }
    const active = selection.activeKey ? engine.store.get(selection.activeKey) : null;
    sidebar.render(active ? [active] : selected);
  }

  // ── Fullscreen ──
  function orderedItems() {
    return engine.store.all();
  }

  /** Index of the item currently shown in the lightbox. The lightbox tracks
   *  its own position: deriving it from selection.activeKey meant that any
   *  state where activeKey was null reset navigation to item 0. */
  let fullscreenIndex = -1;

  function openFullscreenAt(key) {
    const items = orderedItems();
    const idx = items.findIndex((i) => i.key === key);
    if (idx === -1) return;
    // The opened item becomes the cursor. Previously activeKey was only set
    // when unset, so opening tile 40 with the cursor on tile 1 left Space and
    // arrow navigation operating on tile 1 while the lightbox showed tile 40.
    selection.setActive(key);
    fullscreenIndex = idx;
    fullscreen.show(items[idx], {
      index: idx,
      total: items.length,
      selected: selection.has(key),
    });
    // Opening direction is unknown; warm the forward neighbor as the common
    // case (the first arrow press is usually → / ArrowRight).
    if (items[idx + 1]) fullscreen.prefetch(items[idx + 1]);
  }

  async function navigateFullscreen(delta, extend = false) {
    const items = orderedItems();
    if (!items.length) return;
    let idx = fullscreenIndex;
    if (idx < 0 || idx >= items.length) {
      // First navigation without a known position: start from the active item.
      idx = items.findIndex((i) => i.key === selection.activeKey);
      if (idx === -1) idx = 0;
    }
    let next = idx + delta;
    if (next < 0) next = 0;
    if (next >= items.length) {
      if (engine.hasMore) {
        await engine.loadNextPage();
      }
      next = Math.min(next, orderedItems().length - 1);
    }
    const item = orderedItems()[next];
    if (item) {
      const keys = orderedItems().map((i) => i.key);
      if (extend) selection.selectRange(item.key, keys);
      else selection.setActive(item.key);
      fullscreenIndex = next;
      fullscreen.show(item, {
        index: next,
        total: orderedItems().length,
        selected: selection.has(item.key),
      });
      // Triple-buffer prefetch: warm the neighbor in the travel direction so
      // the next step in the same direction is already in the HTTP cache.
      // (Opening via tile click is covered by openFullscreenAt below.)
      const neighbor = orderedItems()[next + delta];
      if (neighbor) fullscreen.prefetch(neighbor);
    }
  }

  // ── Events → UI ──
  engine.addEventListener('items:updated', (/** @type {CustomEvent} */ e) => {
    grid.replace(e.detail.items);
    if (backgroundRefreshToken !== filterApplyToken && scrollHost !== mountGrid) scrollHost.scrollTop = 0;
    renderSidebar();
  });
  engine.addEventListener('items:appended', (/** @type {CustomEvent} */ e) => {
    grid.append(e.detail.items);
  });
  engine.addEventListener('total:updated', (/** @type {CustomEvent} */ e) => {
    totalEl.textContent = formatTotal(e.detail.total);
  });
  engine.addEventListener('page:error', (/** @type {CustomEvent} */ e) => {
    if (backgroundRefreshToken === filterApplyToken) backgroundRefreshFailed = true;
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
      // Shift+Arrow extends the selection from the anchor to the item moved
      // to, mirroring the grid. Space toggles the viewed item and never moves.
      const extend = ev.shiftKey;
      switch (ev.key) {
        case 'Escape': fullscreen.close(); break;
        case 'ArrowLeft': navigateFullscreen(-1, extend); break;
        case 'ArrowRight': navigateFullscreen(1, extend); break;
        default:
          if (ev.code === 'Space') {
            ev.preventDefault();
            if (selection.activeKey) selection.toggle(selection.activeKey);
          }
          break;
      }
      return;
    }
    const target = /** @type {HTMLElement} */ (ev.target);
    if (target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) return;
    // Match the physical key: ev.key for Space varies with modifiers/layout.
    const isSpace = ev.code === 'Space';
    // Shift+Arrow extends the selection from the anchor to the new active
    // item (file-manager convention). Plain arrows only move the cursor.
    const extend = ev.shiftKey;
    switch (ev.key) {
      case 'ArrowRight':
      case 'ArrowLeft': nudgeActive(ev.key === 'ArrowRight' ? 1 : -1, extend); break;
      // Up/Down move a ROW, not a single item. With no row in that direction
      // they jump to the first/last item instead.
      case 'ArrowDown': nudgeActiveRow(1, extend); break;
      case 'ArrowUp': nudgeActiveRow(-1, extend); break;
      case 'Home': nudgeActiveTo(0, extend); break;
      case 'End': nudgeActiveTo(engine.store.size - 1, extend); break;
      case 'Enter': if (selection.activeKey) openFullscreenAt(selection.activeKey); break;
      case 'f': if (selection.activeKey) openFullscreenAt(selection.activeKey); break;
      case 'Escape': selection.clear(); break;
      default:
        // Space toggles the ACTIVE item. Toggling used to clear activeKey when
        // it deselected, which orphaned the cursor; it must stay put.
        if (isSpace) {
          ev.preventDefault();
          if (selection.activeKey) selection.toggle(selection.activeKey);
        }
        break;
    }
  });

  function nudgeActive(delta, extend = false) {
    const keys = grid.visibleKeys();
    if (!keys.length) return;
    let idx = selection.activeKey ? keys.indexOf(selection.activeKey) : -1;
    idx = Math.max(0, Math.min(keys.length - 1, idx + delta));
    moveActiveTo(keys, idx, extend);
  }

  /** Move the cursor to keys[idx]; optionally extend the selection to it. */
  function moveActiveTo(keys, idx, extend) {
    const key = keys[idx];
    if (extend) selection.selectRange(key, keys);
    else selection.setActive(key);
    grid.scrollToKey(key);
    refreshRangePreview();
  }

  /**
   * Move the cursor one rendered row up/down to the horizontally nearest
   * tile. At the top/bottom row, go to the first/last visible item.
   */
  function nudgeActiveRow(rowDelta, extend = false) {
    const keys = grid.visibleKeys();
    if (!keys.length) return;
    const from = selection.activeKey ?? keys[0];
    const target = grid.keyAtRowOffset(from, rowDelta);
    if (target) {
      moveActiveTo(keys, keys.indexOf(target), extend);
      return;
    }
    // No row in that direction: extreme case -> first / last item.
    moveActiveTo(keys, rowDelta > 0 ? keys.length - 1 : 0, extend);
  }

  // ── Hover previews ──
  // Blue on plain hover = "click makes this the active item".
  // Orange with Ctrl/Cmd = "click adds this one item".
  // Orange range with Shift = "click adds everything from the active item".
  /** Tile key currently under the pointer, if any. @type {string|null} */
  let hoveredKey = null;

  function syncModifierClasses() {
    document.body.classList.toggle('mod-toggle', modState.toggle);
    document.body.classList.toggle('mod-range', modState.range);
  }
  const modState = { toggle: false, range: false };

  function readModifiers(ev) {
    modState.toggle = ev.ctrlKey || ev.metaKey;
    modState.range = ev.shiftKey;
    syncModifierClasses();
  }

  /**
   * Repaint the Shift-range preview from the active item to whichever end
   * moved last: the hovered tile, or the cursor itself when arrowing.
   */
  function refreshRangePreview() {
    if (!modState.range || !selection.activeKey) {
      grid.clearRangePreview();
      return;
    }
    grid.showRangePreview(hoveredKey ?? selection.activeKey, selection.activeKey);
  }

  // Pointer position: track the hovered tile so Shift can range to it.
  mounts.grid.addEventListener('pointerover', (/** @type {PointerEvent} */ ev) => {
    const tile = /** @type {HTMLElement} */ (ev.target)?.closest?.('.gtile');
    const key = tile?.dataset?.key ?? null;
    if (key === hoveredKey) return;
    hoveredKey = key;
    refreshRangePreview();
  });
  mounts.grid.addEventListener('pointerleave', () => {
    hoveredKey = null;
    refreshRangePreview();
  });

  // Modifier keys: keydown/keyup keeps the body classes honest even when the
  // modifier is pressed or released while the pointer is over the grid.
  document.addEventListener('keydown', (/** @type {KeyboardEvent} */ ev) => {
    readModifiers(ev);
    if (ev.key === 'Shift') refreshRangePreview();
  });
  document.addEventListener('keyup', (/** @type {KeyboardEvent} */ ev) => {
    readModifiers(ev);
    if (ev.key === 'Shift') refreshRangePreview();
  });
  // Safety nets: never leave a modifier class stuck on.
  window.addEventListener('blur', () => {
    modState.toggle = false; modState.range = false;
    syncModifierClasses();
    grid.clearRangePreview();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      modState.toggle = false; modState.range = false;
      syncModifierClasses();
      grid.clearRangePreview();
    }
  });

  async function nudgeActiveTo(idx, extend = false) {
    while ((idx === engine.store.size - 1) && engine.hasMore && engine.store.size <= idx) {
      await engine.loadNextPage();
    }
    const keys = grid.visibleKeys();
    const clamped = Math.max(0, Math.min(keys.length - 1, idx));
    if (keys[clamped]) moveActiveTo(keys, clamped, extend);
  }

  // ── Toolbar (simple, page-local for Phase 1; GalleryToolbar integration
  //    lands with the shared-visual pass) ──
  const totalEl = document.createElement('span');
  totalEl.className = 'gstatus-total';
  const countEl = document.createElement('span');
  countEl.className = 'gstatus-count';
  const statusEl = document.createElement('span');
  statusEl.className = 'gstatus-msg';
  let advancedFilters = null;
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

    // Order: a one-click toggle rather than a two-option dropdown. Shows an
    // arrow for the CURRENT direction; clicking flips it.
    const order = document.createElement('button');
    order.type = 'button';
    order.className = 'gorder';
    const renderOrder = () => {
      const desc = filter.order !== 'asc';
      order.textContent = desc ? '↓' : '↑';
      order.setAttribute('aria-pressed', desc ? 'true' : 'false');
      order.title = desc ? 'Descending — click for ascending' : 'Ascending — click for descending';
      order.setAttribute('aria-label', order.title);
    };
    // Clear (and any state restore) sets `order.value`; forward that to the button.
    Object.defineProperty(order, 'value', {
      get: () => filter.order,
      set: (v) => { filter.order = v; renderOrder(); },
    });
    renderOrder();
    order.addEventListener('click', () => {
      filter.order = filter.order === 'asc' ? 'desc' : 'asc';
      renderOrder();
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
        advancedFilters.refresh();
      });
    });

    // Advanced Filters dropdown: every server-side filter element, with
    // counts from POST /api/filters/facets. Writes to filter.terms.
    const advMount = document.createElement('div');
    advMount.className = 'gadv-mount';
    advancedFilters = createAdvancedFilters(advMount, {
      filter,
      onChange: () => onFilterChanged(),
    });

    const autoRefresh = document.createElement('label');
    autoRefresh.className = 'gauto-refresh';
    const autoRefreshToggle = document.createElement('input');
    autoRefreshToggle.type = 'checkbox';
    autoRefreshToggle.checked = autoRefreshEnabled;
    autoRefreshToggle.addEventListener('change', () => {
      autoRefreshEnabled = autoRefreshToggle.checked;
      try { localStorage.setItem(autoRefreshKey, String(autoRefreshEnabled)); } catch { /* unavailable */ }
      if (autoRefreshEnabled) void pollImageChanges();
    });
    autoRefresh.append(autoRefreshToggle, document.createTextNode('Auto refresh'));
    bar.append(search, advMount, tags, excl, sort, order, group, nsfw);
    if (provider.id === 'local-library') bar.append(autoRefresh);
    bar.append(clear);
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

  async function pollImageChanges() {
    if (destroyed || !autoRefreshEnabled || document.hidden || refreshInFlight || engine.loading || !provider.stateSignature) return;
    refreshInFlight = true;
    try {
      const signature = await provider.stateSignature();
      if (destroyed || !autoRefreshEnabled || document.hidden || signature == null) return;
      if (lastStateSignature == null) {
        lastStateSignature = signature;
        return;
      }
      if (signature === lastStateSignature) return;
      const token = filterApplyToken;
      const previousCount = engine.store.size;
      const previousScroll = scrollHost.scrollTop;
      backgroundRefreshToken = token;
      backgroundRefreshFailed = false;
      await engine.reset();
      while (!destroyed && !backgroundRefreshFailed && token === filterApplyToken && engine.hasMore && engine.store.size < previousCount && !engine.loading) {
        const before = engine.store.size;
        await engine.loadNextPage();
        if (engine.store.size <= before) break;
      }
      if (destroyed || backgroundRefreshFailed || token !== filterApplyToken) return;
      renderAll();
      scrollHost.scrollTop = previousScroll;
      const activeItem = engine.store.get(selection.activeKey);
      if (fullscreen.isOpen() && activeItem) {
        fullscreenIndex = orderedItems().findIndex((item) => item.key === activeItem.key);
        fullscreen.updateMetadata(activeItem, {
          index: fullscreenIndex,
          total: orderedItems().length,
          selected: selection.has(activeItem.key),
        });
      }
      if (advancedFilters) advancedFilters.refresh();
      lastStateSignature = signature;
    } finally {
      backgroundRefreshToken = null;
      refreshInFlight = false;
    }
  }

  function onRefreshVisibilityChange() {
    if (!document.hidden) void pollImageChanges();
  }

  // ── Boot: restore scroll after first paint ──
  if (provider.id === 'local-library' && provider.stateSignature) {
    lastStateSignature = await provider.stateSignature();
  }
  await onFilterChanged(false);
  const savedScroll = scrollRestoration.read(scrollKey);
  if (savedScroll && savedScroll > 0) {
    // Defer until tiles have laid out (best-effort, non-blocking).
    requestAnimationFrame(() => {
      scrollHost.scrollTop = savedScroll;
    });
  }

  if (provider.id === 'local-library' && provider.stateSignature) {
    refreshTimer = window.setInterval(() => { void pollImageChanges(); }, 2500);
    document.addEventListener('visibilitychange', onRefreshVisibilityChange);
  }

  return {
    engine,
    selection,
    filter,
    grid,
    sidebar,
    fullscreen,
    refresh: () => onFilterChanged(false),
    advancedFilters,
    destroy: () => {
      destroyed = true;
      engine.destroy();
      if (refreshTimer != null) window.clearInterval(refreshTimer);
      document.removeEventListener('visibilitychange', onRefreshVisibilityChange);
    },
  };
}
