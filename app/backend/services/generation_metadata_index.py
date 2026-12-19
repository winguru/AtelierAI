# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/gallery-filter.md
# 📄 docs: app/docs/memories/image-api.md
# ──────────────────────────────────────────────────────────────────────────────
"""Generation-metadata index: sidecar envelope → normalized ``generation_*`` rows.

The ``generation_processes`` / ``generation_stages`` / ``generation_prompts``
/ ``generation_resources`` tables are what the server-side attribute filters
(``base_model:``, ``checkpoint:``, ``lora:``, ``prompt:``) and the facet
endpoint query. This module is the single writer for those rows.

Two entry points share :func:`build_rows`:

- :func:`sync_image_generation_rows` — live path. Called from
  ``civitai_envelope_wiring.enrich_image_envelopes`` right after an image's
  envelope is upserted, so freshly imported images are filterable at once.
- ``scripts/backfill_generation_metadata.py`` — bulk path for images that
  already had envelopes before the index existed.

Source of truth is ``civitai_data.normalized.generation`` in the sidecar
(the envelope-retention layer, ~99% coverage). The older rescan path in
``routers.civitai.models`` reads the sparse legacy ``civitai`` key instead,
which is why ``model_observations`` was never populated.

Both paths replace only rows owned by the CivitAI envelope index.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

SOURCE_TYPE = "civitai"
SOURCE_LABEL = "civitai:getGenerationData"

#: CivitAI ``modelType`` → canonical ``generation_resources.resource_type``.
#: Mirrors ``routers.civitai.models._resource_type_from_civitai`` so the two
#: writers agree on vocabulary.
_RESOURCE_TYPE_BY_MODEL_TYPE: dict[str, str] = {
    "checkpoint": "checkpoint",
    "model": "checkpoint",
    "lora": "lora",
    "locon": "lora",
    "lycoris": "lora",
    "vae": "vae",
    "upscaler": "upscaler",
    "upsampler": "upscaler",
    "controlnet": "controlnet",
    "embedding": "embedding",
    "textualinversion": "embedding",
}

#: Cap a single prompt text at this many characters to keep rows bounded.
MAX_PROMPT_CHARS = 20_000


# ---------------------------------------------------------------------------
# Coercion helpers (defensive — envelope payloads are partial/null-prone)
# ---------------------------------------------------------------------------

def resource_type_from_civitai(model_type: Any) -> str:
    """Normalise a CivitAI ``modelType`` string to a canonical resource_type."""
    raw = str(model_type or "").strip().lower()
    return _RESOURCE_TYPE_BY_MODEL_TYPE.get(raw, "unknown")


def _text(value: Any) -> str | None:
    """Coerce to a stripped string or None. Dicts/lists become None."""
    if value is None or isinstance(value, (dict, list)):
        return None
    s = str(value).strip()
    return s or None


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(float(str(value).strip()))
    except (ValueError, TypeError):
        return None


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (ValueError, TypeError):
        return None


def _dumps(value: Any) -> str | None:
    """Compact JSON for a JSON column, or None."""
    if value is None:
        return None
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None


def _seed_text(seed: int | None) -> str | None:
    """GenerationStage.seed is a String column; None stays None."""
    return str(seed) if seed is not None else None


# ---------------------------------------------------------------------------
# Envelope → rows
# ---------------------------------------------------------------------------

def load_generation(sidecar: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``civitai_data.normalized.generation`` if present and a dict."""
    if not isinstance(sidecar, dict):
        return None
    section = sidecar.get("civitai_data")
    if not isinstance(section, dict):
        return None
    normalized = section.get("normalized")
    if not isinstance(normalized, dict):
        return None
    gen = normalized.get("generation")
    return gen if isinstance(gen, dict) else None


