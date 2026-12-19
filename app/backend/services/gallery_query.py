# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/query-model.md
# ──────────────────────────────────────────────────────────────────────────────
"""Unified gallery query engine.

``GalleryQuery`` accepts a ``GalleryQueryRequest`` (structured JSON) and
produces a ``GalleryQueryResponse`` containing any combination of:

- **summary** — total image count, tag count, top tags
- **images**  — a paginated page of display-item dicts
- **tags**    — tag detail rows for the filtered set

It replaces the CGI-string-based flow:
    parse_gallery_filter() → apply_gallery_filter() → _load_display_image_items_unified()

Internally it delegates to the existing ``ImageQueryService`` low-level
filter methods and reuses the display-item builders in ``main.py``.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import sqlalchemy as sa
from sqlalchemy import func, text
from sqlalchemy.orm import Session, joinedload

from models import (
    Artist,
    AuthorityTerm,
    ImageConceptObservation,
    ImageModel,
    ImageVariantGroupMembership,
    TagAuthority,
)
from services.display_item_builder import OVERFETCH_FACTOR as _OVERFETCH_FACTOR
from services.image_query_service import ImageQueryService
from services.query_model import (
    GalleryFilter,
    GalleryQueryRequest,
    GalleryQueryResponse,
    ImageItem,
    ImagePageSpec,
    PageInfo,
    SummaryResult,
    SummarySpec,
    TagDetailItem,
    TagDetailSpec,
    TopTag,
    filter_cache_key,
)

# ── Unfiltered aggregate cache ──────────────────────────────────────────────
# When constrained_ids is None (no filter), COUNT and tag aggregation are
# deterministic until data changes.  We cache these with a short TTL so the
# first request of each batch pays the cost but subsequent ones are free.
_UNFILTERED_CACHE_TTL = max(1.0, float(os.getenv("ATELIER_UNFILTERED_CACHE_TTL", "30")))
_unfiltered_cache_lock = threading.Lock()
_unfiltered_cache: dict[str, tuple[float, Any]] = {}


def _get_unfiltered(key: str) -> Optional[Any]:
    """Return cached value if still valid, else None."""
    entry = _unfiltered_cache.get(key)
    if entry is None:
        return None
    if time.monotonic() - entry[0] > _UNFILTERED_CACHE_TTL:
        del _unfiltered_cache[key]
        return None
    return entry[1]


def _set_unfiltered(key: str, value: Any) -> None:
    """Store value with current timestamp."""
    _unfiltered_cache[key] = (time.monotonic(), value)


# ── Sort-aware keyset cursors ───────────────────────────────────────────
# A cursor is either a bare id ("12345", id-sorted pages — the legacy
# format) or "<prefix>:<key>:<id>" where prefix names the sort column
# (e.g. "dm:...", "dc:...", "fs:...", "ci:...", "cp:...", "an:...").
# The keyset WHERE clause mirrors the ORDER BY so cursor pages are
# deterministic for every sort, not just id sorts.
_CURSOR_PREFIX_TO_SORT = {
    "dm": "date_modified",
    "dc": "date_created",
    "mc": "metadata_created",
    "fs": "file_size",
    "fh": "file_hash",
    "ci": "civitai_image_id",
    "cp": "civitai_post_id",
    "an": "artist",
}
_CURSOR_SORT_TO_PREFIX = {v: k for k, v in _CURSOR_PREFIX_TO_SORT.items()}
_CURSOR_PREFIXES = frozenset(_CURSOR_PREFIX_TO_SORT)


def _cursor_sort_column(sort: str):
    """Map a sort literal to its (column, prefix) pair, or (None, None)
    when the sort is id-based (bare-id cursor)."""
    if sort == "date_modified":
        return ImageModel.date_modified, "dm"
    if sort == "date_created":
        return ImageModel.date_created, "dc"
    if sort == "metadata_created":
        return ImageModel.metadata_created, "mc"
    if sort == "file_size":
        return ImageModel.file_size, "fs"
    if sort == "file_hash":
        return ImageModel.file_hash, "fh"
    if sort == "civitai_image_id":
        return ImageModel.civitai_image_id, "ci"
    if sort == "civitai_post_id":
        return ImageModel.civitai_post_id, "cp"
    if sort == "artist":
        return Artist.name, "an"
    return None, None


def _encode_cursor_value(value) -> str:
    """Serialize a cursor key value (datetime/int/str) into a cursor string."""
    if value is None:
        return "null"
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _decode_cursor_key(prefix: str, raw: str):
    """Decode a '<prefix>:<key>:<id>' cursor into (key_value, id).

    The key value is parsed per the prefix's column type: ints for
    numeric columns, ISO strings for datetimes, plain strings for names,
    and None for the 'null' marker (nulls_last pages).
    """
    # raw looks like '<prefix>:<key>:<id>' — split from the RIGHT so keys
    # containing ':' (artist names never do, but ISO datetimes could in
    # exotic microsecond formats) survive.
    body = raw.split(":", 1)[1] if ":" in raw else raw
    key_part, id_part = body.rsplit(":", 1)
    try:
        cursor_id = int(id_part)
    except (ValueError, TypeError):
        return None
    if key_part == "null":
        return (None, cursor_id)
    if prefix in ("fs", "ci", "cp"):
        try:
            return (int(key_part), cursor_id)
        except (ValueError, TypeError):
            return None
    if prefix in ("dm", "dc", "mc"):
        try:
            return (datetime.fromisoformat(key_part), cursor_id)
        except (ValueError, TypeError):
            return (key_part, cursor_id)  # tolerate non-ISO legacy keys
    return (key_part, cursor_id)  # "an": artist name string


def _keyset_where_clause(sort: str, cursor_key, order: str):
    """Build the keyset WHERE for a (key, id) cursor.

    Mirrors ORDER BY <col> <dir>, id <dir> with nulls_last: rows strictly
    PAST the cursor position. For DESC ordering the next rows have
    SMALLER key values (col < key, or col = key AND id < cursor_id);
    for ASC, larger. A NULL key cursor (trailing nulls block) yields no
    further rows.
    """
    key_col, _prefix = _cursor_sort_column(sort)
    if key_col is None:
        return text("1 = 1")
    key_value, cursor_id = cursor_key
    if key_value is None:
        # Cursor sits in the trailing NULL block: nothing follows it.
        return text("1 = 0")
    if order == "desc":
        return sa.or_(
            key_col < key_value,
            sa.and_(key_col == key_value, ImageModel.id < cursor_id),
        )
    return sa.or_(
        key_col > key_value,
        sa.and_(key_col == key_value, ImageModel.id > cursor_id),
    )


class GalleryQuery:
    """Execute a unified gallery query.

    Usage::

        gq = GalleryQuery(db=db, query_service=srv, config=_config_dict)
        resp = gq.execute(request)
    """

    def __init__(
        self,
        *,
        db: Session,
        query_service: ImageQueryService,
        image_library_path: str,
        image_resources_path: str,
        # Lazy-imported callables from main.py to avoid circular imports.
        active_image_filter: Any = None,
        apply_image_list_filters: Any = None,
        build_display_items_for_image: Any = None,
        merge_duplicate_grouped_items: Any = None,
        read_nsfw_ratings_for_image: Any = None,
        get_video_poster_path: Any = None,
        get_video_thumbnail_path: Any = None,
        image_data_from_db: Any = None,
    ):
        self._db = db
        self._qs = query_service
        self._image_library_path = image_library_path
        self._image_resources_path = image_resources_path
        # External callables (injected to avoid importing main.py)
        self._active_image_filter = active_image_filter
        # Base filter chosen for the most recent _resolve_filter call.
        # Usually the injected active filter; relaxed to admit placeholder
        # rows when included status terms target inactive rows (e.g.
        # status:civitai_deleted tombstones).
        self._last_base_image_filter = active_image_filter()
        self._apply_image_list_filters = apply_image_list_filters
        self._build_display_items_for_image = build_display_items_for_image
        self._merge_duplicate_grouped_items = merge_duplicate_grouped_items
        self._read_nsfw_ratings_for_image = read_nsfw_ratings_for_image
        self._get_video_poster_path = get_video_poster_path
        self._get_video_thumbnail_path = get_video_thumbnail_path
        self._image_data_from_db = image_data_from_db

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def execute(self, request: GalleryQueryRequest) -> GalleryQueryResponse:
        """Execute the full query and return a ``GalleryQueryResponse``."""
        # 1. Resolve filter → constrained image IDs (or None for unfiltered)
        constrained_ids = self._resolve_filter(request.filter, request.search)

        # 2. Pre-compute shared values that multiple sections may need.
        #    - total_count: used by both summary.total_images and page.total
        #    - tag_rows:    used by both summary.top_tags and tags section
        total_count: Optional[int] = None
        tag_rows: Optional[list[tuple]] = None

        need_total_count = (
            (request.summary is not None
             and "total_images" in (request.summary.fields or []))
            or request.images is not None
        )
        need_tag_rows = (
            (request.summary is not None
             and ("total_tags" in (request.summary.fields or [])
                  or "top_tags" in (request.summary.fields or [])))
            or request.tags is not None
        )

        if need_total_count:
            total_count = self._count_images(constrained_ids, request.search)

        if need_tag_rows:
            # When tags section is also requested, we need ALL rows so that
            # _compute_tag_details can paginate/slice in Python.  Otherwise
            # we only need the summary's top-N.
            if request.tags is not None:
                limit = 0  # unlimited
            else:
                limit = (request.summary.top_tags_limit
                         if request.summary is not None else 20)
            tag_rows = self._query_top_tags(constrained_ids, limit)

        # 3. Compute optional sections using shared intermediates.
        summary = None
        if request.summary is not None:
            summary = self._compute_summary(
                request.summary, constrained_ids, request.search,
                _total_count=total_count,
                _tag_rows=tag_rows,
            )

        images = None
        page = None
        if request.images is not None:
            images, page = self._fetch_image_page(
                request.images, constrained_ids, request.search,
                _total_count=total_count,
            )

        tags = None
        if request.tags is not None:
            tags = self._compute_tag_details(
                request.tags, constrained_ids,
                _tag_rows=tag_rows,
            )

        return GalleryQueryResponse(
            filter_echo=request.filter.model_dump(),
            summary=summary,
            page=page,
            images=images,
            tags=tags,
        )

    # ------------------------------------------------------------------
    # Filter resolution
    # ------------------------------------------------------------------

    def _resolve_filter(
        self,
        gallery_filter: GalleryFilter,
        search: Optional[str],
    ) -> Optional[set[int]]:
        """Apply all filter clauses and return constrained IDs (or None).

        Results are cached in the shared ``_search_cache`` keyed by a
        deterministic hash of the filter + search.  A cache hit avoids
        re-executing the filter query, which is the expensive part.
        """
        from utils.cache import _build_search_cache_key, _search_cache_get, _search_cache_put  # noqa: PLC0415

        # ── Decide base filter (before any early return) ─────────────────
        # Convert structured filter to the flat format parse_gallery_filter
        # expects, then check whether included status terms target rows the
        # standard active filter hides (e.g. status:civitai_deleted
        # tombstones are image_status='placeholder').  Widening must be
        # decided up-front so cached and uncached paths behave identically.
        from services.gallery_filter_service import (
            apply_gallery_filter,
            parse_gallery_filter,
            relaxed_active_image_filter,
            status_terms_include_inactive,
        )

        included_strs = self._flatten_filter_to_strings(gallery_filter.included)
        excluded_strs = self._flatten_filter_to_strings(gallery_filter.excluded)
        hidden_strs = self._flatten_filter_to_strings(gallery_filter.hidden)
        missing_strs = gallery_filter.missing  # already flat list

        parsed = parse_gallery_filter(included_strs, excluded_strs, hidden_strs, missing_strs)
        self._last_base_image_filter = (
            relaxed_active_image_filter()
            if status_terms_include_inactive(parsed)
            else self._active_image_filter()
        )

        # ── Check cache ─────────────────────────────────────────────────
        _UNFILTERED_SENTINEL = object()
        fkey = filter_cache_key(gallery_filter, search)
        cache_key = _build_search_cache_key(
            "constrained_ids", payload={"filter_key": fkey},
        )
        cached = _search_cache_get(cache_key)
        if cached is not None:
            # Cache stores frozenset for filtered, or "unfiltered" string for None.
            if isinstance(cached, frozenset):
                return set(cached)
            if cached == "unfiltered":
                return None
            return cached

        # ── Compute ─────────────────────────────────────────────────────
        images_query = (
            self._db.query(ImageModel)
            .options(
                joinedload(ImageModel.artist),
                joinedload(ImageModel.license),
                joinedload(ImageModel.collections),
            )
            .filter(self._last_base_image_filter)
        )

        # Text search
        if search:
            images_query = self._apply_image_list_filters(
                images_query, search=search,
            )

        filtered_query, constrained_ids = apply_gallery_filter(
            images_query, parsed, self._db, self._qs,
        )

        # When relational filters (collection, source, artist, etc.) were
        # applied to the query but no ID-based filters (tag, feature, nsfw,
        # status, missing) exist, constrained_ids will be None.  Materialize
        # IDs from the filtered query so callers get the right set.
        if constrained_ids is None and parsed.has_relational_filters():
            constrained_ids = set(
                row[0] for row in
                filtered_query.with_entities(ImageModel.id).all()
            )

        # ── Store in cache ──────────────────────────────────────────────
        # frozenset for filtered IDs, "unfiltered" string for None (avoids
        # ambiguity with _search_cache_get returning None on miss).
        cache_value: object = frozenset(constrained_ids) if constrained_ids is not None else "unfiltered"
        _search_cache_put(cache_key, cache_value, ttl_seconds=30.0)

        return constrained_ids

    @staticmethod
    def _flatten_filter_to_strings(
        filter_dict: dict[str, Any],
    ) -> list[str]:
        """Convert structured filter dict to flat "type:value" strings.

        AND-of-ORs values are flattened — the current filter service
        doesn't support OR groups natively, so each value becomes a
        separate AND term.  This preserves the existing behaviour while
        the service is being migrated.

        Example input:
            {"tag": "anthro", "collection": [["MLP", "Pony"], ["Favorites"]]}
        Output:
            ["tag:anthro", "collection:MLP", "collection:Pony", "collection:Favorites"]
        """
        result: list[str] = []
        for term_type, value in filter_dict.items():
            if isinstance(value, str):
                result.append(f"{term_type}:{value}")
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, str):
                        result.append(f"{term_type}:{item}")
                    elif isinstance(item, list):
                        for sub in item:
                            result.append(f"{term_type}:{sub}")
        return result

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def _compute_summary(
        self,
        spec: SummarySpec,
        constrained_ids: Optional[set[int]],
        search: Optional[str],
        *,
        _total_count: Optional[int] = None,
        _tag_rows: Optional[list[tuple]] = None,
    ) -> SummaryResult:
        """Compute summary counts for the filtered set."""
        result = SummaryResult()
        fields = set(spec.fields)

        if "total_images" in fields:
            if _total_count is not None:
                result.total_images = _total_count
            else:
                result.total_images = self._count_images(constrained_ids, search)

        if "total_tags" in fields or "top_tags" in fields:
            if _tag_rows is not None:
                tag_rows = _tag_rows
            else:
                tag_rows = self._query_top_tags(constrained_ids, spec.top_tags_limit)
            if "total_tags" in fields:
                result.total_tags = sum(r[1] for r in tag_rows)
            if "top_tags" in fields:
                result.top_tags = [
                    TopTag(name=r[0], count=r[1], source=r[2] if len(r) > 2 else None)
                    for r in tag_rows
                ]

        return result

    def _count_images(
        self,
        constrained_ids: Optional[set[int]],
        search: Optional[str],
    ) -> int:
        if constrained_ids is not None:
            return len(constrained_ids)
        # Unfiltered count: try cache first.
        cache_key = f"count:{search or ''}"
        cached = _get_unfiltered(cache_key)
        if cached is not None:
            return cached
        q = (
            self._db.query(func.count(ImageModel.id))
            .filter(self._active_image_filter())
        )
        if search:
            q = self._apply_image_list_filters(q, search=search)
        result = q.scalar() or 0
        _set_unfiltered(cache_key, result)
        return result

    def _query_top_tags(
        self,
        constrained_ids: Optional[set[int]],
        limit: int,
    ) -> list[tuple]:
        """Query top tags from authority_terms for the filtered set.

        Returns list of (name, count, source) tuples, sorted by count DESC.
        When *constrained_ids* is None (unfiltered), the full aggregation is
        cached with a short TTL.
        """
        # Unfiltered case: try cache first.
        if constrained_ids is None:
            cache_key = "top_tags:all"
            cached = _get_unfiltered(cache_key)
            if cached is not None:
                rows = cached
                if limit > 0:
                    rows = rows[:limit]
                return rows

        from models import (
            AuthorityTerm,
            TagAuthority,
            ImageConceptObservation,
        )

        # Base join: authority_terms → image_concept_observations
        q = (
            self._db.query(
                AuthorityTerm.external_name,
                func.count(ImageConceptObservation.id).label("cnt"),
                TagAuthority.name.label("source"),
            )
            .join(
                ImageConceptObservation,
                ImageConceptObservation.authority_term_id == AuthorityTerm.id,
            )
            .join(
                TagAuthority,
                TagAuthority.id == AuthorityTerm.authority_id,
            )
            .group_by(AuthorityTerm.external_name, TagAuthority.name)
        )

        if constrained_ids is not None:
            q = q.filter(
                ImageConceptObservation.image_id.in_(list(constrained_ids))
            )

        q = q.order_by(func.count(ImageConceptObservation.id).desc())

        if constrained_ids is None and limit == 0:
            # Cache the full unlimited result.
            rows = q.all()
            _set_unfiltered("top_tags:all", rows)
            return rows

        if limit > 0:
            q = q.limit(limit)
        return q.all()

    # ------------------------------------------------------------------
    # Image page
    # ------------------------------------------------------------------

    def _fetch_image_page(
        self,
        spec: ImagePageSpec,
        constrained_ids: Optional[set[int]],
        search: Optional[str],
        *,
        _total_count: Optional[int] = None,
    ) -> tuple[list[ImageItem], PageInfo]:
        """Fetch a page of images with display-item building.

        Returns (display_items, page_info).
        """
        db = self._db
        limit = spec.limit

        # Base query — use the filter chosen by _resolve_filter so pages
        # match the constrained ID set (relaxed when the filter includes
        # status terms that target inactive rows).
        images_query = (
            db.query(ImageModel)
            .options(
                joinedload(ImageModel.artist),
                joinedload(ImageModel.license),
                joinedload(ImageModel.collections),
            )
            .filter(self._last_base_image_filter)
        )

        if search:
            images_query = self._apply_image_list_filters(
                images_query, search=search,
            )

        # Constrained IDs
        if constrained_ids is not None:
            if constrained_ids:
                images_query = images_query.filter(
                    ImageModel.id.in_(list(constrained_ids))
                )
            else:
                images_query = images_query.filter(text("1 = 0"))

        # Sort — each branch builds the order-by column list. date_added uses
        # the id (insertion order) as a stable proxy — order asc/desc
        # distinguishes oldest/newest first. date_created/date_modified use
        # nulls_last so undated rows cluster at the end deterministically;
        # the id tiebreaker keeps pagination stable.
        sort = spec.sort
        order = spec.order

        def _asc(col):
            return col.asc().nulls_last()

        def _desc(col):
            return col.desc().nulls_last()

        if sort == "date_modified":
            _order_cols = [ImageModel.date_modified, ImageModel.id]
        elif sort == "date_created":
            _order_cols = [ImageModel.date_created, ImageModel.id]
        elif sort == "metadata_created":
            # True creation/publication date from image metadata (envelope
            # retention design §7) — NOT file stat times.
            _order_cols = [ImageModel.metadata_created, ImageModel.id]
        elif sort == "file_size":
            _order_cols = [ImageModel.file_size, ImageModel.id]
        elif sort == "file_hash":
            _order_cols = [ImageModel.file_hash, ImageModel.id]
        elif sort == "civitai_image_id":
            _order_cols = [ImageModel.civitai_image_id, ImageModel.id]
        elif sort == "civitai_post_id":
            # Post grouping: same-post images adjacent; nulls (non-civitai)
            # last regardless of direction so they cluster at the end.
            _order_cols = [ImageModel.civitai_post_id, ImageModel.id]
        elif sort == "artist":
            # Artist name via the artist relationship (outerjoin keeps
            # artist-less images); nulls_last clusters them at the end.
            images_query = images_query.outerjoin(ImageModel.artist)
            _order_cols = [Artist.name, ImageModel.id]
        elif sort == "random":
            _order_cols = [func.random()]
        else:
            # date_added (default) and legacy "last_added": id insertion order.
            _order_cols = [ImageModel.id]

        if order == "desc":
            images_query = images_query.order_by(*[_desc(c) for c in _order_cols])
        else:
            images_query = images_query.order_by(*[_asc(c) for c in _order_cols])

        # Random sort is non-deterministic — keyset cursors are meaningless;
        # fall back to offset pagination for it.
        _cursor_keyset_ok = sort != "random"

        # Cursor / offset pagination
        use_overfetch = spec.group_variants
        # Keyset cursor: "id" for id-sorted pages, "sortkey:id" for column
        # sorts (decoded below). Random uses offset fallback.
        use_cursor = (use_overfetch or spec.cursor is not None) and _cursor_keyset_ok
        cursor_id = None
        cursor_key = None  # (sort-column value, id) for keyset pages
        if spec.cursor is not None and _cursor_keyset_ok:
            raw_cursor = str(spec.cursor)
            parts = raw_cursor.split(":", 1)
            try:
                if len(parts) == 2 and parts[0] in _CURSOR_PREFIXES:
                    # '<prefix>:<key>:<id>' — _decode_cursor_key parses both
                    # the typed key value AND the trailing id.
                    cursor_key = _decode_cursor_key(parts[0], raw_cursor)
                    cursor_id = cursor_key[1] if cursor_key is not None else None
                else:
                    # Legacy bare-id cursor (id sort, or pre-multi-sort pages)
                    cursor_id = int(raw_cursor)
            except (ValueError, TypeError):
                cursor_id = None
                cursor_key = None

        if cursor_id is not None:
            if cursor_key is not None:
                images_query = images_query.filter(
                    _keyset_where_clause(sort, cursor_key, order)
                )
            elif order == "desc":
                images_query = images_query.filter(ImageModel.id < cursor_id)
            else:
                images_query = images_query.filter(ImageModel.id > cursor_id)
        elif spec.cursor is not None and not _cursor_keyset_ok:
            # Random sort with a cursor: fall back to offset approximation.
            pass

        if use_overfetch or (cursor_id is not None):
            if use_overfetch:
                images_query = images_query.limit(limit * _OVERFETCH_FACTOR)
            else:
                images_query = images_query.limit(limit)
        elif spec.offset is not None and spec.offset > 0:
            images_query = images_query.offset(spec.offset).limit(limit)
        else:
            images_query = images_query.limit(limit)

        images = images_query.all()
        # Remember the original page boundary before variant-group expansion
        # so the cursor reflects the actual pagination position.
        _page_images = list(images)

        # Build display items
        image_to_variant_group: dict[int, int] = {}
        if spec.group_variants:
            image_ids = [img.id for img in images]
            fetched_id_set = set(image_ids)
            try:
                membership_rows = (
                    db.query(
                        ImageVariantGroupMembership.image_id,
                        ImageVariantGroupMembership.group_id,
                    )
                    .filter(ImageVariantGroupMembership.image_id.in_(image_ids))
                    .all()
                )
                for img_id, grp_id in membership_rows:
                    if img_id not in image_to_variant_group:
                        image_to_variant_group[img_id] = grp_id
            except Exception:
                membership_rows = []

            # ── Expand variant groups: fetch sibling members not in page ──
            # When variant group members are spread across a wide ID range,
            # cursor-based pagination may exclude some siblings. We backfill
            # them so every displayed group is complete.
            if membership_rows:
                group_ids = {grp_id for _, grp_id in membership_rows}
                sibling_rows = (
                    db.query(
                        ImageVariantGroupMembership.image_id,
                        ImageVariantGroupMembership.group_id,
                    )
                    .filter(ImageVariantGroupMembership.group_id.in_(group_ids))
                    .all()
                )
                missing_ids = {
                    sib_id for sib_id, _ in sibling_rows
                    if sib_id not in fetched_id_set
                }
                if missing_ids:
                    missing_query = (
                        db.query(ImageModel)
                        .options(
                            joinedload(ImageModel.artist),
                            joinedload(ImageModel.license),
                            joinedload(ImageModel.collections),
                        )
                        .filter(ImageModel.id.in_(list(missing_ids)))
                        .filter(self._last_base_image_filter)
                    )
                    if constrained_ids is not None:
                        if constrained_ids:
                            missing_query = missing_query.filter(
                                ImageModel.id.in_(list(constrained_ids))
                            )
                        else:
                            missing_query = missing_query.filter(text("1 = 0"))
                    missing_images = missing_query.all()
                    if missing_images:
                        images.extend(missing_images)
                        for img_id, grp_id in sibling_rows:
                            if img_id not in image_to_variant_group:
                                image_to_variant_group[img_id] = grp_id

        # ── Batched tag query ────────────────────────────────────────────
        # Fetch civitai, prompt, and danbooru tags for ALL images on the
        # page in a single query, then group by (image_id, authority).
        _TAG_AUTHORITIES = ("civitai", "prompt", "danbooru")
        image_ids = [img.id for img in images]
        _tags_by_image: dict[int, dict[str, list[str]]] = {}
        if image_ids:
            tag_rows = (
                db.query(
                    ImageConceptObservation.image_id,
                    TagAuthority.name,
                    AuthorityTerm.external_name,
                )
                .join(
                    AuthorityTerm,
                    AuthorityTerm.id == ImageConceptObservation.authority_term_id,
                )
                .join(TagAuthority, TagAuthority.id == AuthorityTerm.authority_id)
                .filter(
                    ImageConceptObservation.image_id.in_(image_ids),
                    TagAuthority.name.in_(_TAG_AUTHORITIES),
                )
                .order_by(AuthorityTerm.external_name.asc())
                .all()
            )
            for img_id, authority, tag_name in tag_rows:
                if tag_name:
                    _tags_by_image.setdefault(img_id, {}).setdefault(
                        authority, [],
                    ).append(tag_name)

        # ── Per-image display-item construction ──────────────────────────
        display_items: list[dict[str, Any]] = []
        for image in images:
            db_dict = self._image_data_from_db(image).to_dict()
            db_dict["exif_data"] = None
            db_dict["civitai_data"] = None
            db_dict["json_metadata"] = None
            merged = db_dict

            if (image.mimetype or "").lower().startswith("video/"):
                image_path = Path(self._image_library_path) / str(image.file_path)
                poster_path = self._get_video_poster_path(
                    image_path, self._image_resources_path,
                )
                thumb_path = self._get_video_thumbnail_path(
                    image_path, self._image_resources_path,
                )
                if poster_path.exists() and poster_path.is_file():
                    merged["video_poster_url"] = f"/api/images/{image.file_hash}/video_poster"
                if thumb_path.exists() and thumb_path.is_file():
                    merged["video_thumbnail_url"] = (
                        f"/api/images/{image.file_hash}/video_thumbnail"
                    )

            merged["collection_names"] = [c.name for c in image.collections]
            merged["collection_ids"] = [c.id for c in image.collections]
            # True metadata creation date (envelope retention design §7).
            merged["metadata_created"] = (
                image.metadata_created.isoformat()
                if image.metadata_created is not None
                else None
            )
            merged["artist_name"] = (
                image.artist.name if image.artist is not None else None
            )
            merged["artist_deleted"] = (
                image.artist.civitai_user_deleted if image.artist is not None else None
            )
            merged["artist_original_name"] = (
                image.artist.civitai_user_original_name if image.artist is not None else None
            )
            nsfw_ratings = self._read_nsfw_ratings_for_image(image)
            merged["nsfw_ratings"] = nsfw_ratings
            merged["nsfw_rating"] = nsfw_ratings[0] if nsfw_ratings else None
            merged["user_nsfw_rating"] = image.user_nsfw_rating
            merged["user_nsfw_safety_class"] = image.user_nsfw_safety_class
            db_user_tags = getattr(image, "user_tags", None)
            if isinstance(db_user_tags, list) and db_user_tags:
                merged["user_tags"] = db_user_tags
            db_user_neg_tags = getattr(image, "user_negative_tags", None)
            if isinstance(db_user_neg_tags, list) and db_user_neg_tags:
                merged["user_negative_tags"] = db_user_neg_tags

            # Assign pre-fetched tags from batched query
            img_tags = _tags_by_image.get(image.id, {})
            merged["civitai_tags"] = img_tags.get("civitai", [])
            merged["prompt_tags"] = img_tags.get("prompt", [])
            merged["danbooru_tags"] = img_tags.get("danbooru", [])

            display_items.extend(
                self._build_display_items_for_image(
                    image,
                    merged,
                    group_variants=spec.group_variants,
                    variant_group_id=image_to_variant_group.get(image.id),
                )
            )

        if spec.group_variants:
            display_items = self._merge_duplicate_grouped_items(display_items)

        # Pagination info
        next_cursor: Optional[str] = None
        has_more = False
        raw_count = len(display_items)
        if use_cursor or use_overfetch:
            overfetch_limit = limit * _OVERFETCH_FACTOR
            _overfetch_hit_ceiling = (
                use_overfetch and len(_page_images) >= overfetch_limit
            )
            if raw_count > limit:
                display_items = display_items[:limit]
                # We had to truncate — there is definitely more data.
                has_more = True
            elif _overfetch_hit_ceiling:
                # Variant collapsing reduced the overfetch window below
                # `limit`, but the DB query hit its row ceiling — there are
                # more rows beyond this page.
                has_more = True
            elif len(_page_images) >= limit:
                # Cursor/overfetch path: full page of rows fetched — more
                # rows likely exist.
                has_more = True
        elif len(_page_images) >= limit:
            # Flat (offset) mode: a full page means more rows are likely;
            # emit a cursor so clients can request the next page. Offset
            # remains available for random sort (keyset is meaningless).
            has_more = True

        # Use the original page (before variant-group expansion) for the
        # cursor so pagination stays deterministic. Keyset cursors encode
        # the sort column value; id sorts keep the legacy bare-id format.
        def _emit_cursor(last_img) -> Optional[str]:
            if last_img is None:
                return None
            if sort in ("date_modified", "date_created", "metadata_created",
                        "file_size", "file_hash", "civitai_image_id", "civitai_post_id", "artist"):
                if sort == "date_modified":
                    key_val = last_img.date_modified
                elif sort == "date_created":
                    key_val = last_img.date_created
                elif sort == "metadata_created":
                    key_val = last_img.metadata_created
                elif sort == "file_size":
                    key_val = last_img.file_size
                elif sort == "file_hash":
                    key_val = last_img.file_hash
                elif sort == "civitai_image_id":
                    key_val = last_img.civitai_image_id
                elif sort == "civitai_post_id":
                    key_val = last_img.civitai_post_id
                else:
                    key_val = last_img.artist.name if last_img.artist else None
                prefix = _CURSOR_SORT_TO_PREFIX[sort]
                return f"{prefix}:{_encode_cursor_value(key_val)}:{last_img.id}"
            return str(last_img.id)

        if has_more and _page_images and sort != "random":
            next_cursor = _emit_cursor(_page_images[-1])
        else:
            next_cursor = None

        # Total count
        if _total_count is not None:
            total_count = _total_count
        else:
            total_count = self._count_images(constrained_ids, search)

        page_info = PageInfo(
            offset=spec.offset or 0,
            limit=limit,
            total=total_count,
            next_cursor=next_cursor,
            has_more=has_more,
        )

        # Wrap raw dicts as ImageItem (allows extra fields)
        image_items = [ImageItem(**item) for item in display_items]
        return image_items, page_info

    # ------------------------------------------------------------------
    # Tag details
    # ------------------------------------------------------------------

    def _compute_tag_details(
        self,
        spec: TagDetailSpec,
        constrained_ids: Optional[set[int]],
        *,
        _tag_rows: Optional[list[tuple]] = None,
    ) -> list[TagDetailItem]:
        """Compute tag detail rows for the filtered set.

        When ``_tag_rows`` is provided (pre-computed by the caller from
        ``_query_top_tags``), we slice/filter them in Python instead of
        hitting the DB again.  This is a significant win when both summary
        and tags are requested in the same call.
        """
        # Fast path: reuse pre-computed rows.
        if _tag_rows is not None:
            rows = _tag_rows
            # Apply optional source filter.
            if spec.source is not None:
                src_lower = spec.source.lower()
                rows = [r for r in rows if len(r) > 2 and r[2].lower() == src_lower]
            # Apply offset/limit in Python.
            offset = spec.offset or 0
            rows = rows[offset: offset + spec.limit]
            return [
                TagDetailItem(name=r[0], count=r[1], source=r[2] if len(r) > 2 else None)
                for r in rows
            ]

        # Slow path: query DB.
        from models import (
            AuthorityTerm,
            TagAuthority,
            ImageConceptObservation,
        )

        q = (
            self._db.query(
                AuthorityTerm.external_name,
                func.count(ImageConceptObservation.id).label("cnt"),
                TagAuthority.name.label("source"),
            )
            .join(
                ImageConceptObservation,
                ImageConceptObservation.authority_term_id == AuthorityTerm.id,
            )
            .join(
                TagAuthority,
                TagAuthority.id == AuthorityTerm.authority_id,
            )
            .group_by(AuthorityTerm.external_name, TagAuthority.name)
            .order_by(func.count(ImageConceptObservation.id).desc())
        )

        if constrained_ids is not None:
            q = q.filter(
                ImageConceptObservation.image_id.in_(list(constrained_ids))
            )

        if spec.source is not None:
            q = q.filter(func.lower(TagAuthority.name) == spec.source.lower())

        q = q.offset(spec.offset).limit(spec.limit)
        rows = q.all()

        return [
            TagDetailItem(name=r[0], count=r[1], source=r[2])
            for r in rows
        ]
