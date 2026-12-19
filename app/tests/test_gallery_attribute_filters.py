# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/gallery-filter.md
# ──────────────────────────────────────────────────────────────────────────────
"""Server-side CivitAI generation-attribute filters and facets.

Covers the ``base_model:`` / ``checkpoint:`` / ``lora:`` / ``prompt:`` filter
terms, the ``/api/filters/facets`` counting semantics, the repointed
``missing:model|checkpoint|lora|prompt`` filters, and the backfill row
builder — all against an in-memory SQLite seeded with the normalized
``generation_*`` tables (what ``backfill_generation_metadata.py`` writes).
"""

import json
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import pytest
from database import Base
from models import (
    GenerationFieldValue,
    GenerationProcess,
    GenerationPrompt,
    GenerationProvenanceRecord,
    GenerationResource,
    GenerationSourceAsset,
    GenerationStage,
    ImageModel,
)
from services.gallery_facets import facet_values, facets_payload
from services.gallery_filter_service import apply_gallery_filter, parse_gallery_filter
from services.image_query_service import ImageQueryService
from sqlalchemy import create_engine, or_, text
from sqlalchemy.orm import sessionmaker

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture()
def query_service():
    return ImageQueryService(image_library_path="/nonexistent")


def _active_filter():
    return or_(ImageModel.image_status.is_(None), ImageModel.image_status == "active")


def _image(db, name, *, mimetype="image/png", nsfw_level=None, status="active") -> ImageModel:
    img = ImageModel(
        file_path=f"/lib/{name}",
        file_name=name,
        file_hash=name,
        mimetype=mimetype,
        image_status=status,
        civitai_nsfw_level=nsfw_level,
        has_generation_prompt=True,
        has_a1111_metadata=False,
        a1111_hires=False,
        a1111_regional_prompter=False,
        a1111_adetailer=False,
        has_comfyui_metadata=False,
    )
    db.add(img)
    db.flush()
    return img


def _process(db, img, *, base_model=None, checkpoint=None, loras=(), prompt=None, negative=None):
    """Write the rows the backfill would for one image. Returns the process."""
    gp = GenerationProcess(
        image_id=img.id, source_type="civitai", is_preferred=True,
        is_user_supplied=False, stage_count=1, has_embedded_sources=False,
        has_refiners=False, has_video_generation=False,
    )
    db.add(gp)
    db.flush()
    if prompt:
        db.add(GenerationPrompt(process_id=gp.id, prompt_role="positive", prompt_text=prompt))
    if negative:
        db.add(GenerationPrompt(process_id=gp.id, prompt_role="negative", prompt_text=negative))
    if checkpoint:
        db.add(GenerationResource(
            process_id=gp.id, resource_role="primary", resource_type="checkpoint",
            display_name=checkpoint, normalized_name=checkpoint.lower(),
            base_model_name=base_model, is_primary=True,
        ))
    for lora in loras:
        db.add(GenerationResource(
            process_id=gp.id, resource_role="reference", resource_type="lora",
            display_name=lora, normalized_name=lora.lower(),
            base_model_name=base_model, is_primary=False,
        ))
    return gp


@pytest.fixture()
def seeded(db):
    """Six images spanning the attribute space.

    id  base_model   checkpoint       loras          prompt
    1   Pony         Pony Diffusion   Detail Tweaker  1girl, outdoors
    2   Pony         Pony Diffusion   —               1girl
    3   Illustrious  Nova Furry XL    Theobrobine     1boy, outdoors
    4   Illustrious  WAI-illustrious  —               landscape
    5   (none)       (none)           (none)          (no prompt)  — mp4, nsfw 16
    6   Pony         (no ckpt)        Detail Tweaker  —             — lora only, carries base model
    """
    _process(db, _image(db, "a.png", nsfw_level=1), base_model="Pony", checkpoint="Pony Diffusion",
             loras=["Detail Tweaker"], prompt="1girl, outdoors")
    _process(db, _image(db, "b.png", nsfw_level=4), base_model="Pony", checkpoint="Pony Diffusion",
             prompt="1girl")
    _process(db, _image(db, "c.png", nsfw_level=8), base_model="Illustrious", checkpoint="Nova Furry XL",
             loras=["Theobrobine"], prompt="1boy, outdoors")
    _process(db, _image(db, "d.png", nsfw_level=16), base_model="Illustrious",
             checkpoint="WAI-illustrious", prompt="landscape")
    _image(db, "e.mp4", mimetype="video/mp4", nsfw_level=16)
    _process(db, _image(db, "f.png"), base_model="Pony", loras=["Detail Tweaker"])
    db.commit()
    return db


