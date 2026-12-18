/**
 * Sidebar — detail pane for the active/selected items.
 *
 * Phase 1: shows base fields + tag chips + multi-selection summary with
 * distinct-value merge (main.js getDetailGroupValues semantics).
 * Schema-driven attribute tabs land in Phase 2.
 *
 * @module gallery/components/sidebar
 */

/**
 * @param {HTMLElement} mount
 */
export function createSidebar(mount) {
  const root = document.createElement('div');
  root.className = 'gsidebar';
  root.innerHTML = `
    <div class="gsidebar-header">
      <div class="gsidebar-title" id="gsidebar-title">No selection</div>
      <div class="gsidebar-subtitle" id="gsidebar-subtitle"></div>
    </div>
    <div class="gsidebar-body" id="gsidebar-body"></div>
  `;
  mount.replaceChildren(root);
  const titleEl = /** @type {HTMLElement} */ (root.querySelector('#gsidebar-title'));
  const subtitleEl = /** @type {HTMLElement} */ (root.querySelector('#gsidebar-subtitle'));
  const bodyEl = /** @type {HTMLElement} */ (root.querySelector('#gsidebar-body'));

  /**
   * @param {import('../core/model.js').GalleryItem[]} items selected items
   */
  function render(items) {
    if (!items.length) {
      titleEl.textContent = 'No selection';
      subtitleEl.textContent = '';
      bodyEl.innerHTML = '<p class="gsidebar-empty">Select a tile to inspect it.</p>';
      return;
    }
    if (items.length === 1) {
      const it = items[0];
      titleEl.textContent = it.identity?.fileName || it.key;
      subtitleEl.textContent = [
        it.media?.width && it.media?.height ? `${it.media.width} × ${it.media.height}` : null,
        it.media?.mimetype,
      ].filter(Boolean).join(' · ');
      bodyEl.replaceChildren(renderItemBody(it));
      return;
    }
    titleEl.textContent = `${items.length} items selected`;
    subtitleEl.textContent = '';
    bodyEl.replaceChildren(renderGroupSummary(items));
  }

  /**
   * @param {import('../core/model.js').GalleryItem} it
   */
  function renderItemBody(it) {
    const wrap = document.createElement('div');
    wrap.className = 'gsidebar-fields';

    // A third element marks debug-level rows (machine identifiers). They render
    // in the monospace face, consistent with the debug chips and the fullscreen
    // info bar, so "info you'd only look at while debugging" is visibly
    // secondary to the human-readable properties.
    const rows = [
      ['Key', it.key, true],
      ['Type', it.type],
      ['Status', it.status],
      ['Origin', it.provenance?.origin],
      ['File size', it.media?.fileSize ? formatBytes(it.media.fileSize) : null],
      ['Added', formatDate(it.dates?.added)],
      ['Source', it.identity?.sourceSite],
      ['NSFW', it.nsfw?.rating],
      ['Hash', it.identity?.fileHash ? `${String(it.identity.fileHash).slice(0, 16)}…` : null, true],
    ];
    for (const [label, value, isDebug] of rows) {
      if (value === null || value === undefined || value === '') continue;
      const row = document.createElement('div');
      row.className = 'gsidebar-field' + (isDebug ? ' gsidebar-field-debug' : '');
      row.innerHTML = `<span class="gsidebar-field-label">${escapeHTML(label)}</span>` +
        `<span class="gsidebar-field-value">${escapeHTML(String(value))}</span>`;
      wrap.appendChild(row);
    }

    const tags = [...(it.tags?.civitai || []), ...(it.tags?.user || [])];
    if (tags.length) {
      const tagWrap = document.createElement('div');
      tagWrap.className = 'gsidebar-tags';
      for (const t of tags.slice(0, 40)) {
        const chip = document.createElement('span');
        chip.className = 'chip';
        chip.textContent = t;
        tagWrap.appendChild(chip);
      }
      wrap.appendChild(tagWrap);
    }
    return wrap;
  }

  /**
   * @param {import('../core/model.js').GalleryItem[]} items
   */
  function renderGroupSummary(items) {
    const wrap = document.createElement('div');
    wrap.className = 'gsidebar-fields';
    const distinct = (fn) => new Set(items.map(fn).filter((v) => v !== null && v !== undefined && v !== '')).size;
    const sample = (fn) => {
      const first = fn(items[0]);
      return distinct(fn) === 1 ? String(first) : `${items.filter((i) => fn(i) === first).length}/${items.length} · ${first}`;
    };
    const rows = [
      ['Types', distinct((i) => i.type)],
      ['Statuses', distinct((i) => i.status)],
      ['Mimetypes', distinct((i) => i.media?.mimetype)],
      ['Artists', distinct((i) => i.attributes?.artistName)],
      ['Total size', formatBytes(items.reduce((acc, i) => acc + (i.media?.fileSize || 0), 0))],
      ['Common mimetype', sample((i) => i.media?.mimetype || '—')],
    ];
    for (const [label, value] of rows) {
      const row = document.createElement('div');
      row.className = 'gsidebar-field';
      row.innerHTML = `<span class="gsidebar-field-label">${escapeHTML(label)}</span>` +
        `<span class="gsidebar-field-value">${escapeHTML(String(value))}</span>`;
      wrap.appendChild(row);
    }
    return wrap;
  }

  return { render };
}

/** @param {number} bytes */
function formatBytes(bytes) {
  if (!bytes) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  let v = bytes;
  let u = 0;
  while (v >= 1024 && u < units.length - 1) {
    v /= 1024;
    u += 1;
  }
  return `${v.toFixed(v >= 10 || u === 0 ? 0 : 1)} ${units[u]}`;
}

function formatDate(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d.toLocaleDateString();
}

/** @param {string} s */
function escapeHTML(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c] || c));
}
