from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from local_worker.config import resolve_llm_settings
from local_worker.content.generator import ContentGenerator
from local_worker.content.text import (
    body_to_markdown,  # Retained for fallback & non-LLM pipelines
    clean_summary,  # Retained for fallback & non-LLM pipelines
    count_words,
    truncate,
)
from local_worker.errors import ContentError, LLMGenerationError
from local_worker.models import (
    SEO,
    ContentItem,
    RawItem,
    SourceRef,
    canonical_url,
    content_id,
    parse_datetime,
    slugify,
    utc_now,
)

logger = logging.getLogger(__name__)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def unique_slug(base: str, used: set[str]) -> str:
    candidate = base
    counter = 2
    while candidate in used:
        candidate = f"{base}-{counter}"
        counter += 1
    used.add(candidate)
    return candidate


def read_draft(drafts_dir: str | Path, item_id: str) -> dict[str, Any] | None:
    """Load an externally written draft (`<item_id>.json`) if one exists."""
    path = Path(drafts_dir) / f"{item_id}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[generator] cannot read draft %s: %s", path, exc)
        return None
    if not isinstance(payload, dict):
        logger.warning("[generator] draft %s must be a JSON object; ignoring it", path)
        return None
    return payload


def normalize_raw_items(
    items: Iterable[RawItem],
    settings: dict[str, Any],
    master_db_path: str | Path = "",
    *,
    reviews: dict[str, dict[str, Any]] | None = None,
    deferred_out: list[str] | None = None,
    drafts_dir: str | Path | None = None,
) -> list[ContentItem]:
    app = _mapping(settings.get("app"))
    pipeline = _mapping(settings.get("pipeline"))
    compliance = _mapping(settings.get("compliance"))
    llm_settings = resolve_llm_settings(settings)

    locale = str(app.get("default_locale") or "en")
    content_rating = str(compliance.get("default_content_rating") or "general")
    max_items = int(pipeline.get("max_items_per_run") or 20)
    auto_approve = bool(pipeline.get("auto_approve", False))

    # Initialize generator and check credentials/explicit activation flags
    generator = ContentGenerator(config=llm_settings).set_master_db_path(master_db_path)
    enable_llm = bool(llm_settings.get("enable", False)) and generator.has_llm_credentials

    now = utc_now()
    seen_urls: set[str] = set()
    used_slugs: set[str] = set()
    results: list[ContentItem] = []
    deferred_ids: list[str] = []

    for raw in items:
        errors = raw.validate()
        if errors:
            raise ContentError(f"{raw.source_id}: {'; '.join(errors)}")

        url = canonical_url(raw.source_url)
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        title = raw.title.strip()
        item_id = content_id(url, title)

        existing_review = reviews.get(item_id) if reviews else None

        llm_title = ""
        generated = False
        if not existing_review:
            # A draft written outside the pipeline (e.g. the Freebuff agent via the
            # `brief` stage) wins over the LLM; it goes through the same checks.
            draft_payload = read_draft(drafts_dir, item_id) if drafts_dir else None
            if draft_payload is not None:
                try:
                    llm_title, body, summary = generator.finalize_draft_payload(draft_payload)
                    generated = True
                    logger.info("[generator] using external draft for item_id: %s", item_id)
                except (TypeError, ValueError) as exc:
                    logger.warning(
                        "[generator] ignoring draft for %s, it failed validation: %s",
                        item_id,
                        exc,
                    )
            if not generated and enable_llm:
                logger.info("[generator] generating content via LLM for item_id: %s", item_id)
                is_health_category = raw.category.strip().lower() in {
                    "health",
                    "medical",
                    "wellness",
                }
                try:
                    llm_title, body, summary = generator.set_health_mode(
                        is_health_category
                    ).generate(raw)
                    generated = True
                except LLMGenerationError as exc:
                    # Leave the item out of content_items.json; the next run retries it.
                    logger.warning(
                        "[generator] skipping %s, will retry next run: %s", item_id, exc
                    )
                    deferred_ids.append(item_id)
                    if deferred_out is not None:
                        deferred_out.append(item_id)
                    continue
        if not generated:
            # Fallback path for reviewed items or when LLM is disabled: reuse raw body as-is.
            body = body_to_markdown(raw.body, raw.body_format)
            if not body:
                continue
            summary = clean_summary(raw.summary, body)

        # The model writes a real headline; the lead title is often just a site name.
        # The dedupe id stays derived from the original lead title.
        display_title = llm_title.strip() or title

        base_slug = slugify(display_title) or f"item-{item_id[:8]}"
        slug = unique_slug(base_slug, used_slugs)
        words = count_words(body)

        # Default draft state
        status = "draft"
        reviewed = False
        published_at = None
        noindex = True

        if existing_review:
            status = str(existing_review.get("status") or "draft")
            reviewed = bool(existing_review.get("reviewed", False))
            published_at = parse_datetime(existing_review.get("published_at"))
            noindex = status != "published"
        elif auto_approve and words >= 300:
            status = "published"
            reviewed = True
            published_at = now
            noindex = False

        logger.debug(
            "[generator] item_id=%s words=%d status=%s", item_id, words, status
        )

        item = ContentItem(
            id=item_id,
            slug=slug,
            title=display_title,
            summary=summary,
            body_markdown=body,
            word_count=words,
            locale=locale,
            category=raw.category.strip() or "general",
            tags=raw.tags,
            keywords=raw.keywords,
            content_rating=content_rating,
            affiliate_slug=raw.affiliate_slug,
            sources=(
                SourceRef(
                    url=url,
                    title=title,
                    publisher=raw.publisher,
                    license=raw.license,
                    retrieved_at=raw.retrieved_at,
                ),
            ),
            status=status,
            reviewed=reviewed,
            published_at=published_at,
            updated_at=now,
            seo=SEO(
                title=display_title,
                description=truncate(summary, 160),
                canonical=None,
                noindex=noindex,
            ),
        )
        item.ensure_valid()
        results.append(item)

        if len(results) >= max_items:
            break

    if deferred_ids:
        logger.warning(
            "[generator] %d item(s) could not be generated and were not written "
            "(retried on next run): %s",
            len(deferred_ids),
            ", ".join(deferred_ids),
        )

    return results