def build_rows(
    image_id: int, gen: dict[str, Any], now: str | None = None,
) -> dict[str, list[Any]]:
    """Build the (process, stage, prompts, resources) rows for one image.

    Returns ``{}`` when there is nothing filterable. Dicts of column→value so
    the SQL stays in one place (``write_rows`` / ``sync_image_generation_rows``).
    """
    now = now or datetime.now(UTC).isoformat()
    prompt_text = _text(gen.get("prompt"))
    negative_prompt = _text(gen.get("negative_prompt"))
    resources_raw = gen.get("resources")
    resources_raw = resources_raw if isinstance(resources_raw, list) else []

    # Nothing to index if every interesting field is empty.
    interesting = any([
        prompt_text, negative_prompt, resources_raw,
        _text(gen.get("base_model")), _text(gen.get("process")),
        _text(gen.get("engine")), _text(gen.get("sampler")),
        _int(gen.get("steps")), _int(gen.get("seed")),
    ])
    if not interesting:
        return {}

    has_video = str(_text(gen.get("process")) or "").lower() in {
        "img2video", "txt2video", "video",
    }

    process = {
        "image_id": image_id,
        "source_type": SOURCE_TYPE,
        "source_label": SOURCE_LABEL,
        "is_preferred": 1,
        "is_user_supplied": 0,
        "platform_name": "civitai",
        "platform_version": None,
        "method_family": _text(gen.get("process")),
        "method_variant": _text(gen.get("engine")),
        "stage_count": 1,
        "has_embedded_sources": 0,
        "has_refiners": 0,
        "has_video_generation": 1 if has_video else 0,
        "raw_payload_json": None,
        "workflow_json": None,
        "compatibility_json": None,
        "created_at": now,
        "updated_at": now,
    }

    stage = {
        "stage_index": 0,
        "stage_role": "base",
        "stage_label": None,
        "method_family": _text(gen.get("process")),
        "method_variant": _text(gen.get("engine")),
        "input_image_id": None,
        "input_asset_ref": None,
        "width": None,
        "height": None,
        "base_width": None,
        "base_height": None,
        "sampler_name": _text(gen.get("sampler")),
        "scheduler_name": None,
        "steps": _int(gen.get("steps")),
        "cfg_scale": _float(gen.get("cfg_scale")),
        "seed": _seed_text(_int(gen.get("seed"))),
        "clip_skip": _int(gen.get("clip_skip")),
        "strength": None,
        "denoise_strength": None,
        "guidance_notes": None,
        "compatibility_json": None,
        "raw_stage_json": None,
        "created_at": now,
        "updated_at": now,
    }

    prompts: list[dict[str, Any]] = []
    for role, body in (("positive", prompt_text), ("negative", negative_prompt)):
        if body:
            prompts.append({
                "prompt_role": role,
                "prompt_text": body[:MAX_PROMPT_CHARS],
                "prompt_style": None,
                "source_type": SOURCE_TYPE,
                "token_count": None,
                "parsed_concepts_json": None,
                "parsed_phrases_json": None,
                "raw_prompt_json": None,
                "created_at": now,
            })

    resources: list[dict[str, Any]] = []
    for res in resources_raw:
        if not isinstance(res, dict):
            continue
        model_type = res.get("modelType") or res.get("type")
        rtype = resource_type_from_civitai(model_type)
        display_name = _text(res.get("modelName"))
        version_name = _text(res.get("versionName"))
        base_model_name = _text(res.get("baseModel"))
        # Skip rows that carry nothing filterable.
        if not (display_name or version_name or base_model_name or rtype != "unknown"):
            continue
        raw_identifier = _text(res.get("sourceIdentifier")) or _text(res.get("filename"))
        resources.append({
            "resource_role": "primary" if rtype == "checkpoint" else "reference",
            "resource_type": rtype,
            "display_name": display_name,
            "normalized_name": (display_name or "").lower() or None,
            "version_name": version_name,
            "base_model_name": base_model_name,
            "strength_model": _float(res.get("strength")),
            "strength_clip": None,
            "strength_text_encoder": None,
            "civitai_model_id": _int(res.get("modelId")),
            "civitai_model_version_id": _int(res.get("modelVersionId")),
            "source_identifier": raw_identifier,
            "is_primary": 1 if rtype == "checkpoint" else 0,
            "raw_resource_json": _dumps(res),
            "created_at": now,
            "updated_at": now,
        })

    return {"process": process, "stage": stage, "prompts": prompts, "resources": resources}


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def _delete_rows_core(execute, image_id: int) -> None:
    """Remove only this index's generation rows for ``image_id``."""
    process_query = (
        "SELECT id FROM generation_processes "
        "WHERE image_id = ? AND source_type = ? AND source_label = ?"
    )
    params = (image_id, SOURCE_TYPE, SOURCE_LABEL)
    for table in ("generation_source_assets", "generation_field_values", "generation_provenance_records"):
        if execute(
            f"SELECT 1 FROM {table} WHERE process_id IN ({process_query}) LIMIT 1",
            params,
        ).fetchone():
            raise ValueError(f"Cannot replace generation index with dependent metadata in {table}")
    for table in (
        "generation_prompts", "generation_resources", "generation_source_assets",
        "generation_field_values", "generation_provenance_records",
    ):
        if execute(
            f"SELECT 1 FROM {table} WHERE stage_id IN "
            f"(SELECT id FROM generation_stages WHERE process_id IN ({process_query})) "
            f"AND process_id NOT IN ({process_query}) LIMIT 1",
            params + params,
        ).fetchone():
            raise ValueError(f"Cannot replace generation index with external stage references in {table}")
    for table in ("generation_prompts", "generation_resources", "generation_stages"):
        execute(
            f"DELETE FROM {table} WHERE process_id IN ({process_query})",
            params,
        )
    execute(
        "DELETE FROM generation_processes WHERE image_id = ? AND source_type = ? AND source_label = ?",
        params,
    )


