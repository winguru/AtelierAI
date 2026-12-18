/**
 * AdvancedFilters — the "Advanced Filters" dropdown.
 *
 * A `<details>` disclosure with one section per category from the filter
 * catalogue. Every value and count comes from the server
 * (`POST /api/filters/facets`), so options are offered for the whole library
 * rather than only the images currently loaded (the original gallery's
 * "you must have some resources to sample" limitation). Applying a term never
 * filters in the browser — the panel only writes to `filter.terms`, and the
 * provider sends those terms to `/api/query`.
 *
 * Interactions mirror the original gallery:
 * - pills toggle include on/off for small fixed sets;
 * - large vocabularies (artist, tag, checkpoint, LoRA, base model, collection)
 *   use a search input whose suggestions are narrowed server-side (`q`);
 * - `triState` categories cycle include → exclude → remove per value;
 * - "Data Extraction" entries cycle present → absent → off.
 *
 * @module gallery/components/advanced-filters
 */

import {
  FILTER_CATEGORIES,
  dataExtractionEntries,
  countActiveTerms,
} from '../core/filter-catalogue.js';

const FACET_LIMIT = 60;

/**
 * @param {HTMLElement} mount
 * @param {{
 *   filter: import('../core/filter-state.js').FilterState,
 *   onChange: () => void | Promise<unknown>,
 *   fetchImpl?: typeof fetch,
 *   onCounts?: (counts: Object<string, number>) => void,
 * }} options
 */
