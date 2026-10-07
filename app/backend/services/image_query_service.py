# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/image-api.md
# ──────────────────────────────────────────────────────────────────────────────
from __future__ import annotations

import re
import time
from typing import Any, Optional

from sqlalchemy import false as sa_false, func, or_, select, text

from services import a1111_parser_service as _a1111_svc
from utils.perf_metrics import perf_print

from models import (
    Artist,
    AuthorityTerm,
    CollectionModel,
    Concept,
    ConceptAlias,
    ImageCollectionMembership,
    ImageConceptObservation,
    ImageModel,
    TagAuthority,
)


def db_false():
    """Return a SQLAlchemy expression evaluating to FALSE in SQL."""
    return sa_false()


class ImageQueryService:
    _NSFW_GRANULAR_RATINGS: frozenset[str] = frozenset({"pg", "pg13", "r", "x", "xxx"})
    _NSFW_SAFETY_CLASSES: frozenset[str] = frozenset({"safe", "mature", "explicit"})
    _NSFW_NA_SENTINELS: frozenset[str] = frozenset({"n/a"})
    _A1111_RP_DIRECTIVE_RE: re.Pattern = _a1111_svc.A1111_RP_DIRECTIVE_RE
    _A1111_HIRES_KEYWORDS: tuple[str, ...] = _a1111_svc.A1111_HIRES_KEYWORDS

    """Encapsulates image list filtering and generation software lookup logic.

    All query-time data is read from DB columns — no sidecar JSON file I/O.
    """

    def __init__(self, *, image_library_path: str):
        # image_library_path kept for API compatibility; no longer used for file I/O
        pass

    @staticmethod
    def _dedupe_labels(values: list[str]) -> list[str]:
        seen: set[str] = set()
        deduped: list[str] = []
        for value in values:
            label = str(value or "").strip()
            if not label:
                continue
            key = label.lower()
            if key in seen:
                continue
            seen.add(key)
            deduped.append(label)
        return deduped

    @classmethod
    def _normalize_nsfw_level_value(cls, value: Any) -> Optional[int]:
        if value is None:
            return None
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return None
            try:
                return int(float(cleaned))
            except ValueError:
                return None
        return None

    @classmethod
    def _labels_from_nsfw_level(cls, level: int) -> list[str]:
        # CivitAI NSFW levels are flag values:
        # 1=PG, 2=PG13, 4=R, 8=X, 16=XXX
        if level <= 0:
            return ["Safe"]

        flag_to_labels: list[tuple[int, list[str]]] = [
            (1, ["PG", "Safe"]),
            (2, ["PG13", "Safe"]),
            (4, ["R", "Mature"]),
            (8, ["X", "Explicit"]),
            (16, ["XXX", "Explicit"]),
        ]

        labels: list[str] = []
        for flag, mapped_labels in flag_to_labels:
            if level & flag:
                labels.extend(mapped_labels)

        # Fallback for unexpected positive integers that don't match known flags.
        if not labels:
            return ["Explicit"]
        return cls._dedupe_labels(labels)

    @classmethod
    def _normalize_nsfw_labels(cls, value: Any) -> list[str]:
        if value is None:
            return []

        if isinstance(value, bool):
            return ["Explicit"] if value else ["Safe"]

        if isinstance(value, list):
            labels: list[str] = []
            for item in value:
                labels.extend(cls._normalize_nsfw_labels(item))
            return cls._dedupe_labels(labels)

        normalized_level = cls._normalize_nsfw_level_value(value)
        if normalized_level is not None:
            return cls._labels_from_nsfw_level(normalized_level)

        normalized = str(value or "").strip().lower()
        if not normalized:
            return []

        if normalized in {"pg", "pg13", "pg-13", "pg_13"}:
            return ["PG13", "Safe"] if "13" in normalized else ["PG", "Safe"]
        if normalized == "r":
            return ["R", "Mature"]
        if normalized in {"x", "r18", "r-18", "r18+"}:
            return ["X", "Explicit"]
        if normalized == "xxx":
            return ["XXX", "Explicit"]

        if normalized in {"safe", "sfw", "none"} or "safe" in normalized:
            return ["Safe"]
        if normalized in {"mature", "moderate", "r15"} or "mature" in normalized:
            return ["Mature"]
        if normalized in {"explicit", "adult", "nsfw"} or "explicit" in normalized:
            return ["Explicit"]

        return []

    @classmethod
    def _extract_nsfw_labels_from_payload(cls, payload: Any) -> list[str]:
        if not isinstance(payload, dict):
            return []

        civitai_payload = {}
        raw_civitai = payload.get("civitai")
        raw_civitai_data = payload.get("civitai_data")
        if isinstance(raw_civitai, dict):
            civitai_payload = raw_civitai
        elif isinstance(raw_civitai_data, dict):
            civitai_payload = raw_civitai_data

        raw_meta = civitai_payload.get("meta")
        raw_image = civitai_payload.get("image")
        civitai_meta = raw_meta if isinstance(raw_meta, dict) else {}
        civitai_image = raw_image if isinstance(raw_image, dict) else {}

        candidates = [
            payload.get("nsfw_rating"),
            payload.get("nsfw_ratings"),
            payload.get("nsfw_level"),
            payload.get("nsfw"),
            payload.get("rating"),
            payload.get("content_rating"),
            civitai_payload.get("nsfwLevel"),
            civitai_payload.get("nsfw"),
            civitai_payload.get("rating"),
            civitai_payload.get("nsfwRating"),
            civitai_image.get("nsfwLevel"),
            civitai_image.get("nsfw"),
            civitai_image.get("rating"),
            civitai_image.get("nsfwRating"),
            civitai_meta.get("nsfwLevel"),
            civitai_meta.get("nsfw"),
            civitai_meta.get("rating"),
            civitai_meta.get("nsfwRating"),
        ]

        labels: list[str] = []
        for candidate in candidates:
            labels.extend(cls._normalize_nsfw_labels(candidate))
        return cls._dedupe_labels(labels)

    @staticmethod
    def normalize_query_values(values: Optional[list[str]]) -> list[str]:
        if not values:
            return []
        normalized: list[str] = []
        for value in values:
            next_value = str(value or "").strip().lower()
            if next_value:
                normalized.append(next_value)
        return normalized

    @staticmethod
    def _taxonomy_normalize(value: str) -> str:
        """Canonical taxonomy normalization (taxonomy_service.normalize_text).

        strip → underscores→spaces → lowercase → collapse whitespace. This
        MUST mirror the writer transform so queries hit the indexed
        ``normalized_external_name`` / ``normalized_alias`` columns exactly.
        """
        import re as _re

        text = (value or "").strip().replace("_", " ").lower()
        return _re.sub(r"\s+", " ", text)

    def read_generation_software_for_image(self, image: Any) -> Optional[str]:
        """Return generation software from DB columns only (no sidecar file I/O)."""
        # Primary: dedicated generation_software column
        db_column = getattr(image, "generation_software", None)
        if db_column and str(db_column).strip():
            return str(db_column).strip().lower()

        # Fallback: generation_software inside json_metadata
        db_json = image.json_metadata if isinstance(image.json_metadata, dict) else {}
        db_value = str(db_json.get("generation_software") or "").strip()
        if db_value:
            return db_value.lower()

        return None

    def read_nsfw_ratings_for_image(self, image: Any) -> list[str]:
        """Return NSFW rating labels from DB columns only (no sidecar file I/O).

        Priority chain:
          1. user_nsfw_rating / user_nsfw_safety_class (user override)
          2. civitai_nsfw_level (promoted CivitAI column)
          3. json_metadata → civitai.nsfwLevel / nsfw_rating fields
        """
        # User-defined overrides take priority over all source-derived labels.
        user_rating = getattr(image, "user_nsfw_rating", None)
        user_safety = getattr(image, "user_nsfw_safety_class", None)
        if user_rating or user_safety:
            labels: list[str] = []
            if user_rating:
                labels.extend(self._normalize_nsfw_labels(str(user_rating)))
            if user_safety:
                labels.extend(self._normalize_nsfw_labels(str(user_safety)))
            return self._dedupe_labels(labels)

        # Civitai nsfwLevel promoted column
        civitai_level = getattr(image, "civitai_nsfw_level", None)
        if civitai_level is not None:
            normalized_level = self._normalize_nsfw_level_value(civitai_level)
            if normalized_level is not None:
                return self._labels_from_nsfw_level(normalized_level)

        # json_metadata fallback (DB column, not file I/O)
        db_json = image.json_metadata if isinstance(getattr(image, "json_metadata", None), dict) else {}
        if db_json:
            return self._extract_nsfw_labels_from_payload({
                "civitai": db_json.get("civitai"),
                "nsfw_rating": db_json.get("nsfw_rating"),
                "nsfw_ratings": db_json.get("nsfw_ratings"),
                "nsfw_level": db_json.get("nsfw_level"),
                "rating": db_json.get("rating"),
            })

        return []

    def _read_exif_for_image(self, image: Any) -> dict[str, Any]:
        """Read EXIF data from DB json_metadata only (no sidecar file I/O)."""
        db_json = image.json_metadata if isinstance(getattr(image, "json_metadata", None), dict) else {}
        raw_exif = db_json.get("exif_data") if isinstance(db_json, dict) else None
        return raw_exif if isinstance(raw_exif, dict) else {}

    def _looks_like_a1111_user_comment_payload(self, exif: dict[str, Any]) -> bool:
        """Detect whether EXIF contains A1111-style generation metadata."""
        return _a1111_svc.looks_like_a1111_exif(exif)

    def _get_a1111_parameter_text(self, exif: dict[str, Any]) -> str:
        """Extract normalized A1111 parameter text from EXIF fields."""
        return _a1111_svc._get_a1111_text(exif)

    def read_a1111_features_for_image(self, image: Any) -> dict[str, bool]:
        """Detect A1111 feature flags (Hires, RP, ADetailer) from image EXIF.

        Returns:
            dict with keys: "hires_upscale", "regional_prompter", "adetailer"
        """
        exif = self._read_exif_for_image(image)
        features = _a1111_svc.detect_a1111_features_from_exif(exif)
        return {
            "hires_upscale": features.get("a1111_hires", False),
            "regional_prompter": features.get("a1111_regional_prompter", False),
            "adetailer": features.get("a1111_adetailer", False),
        }

    @staticmethod
    def _user_negative_override_map(session) -> dict[str, set[int]]:
        """Map normalized tag name → image IDs with a user negative override.

        User negative tags (the "x" badge in the gallery UI) are stored as
        user-authority observations with ``is_present=False``.  They coexist
        with the upstream observation (e.g. civitai), which stays
        ``is_present=True`` — so honoring the override requires subtracting
        these image IDs from tag-based matches; filtering on ``is_present``
        alone is not sufficient.
        """
        overrides: dict[str, set[int]] = {}
        user_authority_ids = [
            row[0]
            for row in session.query(TagAuthority.id).filter(
                TagAuthority.name == "user"
            )
        ]
        if not user_authority_ids:
            return overrides
        rows = (
            session.query(
                AuthorityTerm.normalized_external_name,
                ImageConceptObservation.image_id,
            )
            .join(
                ImageConceptObservation,
                ImageConceptObservation.authority_term_id == AuthorityTerm.id,
            )
            .filter(
                AuthorityTerm.authority_id.in_(user_authority_ids),
                ImageConceptObservation.authority_id.in_(user_authority_ids),
                ImageConceptObservation.is_present.is_(False),
            )
            .all()
        )
        for normalized_name, image_id in rows:
            name = str(normalized_name or "").strip().lower()
            if name:
                overrides.setdefault(name, set()).add(image_id)
        return overrides

    @classmethod
    def _image_ids_negated_by_overrides(
        cls, session, matched_tag_names: set[str]
    ) -> set[int]:
        """Return image IDs whose user negative override matches one of *matched_tag_names*.

        Only exact normalized-name hits count, so an override on "furry" does
        not suppress an image that matched via a different tag such as
        "furry ears".
        """
        if not matched_tag_names:
            return set()
        negated: set[int] = set()
        for tag_name, image_ids in cls._user_negative_override_map(session).items():
            if tag_name in matched_tag_names:
                negated |= image_ids
        return negated

    def filter_image_ids_by_tag_names(
        self,
        images_query,
        *,
        include_tags: Optional[list[str]] = None,
        exclude_tags: Optional[list[str]] = None,
    ) -> Optional[list[int]]:
        """Filter images by exact tag name match across all tag sources.

        Looks up tags via two FK paths:
          1. AuthorityTerm.normalized_external_name
             -> ImageConceptObservation.authority_term_id -> image_id
             (the primary path — all authorities including user go through
             authority_terms + observations)
          2. Concept.canonical_name / ConceptAlias.normalized_alias
             -> ImageConceptObservation.concept_id -> image_id
             (supplementary: concept-branch matching for taxonomy navigation)

        User negative overrides are honored: an image whose user-authority
        observation marks a tag ``is_present=False`` is treated as not
        carrying that tag, for both include and exclude semantics.

        For include_tags: image must have ALL listed tags (AND semantics).
        For exclude_tags: image must have NONE of the listed tags.

        Returns:
            Filtered list of image IDs, or None when no tag constraints are specified.
        """
        normalized_include = self.normalize_query_values(include_tags)
        normalized_exclude = self.normalize_query_values(exclude_tags)
        if not normalized_include and not normalized_exclude:
            return None

        session = images_query.session

        negative_overrides = self._user_negative_override_map(session)

        def _image_ids_for_tag_name(tag_name: str) -> set[int]:
            """Return image IDs that carry *tag_name* from any tag source."""
            ids: set[int] = set()

            # Primary path: AuthorityTerm -> ImageConceptObservation
            # All tag authorities (civitai, danbooru, user, prompt, ai_agent)
            # store their tags as authority_terms with observations.
            # Use the INDEXED normalized_external_name column — func.lower()
            # on external_name defeats the index and full-scans 120k rows
            # per tag, which (during imports, with WAL churn + cold cache)
            # stretched gallery queries to seconds and blocked the UI.
            canonical = self._taxonomy_normalize(tag_name)
            at_ids = [
                row[0]
                for row in session.query(AuthorityTerm.id).filter(
                    AuthorityTerm.normalized_external_name == canonical
                )
            ]
            if at_ids:
                for row in session.query(ImageConceptObservation.image_id).filter(
                    ImageConceptObservation.authority_term_id.in_(at_ids),
                    ImageConceptObservation.is_present.is_(True),
                ).distinct():
                    ids.add(row[0])

            # Supplementary path: Concept / ConceptAlias -> observations
            # Covers concept-branch matching where the concept has a different
            # canonical name or alias than the authority_term external_name.
            concept_ids: set[int] = set()
            for row in session.query(Concept.id).filter(
                Concept.canonical_name == tag_name
            ):
                concept_ids.add(row[0])

            for row in session.query(ConceptAlias.concept_id).filter(
                ConceptAlias.normalized_alias == canonical
            ):
                concept_ids.add(row[0])

            if concept_ids:
                for row in session.query(ImageConceptObservation.image_id).filter(
                    ImageConceptObservation.concept_id.in_(list(concept_ids)),
                    ImageConceptObservation.is_present.is_(True),
                ).distinct():
                    ids.add(row[0])

            # User negative override: the image effectively no longer carries
            # this tag, regardless of the upstream observation.
            ids -= negative_overrides.get(tag_name, set())

            return ids

        # Start with all candidate IDs from the base query.
        all_ids: Optional[set[int]] = None

        # Include: intersect per tag (AND semantics).
        if normalized_include:
            for tag_name in normalized_include:
                tag_ids = _image_ids_for_tag_name(tag_name)
                if all_ids is None:
                    all_ids = tag_ids
                else:
                    all_ids &= tag_ids
                if not all_ids:
                    return []

        # Exclude: remove images carrying any excluded tag.
        if normalized_exclude:
            exclude_ids: set[int] = set()
            for tag_name in normalized_exclude:
                exclude_ids |= _image_ids_for_tag_name(tag_name)
            if exclude_ids:
                if all_ids is None:
                    # No include constraint — start from the full query set.
                    base_ids = {
                        row[0]
                        for row in images_query.options()
                        .with_entities(ImageModel.id)
                        .all()
                    }
                    all_ids = base_ids - exclude_ids
                else:
                    all_ids -= exclude_ids

        if all_ids is None:
            return None
        return list(all_ids)

    def filter_image_ids_by_a1111_features(
        self,
        images_query,
        *,
        a1111_hires: Optional[list[str]] = None,
        a1111_regional_prompter: Optional[list[str]] = None,
        a1111_adetailer: Optional[list[str]] = None,
    ) -> Optional[list[int]]:
        """Filter images by A1111 feature presence/absence using DB columns.

        Args:
            a1111_hires: ["present"] to show images with Hires, ["absent"] to show without
            a1111_regional_prompter: ["present"] to show images with RP, ["absent"] to show without
            a1111_adetailer: ["present"] to show images with ADetailer, ["absent"] to show without

        Returns:
            List of image IDs matching all specified feature constraints, or None if no constraints
        """
        column_map = {
            "hires": (self.normalize_query_values(a1111_hires), ImageModel.a1111_hires),
            "regional_prompter": (self.normalize_query_values(a1111_regional_prompter), ImageModel.a1111_regional_prompter),
            "adetailer": (self.normalize_query_values(a1111_adetailer), ImageModel.a1111_adetailer),
        }

        conditions = []
        for _key, (values, column) in column_map.items():
            if not values:
                continue
            modes = set(values)
            if "present" in modes:
                conditions.append(column == True)  # noqa: E712
            elif "absent" in modes:
                conditions.append(column == False)  # noqa: E712

        if not conditions:
            return None

        result = (
            images_query.options()
            .with_entities(ImageModel.id)
            .filter(*conditions)
            .all()
        )
        return [int(row[0]) for row in result]

    def filter_image_ids_by_generation_software(
        self,
        images_query,
        generation_softwares: Optional[list[str]],
    ) -> Optional[list[int]]:
        """Filter images by generation software using the DB column."""
        normalized_generation_softwares = self.normalize_query_values(generation_softwares)
        if not normalized_generation_softwares:
            return None

        allowed_values = set(normalized_generation_softwares)

        # Handle N/A (images with no generation software detected)
        want_na = "n/a" in allowed_values
        named_values = allowed_values - {"n/a"}

        conditions: list = []
        if named_values:
            conditions.append(
                func.lower(ImageModel.generation_software).in_(named_values)
            )
        if want_na:
            conditions.append(ImageModel.generation_software.is_(None))

        if not conditions:
            return None

        combined = or_(*conditions) if len(conditions) > 1 else conditions[0]
        result = (
            images_query.options()
            .with_entities(ImageModel.id)
            .filter(combined)
            .all()
        )
        return [int(row[0]) for row in result]

    def filter_image_ids_by_nsfw_ratings(
        self,
        images_query,
        nsfw_ratings: Optional[list[str]],
    ) -> Optional[list[int]]:
        """Filter images by NSFW ratings using pure SQL (no Python loop or sidecar reads).

        All NSFW data lives in the database — either as user overrides
        (user_nsfw_rating / user_nsfw_safety_class columns) or as
        civitai.nsfwLevel inside json_metadata.  Sidecar reads are never needed.

        CivitAI nsfwLevel flags: 1=PG, 2=PG13, 4=R, 8=X, 16=XXX.
        These map to granular ratings: pg, pg13, r, x, xxx.
        """
        normalized_nsfw_ratings = self.normalize_query_values(nsfw_ratings)
        if not normalized_nsfw_ratings:
            return None

        want_na_rating = "n/a" in normalized_nsfw_ratings
        allowed_values = {v for v in normalized_nsfw_ratings if v != "n/a"}

        # Build the set of CivitAI nsfwLevel values that correspond to
        # the allowed filter values.  The frontend may send granular ratings
        # (pg, pg13, r, x, xxx) *and/or* safety class labels (safe, mature,
        # explicit) because the old Python filter's _labels_from_nsfw_level()
        # produces BOTH in the label set for each nsfwLevel.
        #   pg     -> 1       pg13   -> 2       r      -> 4
        #   x      -> 8       xxx    -> 16
        #   safe   -> 1, 2    mature -> 4       explicit -> 8, 16
        allowed_nsfw_levels: set[int] = set()
        if "pg" in allowed_values:
            allowed_nsfw_levels.add(1)
        if "pg13" in allowed_values:
            allowed_nsfw_levels.add(2)
        if "r" in allowed_values:
            allowed_nsfw_levels.add(4)
        if "x" in allowed_values:
            allowed_nsfw_levels.add(8)
        if "xxx" in allowed_values:
            allowed_nsfw_levels.add(16)
        # Safety class labels also map to nsfwLevel values.
        if "safe" in allowed_values:
            allowed_nsfw_levels.update((1, 2))
        if "mature" in allowed_values:
            allowed_nsfw_levels.add(4)
        if "explicit" in allowed_values:
            allowed_nsfw_levels.update((8, 16))

        # Build SQL conditions
        conditions: list = []

        # --- User overrides take absolute priority ---
        # A non-empty user_nsfw_rating column means the user has explicitly
        # classified this image; the civitai value should be ignored.
        user_has_override = or_(
            ImageModel.user_nsfw_rating.isnot(None),
            ImageModel.user_nsfw_safety_class.isnot(None),
        )

        # When n/a is requested, match images that have no granular rating at all
        # (user override is empty AND civitai nsfwLevel is absent/NULL).
        if want_na_rating:
            no_user_override = ~user_has_override
            # Images without any NSFW data: no user override, no civitai nsfwLevel.
            na_condition = no_user_override & (
                ImageModel.civitai_nsfw_level.is_(None)
            )
            conditions.append(na_condition)

        if allowed_values:
            # User-override path: check user_nsfw_rating / user_nsfw_safety_class
            user_conditions: list = []
            # user_nsfw_rating stores granular ratings like 'pg', 'r', 'xxx'
            if allowed_values:
                user_conditions.append(
                    func.lower(ImageModel.user_nsfw_rating).in_(allowed_values)
                )
            # user_nsfw_safety_class stores safety classes: 'safe', 'mature', 'explicit'
            # Map them back to granular ratings
            safety_to_ratings = {
                "safe": {"pg", "pg13"},
                "mature": {"r"},
                "explicit": {"x", "xxx"},
            }
            for safety_class, ratings in safety_to_ratings.items():
                if allowed_values & ratings:
                    user_conditions.append(
                        func.lower(ImageModel.user_nsfw_safety_class) == safety_class
                    )
            user_match = or_(*user_conditions) if user_conditions else db_false()

            # Civitai nsfwLevel path: match against the promoted column.
            civitai_conditions: list = []
            if allowed_nsfw_levels:
                civitai_conditions.append(
                    ImageModel.civitai_nsfw_level.in_(sorted(allowed_nsfw_levels))
                )
                civitai_match = or_(*civitai_conditions)
            else:
                civitai_match = db_false()

            # An image matches if:
            #   (a) user has an override AND it matches allowed values, OR
            #   (b) user has NO override AND civitai nsfwLevel matches
            has_match = user_has_override & user_match | ~user_has_override & civitai_match
            conditions.append(has_match)

        if not conditions:
            return None

        combined = or_(*conditions)
        result = (
            images_query.options()
            .with_entities(ImageModel.id)
            .filter(combined)
            .all()
        )
        return [int(row[0]) for row in result]

    def filter_image_ids_by_nsfw_safety_classes(
        self,
        images_query,
        nsfw_safety_classes: Optional[list[str]],
    ) -> Optional[list[int]]:
        """Filter images by NSFW safety class using pure SQL.

        Safety classes: safe, mature, explicit.
        Maps CivitAI nsfwLevel flags to safety classes:
          safe    <- nsfwLevel 1 (PG) or 2 (PG13)
          mature  <- nsfwLevel 4 (R)
          explicit <- nsfwLevel 8 (X) or 16 (XXX)
        """
        normalized_nsfw_safety_classes = self.normalize_query_values(nsfw_safety_classes)
        if not normalized_nsfw_safety_classes:
            return None

        want_na_safety = "n/a" in normalized_nsfw_safety_classes
        allowed_values = {v for v in normalized_nsfw_safety_classes if v != "n/a"}

        # Map safety classes to CivitAI nsfwLevel values
        safety_to_levels: dict[str, list[int]] = {
            "safe": [1, 2],
            "mature": [4],
            "explicit": [8, 16],
        }

        # Build SQL conditions
        conditions: list = []

        user_has_override = or_(
            ImageModel.user_nsfw_rating.isnot(None),
            ImageModel.user_nsfw_safety_class.isnot(None),
        )

        if want_na_safety:
            no_user_override = ~user_has_override
            na_condition = no_user_override & (
                ImageModel.civitai_nsfw_level.is_(None)
            )
            conditions.append(na_condition)

        if allowed_values:
            # User-override path
            user_conditions: list = []
            user_conditions.append(
                func.lower(ImageModel.user_nsfw_safety_class).in_(allowed_values)
            )
            # Also check user_nsfw_rating mapped to safety class
            rating_to_safety = {
                "pg": "safe", "pg13": "safe",
                "r": "mature",
                "x": "explicit", "xxx": "explicit",
            }
            for rating, safety in rating_to_safety.items():
                if safety in allowed_values:
                    user_conditions.append(
                        func.lower(ImageModel.user_nsfw_rating) == rating
                    )
            user_match = or_(*user_conditions) if user_conditions else db_false()

            # Civitai nsfwLevel path: use the promoted column.
            allowed_levels: set[int] = set()
            for safety_class in allowed_values:
                allowed_levels.update(safety_to_levels.get(safety_class, []))
            civitai_match = ImageModel.civitai_nsfw_level.in_(sorted(allowed_levels)) if allowed_levels else db_false()

            has_match = user_has_override & user_match | ~user_has_override & civitai_match
            conditions.append(has_match)

        if not conditions:
            return None

        combined = or_(*conditions)
        result = (
            images_query.options()
            .with_entities(ImageModel.id)
            .filter(combined)
            .all()
        )
        return [int(row[0]) for row in result]

    def apply_image_list_filters(
        self,
        images_query,
        *,
        search: Optional[str] = None,
        source_sites: Optional[list[str]] = None,
        mimetypes: Optional[list[str]] = None,
        artist_names: Optional[list[str]] = None,
        collection_names: Optional[list[str]] = None,
        exclude_artist_names: Optional[list[str]] = None,
        exclude_collection_names: Optional[list[str]] = None,
    ):
        normalized_source_sites = self.normalize_query_values(source_sites)
        normalized_mimetypes = self.normalize_query_values(mimetypes)
        normalized_artist_names = self.normalize_query_values(artist_names)
        normalized_collection_names = self.normalize_query_values(collection_names)
        normalized_exclude_artist_names = self.normalize_query_values(exclude_artist_names)
        normalized_exclude_collection_names = self.normalize_query_values(exclude_collection_names)
        normalized_search = str(search or "").strip().lower()

        if normalized_source_sites:
            images_query = images_query.filter(func.lower(ImageModel.source_site).in_(normalized_source_sites))

        if normalized_mimetypes:
            images_query = images_query.filter(func.lower(ImageModel.mimetype).in_(normalized_mimetypes))

        if normalized_artist_names:
            # Try to parse any filter values as integers for civitai_user_id matching
            numeric_artist_ids = []
            for name in normalized_artist_names:
                try:
                    numeric_artist_ids.append(int(name))
                except (ValueError, TypeError):
                    pass

            artist_conditions = [
                func.lower(Artist.name).in_(normalized_artist_names),
                func.lower(Artist.civitai_user_original_name).in_(normalized_artist_names),
            ]
            if numeric_artist_ids:
                artist_conditions.append(Artist.civitai_user_id.in_(numeric_artist_ids))

            images_query = images_query.filter(
                ImageModel.artist.has(or_(*artist_conditions))
            )

        if normalized_exclude_artist_names:
            # Try to parse any filter values as integers for civitai_user_id matching
            numeric_exclude_ids = []
            for name in normalized_exclude_artist_names:
                try:
                    numeric_exclude_ids.append(int(name))
                except (ValueError, TypeError):
                    pass

            exclude_conditions = [
                func.lower(Artist.name).in_(normalized_exclude_artist_names),
                func.lower(Artist.civitai_user_original_name).in_(normalized_exclude_artist_names),
            ]
            if numeric_exclude_ids:
                exclude_conditions.append(Artist.civitai_user_id.in_(numeric_exclude_ids))

            # Use NOT IN subquery instead of ~has() (NOT EXISTS) — SQLite
            # materialises the subquery once with a Bloom filter vs running a
            # correlated subquery per row.
            excluded_artist_ids_sq = (
                select(ImageModel.id)
                .join(Artist, ImageModel.artist_id == Artist.id)
                .where(or_(*exclude_conditions))
                .correlate(None)
                .scalar_subquery()
            )
            images_query = images_query.filter(ImageModel.id.notin_(excluded_artist_ids_sq))

        if normalized_collection_names:
            # Use subquery instead of .any() to avoid conflict with
            # joinedload(ImageModel.collections) on the base query.
            coll_ids_sq = (
                select(ImageCollectionMembership.image_id)
                .join(CollectionModel, CollectionModel.id == ImageCollectionMembership.collection_id)
                .where(func.lower(CollectionModel.name).in_(normalized_collection_names))
                .correlate(None)
                .scalar_subquery()
            )
            images_query = images_query.filter(ImageModel.id.in_(coll_ids_sq))

        if normalized_exclude_collection_names:
            # Use NOT IN subquery for same Bloom-filter optimisation.
            excluded_coll_ids_sq = (
                select(ImageCollectionMembership.image_id)
                .join(CollectionModel, CollectionModel.id == ImageCollectionMembership.collection_id)
                .where(func.lower(CollectionModel.name).in_(normalized_exclude_collection_names))
                .correlate(None)
                .scalar_subquery()
            )
            images_query = images_query.filter(ImageModel.id.notin_(excluded_coll_ids_sq))

        if normalized_search:
            matched_ids = self._search_image_ids_phased(
                images_query.session, normalized_search,
            )
            if matched_ids:
                images_query = images_query.filter(ImageModel.id.in_(matched_ids))
            else:
                images_query = images_query.filter(text("1 = 0"))

        return images_query

    # ------------------------------------------------------------------
    # Phased full-text search
    # ------------------------------------------------------------------

    _HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")

    @classmethod
    def _is_hex_compatible(cls, value: str) -> bool:
        """Return True when *value* could be a substring of a hex hash."""
        return all(c in cls._HEX_CHARS for c in value)

    @staticmethod
    def _tag_branch_search(
        session, like_term: str
    ) -> tuple[set[int], set[str]]:
        """Phase-1 tag/concept matching.

        Returns:
            (image_ids, matched_tag_names) — images matched via
            Concept/ConceptAlias/AuthorityTerm branches (with is_present
            filtering), and the normalized names that matched, used later
            for user negative override subtraction.
        """
        matched: set[int] = set()
        matched_tag_names: set[str] = set()

        # Concepts (canonical_name) + aliases (normalized_alias)
        matching_concept_ids: set[int] = set()
        for row in (
            session.query(Concept.id, Concept.canonical_name)
            .filter(func.lower(Concept.canonical_name).like(like_term))
        ):
            matching_concept_ids.add(row[0])
            matched_tag_names.add(str(row[1] or "").strip().lower())
        for row in (
            session.query(ConceptAlias.concept_id, ConceptAlias.normalized_alias)
            .filter(func.lower(ConceptAlias.normalized_alias).like(like_term))
        ):
            matching_concept_ids.add(row[0])
            matched_tag_names.add(str(row[1] or "").strip().lower())
        if matching_concept_ids:
            for row in (
                session.query(ImageConceptObservation.image_id)
                .filter(
                    ImageConceptObservation.concept_id.in_(matching_concept_ids),
                    ImageConceptObservation.is_present.is_(True),
                )
                .distinct()
            ):
                matched.add(row[0])

        # AuthorityTerms (external_name → ImageConceptObservation)
        matching_auth_rows = session.query(
            AuthorityTerm.id, AuthorityTerm.normalized_external_name
        ).filter(func.lower(AuthorityTerm.external_name).like(like_term))
        matching_auth_ids: list[int] = []
        for term_id, normalized_name in matching_auth_rows:
            matching_auth_ids.append(term_id)
            matched_tag_names.add(str(normalized_name or "").strip().lower())
        if matching_auth_ids:
            for row in (
                session.query(ImageConceptObservation.image_id)
                .filter(
                    ImageConceptObservation.authority_term_id.in_(matching_auth_ids),
                    ImageConceptObservation.is_present.is_(True),
                )
                .distinct()
            ):
                matched.add(row[0])

        return matched, matched_tag_names

    @staticmethod
    def _search_image_ids_phased(
        session,
        normalized_search: str,
    ) -> set[int]:
        """Collect matching image IDs in fast-to-slow order.

        Phase 1 – Lookup-table name searches (tiny tables, indexed names)
                  → FK join to image IDs.
        Phase 2 – Fast indexed-column searches on the images table
                  (skips file_hash when the term is not hex-compatible).
        Phase 3 – Expensive JSON-blob LIKE scans (exif_data, json_metadata).
        """
        like_term = f"%{normalized_search}%"
        matched: set[int] = set()

        t0 = time.perf_counter()

        # ---- Phase 1: small lookup tables → FK → image IDs ----

        tag_branch_matched, matched_tag_names = ImageQueryService._tag_branch_search(
            session, like_term
        )
        matched |= tag_branch_matched

        # Artists (name)
        matching_artist_ids = [
            row[0]
            for row in session.query(Artist.id).filter(func.lower(Artist.name).like(like_term))
        ]
        if matching_artist_ids:
            for row in (
                session.query(ImageModel.id)
                .filter(ImageModel.artist_id.in_(matching_artist_ids))
            ):
                matched.add(row[0])

        # Collections (name)
        matching_collection_ids = [
            row[0]
            for row in session.query(CollectionModel.id).filter(
                func.lower(CollectionModel.name).like(like_term)
            )
        ]
        if matching_collection_ids:
            for row in (
                session.query(ImageCollectionMembership.image_id)
                .filter(ImageCollectionMembership.collection_id.in_(matching_collection_ids))
            ):
                matched.add(row[0])

        # ---- Phase 2: fast column scans on images table ----
        _t1 = time.perf_counter()
        perf_print(
            "search.phase1_lookup_tables",
            _t1 - t0,
            detail=f"ids={len(matched)}",
        )
        column_conditions = [
            func.lower(ImageModel.file_name).like(like_term),
            func.lower(ImageModel.source_url).like(like_term),
            func.lower(ImageModel.source_site).like(like_term),
            func.lower(ImageModel.mimetype).like(like_term),
            func.lower(ImageModel.generation_software).like(like_term),
        ]
        if ImageQueryService._is_hex_compatible(normalized_search):
            column_conditions.append(func.lower(ImageModel.file_hash).like(like_term))

        # CivitAI image ID: when the term is a pure number, also match the
        # URL path pattern explicitly (/images/{id}) and check civitai_hash /
        # civitai_uuid columns which are indexed.
        if normalized_search.isdigit():
            column_conditions.append(
                ImageModel.source_url.like(f"%/images/{normalized_search}%")
            )
            column_conditions.append(ImageModel.civitai_hash.like(like_term))
            column_conditions.append(ImageModel.civitai_uuid.like(like_term))

        for row in (
            session.query(ImageModel.id).filter(or_(*column_conditions))
        ):
            matched.add(row[0])

        _t2 = time.perf_counter()
        perf_print(
            "search.phase2_columns",
            _t2 - _t1,
            detail=f"ids={len(matched)}",
        )

        # ---- User negative overrides ----
        # Images matching ONLY via tag/concept branches but carrying a user
        # negative override for a matched tag name no longer count as a tag
        # match.  Phase-2 column matches (file name, URL, …) are unaffected.
        if tag_branch_matched:
            negated_ids = ImageQueryService._image_ids_negated_by_overrides(
                session, matched_tag_names
            )
            if negated_ids:
                matched -= negated_ids & tag_branch_matched

        return matched