def _ids(db, *, included=(), excluded=(), hidden=(), missing=()) -> set[str]:
    """Apply the filter and return matching file names (honouring pre_filtered_ids)."""
    parsed = parse_gallery_filter(list(included), list(excluded), list(hidden), list(missing))
    q = db.query(ImageModel).filter(_active_filter())
    q, pre = apply_gallery_filter(q, parsed, db, ImageQueryService(image_library_path="/nonexistent"))
    if pre is not None:
        q = q.filter(ImageModel.id.in_(pre))
    return {row.file_name for row in q.distinct().all()}


# ---------------------------------------------------------------------------
# Filter terms
# ---------------------------------------------------------------------------

class TestCheckpointAndLora:
    def test_checkpoint_include_is_case_insensitive(self, seeded):
        assert _ids(seeded, included=["checkpoint:nova furry xl"]) == {"c.png"}

    def test_checkpoint_exclude(self, seeded):
        assert _ids(seeded, excluded=["checkpoint:Pony Diffusion"]) == {"c.png", "d.png", "e.mp4", "f.png"}

    def test_lora_include(self, seeded):
        assert _ids(seeded, included=["lora:Detail Tweaker"]) == {"a.png", "f.png"}

    def test_multiple_values_same_type_are_or(self, seeded):
        assert _ids(seeded, included=["lora:Detail Tweaker", "lora:Theobrobine"]) == {"a.png", "c.png", "f.png"}

    def test_lora_and_checkpoint_are_and(self, seeded):
        assert _ids(seeded, included=["lora:Detail Tweaker", "checkpoint:Pony Diffusion"]) == {"a.png"}

    def test_exact_match_not_substring(self, seeded):
        # "Detail" alone must not match "Detail Tweaker"
        assert _ids(seeded, included=["lora:Detail"]) == set()


class TestBaseModel:
    def test_base_model_case_insensitive(self, seeded):
        assert _ids(seeded, included=["base_model:pony"]) == {"a.png", "b.png", "f.png"}

    def test_base_model_found_via_lora_only_image(self, seeded):
        # f.png has no checkpoint; its base model is known from its lora row.
        assert "f.png" in _ids(seeded, included=["base_model:Pony"])

    def test_base_model_exclude(self, seeded):
        assert _ids(seeded, excluded=["base_model:Pony"]) == {"c.png", "d.png", "e.mp4"}

    def test_base_model_or(self, seeded):
        assert _ids(seeded, included=["base_model:Pony", "base_model:Illustrious"]) == {
            "a.png", "b.png", "c.png", "d.png", "f.png",
        }


class TestPrompt:
    def test_prompt_substring_case_insensitive(self, seeded):
        assert _ids(seeded, included=["prompt:1GIRL"]) == {"a.png", "b.png"}

    def test_prompt_matches_negative_prompt_too(self, db):
        _process(db, _image(db, "n.png"), negative="worst quality, blurry")
        db.commit()
        assert _ids(db, included=["prompt:blurry"]) == {"n.png"}

    def test_multiple_prompt_terms_are_and(self, seeded):
        assert _ids(seeded, included=["prompt:1girl", "prompt:outdoors"]) == {"a.png"}

    def test_prompt_exclude_removes_any_match(self, seeded):
        assert _ids(seeded, excluded=["prompt:outdoors"]) == {"b.png", "d.png", "e.mp4", "f.png"}

    def test_prompt_with_commas_and_colons_survives_parsing(self, db):
        # Values may contain commas; the term parser splits on the FIRST colon only.
        _process(db, _image(db, "p.png"), prompt="score_9, (best quality:1.2)")
        db.commit()
        assert _ids(db, included=["prompt:(best quality:1.2)"]) == {"p.png"}


