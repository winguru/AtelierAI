# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/gallery-filter.md
# ──────────────────────────────────────────────────────────────────────────────
"""Faceted value counts for gallery attribute filters.

A *facet* is the list of distinct values for one filterable attribute,
each with the number of images that would match if that value were chosen.
Counts honour the rest of the active filter (every other term stays applied)
but ignore the facet's own attribute, so picking ``base_model:Pony`` does not
collapse the other base-model choices to zero — standard faceted-search
behaviour.

All counting is done by the database over the normalized tables populated by
``scripts/backfill_generation_metadata.py``. Nothing is sampled from loaded
tiles, so ``video/mp4`` is offered even when no video is on screen (the
original gallery's "you must have some resources to sample" limitation).

Attributes
----------
``mimetype`` / ``source``
    Direct ``images`` columns.
``base_model`` / ``checkpoint`` / ``lora`` / ``resource_type``
    ``generation_resources`` joined through ``generation_processes``.
    Values are matched case-insensitively (``normalized_name`` /
    ``lower(base_model_name)``) exactly as the filter terms are.
``nsfw``
    ``images.civitai_nsfw_level`` bit flags expanded to the PG/PG13/R/X/XXX
    labels the ``nsfw:`` filter term accepts.

Use :func:`facet_values` directly, or :func:`facets_payload` for the HTTP
shape (several attributes at once, each with counts and an optional
``q`` substring narrowing).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from models import (
    Artist,
    AuthorityTerm,
    CollectionModel,
    GenerationProcess,
    GenerationResource,
    ImageCollectionMembership,
    ImageConceptObservation,
    ImageModel,
)
from schemas import ParsedGalleryFilter
from services.gallery_filter_service import (
    apply_gallery_filter,
    relaxed_active_image_filter,
    status_terms_include_inactive,
)
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Query, Session

logger = logging.getLogger(__name__)

#: Attributes the endpoint accepts, in display order.
FACET_ATTRIBUTES: tuple[str, ...] = (
    "mimetype",
    "source",
    "nsfw",
    "software",
    "base_model",
    "resource_type",
    "checkpoint",
    "lora",
    "artist",
    "collection",
    "tag",
)

#: civitai_nsfw_level bit → rating label (mirrors ImageQueryService NSFW labels).
_NSFW_BITS: tuple[tuple[int, str], ...] = (
    (1, "pg"),
    (2, "pg13"),
    (4, "r"),
    (8, "x"),
    (16, "xxx"),
)

#: Attributes served from generation_resources: (attribute, resource_type filter).
#: ``None`` resource_type means "any resource type".
_RESOURCE_FACETS: dict[str, str | None] = {
    "base_model": None,
    "checkpoint": "checkpoint",
    "lora": "lora",
    "resource_type": None,
}


# ---------------------------------------------------------------------------
# Filter handling
# ---------------------------------------------------------------------------

def _parsed_without(parsed: ParsedGalleryFilter, attribute: str) -> ParsedGalleryFilter:
    """Copy of ``parsed`` with every term for ``attribute`` removed.

    Facet counts for an attribute must not be constrained by that same
    attribute's current selection (see module docstring).
    """
    def strip(group: dict[str, list[str]]) -> dict[str, list[str]]:
        return {k: list(v) for k, v in group.items() if k != attribute}

    return ParsedGalleryFilter(
        included_by_type=strip(parsed.included_by_type),
        excluded_by_type=strip(parsed.excluded_by_type),
        hidden_by_type=strip(parsed.hidden_by_type) if attribute != "nsfw" else dict(parsed.hidden_by_type),
        missing_keys=set(parsed.missing_keys),
        missing_features=set(parsed.missing_features),
        raw_text=parsed.raw_text,
        dry_run=parsed.dry_run,
    )


def _constrained_image_ids(
    db: Session,
    parsed: ParsedGalleryFilter,
    attribute: str,
    query_service,
    active_image_filter: Callable,
) -> Query:
    """``SELECT images.id`` with every active term applied except ``attribute``.

    The base filter is relaxed when an included status term targets rows the
    standard active set excludes (gallery-filter.md: only *included* status
    terms widen the base).
    """
    scoped = _parsed_without(parsed, attribute)
    base = (
        relaxed_active_image_filter()
        if status_terms_include_inactive(scoped)
        else active_image_filter()
    )
    images_query = db.query(ImageModel.id).filter(base)
    images_query, pre_ids = apply_gallery_filter(images_query, scoped, db, query_service)
    if pre_ids is not None:
        images_query = images_query.filter(ImageModel.id.in_(pre_ids))
    return images_query


# ---------------------------------------------------------------------------
# Counting
# ---------------------------------------------------------------------------

def _count_column_values(
    db: Session,
    column: ColumnElement,
    images_query: Query,
    *,
    q: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    """GROUP BY a column on ``images`` restricted to ``images_query``."""
    value_expr = func.lower(func.coalesce(column, ""))
    stmt = (
        select(value_expr.label("value"), func.count(ImageModel.id).label("count"))
        .where(ImageModel.id.in_(images_query))
        .group_by(value_expr)
        .order_by(func.count(ImageModel.id).desc(), value_expr)
        .limit(limit)
    )
    if q:
        stmt = stmt.where(value_expr.like(f"%{q.lower()}%"))
    rows = db.execute(stmt).all()
    return [{"value": v, "count": int(n)} for v, n in rows if v]


def _count_resource_values(
    db: Session,
    value_expr: ColumnElement,
    images_query: Query,
    *,
    resource_type: str | None,
    q: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    """GROUP BY a generation_resources column, counting distinct images."""
    conditions = [value_expr.is_not(None)]
    if resource_type is not None:
        conditions.append(GenerationResource.resource_type == resource_type)
    stmt = (
        select(value_expr.label("value"), func.count(func.distinct(GenerationProcess.image_id)).label("count"))
        .join(GenerationProcess, GenerationProcess.id == GenerationResource.process_id)
        .where(*conditions)
        .where(GenerationProcess.image_id.in_(images_query))
        .group_by(value_expr)
        .order_by(func.count(func.distinct(GenerationProcess.image_id)).desc(), value_expr)
        .limit(limit)
    )
    if q:
        stmt = stmt.where(func.lower(value_expr).like(f"%{q.lower()}%"))
    rows = db.execute(stmt).all()
    return [{"value": v, "count": int(n)} for v, n in rows]


def _count_joined_values(
    db: Session,
    value_expr: ColumnElement,
    join_key,  # column on the joined table that links to images.id
    images_query: Query,
    *,
    q: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    """GROUP BY a column on a table joined to ``images`` 1:N (artist).

    Grouped on ``lower(value)`` so the facet value is exactly what the
    ``artist:`` term matches (case-insensitive) and artists differing only
    by case are not split into separate rows.
    """
    value_expr = func.lower(value_expr)
    stmt = (
        select(value_expr.label("value"), func.count(func.distinct(ImageModel.id)).label("count"))
        .select_from(ImageModel)
        .join(join_key[0], join_key[1])
        .where(ImageModel.id.in_(images_query))
        .where(value_expr.is_not(None))
        .group_by(value_expr)
        .order_by(func.count(func.distinct(ImageModel.id)).desc(), value_expr)
        .limit(limit)
    )
    if q:
        stmt = stmt.where(value_expr.like(f"%{q.lower()}%"))
    rows = db.execute(stmt).all()
    return [{"value": v, "count": int(n)} for v, n in rows]


def _count_collection_values(db: Session, images_query: Query, *, q: str | None, limit: int) -> list[dict[str, Any]]:
    """Collection names via the ``image_collections`` membership table."""
    name_expr = func.lower(CollectionModel.name)
    stmt = (
        select(name_expr.label("value"), func.count(func.distinct(ImageModel.id)).label("count"))
        .select_from(ImageModel)
        .join(ImageCollectionMembership, ImageCollectionMembership.image_id == ImageModel.id)
        .join(CollectionModel, CollectionModel.id == ImageCollectionMembership.collection_id)
        .where(ImageModel.id.in_(images_query))
        .group_by(name_expr)
        .order_by(func.count(func.distinct(ImageModel.id)).desc(), name_expr)
        .limit(limit)
    )
    if q:
        stmt = stmt.where(name_expr.like(f"%{q.lower()}%"))
    rows = db.execute(stmt).all()
    return [{"value": v, "count": int(n)} for v, n in rows]


def _count_tag_values(db: Session, images_query: Query, *, q: str | None, limit: int) -> list[dict[str, Any]]:
    """Tag names from authority-term observations, one row per normalized name.

    ``tag:`` terms match ``normalized_external_name`` (case-insensitive), so
    that is the value returned; the display name is attached for the UI.
    """
    stmt = (
        select(
            AuthorityTerm.normalized_external_name.label("value"),
            func.min(AuthorityTerm.external_name).label("display"),
            func.count(func.distinct(ImageConceptObservation.image_id)).label("count"),
        )
        .join(ImageConceptObservation, ImageConceptObservation.authority_term_id == AuthorityTerm.id)
        .where(ImageConceptObservation.image_id.in_(images_query))
        .where(ImageConceptObservation.is_present.is_(True))
        .group_by(AuthorityTerm.normalized_external_name)
        .order_by(func.count(func.distinct(ImageConceptObservation.image_id)).desc())
        .limit(limit)
    )
    if q:
        stmt = stmt.where(AuthorityTerm.normalized_external_name.like(f"%{q.lower()}%"))
    rows = db.execute(stmt).all()
    return [{"value": v, "display": d, "count": int(n)} for v, d, n in rows]


def _count_nsfw(
    db: Session,
    images_query: Query,
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Expand ``civitai_nsfw_level`` bit flags into rating-label counts."""
    rows = db.execute(
        select(ImageModel.civitai_nsfw_level, func.count(ImageModel.id))
        .where(ImageModel.id.in_(images_query))
        .group_by(ImageModel.civitai_nsfw_level)
    ).all()
    totals: dict[str, int] = {}
    unrated = 0
    for level, n in rows:
        if level is None:
            unrated += int(n)
            continue
        for bit, label in _NSFW_BITS:
            if int(level) & bit:
                totals[label] = totals.get(label, 0) + int(n)
    ordered = ["pg", "pg13", "r", "x", "xxx"]
    out = [{"value": lbl, "count": totals[lbl]} for lbl in ordered if lbl in totals]
    out.sort(key=lambda d: -d["count"])
    if unrated:
        out.append({"value": "unrated", "count": unrated})
    return out[:limit]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def facet_values(
    db: Session,
    attribute: str,
    parsed: ParsedGalleryFilter,
    query_service,
    *,
    active_image_filter: Callable,
    q: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Return ``[{"value", "count"}]`` for one attribute, honouring ``parsed``.

    Unknown attributes raise ``KeyError``.
    """
    if attribute not in FACET_ATTRIBUTES:
        raise KeyError(attribute)
    images_query = _constrained_image_ids(
        db, parsed, attribute, query_service, active_image_filter,
    )

    if attribute == "mimetype":
        return _count_column_values(db, ImageModel.mimetype, images_query, q=q, limit=limit)
    if attribute == "source":
        return _count_column_values(db, ImageModel.source_site, images_query, q=q, limit=limit)
    if attribute == "software":
        return _count_column_values(db, ImageModel.generation_software, images_query, q=q, limit=limit)
    if attribute == "nsfw":
        return _count_nsfw(db, images_query, limit=limit)
    if attribute == "artist":
        return _count_joined_values(
            db, Artist.name, (Artist, Artist.id == ImageModel.artist_id), images_query, q=q, limit=limit,
        )
    if attribute == "collection":
        return _count_collection_values(db, images_query, q=q, limit=limit)
    if attribute == "tag":
        return _count_tag_values(db, images_query, q=q, limit=limit)

    resource_type = _RESOURCE_FACETS[attribute]
    if attribute == "base_model":
        return _count_resource_values(
            db, GenerationResource.base_model_name, images_query,
            resource_type=resource_type, q=q, limit=limit,
        )
    if attribute == "resource_type":
        return _count_resource_values(
            db, GenerationResource.resource_type, images_query,
            resource_type=resource_type, q=q, limit=limit,
        )
    return _count_resource_values(
        db, GenerationResource.display_name, images_query,
        resource_type=resource_type, q=q, limit=limit,
    )


def facets_payload(
    db: Session,
    attributes: list[str],
    parsed: ParsedGalleryFilter,
    query_service,
    *,
    active_image_filter: Callable,
    q: str | None = None,
    limit: int = 200,
) -> dict[str, list[dict[str, Any]]]:
    """HTTP shape: ``{attribute: [{"value", "count"}, ...]}`` for each requested."""
    out: dict[str, list[dict[str, Any]]] = {}
    for attribute in attributes:
        try:
            out[attribute] = facet_values(
                db, attribute, parsed, query_service,
                active_image_filter=active_image_filter, q=q, limit=limit,
            )
        except KeyError:
            logger.debug("Ignoring unknown facet attribute %r", attribute)
    return out