export function createAdvancedFilters(mount, options) {
  const { filter, onChange } = options;
  const doFetch = options.fetchImpl ?? ((...a) => fetch(...a));

  /** @type {Object<string, Array<{value: string, count: number, display?: string}>>} */
  let facets = {};
  /** @type {AbortController|null} */
  let inflight = null;
  /** @type {Set<string>} sections the user has opened at least once (lazy facet loads). */
  const touched = new Set();
  let facetsRequested = false;

  const root = document.createElement('details');
  root.className = 'gadv';
  root.addEventListener('toggle', () => {
    if (root.open && !facetsRequested) {
      facetsRequested = true;
      void loadFacets();
    }
  });
  // Close when clicking outside, like a dropdown.
  document.addEventListener('pointerdown', (ev) => {
    if (root.open && ev.target instanceof Node && !root.contains(ev.target)) {
      // Don't fight a click on our own summary (the browser toggles it).
      if (ev.target !== summary) root.open = false;
    }
  });

  const summary = document.createElement('summary');
  summary.className = 'gadv-summary';
  const summaryLabel = document.createElement('span');
  summaryLabel.textContent = 'Advanced Filters';
  const summaryBadge = document.createElement('span');
  summaryBadge.className = 'gadv-badge';
  summary.append(summaryLabel, summaryBadge);

  const body = document.createElement('div');
  body.className = 'gadv-body';

  // ── Header: note + Clear All ──
  const actions = document.createElement('div');
  actions.className = 'gadv-actions';
  const note = document.createElement('p');
  note.className = 'gadv-note';
  note.textContent = 'Combine categories to narrow the gallery. Counts are for the whole library and follow the other active filters.';
  const clearBtn = document.createElement('button');
  clearBtn.type = 'button';
  clearBtn.className = 'btn ghost btn-sm';
  clearBtn.textContent = 'Clear All';
  clearBtn.addEventListener('click', () => {
    filter.terms = {};
    commit();
  });
  actions.append(note, clearBtn);
  body.appendChild(actions);

  const quickChips = document.createElement('div');
  quickChips.className = 'gadv-chips';

  const sections = new Map();
  for (const cat of FILTER_CATEGORIES) {
    const section = buildSection(cat);
    sections.set(cat.id, section);
    body.appendChild(section.el);
  }
  root.append(summary, body);
  mount.append(root, quickChips);

  function buildSection(cat) {
    const el = document.createElement('section');
    el.className = 'gadv-section';
    el.dataset.category = cat.id;
    const head = document.createElement('div');
    head.className = 'gadv-head';
    const title = document.createElement('h3');
    title.className = 'gadv-title';
    title.textContent = cat.label;
    head.appendChild(title);
    if (cat.hint) {
      const hint = document.createElement('p');
      hint.className = 'gadv-hint';
      hint.textContent = cat.hint;
      head.appendChild(hint);
    }
    el.appendChild(head);

    /** @type {HTMLElement} */
    let list;
    /** @type {HTMLInputElement|null} */
    let input = null;
    /** @type {HTMLElement} */
    let suggest;
    /** True while this section's search input has focus. */
    let searchFocused = false;
    /** Blur-delay handle so a suggestion mousedown still lands. */
    let blurTimer = 0;
    /** The section's state object. Input handlers run before buildSection
     *  returns, so they build it through this closure instead of capturing a
     *  variable that does not exist yet. */
    const sectionState = () => ({ el, list, input, suggest, selected, cat, searchFocused: () => searchFocused });

    if (cat.mode === 'prompt') {
      list = document.createElement('div');
      list.className = 'gadv-prompt';
      input = document.createElement('input');
      input.type = 'search';
      input.className = 'gadv-input';
      input.placeholder = cat.placeholder || 'Prompt contains…';
      input.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') {
          // "1girl outdoors" / "1girl, outdoors" → two AND-ed substrings
          // (prompts store tags comma-separated, so the literal string with
          // the space would never match).
          const parts = input.value.split(/[,\n]+/).flatMap((p) => p.trim().split(/\s+/)).filter(Boolean);
          for (const v of parts) addValue(cat, v, 'include');
          input.value = '';
        }
      });
      list.appendChild(input);
      el.appendChild(list);
    } else if (cat.mode === 'search') {
      list = document.createElement('div');
      list.className = 'gadv-search';
      input = document.createElement('input');
      input.type = 'search';
      input.className = 'gadv-input';
      input.placeholder = cat.placeholder || `Add ${cat.label.toLowerCase()} filter`;
      input.autocomplete = 'off';
      suggest = document.createElement('div');
      suggest.className = 'gadv-suggest';
      // The popover must only appear on user intent (focus/typing). Rendering
      // it on every facet refresh left a 260px list open over the next
      // section's pills, intercepting their clicks.
      input.addEventListener('focus', () => {
        window.clearTimeout(blurTimer);
        searchFocused = true;
        renderSuggestions(sectionState());
      });
      input.addEventListener('blur', () => {
        // Delay so a suggestion's mousedown (which prevents default, keeping
        // focus) still lands before we decide the input lost focus.
        blurTimer = window.setTimeout(() => {
          searchFocused = false;
          suggest.classList.remove('open');
        }, 120);
      });
      let debounce = 0;
      input.addEventListener('input', () => {
        window.clearTimeout(debounce);
        debounce = window.setTimeout(() => {
          void loadFacets({ [cat.facet]: input.value.trim() });
        }, 180);
        renderSuggestions(sectionState());
      });
      input.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          const v = input.value.trim();
          if (v) addValue(cat, v, 'include');
          input.value = '';
          void loadFacets({ [cat.facet]: '' });
        } else if (ev.key === 'Escape') {
          input.blur();
          root.open = false;
        }
      });
      list.append(input, suggest);
      el.appendChild(list);
    } else {
      list = document.createElement('div');
      list.className = 'gadv-pills';
      el.appendChild(list);
    }

    const selected = document.createElement('div');
    selected.className = 'gadv-selected';
    el.appendChild(selected);

    return sectionState();
  }

  // ── Term state helpers ──
  function entry(type) {
    return filter.terms[type] || {};
  }
  function has(type, bucket, value) {
    return (entry(type)[bucket] || []).includes(value);
  }
  /** Buckets a value can live in. `hidden` = server-side "remove these"
   *  (NSFW pills); the rest are include / exclude / missing-data. */
  const BUCKETS = ['include', 'exclude', 'hidden', 'missing'];

  function addValue(cat, value, bucket) {
    const type = cat.type;
    const e = filter.terms[type] || (filter.terms[type] = {});
    const list = e[bucket] || (e[bucket] = []);
    // A value lives in exactly one bucket at a time.
    for (const b of BUCKETS) {
      if (b !== bucket && e[b]) e[b] = e[b].filter((v) => v !== value);
    }
    if (!list.includes(value)) list.push(value);
    commit();
  }

  function removeValue(type, value) {
    const e = filter.terms[type];
    if (!e) return;
    for (const b of BUCKETS) {
      if (e[b]) e[b] = e[b].filter((v) => v !== value);
    }
    if (BUCKETS.every((b) => !e[b]?.length)) delete filter.terms[type];
    commit();
  }
  /** include → exclude → remove (original gallery tri-state). */
  function cycleValue(cat, value) {
    if (has(cat.type, 'include', value)) {
      addValue(cat, value, 'exclude');
    } else if (has(cat.type, 'exclude', value)) {
      removeValue(cat.type, value);
    } else {
      addValue(cat, value, 'include');
    }
  }
  /** Data extraction: off → present → absent → off. */
  function cycleData(dx) {
    const type = dx.presentType || 'data';
    if (dx.presentValue && has(type, 'include', dx.presentValue)) {
      removeValue(type, dx.presentValue);
      addValue({ type: 'data' }, dx.missingKey, 'missing');
    } else if (has('data', 'missing', dx.missingKey) || has('feature', 'missing', dx.missingKey)) {
      removeValue('data', dx.missingKey);
      removeValue('feature', dx.missingKey);
    } else if (dx.presentValue) {
      addValue({ type }, dx.presentValue, 'include');
    } else {
      addValue({ type: 'data' }, dx.missingKey, 'missing');
    }
  }

  async function commit() {
    renderAll();
    await onChange();
    // Counts follow the new filter; refresh in the background.
    void loadFacets();
  }

  // ── Facets ──
  function facetQueryBody(overrides) {
    const others = {};
    for (const [type, e] of Object.entries(filter.terms)) others[type] = { ...e };
    return {
      attributes: FILTER_CATEGORIES.filter((c) => c.facet).map((c) => c.facet),
      filter: toBackendFilter(others),
      ...(Object.keys(overrides || {}).length ? { perAttributeQ: overrides } : {}),
      limit: FACET_LIMIT,
    };
  }
  function toBackendFilter(terms) {
    const included = {};
    const excluded = {};
    const hidden = {};
    const missing = [];
    for (const [type, e] of Object.entries(terms || {})) {
      if (e.include?.length) included[type] = [...e.include];
      if (e.exclude?.length) excluded[type] = [...e.exclude];
      if (e.hidden?.length) hidden[type] = [...e.hidden];
      for (const m of e.missing || []) if (!missing.includes(m)) missing.push(m);
    }
    if (filter.includedTags.length) included.tag = [...(included.tag || []), ...filter.includedTags];
    if (filter.excludedTags.length) excluded.tag = [...(excluded.tag || []), ...filter.excludedTags];
    return { included, excluded, hidden, missing };
  }

  async function loadFacets(perAttributeQ) {
    if (inflight) inflight.abort();
    const ctrl = inflight = new AbortController();
    try {
      const resp = await doFetch('/api/filters/facets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(facetQueryBody(perAttributeQ)),
        signal: ctrl.signal,
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (ctrl.signal.aborted) return;
      facets = { ...facets, ...data };
      renderAll();
    } catch (err) {
      if (err?.name !== 'AbortError') console.warn('[advanced-filters] facets failed', err);
    } finally {
      if (inflight === ctrl) inflight = null;
    }
  }

  // ── Rendering ──
  function pill(label, state, count, onClick, title) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = `gadv-pill${state ? ` is-${state}` : ''}`;
    b.title = title || '';
    const name = document.createElement('span');
    name.className = 'gadv-pill-name';
    name.textContent = label;
    b.appendChild(name);
    if (typeof count === 'number') {
      const c = document.createElement('span');
      c.className = 'gadv-pill-count';
      c.textContent = count.toLocaleString();
      b.appendChild(c);
    }
    b.addEventListener('click', onClick);
    return b;
  }

  function renderSection(s) {
    const { cat, list, selected, suggest, input } = s;
    if (cat.id === 'data') {
      list.replaceChildren(...dataExtractionEntries().map((dx) => {
        const present = dx.presentValue && has(dx.presentType, 'include', dx.presentValue);
        const absent = has('data', 'missing', dx.missingKey) || has('feature', 'missing', dx.missingKey);
        const state = present ? 'include' : absent ? 'exclude' : null;
        const b = pill(dx.label, state, null, () => { cycleData(dx); }, 'Click: present → absent → off');
        return b;
      }));
    } else if (cat.mode === 'pill') {
      const values = cat.fixed || (facets[cat.facet] || []);
      const type = cat.hidden ? 'nsfw' : cat.type;
      const bucket = cat.hidden ? 'hidden' : 'include';
      list.replaceChildren(...values.map((v) => {
        const value = v.value;
        const active = has(type, bucket, value);
        const hiddenActive = cat.hidden && active;
        const b = pill(v.display || v.label || value, active ? bucket : null, v.count, () => {
          if (cat.hidden) {
            // NSFW pills hide ratings ABOVE the chosen one (server-hidden
            // strategy), so selecting "PG13" hides R/X/XXX.
            const order = cat.fixed.map((f) => f.value);
            const idx = order.indexOf(value);
            const toHide = order.slice(idx + 1);
            const e = filter.terms[type] || (filter.terms[type] = {});
            e.hidden = active ? [] : toHide;
            if (!e.hidden.length) delete e.hidden;
            if (BUCKETS.every((b) => !e[b]?.length)) delete filter.terms[type];
            commit();
          } else {
            // Pill categories are two-state (include ↔ remove); the
            // include → exclude → remove cycle belongs to the triState search
            // categories (artist / tag / collection) via cycleValue.
            if (active) removeValue(type, value);
            else addValue(cat, value, 'include');
          }
        }, cat.hidden ? `Hide ratings above ${v.label}` : (active ? 'Click to remove' : 'Click to include'));
        return b;
      }));
    } else if (cat.mode === 'search') {
      renderSuggestions(s);
    }
    renderSelected(s);
  }

  function renderSuggestions(s) {
    const { cat, suggest, input } = s;
    if (!suggest) return;
    // Never show the popover unless the user is in this input.
    if (!s.searchFocused()) {
      suggest.replaceChildren();
      suggest.classList.remove('open');
      return;
    }
    const q = (input.value || '').trim().toLowerCase();
    const rows = facets[cat.facet] || [];
    const shown = rows.filter((r) => !q || r.value.toLowerCase().includes(q) || (r.display || '').toLowerCase().includes(q)).slice(0, 12);
    if (!shown.length) {
      suggest.replaceChildren();
      suggest.classList.remove('open');
      return;
    }
    suggest.replaceChildren(...shown.map((r) => {
      const value = r.value;
      const state = has(cat.type, 'include', value) ? 'include' : has(cat.type, 'exclude', value) ? 'exclude' : null;
      const b = document.createElement('button');
      b.type = 'button';
      b.className = `gadv-suggest-item${state ? ` is-${state}` : ''}`;
      b.textContent = r.display || value;
      const c = document.createElement('span');
      c.className = 'gadv-pill-count';
      c.textContent = r.count.toLocaleString();
      b.appendChild(c);
      b.addEventListener('mousedown', (ev) => {
        ev.preventDefault(); // keep focus in the input
        if (cat.triState) cycleValue(cat, value);
        else if (state) removeValue(cat.type, value);
        else addValue(cat, value, 'include');
        input.value = '';
        void loadFacets({ [cat.facet]: '' });
      });
      return b;
    }));
    suggest.classList.add('open');
  }

  function renderSelected(s) {
    const { cat, selected } = s;
    const e = entry(cat.type);
    /** @type {{bucket: string, value: string}[]} */
    const items = [];
    for (const bucket of BUCKETS) {
      for (const v of e[bucket] || []) items.push({ bucket, value: v });
    }
    if (!items.length) {
      selected.replaceChildren();
      return;
    }
    selected.replaceChildren(...items.map(({ bucket, value }) => {
      const chip = document.createElement('span');
      chip.className = `gadv-chip is-${bucket}`;
      const mode = document.createElement('b');
      mode.className = 'gadv-chip-mode';
      mode.textContent = bucket === 'include' ? '+' : bucket === 'exclude' ? '–'
 : bucket === 'hidden' ? '⊘' : '∅';
      const name = document.createElement('span');
      name.textContent = value === '*' ? 'any' : value;
      const x = document.createElement('button');
      x.type = 'button';
      x.className = 'gadv-chip-x';
      x.textContent = '×';
      x.setAttribute('aria-label', `Remove ${value}`);
      x.addEventListener('click', () => removeValue(cat.type, value));
      chip.append(mode, name, x);
      return chip;
    }));
  }

  function renderQuickChips() {
    /** @type {{cat: object, bucket: string, value: string}[]} */
    const all = [];
    for (const cat of FILTER_CATEGORIES) {
      const e = entry(cat.type);
      for (const bucket of BUCKETS) {
        for (const v of e[bucket] || []) all.push({ cat, bucket, value: v });
      }
    }
    if (!all.length) {
      quickChips.replaceChildren();
      quickChips.classList.remove('open');
      return;
    }
    quickChips.classList.add('open');
    quickChips.replaceChildren(...all.map(({ cat, bucket, value }) => {
      const chip = document.createElement('span');
      chip.className = `gadv-chip is-${bucket}`;
      const type = document.createElement('b');
      type.className = 'gadv-chip-type';
      type.textContent = cat.label.toUpperCase();
      const name = document.createElement('span');
      name.textContent = value === '*' ? 'any' : value;
      const x = document.createElement('button');
      x.type = 'button';
      x.className = 'gadv-chip-x';
      x.textContent = '×';
      x.setAttribute('aria-label', `Remove ${value}`);
      x.addEventListener('click', () => removeValue(cat.type, value));
      chip.append(type, name, x);      return chip;
    }));
  }

  function renderAll() {
    const n = countActiveTerms(filter.terms);
    summaryBadge.textContent = n ? `${n} active filter${n === 1 ? '' : 's'}` : 'No active filters';
    summaryBadge.classList.toggle('active', n > 0);
    clearBtn.disabled = n === 0;
    for (const s of sections.values()) renderSection(s);
    renderQuickChips();
  }

  renderAll();

  return {
    el: root,
    /** Re-render from the current filter (e.g. after Clear on the toolbar). */
    refresh() {
      renderAll();
      if (facetsRequested) void loadFacets();
    },
    /** Force a facet reload (e.g. after the gallery refreshes). */
    reloadFacets() {
      facetsRequested = true;
      return loadFacets();
    },
  };
}