class TestCombinedWithExistingTerms:
    def test_attribute_plus_mimetype(self, seeded):
        assert _ids(seeded, included=["base_model:Pony", "mimetype:video/mp4"]) == set()
        assert _ids(seeded, included=["base_model:Illustrious", "mimetype:image/png"]) == {"c.png", "d.png"}

    def test_unknown_term_type_is_ignored(self, seeded):
        assert _ids(seeded, included=["bogus:xyz"]) == {
            "a.png", "b.png", "c.png", "d.png", "e.mp4", "f.png",
        }

    @pytest.mark.parametrize("term_type", ["base_model", "checkpoint", "lora", "resource_type", "prompt"])
    def test_attribute_terms_are_relational(self, term_type):
        """Regression: ``GalleryQuery._resolve_filter`` only materializes IDs
        when ``has_relational_filters()`` is true. If an attribute type is
        missing from ``_RELATIONAL_TYPES`` the /api/query path silently
        returns EVERY image (the term is parsed but the constrained query is
        discarded). Every type compiled onto the SQL query must be listed."""
        parsed = parse_gallery_filter([f"{term_type}:x"])
        assert parsed.has_relational_filters() is True, term_type
        parsed = parse_gallery_filter([], [f"{term_type}:x"])
        assert parsed.has_relational_filters() is True, term_type

    def test_resource_type_term(self, seeded):
        assert _ids(seeded, included=["resource_type:embedding"]) == set()
        assert _ids(seeded, included=["resource_type:lora"]) == {"a.png", "c.png", "f.png"}
        assert _ids(seeded, excluded=["resource_type:lora"]) == {"b.png", "d.png", "e.mp4"}
        # Equivalent to the missing: form.
        assert _ids(seeded, excluded=["resource_type:checkpoint"]) == _ids(seeded, missing=["checkpoint"])


# ---------------------------------------------------------------------------
# missing:* consistency
# ---------------------------------------------------------------------------

class TestHiddenNsfwSemantics:
    """``hidden.nsfw`` names ratings to REMOVE (the "hide adult content" control).

    Regression: the branch used to intersect the *matching* IDs, keeping only
    the hidden ratings — the exact opposite of the request — which silently
    broke NSFW visibility in both the main gallery and the lab's pills.
    """

    def test_hiding_ratings_removes_them(self, seeded):
        # a=PG(1), b=R(4), c=X(8), d/e=XXX(16), f=unrated.
        assert _ids(seeded, hidden=["nsfw:x", "nsfw:xxx"]) == {"a.png", "b.png", "f.png"}

    def test_hide_everything_above_pg13_keeps_pg_pg13_and_unrated(self, seeded):
        assert _ids(seeded, hidden=["nsfw:r", "nsfw:x", "nsfw:xxx"]) == {"a.png", "f.png"}

    def test_hidden_equals_total_minus_rated_matches(self, seeded, query_service):
        # ``nsfw`` is a hidden-only term type, so express the complement via
        # the facet: hidden(r,x,xxx) keeps exactly the images that carry none
        # of those ratings — including unrated ones, which are in no bucket.
        vals = {v["value"]: v["count"] for v in facet_values(
            seeded, "nsfw", parse_gallery_filter(), query_service, active_image_filter=_active_filter)}
        assert vals == {"xxx": 2, "r": 1, "x": 1, "pg": 1, "unrated": 1}
        kept = _ids(seeded, hidden=["nsfw:r", "nsfw:x", "nsfw:xxx"])
        assert len(kept) == vals["pg"] + vals["unrated"] == 2

    def test_hidden_safety_class_removes_explicit(self, seeded):
        assert _ids(seeded, hidden=["nsfw_safety:Explicit"]) == {"a.png", "b.png", "f.png"}


class TestMissingFilters:
    def test_missing_lora_complements_lora_presence(self, seeded):
        with_lora = {"a.png", "c.png", "f.png"}
        assert _ids(seeded, missing=["lora"]) == {"a.png", "b.png", "c.png", "d.png", "e.mp4", "f.png"} - with_lora

    def test_missing_checkpoint(self, seeded):
        assert _ids(seeded, missing=["checkpoint"]) == {"e.mp4", "f.png"}

    def test_missing_model_no_resources_at_all(self, seeded):
        assert _ids(seeded, missing=["model"]) == {"e.mp4"}

    def test_missing_prompt_uses_prompt_table(self, seeded):
        assert _ids(seeded, missing=["prompt"]) == {"e.mp4", "f.png"}

    def test_missing_respects_other_terms(self, seeded):
        # No-lora images among Pony ones only.
        assert _ids(seeded, included=["base_model:Pony"], missing=["lora"]) == {"b.png"}


# ---------------------------------------------------------------------------
# Facets
# ---------------------------------------------------------------------------