def _insert_rows_core(execute, image_id: int, rows: dict[str, list[Any]]) -> dict[str, int]:
    """Insert the process/stage/prompt/resource rows. Returns row counts."""
    def insert(table: str, row: dict[str, Any], extra: dict[str, Any]) -> int:
        cols = {**row, **extra}
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        cur = execute(
            f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(cols.values()),
        )
        return int(getattr(cur, "lastrowid", 0) or 0)

    process_id = insert("generation_processes", rows["process"], {})
    insert("generation_stages", rows["stage"], {"process_id": process_id})
    for p in rows["prompts"]:
        insert("generation_prompts", p, {"process_id": process_id, "stage_id": None})
    for r in rows["resources"]:
        insert("generation_resources", r, {"process_id": process_id, "stage_id": None})
    return {
        "processes": 1,
        "stages": 1,
        "prompts": len(rows["prompts"]),
        "resources": len(rows["resources"]),
    }


def write_rows_sqlite(conn, image_id: int, rows: dict[str, list[Any]]) -> dict[str, int]:
    """Bulk path: replace rows using a raw ``sqlite3`` connection. Caller commits."""
    _delete_rows_core(conn.execute, image_id)
    return _insert_rows_core(conn.execute, image_id, rows)


def sync_image_generation_rows(
    db: Session,
    image_id: int,
    sidecar_path: Path,
    *,
    commit: bool = True,
) -> bool:
    """Live path: (re)index one image from its sidecar. Returns success.

    Replaces only rows owned by this index. An envelope that no longer carries
    a generation block removes its stale index rows.

    ``commit=False`` when the caller owns the transaction (the import path
    flushes the image row but commits later — a separate session could not
    see that row and would contend for SQLite's write lock). In that mode a
    failure is contained with a SAVEPOINT so the caller's pending work is
    kept; otherwise the caller is responsible for rolling back.
    Fail-open: never raises (AGENTS.md: enrichment must not block uploads).
    """
    try:
        try:
            with open(sidecar_path, "r", encoding="utf-8") as f:
                sidecar = json.load(f)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.debug("generation index: cannot read %s: %s", sidecar_path, exc)
            return False

        gen = load_generation(sidecar)
        rows = build_rows(image_id, gen) if gen else {}

        # Raw DBAPI statements with ``?`` placeholders are shared with the
        # sqlite3 bulk path, so go through exec_driver_sql rather than
        # text(), which wants a dict for named binds.
        def execute(sql: str, params: tuple):
            return db.connection().exec_driver_sql(sql, params)

        if commit:
            _delete_rows_core(execute, image_id)
            if rows:
                _insert_rows_core(execute, image_id, rows)
            db.commit()
            return True

        # Ambient transaction: isolate our writes in a savepoint.
        nested = db.begin_nested()
        try:
            _delete_rows_core(execute, image_id)
            if rows:
                _insert_rows_core(execute, image_id, rows)
            nested.commit()
        except Exception:
            nested.rollback()
            raise
        return True
    except Exception as exc:  # noqa: BLE001 — fail-open on the import path
        if commit:
            db.rollback()
        logger.warning("generation index sync failed for image %s: %s", image_id, exc)
        return False
