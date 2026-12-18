import os
import json
import time
from datetime import timedelta
from typing import Callable, Dict, List, Optional

# ── Memory ───────────────────────────────────────────────────────────────────
# 📄 docs: app/docs/memories/civitai-sync-tasks.md
# ──────────────────────────────────────────────────────────────────────────────

from .http_client import CivitaiRequestError

from .civitai_api import CivitaiAPI


class CivitaiPrivateScraper:
    """
    High-level scraper for CivitAI collections.

    Uses CivitaiAPI for all API communication and focuses on:
    - Collection pagination
    - Data merging (basic info + generation data)
    - Resource processing (models, LoRAs)

    Usage:
        scraper = CivitaiPrivateScraper(auto_authenticate=True)
        data = scraper.scrape(collection_id, limit=50)
    """

    def __init__(self, session_cookie=None, auto_authenticate=False):
        """Initialize the scraper with the user's session cookie.

        Args:
            session_cookie: Optional session cookie. If None and auto_authenticate=True,
                          will try to retrieve automatically.
            auto_authenticate: If True, attempts to get session token automatically.
        """
        # Use CivitaiAPI for all API communication
        self.api = CivitaiAPI(
            session_cookie=session_cookie, auto_authenticate=auto_authenticate
        )

    # ==========================================
    # Collection Fetching with Pagination
    # ==========================================

    def _debug_session_token(self, debug: bool) -> None:
        """Print debug info about session token validity."""
        if debug:
            if not self.api.session_cookie or len(self.api.session_cookie) < 100:
                print(
                    "  DEBUG: ⚠️  Session token invalid! Length: "
                    f"{len(self.api.session_cookie) if self.api.session_cookie else 0}"
                )
            else:
                print(
                    "  DEBUG: ✅ Session token valid. Length: "
                    f"{len(self.api.session_cookie)}"
                )

    @staticmethod
    def _collection_page_cache_ttl() -> timedelta:
        """Freshness window for cached collection pages (minutes → timedelta).

        Short by design: the first page of a collection changes as items are
        added, so a long TTL would hide new additions from the Sync Lab. 15
        minutes keeps re-fetches (page refresh, step re-run) free while still
        discovering changes promptly. Override via
        ``CIVITAI_COLLECTION_PAGE_CACHE_TTL_MINUTES``.
        """
        raw = os.environ.get("CIVITAI_COLLECTION_PAGE_CACHE_TTL_MINUTES", "15")
        try:
            minutes = max(1, int(float(raw)))
        except (TypeError, ValueError):
            minutes = 15
        return timedelta(minutes=minutes)

    @staticmethod
    def _normalize_collection_page(payload: object) -> dict | None:
        """Coerce a cached getInfinite payload back into page shape.

        Cache rows store the deserialized page dict (``items``/``nextCursor``
        at top level, or CivitAI's ``result.data.json`` wrapper). Returns
        None when the payload isn't a usable page — the caller then falls
        through to a live fetch.
        """
        if not isinstance(payload, dict):
            return None
        if "nextCursor" in payload or "items" in payload:
            return payload
        result = payload.get("result")
        if isinstance(result, dict):
            data = result.get("data")
            if isinstance(data, dict):
                inner = data.get("json")
                if isinstance(inner, dict) and (
                    "nextCursor" in inner or "items" in inner
                ):
                    return inner
        return None

    def _make_collection_request(
        self,
        collection_id: int,
        cursor: Optional[str],
        debug: bool,
        *,
        use_cache: bool = True,
    ) -> tuple:
        """Make a single API request for collection items.

        Cache-first: the DB cache (``civitai_api_cache``) is checked before
        the live call, and every live page is written through. Collection
        listings paginate via cursor — each (collectionId, cursor) pair is a
        distinct cache row — so re-fetching a recently-synced collection
        replays from cache instead of hammering ``image.getInfinite`` (a
        919-page fetch previously cost 919 live requests on EVERY re-run;
        observed 2026-09-18: zero cache rows recorded for collection pages).
        The freshness window is short (default 15 min, configurable via
        ``CIVITAI_COLLECTION_PAGE_CACHE_TTL_MINUTES``) so genuinely new
        collection additions surface on the next fetch without a manual
        purge; pass ``use_cache=False`` to force a live re-fetch.

        Returns:
            tuple: (response_data, next_cursor) or (None, None) on error
        """
        endpoint = "image.getInfinite"
        payload_data = {**self.api.default_params}
        payload_data["collectionId"] = int(collection_id)
        payload_data["cursor"] = cursor
        params = {"input": self._build_trpc_payload(payload_data)}

        if debug:
            print(f"  DEBUG: Request URL: {self.api.base_url}/{endpoint}")
            print(f"  DEBUG: Payload Data: {json.dumps(payload_data, indent=2)}")
            print(f"  DEBUG: TRPC Payload: {params}")

        if use_cache:
            # Cache probe ONLY — a plain get_cached_or_fetch would itself
            # perform the live fetch via _make_request, and the flat-array
            # handling below would then fetch a SECOND time. On a miss we
            # fetch once here and record to the cache ourselves.
            cached = self.api.get_cached_or_fetch(
                endpoint,
                payload_data,
                max_age=self._collection_page_cache_ttl(),
                cache_only=True,
            )
            if cached is not None:
                page = self._normalize_collection_page(cached)
                if page is not None:
                    return page, page.get("nextCursor")

        try:
            data = self.api._make_raw_request(endpoint, payload_data, strict=True)
        except CivitaiRequestError as exc:
            print(f"Error fetching collection page: {exc}")
            return None, None

        if debug:
            print(f"  DEBUG: Request URL: {self.api.base_url}/{endpoint}")

        # Unwrap the tRPC envelope exactly as CivitaiAPI._make_request does.
        # Observed 2026-12-15: ``image.getInfinite`` collection pages return
        # the standard superjson object shape — the page (``items`` /
        # ``nextCursor``) lives at ``result.data.json``. The earlier
        # assumption that _make_raw_request already unwrapped the envelope
        # was wrong; reading ``data.get("nextCursor")`` at the top level
        # always returned None, so pagination stopped after page 1
        # (symptom: sync lab showed only 100 items for collections with
        # many more).
        if isinstance(data, str):
            # Some transports return the stringified flat array unwrapped.
            data = {"result": {"data": data}}
        if isinstance(data, dict):
            result_wrapper = data.get("result")
            if isinstance(result_wrapper, dict):
                result_data = result_wrapper.get("data")
                if isinstance(result_data, dict) and "json" in result_data:
                    # Standard superjson object shape → page dict.
                    data = result_data["json"]
                elif isinstance(result_data, str):
                    # Column-oriented flat-array serialization (mid-2026
                    # format): result.data is a stringified JSON flat array.
                    deserialized = self.api._deserialize_trpc_flat_array(data)
                    if deserialized is not None:
                        self.api._record_to_db_cache(
                            endpoint, payload_data, deserialized, 200
                        )
                        return deserialized, deserialized.get("nextCursor")
                    data = result_data
                # else: keep data as-is (already unwrapped or unknown shape).

        if not isinstance(data, dict):
            self.api._record_to_db_cache(endpoint, payload_data, data, 200)
            return None, None

        # ``data`` is now the page dict (``items``/``nextCursor`` at top
        # level). Cache it so re-syncs replay from the DB cache.
        self.api._record_to_db_cache(endpoint, payload_data, data, 200)
        next_cursor = data.get("nextCursor")
        return data, next_cursor

    def _check_duplicates(self, page_items: List[Dict], seen_item_ids: set) -> bool:
        """Check if page contains duplicate items from previous pages.

        Returns:
            True if duplicates detected, False otherwise
        """
        new_item_ids = {item.get("id") for item in page_items}
        duplicate_count = len(new_item_ids & seen_item_ids)

        if duplicate_count > 0:
            print(
                f"  ⚠️  Cursor pagination bug detected: {duplicate_count}/{len(page_items)} items are duplicates."
            )
            return True
        return False

    def fetch_collection_items(
        self,
        collection_id: int,
        limit: Optional[int] = None,
        debug: bool = False,
        progress_callback: Optional[Callable[[int, int, int], None]] = None,
        collection_name: Optional[str] = None,
        collection_type: Optional[str] = None,
        initial_items: Optional[List[Dict]] = None,
        initial_cursor: Optional[str] = None,
        should_stop: Callable[[], bool] | None = None,
        use_cache: bool = True,
    ) -> List[Dict]:
        """Fetch collection items with full pagination support.

        Args:
            collection_id: The CivitAI collection ID
            limit: Maximum number of items to fetch (None = all)
            collection_name: Human-readable collection name for log output
            collection_type: Collection type label ("Image" or "Post")
            initial_items: Pre-fetched items to prepend (e.g. from a probe),
                avoiding a redundant first-page fetch.
            initial_cursor: Cursor to resume pagination from (skips page 1
                when ``initial_items`` contains those results already).
            should_stop: Optional predicate polled between pages; when it
                returns True, pagination stops early and items collected so
                far are returned. Used for cooperative task cancellation.
            use_cache: Serve pages from the DB cache when fresh (default).
                Pass False to force live requests (e.g. right after adding
                items to the collection on CivitAI).

        Returns:
            List of collection items
        """
        items: list[dict] = list(initial_items) if initial_items else []
        cursor = initial_cursor
        page_count = 0
        seen_item_ids: set[int] = {item.get("id") for item in items}

        type_qualifier = f" {collection_type}" if collection_type else ""
        if collection_name:
            print(f"Fetching items for CivitAI{type_qualifier} Collection: {collection_id} ({collection_name})")
        else:
            print(f"Fetching items for CivitAI{type_qualifier} Collection: {collection_id}")
        self._debug_session_token(debug)

        while True:
            # Cooperative cancellation: stop paginating when the caller
            # requests it (e.g. a background task cancel was requested).
            if should_stop is not None and should_stop():
                print(
                    f"  Stop requested after {len(items)} items; halting pagination."
                )
                break

            # Check if we've hit the limit
            if limit is not None and len(items) >= limit:
                print(f"  Reached limit of {limit} items.")
                break

            # Make API request
            data, next_cursor = self._make_collection_request(
                collection_id, cursor, debug, use_cache=use_cache
            )
            if data is None:
                break

            # Parse items from response
            page_items = self._find_deep_image_list(data)
            if not page_items:
                break

            # Check for duplicates
            if self._check_duplicates(page_items, seen_item_ids):
                print(
                    f"  Stopping at {len(items)} unique items to avoid infinite loop."
                )
                break

            seen_item_ids.update({item.get("id") for item in page_items})

            # Add items (respect limit)
            remaining = limit - len(items) if limit else None
            if remaining is not None and len(page_items) > remaining:
                page_items = page_items[:remaining]
                items.extend(page_items)
                if progress_callback is not None:
                    progress_callback(page_count + 1, len(page_items), len(items))
                print(f"  Reached limit of {limit} items.")
                break

            items.extend(page_items)
            page_count += 1
            if progress_callback is not None:
                progress_callback(page_count, len(page_items), len(items))
            print(
                f"  Page {page_count}: Fetched {len(page_items)} items (total: {len(items)})"
            )

            # Check for next cursor
            if next_cursor and next_cursor != cursor:
                cursor = next_cursor
            else:
                break

        print(f"Found {len(items)} total items ({len(seen_item_ids)} unique).")
        return items

    # ==========================================
    # Scraping with Limit Support
    # ==========================================

    def scrape(
        self, collection_id: int, limit: Optional[int] = None, debug: bool = False
    ) -> List[Dict]:
        """Scrape collection items with full details.

        Args:
            collection_id: The CivitAI collection ID
            limit: Maximum number of items to fetch (None = all)

        Returns:
            List of curated image data with tags and full generation info
        """
        collection_items = self.fetch_collection_items(
            collection_id, limit, debug=debug
        )
        if not collection_items:
            return []

        curated_data = []
        print(f"Fetching details for {len(collection_items)} images...")

        for idx, item in enumerate(collection_items):
            img_id = item.get("id")
            if img_id is None:
                print(
                    f"  [{idx+1}/{len(collection_items)}] Skipping item without ID..."
                )
                continue
            print(f"  [{idx+1}/{len(collection_items)}] Processing ID {img_id}...")

            details = self.api.fetch_generation_data(img_id)

            if details:
                merged = self._merge_data(item, details)

                # Fetch tags for this image using CivitaiAPI
                tags = self.api.fetch_image_tags(img_id)
                merged["tags"] = tags
                if tags:
                    print(f"    - Found {len(tags)} tags")

                curated_data.append(merged)

            time.sleep(0.2)

        return curated_data

    # ==========================================
    # Helper Methods (Aliased from CivitaiAPI)
    # ==========================================

    def _build_trpc_payload(self, payload_data):
        """Delegate to API's _build_trpc_payload method."""
        return self.api._build_trpc_payload(payload_data)

    def _find_deep_image_list(self, obj, depth: int = 0) -> Optional[List]:
        """Delegate to API's _find_deep_image_list method."""
        return self.api._find_deep_image_list(obj, depth)

    def _is_image_list(self, obj) -> bool:
        """Delegate to API's _is_image_list method."""
        return self.api._is_image_list(obj)

    def _search_in_list(self, obj, depth: int) -> Optional[List]:
        """Delegate to API's _search_list method."""
        return self.api._search_list(obj, depth)

    def _search_in_dict(self, obj, depth: int) -> Optional[List]:
        """Delegate to API's _search_dict_* methods (combined logic)."""
        # Check common keys first
        result = self.api._search_dict_keys(obj, depth)
        if result:
            return result
        # Recursively check all values
        return self.api._search_dict_values(obj, depth)

    # ==========================================
    # Data Processing Methods
    # ==========================================

    def _get_extension_from_mime(self, mime_type: str) -> str:
        """Maps CivitAI mime types to the desired file extension."""
        if not mime_type:
            return ".jpeg"  # Default fallback

        mime_lower = mime_type.lower()

        if "png" in mime_lower:
            return ".png"
        elif "webp" in mime_lower:
            return ".webp"
        elif "tiff" in mime_lower or "tif" in mime_lower:
            return ".tif"
        elif "mp4" in mime_lower:
            return ".mp4"
        elif "jpeg" in mime_lower or "jpg" in mime_lower:
            return ".jpeg"
        else:
            # Fallback for unknown types
            return ".jpeg"

    def _sanitize_filename_extension(self, name: str, mime_type: str) -> str:
        """
        Checks if the filename already has an extension.
        If it does, it checks if it matches the mime type.
        If it doesn't match or is missing, it appends the correct one.
        """
        if not name:
            return f"unknown{self._get_extension_from_mime(mime_type)}"

        # Get the expected extension based on the API mime type
        target_ext = self._get_extension_from_mime(mime_type)

        # Split the current name into root and extension
        base_name, current_ext = os.path.splitext(name)

        # Normalize current extension to lowercase for comparison
        if current_ext:
            current_ext = current_ext.lower()

        # Scenario 1: No extension exists (e.g. "image_name")
        if not current_ext:
            return f"{base_name}{target_ext}"

        # Scenario 2: Extension matches target (e.g. name="img.jpeg", mime="image/jpeg")
        if current_ext == target_ext:
            return name

        # Scenario 3: Extension mismatch (e.g. name="img.jpeg", mime="image/png")
        # We strip the wrong extension and add the correct one derived from mime type
        return f"{base_name}{target_ext}"

    def _get_resource_type(self, res: Dict) -> str:
        """Determines the resource type with fallback detection."""
        type_ = res.get("modelType")
        if type_:
            return type_.lower()

        type_ = res.get("type")
        if type_:
            return type_.lower()

        name_res = res.get("modelName", "").lower()
        if "lora" in name_res:
            return "lora"
        elif "checkpoint" in name_res:
            return "checkpoint"

        return "model"

    def _process_resources(self, resources: List[Dict]) -> tuple:
        """Extracts model and lora information from resources list.

        Returns:
            tuple: (model_name, model_version, loras_list)
        """
        model_name = "Unknown"
        model_version = ""
        loras = []

        for res in resources:
            type_lower = self._get_resource_type(res)
            raw_name_res = res.get("modelName")
            name_res = str(raw_name_res) if raw_name_res is not None else ""
            weight = res.get("strength") or 1.0
            raw_version_name = res.get("versionName")
            version_name = str(raw_version_name) if raw_version_name is not None else ""
            model_id = res.get("modelId")
            model_version_id = res.get("modelVersionId") or res.get("versionId")

            if type_lower == "lora":
                loras.append(
                    {
                        "name": name_res,
                        "weight": weight,
                        "model_id": model_id,
                        "model_version_id": model_version_id,
                        "version_name": version_name,
                    }
                )
            elif type_lower == "checkpoint":
                model_name = name_res
                model_version = version_name or ""
            elif type_lower == "model" and (not model_name or model_name == "Unknown"):
                model_name = name_res
                model_version = version_name or ""

        return model_name, model_version, loras

    def _merge_data(self, collection_item: Dict, generation_data: Dict) -> Dict:
        """Merges the lite collection item with the full generation data.

        Args:
            collection_item: Basic image data from collection
            generation_data: Full generation data from API

        Returns:
            Merged dictionary with all image information
        """
        # Extract Base Info
        image_id = collection_item.get("id")
        image_hash = collection_item.get("url")
        raw_name = collection_item.get("name") or "image"
        mime_type = collection_item.get("mimeType", "image/jpeg")

        # Use the helper to ensure we have exactly one correct extension
        safe_name = self._sanitize_filename_extension(raw_name, mime_type)

        # Construct Image URL
        image_url = (
            "https://image.civitai.com/xG1nkqKTMzGDvpLrqFT7WA/"
            f"{image_hash}/original=true/{safe_name}"
        )

        # Get author - try multiple fields
        author_name = (
            collection_item.get("username")
            or collection_item.get("user", {}).get("username")
            or collection_item.get("account", {}).get("username")
            or "Unknown"
        )

        # Extract Meta & Resources
        meta = generation_data.get("meta") or {}
        resources = generation_data.get("resources", [])

        # Inject resources for easier processing
        meta["resources"] = resources

        # Process Resources (Models/Loras)
        model_name, model_version, loras = self._process_resources(resources)

        return {
            "image_id": image_id,
            "image_url": image_url,
            "author": author_name,
            "tags": [],  # Will be populated by scrape() method
            "prompt": meta.get("prompt", ""),
            "negative_prompt": meta.get("negativePrompt", ""),
            "model": model_name,
            "model_version": model_version,
            "loras": loras,
            "sampler": meta.get("sampler", ""),
            "steps": meta.get("steps", ""),
            "cfg_scale": meta.get("cfgScale", ""),
            "seed": meta.get("seed", ""),
            "raw_meta_json": meta,
        }