class TestFacets:
    def test_global_facet_counts_everything_not_just_loaded(self, seeded, query_service):
        parsed = parse_gallery_filter()
        vals = {v["value"]: v["count"] for v in facet_values(
            seeded, "mimetype", parsed, query_service, active_image_filter=_active_filter)}
        assert vals == {"image/png": 5, "video/mp4": 1}

    def test_base_model_facet_ignores_own_selection(self, seeded, query_service):
        # With Pony already chosen, other base models must keep their counts.
        parsed = parse_gallery_filter(["base_model:Pony"])
        vals = {v["value"]: v["count"] for v in facet_values(
            seeded, "base_model", parsed, query_service, active_image_filter=_active_filter)}
        assert vals == {"Pony": 3, "Illustrious": 2}

    def test_facet_honours_other_attributes(self, seeded, query_service):
        parsed = parse_gallery_filter(["base_model:Pony"])
        vals = {v["value"]: v["count"] for v in facet_values(
            seeded, "lora", parsed, query_service, active_image_filter=_active_filter)}
        # Only Pony images: a.png and f.png use Detail Tweaker; Theobrobine (c.png) is Illustrious.
        assert vals == {"Detail Tweaker": 2}

    def test_facet_counts_distinct_images_not_rows(self, db, query_service):
        img = _image(db, "two.png")
        _process(db, img, base_model="Pony", loras=["A", "B"])  # one image, two lora rows
        db.commit()
        vals = {v["value"]: v["count"] for v in facet_values(
            db, "base_model", parse_gallery_filter(), query_service, active_image_filter=_active_filter)}
        assert vals == {"Pony": 1}

    def test_q_narrows_values(self, seeded, query_service):
        vals = facet_values(seeded, "checkpoint", parse_gallery_filter(), query_service,
                            active_image_filter=_active_filter, q="nova")
        assert [v["value"] for v in vals] == ["Nova Furry XL"]

    def test_nsfw_facet_expands_bits_in_rating_order(self, seeded, query_service):
        vals = facet_values(seeded, "nsfw", parse_gallery_filter(), query_service,
                            active_image_filter=_active_filter)
        # a=1→pg, b=4→r, c=8→x, d=16 & e=16→xxx, f has no level.
        assert {v["value"]: v["count"] for v in vals} == {"pg": 1, "r": 1, "x": 1, "xxx": 2, "unrated": 1}
        # Highest-count first, unrated last.
        order = [v["value"] for v in vals]
        assert order[0] == "xxx"
        assert order[-1] == "unrated"

    def test_unknown_attribute_raises_and_payload_skips(self, seeded, query_service):
        with pytest.raises(KeyError):
            facet_values(seeded, "nope", parse_gallery_filter(), query_service,
                         active_image_filter=_active_filter)
        out = facets_payload(seeded, ["nope", "mimetype"], parse_gallery_filter(), query_service,
                             active_image_filter=_active_filter)
        assert list(out) == ["mimetype"]

    def test_artist_collection_and_tag_facets(self, db, query_service):
        from models import Artist, CollectionModel, ImageCollectionMembership

        a1 = Artist(name="alpha")
        a2 = Artist(name="Beta")
        c1 = CollectionModel(name="mlp", source="user")
        db.add_all([a1, a2, c1])
        db.flush()
        i1 = _image(db, "1.png")
        i1.artist_id = a1.id
        i2 = _image(db, "2.png")
        i2.artist_id = a2.id
        i3 = _image(db, "3.png")
        i3.artist_id = a1.id
        db.add(ImageCollectionMembership(image_id=i1.id, collection_id=c1.id))
        db.add(ImageCollectionMembership(image_id=i3.id, collection_id=c1.id))
        db.commit()
        f = _active_filter
        artists = {v["value"]: v["count"] for v in
                   facet_values(db, "artist", parse_gallery_filter(), query_service, active_image_filter=f)}
        assert artists == {"alpha": 2, "beta": 1}
        colls = {v["value"]: v["count"] for v in
                 facet_values(db, "collection", parse_gallery_filter(), query_service, active_image_filter=f)}
        assert colls == {"mlp": 2}
        # Artist facet honours another attribute's filter.
        vals = facet_values(db, "artist", parse_gallery_filter(["mimetype:image/png"]), query_service,
                            active_image_filter=f, q="alp")
        assert [v["value"] for v in vals] == ["alpha"]

    def test_tag_facet_counts_distinct_images_and_honours_is_present(self, db, query_service):
        from models import AuthorityTerm, ImageConceptObservation, TagAuthority

        auth = TagAuthority(name="civitai", is_external=True)
        db.add(auth)
        db.flush()
        t_woman = AuthorityTerm(authority_id=auth.id, external_name="Woman", normalized_external_name="woman")
        t_bad = AuthorityTerm(authority_id=auth.id, external_name="Wrong", normalized_external_name="wrong")
        db.add_all([t_woman, t_bad])
        db.flush()
        for name in ("1.png", "2.png", "3.png"):
            img = _image(db, name)
            db.add(ImageConceptObservation(image_id=img.id, authority_id=auth.id,
                                           authority_term_id=t_woman.id, is_present=True))
        img_neg = _image(db, "4.png")
        db.add(ImageConceptObservation(image_id=img_neg.id, authority_id=auth.id,
                                       authority_term_id=t_bad.id, is_present=False))
        db.commit()
        vals = {v["value"]: v for v in
                facet_values(db, "tag", parse_gallery_filter(), query_service, active_image_filter=_active_filter)}
        assert vals["woman"]["count"] == 3
        assert vals["woman"]["display"] == "Woman"
        assert "wrong" not in vals  # is_present=False rows are not offered

    def test_software_facet_from_column(self, db, query_service):
        _image(db, "a1111.png").generation_software = "A1111"
        _image(db, "other.png").generation_software = "ComfyUI"
        _image(db, "none.png")
        db.commit()
        vals = {v["value"]: v["count"] for v in
                facet_values(db, "software", parse_gallery_filter(), query_service, active_image_filter=_active_filter)}
        assert vals == {"a1111": 1, "comfyui": 1}


# ---------------------------------------------------------------------------
# Backfill row builder (pure function — no I/O)
# ---------------------------------------------------------------------------

class TestBackfillRowBuilder:
    def test_build_rows_from_envelope_shape(self):
        from services.generation_metadata_index import build_rows
        gen = {
            "process": "txt2img", "engine": "unknown", "base_model": None,
            "prompt": "1girl, outdoors", "negative_prompt": "worst quality",
            "cfg_scale": 2.5, "steps": 20, "sampler": "Euler a", "seed": 35267690, "clip_skip": 2,
            "resources": [
                {"modelType": "Checkpoint", "modelName": "WAI-illustrious-SDXL",
                 "versionName": "v16.0", "modelId": 123, "modelVersionId": 2514310,
                 "baseModel": "Illustrious"},
                {"modelType": "LORA", "modelName": "Theobrobine Style", "weight": 1.0,
                 "modelVersionId": 1004655, "baseModel": "Illustrious"},
                "junk-not-a-dict",
            ],
        }
        rows = build_rows(7, gen, "2026-12-17T00:00:00+00:00")

        assert rows["process"]["image_id"] == 7
        assert rows["process"]["source_type"] == "civitai"
        assert rows["stage"]["sampler_name"] == "Euler a"
        assert rows["stage"]["seed"] == "35267690"
        assert rows["stage"]["cfg_scale"] == 2.5
        assert [p["prompt_role"] for p in rows["prompts"]] == ["positive", "negative"]
        assert [r["resource_type"] for r in rows["resources"]] == ["checkpoint", "lora"]
        assert rows["resources"][0]["normalized_name"] == "wai-illustrious-sdxl"
        assert rows["resources"][0]["base_model_name"] == "Illustrious"  # display casing kept
        assert rows["resources"][0]["is_primary"] == 1
        assert rows["resources"][1]["civitai_model_id"] is None

    def test_empty_generation_yields_nothing(self):
        from services.generation_metadata_index import build_rows

        assert build_rows(1, {"process": None, "prompt": None, "resources": []}, "now") == {}


# ---------------------------------------------------------------------------
# Live index hook (new images become filterable inside the import transaction)
# ---------------------------------------------------------------------------

class TestLiveIndexHook:
    """``sync_image_generation_rows`` runs in the caller's uncommitted session.

    The import path flushes the image row and commits later, so the hook must
    neither commit on its own nor corrupt the caller's transaction on failure.
    """

    def _sidecar(self, tmp_path, name, generation):
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps({"civitai_data": {"normalized": {"generation": generation}}}))
        return p

    @pytest.mark.parametrize("foreign_keys", [False, True])
    @pytest.mark.parametrize("writer", ["live", "bulk"])
    def test_refresh_preserves_other_sources(self, db, tmp_path, foreign_keys, writer):
        from services.generation_metadata_index import (
            build_rows,
            sync_image_generation_rows,
            write_rows_sqlite,
        )

        db.execute(text(f"PRAGMA foreign_keys = {int(foreign_keys)}"))
        image = _image(db, "other.png")
        other = _process(db, image, prompt="other source prompt")
        other.source_type = "comfyui"
        other.source_label = "user workflow"
        same_source = _process(db, image, prompt="separate civitai prompt")
        same_source.source_label = "other civitai metadata"
        db.add(GenerationSourceAsset(process_id=other.id, asset_role="input"))
        db.flush()
        sidecar = self._sidecar(tmp_path, "other", {"prompt": "first index"})

        def refresh(prompt):
            generation = {"prompt": prompt}
            if writer == "live":
                self._sidecar(tmp_path, "other", generation)
                assert sync_image_generation_rows(db, image.id, sidecar, commit=False)
            else:
                connection = db.connection().connection.driver_connection
                write_rows_sqlite(connection, image.id, build_rows(image.id, generation))

        refresh("first index")
        refresh("updated index")
        db.expire_all()
        assert db.query(GenerationProcess).filter_by(image_id=image.id).count() == 3
        assert db.query(GenerationSourceAsset).filter_by(process_id=other.id).count() == 1
        prompts = {row.prompt_text for row in db.query(GenerationPrompt).all()}
        assert prompts == {"other source prompt", "separate civitai prompt", "updated index"}

        sidecar.write_text(json.dumps({"civitai_data": {"normalized": {}}}))
        assert sync_image_generation_rows(db, image.id, sidecar, commit=False)
        db.expire_all()
        assert db.query(GenerationProcess).filter_by(image_id=image.id).count() == 2
        assert db.query(GenerationSourceAsset).filter_by(process_id=other.id).count() == 1

    @pytest.mark.parametrize("foreign_keys", [False, True])
    @pytest.mark.parametrize("dependent_type", ["asset", "field", "provenance"])
    def test_dependent_metadata_prevents_index_replacement(
        self, db, tmp_path, foreign_keys, dependent_type,
    ):
        from services.generation_metadata_index import (
            build_rows,
            sync_image_generation_rows,
            write_rows_sqlite,
        )

        db.execute(text(f"PRAGMA foreign_keys = {int(foreign_keys)}"))
        image = _image(db, "protected.png")
        sidecar = self._sidecar(tmp_path, "protected", {"prompt": "original"})
        assert sync_image_generation_rows(db, image.id, sidecar, commit=False)
        process = db.query(GenerationProcess).filter_by(image_id=image.id).one()
        dependent = {
            "asset": lambda: GenerationSourceAsset(process_id=process.id, asset_role="input"),
            "field": lambda: GenerationFieldValue(process_id=process.id, field_name="custom"),
            "provenance": lambda: GenerationProvenanceRecord(process_id=process.id),
        }[dependent_type]()
        db.add(dependent)
        db.flush()
        self._sidecar(tmp_path, "protected", {"prompt": "replacement"})

        connection = db.connection().connection.driver_connection
        with pytest.raises(ValueError, match="dependent metadata"):
            write_rows_sqlite(connection, image.id, build_rows(image.id, {"prompt": "replacement"}))
        assert not sync_image_generation_rows(db, image.id, sidecar, commit=False)
        assert db.query(type(dependent)).filter_by(process_id=process.id).count() == 1
        assert db.query(GenerationPrompt).filter_by(process_id=process.id).one().prompt_text == "original"
        db.commit()
        db.execute(text("PRAGMA foreign_keys = OFF"))

    @pytest.mark.parametrize("foreign_keys", [False, True])
    def test_external_stage_reference_prevents_replacement(self, db, tmp_path, foreign_keys):
        from services.generation_metadata_index import sync_image_generation_rows

        db.execute(text(f"PRAGMA foreign_keys = {int(foreign_keys)}"))
        image = _image(db, "stage.png")
        sidecar = self._sidecar(tmp_path, "stage", {"prompt": "original"})
        assert sync_image_generation_rows(db, image.id, sidecar, commit=False)
        indexed = db.query(GenerationProcess).filter_by(image_id=image.id).one()
        stage = db.query(GenerationStage).filter_by(process_id=indexed.id).one()
        other = _process(db, image)
        other.source_type = "comfyui"
        db.add(GenerationSourceAsset(process_id=other.id, stage_id=stage.id, asset_role="input"))
        db.flush()
        self._sidecar(tmp_path, "stage", {"prompt": "replacement"})

        assert not sync_image_generation_rows(db, image.id, sidecar, commit=False)
        assert db.query(GenerationStage).filter_by(id=stage.id).count() == 1
        assert db.query(GenerationSourceAsset).filter_by(stage_id=stage.id).count() == 1
        assert db.query(GenerationPrompt).filter_by(process_id=indexed.id).one().prompt_text == "original"

    def test_backfill_only_skips_its_own_index(self, db):
        from scripts.backfill_generation_metadata import _load_existing_processes

        image = _image(db, "backfill.png")
        other = _process(db, image)
        other.source_type = "comfyui"
        db.flush()
        connection = db.connection().connection.driver_connection
        assert image.id not in _load_existing_processes(connection)

        indexed = _process(db, image)
        indexed.source_label = "civitai:getGenerationData"
        db.flush()
        assert image.id in _load_existing_processes(connection)

    def test_indexes_inside_ambient_transaction(self, tmp_path):
        from services.generation_metadata_index import sync_image_generation_rows

        db = _file_db(tmp_path)
        img = _image(db, "x.png", nsfw_level=None)
        db.flush()  # not committed — mirrors the import path
        sc = self._sidecar(tmp_path, "x", {
            "process": "txt2img", "prompt": "1girl, outdoors",
            "resources": [{"modelType": "Checkpoint", "modelName": "Nova Furry XL",
                           "baseModel": "Illustrious"}],
        })
        assert sync_image_generation_rows(db, img.id, sc, commit=False) is True
        assert _ids(db, included=["base_model:illustrious", "prompt:1girl"]) == {"x.png"}
        db.commit()
        db2 = _file_session(tmp_path)
        assert _ids(db2, included=["checkpoint:nova furry xl"]) == {"x.png"}

    def test_corrupt_sidecar_is_fail_open(self, tmp_path):
        from services.generation_metadata_index import sync_image_generation_rows

        db = _file_db(tmp_path)
        img = _image(db, "y.png", nsfw_level=None)
        db.flush()
        sc = tmp_path / "y.json"
        sc.write_text("{not json")
        assert sync_image_generation_rows(db, img.id, sc, commit=False) is False
        # Caller's pending work survives and commits cleanly.
        assert db.query(ImageModel).count() == 1
        db.commit()
        assert _file_session(tmp_path).query(ImageModel).count() == 1

    def test_envelope_removed_clears_stale_rows(self, tmp_path):
        from services.generation_metadata_index import sync_image_generation_rows

        db = _file_db(tmp_path)
        img = _image(db, "z.png", nsfw_level=None)
        db.flush()
        sc = self._sidecar(tmp_path, "z", {"prompt": "1girl"})
        assert sync_image_generation_rows(db, img.id, sc, commit=False) is True
        assert _ids(db, included=["prompt:1girl"]) == {"z.png"}
        # Envelope later loses its generation block → rows must not linger.
        sc.write_text(json.dumps({"civitai_data": {"normalized": {}}}))
        assert sync_image_generation_rows(db, img.id, sc, commit=False) is True
        assert _ids(db, included=["prompt:1girl"]) == set()

    def test_enrich_wiring_passes_caller_session(self, tmp_path, monkeypatch):
        """enrich_image_envelopes forwards db/image_pk and does not commit."""
        from services import civitai_envelope_wiring as wiring

        db = _file_db(tmp_path)
        img = _image(db, "w.png", nsfw_level=None)
        db.flush()
        self._sidecar(tmp_path, "w", {"prompt": "landscape"})

        class _StubService:
            def upsert_envelope(self, *a, **k):
                return True

        monkeypatch.setattr(wiring, "get_envelope_service", lambda: _StubService())
        ok = wiring.enrich_image_envelopes(
            42, "w.png", library_path=str(tmp_path), db=db, image_pk=img.id,
        )
        assert ok is True
        assert _ids(db, included=["prompt:landscape"]) == {"w.png"}


def _file_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 't.sqlite'}")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def _file_session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 't.sqlite'}")
    return sessionmaker(bind=engine)()
