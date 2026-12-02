from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from local_worker.config import MODE_ENV_VAR, load_settings, resolve_llm_settings
from local_worker.content.export_hugo import export_to_hugo
from local_worker.content.generator import ContentGenerator
from local_worker.content.normalize import normalize_raw_items, read_draft, unique_slug
from local_worker.content.review import ReviewService, ReviewStore
from local_worker.content.validate import validate_content_items
from local_worker.errors import ConfigError, ContentError, LocalWorkerError, ScrapeError
from local_worker.models import (
    SCHEMA_VERSION,
    ContentItem,
    RawItem,
    canonical_url,
    content_id,
    isoformat,
    string_list,
    utc_now,
)
from local_worker.pipeline.affiliate_sync import sync_from_master_db
from local_worker.pipeline.kv_sync import resolve_namespace_id, sync_affiliate_offers
from local_worker.scraper import build_sources
from local_worker.scraper.base import SourceContext
from local_worker.scraper.http import HttpClient

load_dotenv()

logger = logging.getLogger("local_worker.pipeline")

# `LOCAL_WORKER_ROOT` lets the local console (or tests) point every stage at
# another checkout while keeping the same installed package.
PROJECT_ROOT = Path(os.environ.get("LOCAL_WORKER_ROOT") or Path(__file__).resolve().parents[4])
DEFAULT_SETTINGS = PROJECT_ROOT / "config/settings.yaml"


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        force=True,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="local-worker")
    parser.add_argument(
        "stage",
        choices=[
            "sync-affiliate",
            "scrape",
            "content",
            "brief",
            "export",
            "build",
            "deploy-pages",
            "deploy-worker",
            "validate",
            "sync-kv",
            "review",
            "serve",
            "all",
        ],
    )
    parser.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS)
    parser.add_argument(
        "--mode",
        help="Settings profile from the `modes:` block (test / production); "
        f"overrides app.mode and {MODE_ENV_VAR}",
    )
    parser.add_argument("--auto-approve", action="store_true", help="Auto-approve eligible drafts")
    parser.add_argument("--dry-run", action="store_true", help="Dry run for sync actions")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable verbose logging")

    # Arguments for the local control panel (serve)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address for the serve stage")
    parser.add_argument("--port", type=int, default=8787, help="Port for the serve stage")

    # Arguments for review action
    parser.add_argument("--action", choices=["list", "approve", "reject"], default="list")
    parser.add_argument("--target", type=str, default="", help="Slug or ID of item to review")
    parser.add_argument("--reviewer", type=str, default="editorial", help="Reviewer identifier")
    parser.add_argument("--notes", type=str, default="", help="Review notes or rejection reason")

    return parser


def _section(settings: dict[str, Any], name: str) -> dict[str, Any]:
    value = settings.get(name)
    return value if isinstance(value, dict) else {}


def _resolve(root: Path, value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def _data_dir(root: Path, settings: dict[str, Any]) -> Path:
    pipeline = _section(settings, "pipeline")
    value = str(pipeline.get("data_dir") or "01-local-worker/build/data")
    return _resolve(root, value)


def _drafts_dir(root: Path, settings: dict[str, Any]) -> Path:
    pipeline = _section(settings, "pipeline")
    value = str(pipeline.get("drafts_dir") or "01-local-worker/drafts")
    return _resolve(root, value)


def _output_dir(root: Path, settings: dict[str, Any]) -> Path:
    pipeline = _section(settings, "pipeline")
    value = str(pipeline.get("output_dir") or "01-local-worker/build/public")
    return _resolve(root, value)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ContentError(f"file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContentError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ContentError(f"expected a JSON object in {path}")
    return data


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _existing_content_state(
    data_dir: Path,
) -> tuple[frozenset[str], frozenset[str], tuple[str, ...]]:
    """URLs, topic queries and titles already covered by generated content."""
    path = data_dir / "content_items.json"
    if not path.exists():
        return frozenset(), frozenset(), ()

    payload = _read_json(path)
    urls: set[str] = set()
    queries: set[str] = set()
    titles: list[str] = []
    for entry in payload.get("items") or []:
        if not isinstance(entry, dict):
            continue
        item = ContentItem.from_dict(entry)
        urls.update(
            canonical_url(source.url)
            for source in item.sources
            if source.url.strip()
        )
        titles.append(item.title)
        titles.extend(source.title for source in item.sources if source.title)
        if "topic" in item.tags:
            queries.update(item.keywords)
    return frozenset(urls), frozenset(queries), tuple(dict.fromkeys(titles))


def _lead_history_path(data_dir: Path) -> Path:
    return data_dir / "lead_history.json"


def _read_lead_history(data_dir: Path) -> tuple[set[str], set[str], set[str]]:
    """Leads seen by earlier scrape runs, even before content is generated."""
    path = _lead_history_path(data_dir)
    if not path.exists():
        return set(), set(), set()
    payload = _read_json(path)
    return (
        set(string_list(payload.get("urls"))),
        set(string_list(payload.get("queries"))),
        set(string_list(payload.get("titles"))),
    )


def _write_lead_history(
    data_dir: Path,
    *,
    urls: set[str],
    queries: set[str],
    titles: set[str],
) -> None:
    _write_json(
        _lead_history_path(data_dir),
        {
            "schema_version": SCHEMA_VERSION,
            "updated_at": isoformat(utc_now()),
            "urls": sorted(urls),
            "queries": sorted(queries),
            "titles": sorted(titles),
        },
    )


def _release_failed_leads(
    data_dir: Path,
    raw_items: list[RawItem],
    failed_ids: set[str],
) -> None:
    """Make leads whose generation failed eligible for a later scrape retry."""
    if not failed_ids:
        return
    failed = [
        raw
        for raw in raw_items
        if content_id(canonical_url(raw.source_url), raw.title.strip()) in failed_ids
    ]
    if not failed:
        return

    urls, queries, titles = _read_lead_history(data_dir)
    for raw in failed:
        urls.discard(canonical_url(raw.source_url))
        if "topic" in raw.tags:
            queries.difference_update(raw.keywords)
            titles.discard(raw.title)
    _write_lead_history(data_dir, urls=urls, queries=queries, titles=titles)
    logger.info(
        "[content] released %d failed lead(s) for retry on the next scrape",
        len(failed),
    )


def run_map_affiliate(
    root: Path,
    settings: dict[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Generate Hugo public map + KV offers from master-affiliate-db."""
    result = sync_from_master_db(root, settings, dry_run=dry_run)
    logger.info(
        "[sync-affiliate] master=%s offers=%d hugo=%d written=%s",
        result["master_db"],
        result["offer_count"],
        result["hugo_entry_count"],
        result["written"],
    )
    return result


def run_scrape(root: Path, settings: dict[str, Any]) -> Path:
    scraper = _section(settings, "scraper")
    pipeline = _section(settings, "pipeline")
    data_dir = _data_dir(root, settings)

    max_items = int(
        scraper.get("max_items_per_run")
        or pipeline.get("max_items_per_run")
        or 200
    )
    existing_urls, used_queries, content_titles = _existing_content_state(data_dir)
    history_urls, history_queries, history_titles = _read_lead_history(data_dir)
    exclude_urls = existing_urls | frozenset(history_urls)
    exclude_queries = used_queries | frozenset(history_queries)
    exclude_titles = tuple(dict.fromkeys([*content_titles, *sorted(history_titles)]))

    http = HttpClient(
        user_agent=str(scraper.get("user_agent") or "LocalWorker/0.1"),
        timeout_seconds=float(scraper.get("request_timeout_seconds") or 20),
        delay_ms=int(scraper.get("request_delay_ms") or 0),
        respect_robots=bool(scraper.get("respect_robots_txt", True)),
    )
    context = SourceContext(
        client=http,
        retrieved_at=utc_now(),
        exclude_urls=exclude_urls,
        exclude_queries=exclude_queries,
        exclude_titles=exclude_titles,
        max_new_items=max_items,
    )
    sources = build_sources(settings, context)

    raw_items: list[RawItem] = []
    fetched_sources: list[str] = []
    with http:
        for source in sources:
            try:
                items = source.fetch()
            except ScrapeError as exc:
                if bool(scraper.get("continue_on_error", False)):
                    logger.warning("[scrape] skip %s: %s", source.source_id, exc)
                    continue
                raise
            fetched_sources.append(source.source_id)
            logger.info("[scrape] %s: %d item(s)", source.source_id, len(items))
            raw_items.extend(items)

    seen_urls: set[str] = set()
    items: list[RawItem] = []
    repeated_count = 0
    for item in raw_items:
        key = canonical_url(item.source_url)
        if key in seen_urls:
            continue
        if key in exclude_urls:
            repeated_count += 1
            continue
        seen_urls.add(key)
        items.append(item)
        if len(items) >= max_items:
            break

    if exclude_urls or exclude_queries:
        logger.info(
            "[scrape] %d known URL(s) and %d used query/queries deprioritised, "
            "%d repeated result(s) dropped, %d new item(s) kept",
            len(exclude_urls),
            len(exclude_queries),
            repeated_count,
            len(items),
        )

    if not items and sources:
        logger.warning(
            "[scrape] 0 new item(s) from %d enabled source(s): every lead was already "
            "known or the source returned no results. Widen scraper.sources queries "
            "before the next run.",
            len(sources),
        )

    if items:
        history_urls.update(canonical_url(item.source_url) for item in items)
        for item in items:
            if "topic" in item.tags:
                history_queries.update(item.keywords)
                history_titles.add(item.title)
        _write_lead_history(
            data_dir,
            urls=history_urls,
            queries=history_queries,
            titles=history_titles,
        )

    path = data_dir / "raw_items.json"
    _write_json(
        path,
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at": isoformat(utc_now()),
            "source_ids": fetched_sources,
            "item_count": len(items),
            "items": [item.to_dict() for item in items],
        },
    )
    logger.info("[scrape] wrote %d raw item(s) to %s", len(items), path)
    return path


def run_content(root: Path, settings: dict[str, Any]) -> Path:
    data_dir = _data_dir(root, settings)
    raw_payload = _read_json(data_dir / "raw_items.json")
    entries = raw_payload.get("items")
    if not isinstance(entries, list):
        raise ContentError("raw_items.json requires an items array")

    raw_items = [
        RawItem.from_dict(entry)
        for entry in entries
        if isinstance(entry, dict)
    ]

    # Incremental generation: items that already exist are kept as-is, so the
    # command is safe to re-run. Deleting a generated item makes the next run
    # produce it again (the id is derived from source URL + title).
    content_path = data_dir / "content_items.json"
    existing_items: list[ContentItem] = []
    existing_ids: set[str] = set()
    if content_path.exists():
        existing_payload = _read_json(content_path)
        for entry in existing_payload.get("items") or []:
            if not isinstance(entry, dict):
                continue
            existing_item = ContentItem.from_dict(entry)
            existing_items.append(existing_item)
            existing_ids.add(existing_item.id)

    pending_raw_items = [
        raw
        for raw in raw_items
        if content_id(canonical_url(raw.source_url), raw.title.strip()) not in existing_ids
    ]
    skipped_count = len(raw_items) - len(pending_raw_items)
    if skipped_count:
        logger.info(
            "[content] skipping %d item(s) already generated (delete an entry to regenerate it)",
            skipped_count,
        )
    if not pending_raw_items:
        logger.info("[content] nothing to generate: %d item(s) up to date", len(existing_items))
        return content_path

    # Load persistent review state if present
    review_store = ReviewStore(data_dir / "review_state.json")
    saved_reviews = review_store.load()

    master_db_path = root / "config/master-affiliate-db.json"
    deferred_ids: list[str] = []
    new_items = normalize_raw_items(
        pending_raw_items,
        settings,
        master_db_path,
        reviews=saved_reviews,
        deferred_out=deferred_ids,
        drafts_dir=_drafts_dir(root, settings),
    )

    if not new_items:
        _release_failed_leads(data_dir, pending_raw_items, set(deferred_ids))
        logger.warning(
            "[content] no item(s) generated this run (see warnings above); %d item(s) left unchanged",
            len(existing_items),
        )
        return content_path

    _release_failed_leads(data_dir, pending_raw_items, set(deferred_ids))

    used_slugs = {item.slug for item in existing_items}
    for index, item in enumerate(new_items):
        if item.slug in used_slugs:
            # unique_slug registers the new slug itself.
            new_items[index] = replace(item, slug=unique_slug(item.slug, used_slugs))
        else:
            used_slugs.add(item.slug)
    items = [*existing_items, *new_items]

    errors = validate_content_items(items)
    if errors:
        message = "\n".join(f"- {error}" for error in errors)
        raise ContentError(f"content validation failed:\n{message}")

    generated_at = isoformat(utc_now())
    _write_json(
        content_path,
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at": generated_at,
            "item_count": len(items),
            "items": [item.to_dict() for item in items],
        },
    )

    status_counts = Counter(item.status for item in items)
    category_counts = Counter(item.category for item in items)
    _write_json(
        data_dir / "manifest.json",
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at": generated_at,
            "raw_item_count": len(raw_items),
            "skipped_existing_count": skipped_count,
            "content_item_count": len(items),
            "status_counts": dict(sorted(status_counts.items())),
            "category_counts": dict(sorted(category_counts.items())),
            "affiliate_linked_count": sum(1 for item in items if item.affiliate_slug),
            "outputs": {
                "raw_items": "raw_items.json",
                "content_items": "content_items.json",
            },
        },
    )

    logger.info(
        "[content] wrote %d content item(s) to %s (%d new)",
        len(items),
        content_path,
        len(new_items),
    )

    # Automatically export to Hugo site
    build_conf = _section(settings, "build")
    site_dir = _resolve(root, str(build_conf.get("site_dir") or "03-distribution/site"))
    if site_dir.exists():
        export_to_hugo(items, site_dir)
        logger.info("[content] synchronized content to Hugo site at %s", site_dir)

    return content_path


def run_brief(root: Path, settings: dict[str, Any]) -> list[Path]:
    """Write a writing brief per pending lead so an agent can draft it by hand.

    The resulting `01-local-worker/drafts/<item_id>.json` files are picked up by
    `content` instead of calling an LLM (and are validated the same way). Drafts
    are tracked in git so the workflow survives a machine change.
    """
    data_dir = _data_dir(root, settings)
    raw_payload = _read_json(data_dir / "raw_items.json")
    entries = raw_payload.get("items")
    if not isinstance(entries, list):
        raise ContentError("raw_items.json requires an items array")
    raw_items = [RawItem.from_dict(entry) for entry in entries if isinstance(entry, dict)]

    existing_ids: set[str] = set()
    content_path = data_dir / "content_items.json"
    if content_path.exists():
        for entry in _read_json(content_path).get("items") or []:
            if isinstance(entry, dict):
                existing_ids.add(str(entry.get("id") or ""))

    drafts_dir = _drafts_dir(root, settings)
    briefs_dir = data_dir / "briefs"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    briefs_dir.mkdir(parents=True, exist_ok=True)

    generator = ContentGenerator(config=resolve_llm_settings(settings)).set_master_db_path(
        root / "config/master-affiliate-db.json"
    )

    written: list[Path] = []
    pending = 0
    for raw in raw_items:
        url = canonical_url(raw.source_url)
        if not url:
            continue
        item_id = content_id(url, raw.title.strip())
        if item_id in existing_ids:
            continue
        pending += 1
        if read_draft(drafts_dir, item_id) is not None:
            logger.info("[brief] draft already exists for %s; skipping", item_id)
            continue

        is_health = raw.category.strip().lower() in {"health", "medical", "wellness"}
        generator.set_health_mode(is_health)
        tokens = sorted(generator.ensure_tokens_loaded())
        system_prompt, user_prompt = generator.build_prompts(raw)
        draft_path = drafts_dir / f"{item_id}.json"

        lines = [
            f"# Content brief: {raw.title.strip()}",
            "",
            f"- item_id: `{item_id}`",
            f"- source_url: {url}",
            f"- category: {raw.category}",
            f"- tags: {', '.join(raw.tags) or '-'}",
            f"- affiliate_slug: {raw.affiliate_slug or '-'}",
            "",
            "Write the article yourself (e.g. with the Freebuff agent), then save it as",
            f"`{draft_path.relative_to(root)}`: `content` reuses that draft instead of",
            "calling the configured LLM model, and validates it with the same gates",
            "(English only, 200+ words, allowlisted affiliate tokens, closed shortcodes).",
            "",
            "Required JSON shape:",
            "",
            "```json",
            '{"title": "...", "summary": "...", "body_markdown": "..."}',
            "```",
            "",
            'Use Hugo shortcodes exactly as `{{< affiliate name="TOKEN" >}}`; never',
            "truncate one, and only use tokens from the allowlist below.",
            "",
            f"Allowlisted tokens: {', '.join(f'`{t}`' for t in tokens) or '(none)'}",
            "",
            "## System prompt",
            "",
            system_prompt,
            "",
            "## User prompt",
            "",
            user_prompt,
            "",
        ]
        brief_path = briefs_dir / f"{item_id}.md"
        brief_path.write_text("\n".join(lines), encoding="utf-8")
        written.append(brief_path)
        logger.info("[brief] wrote %s", brief_path)

    if not pending:
        logger.info("[brief] nothing to do: %d lead(s) already have content", len(raw_items))
    else:
        logger.info(
            "[brief] %d pending lead(s), %d new brief(s) in %s",
            pending,
            len(written),
            briefs_dir,
        )
    return written


def run_export(root: Path, settings: dict[str, Any]) -> list[Path]:
    data_dir = _data_dir(root, settings)
    content_path = data_dir / "content_items.json"
    payload = _read_json(content_path)
    entries = payload.get("items") or []

    items = [
        ContentItem.from_dict(entry)
        for entry in entries
        if isinstance(entry, dict)
    ]

    build_conf = _section(settings, "build")
    site_dir = _resolve(root, str(build_conf.get("site_dir") or "03-distribution/site"))
    written = export_to_hugo(items, site_dir)
    logger.info("[export] exported %d post(s) to %s/content/posts/", len(written), site_dir)
    return written


def run_validate(root: Path, settings: dict[str, Any]) -> None:
    data_dir = _data_dir(root, settings)
    content_path = data_dir / "content_items.json"
    payload = _read_json(content_path)

    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ContentError(
            f"unsupported content schema_version: {payload.get('schema_version')}"
        )

    entries = payload.get("items")
    if not isinstance(entries, list):
        raise ContentError("content_items.json requires an items array")

    items = [
        ContentItem.from_dict(entry)
        for entry in entries
        if isinstance(entry, dict)
    ]
    errors = validate_content_items(items)
    if int(payload.get("item_count", len(items))) != len(items):
        errors.append("item_count does not match the items array length")
    if errors:
        message = "\n".join(f"- {error}" for error in errors)
        raise ContentError(f"content validation failed:\n{message}")

    logger.info("[validate] %d content item(s) passed", len(items))


def run_build(root: Path, settings: dict[str, Any]) -> None:
    build = _section(settings, "build")
    site_dir = _resolve(root, str(build.get("site_dir") or "03-distribution/site"))
    output_dir = _output_dir(root, settings)
    hugo = str(build.get("hugo_binary") or "hugo")

    # Ensure export to Hugo is fresh
    data_dir = _data_dir(root, settings)
    content_path = data_dir / "content_items.json"
    if content_path.exists():
        run_export(root, settings)

    app = _section(settings, "app")
    base_url = str(app.get("base_url") or "").strip()
    hugo_args = [
        hugo,
        "--source",
        str(site_dir),
        "--minify",
        "--destination",
        str(output_dir),
    ]
    # Absolute URLs (canonical, sitemap, og:url) must come from the deploy config.
    if base_url:
        hugo_args.extend(["--baseURL", base_url if base_url.endswith("/") else f"{base_url}/"])

    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            hugo_args,
            check=True,
            cwd=root,
        )
    except FileNotFoundError as exc:
        raise ContentError(
            "hugo binary not found; install Hugo Extended or set build.hugo_binary"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise ContentError(f"hugo build failed with exit code {exc.returncode}") from exc

    logger.info("[build] wrote static site to %s", output_dir)


def worker_name(settings: dict[str, Any]) -> str:
    """Worker name from settings; mode overlays can point modes at different Workers."""
    return str(_section(settings, "cloudflare").get("worker_name") or "").strip()


def _render_worker_config(
    base: str,
    *,
    name: str,
    namespace_id: str | None,
    binding: str,
) -> str:
    """Copy wrangler.toml, swapping the Worker name and mode-specific KV id.

    Wrangler has no CLI flag for a KV namespace id, so each deploy writes a
    sibling config (same directory, so `main` stays relative) and passes
    `--config`. Routes and other settings are preserved.
    """
    text = re.sub(r'(?m)^name\s*=\s*"[^"]*"', f'name = "{name}"', base, count=1)
    if not namespace_id:
        return "# Generated by deploy-worker; do not edit.\n" + text

    lines = text.splitlines()
    in_kv_block = False
    block_binding: str | None = None
    replaced = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            in_kv_block = stripped == "[[kv_namespaces]]"
            block_binding = None
            continue
        if not in_kv_block:
            continue
        binding_match = re.match(r'binding\s*=\s*"([^"]*)"', stripped)
        if binding_match:
            block_binding = binding_match.group(1)
        elif re.match(r"id\s*=", stripped) and block_binding in (None, binding):
            lines[index] = re.sub(r'id\s*=\s*"[^"]*"', f'id = "{namespace_id}"', line)
            replaced = True
            break

    if not replaced:
        raise ConfigError(
            f"wrangler.toml has no [[kv_namespaces]] block bound to {binding}; "
            "copy wrangler.example.toml and fill in the binding"
        )
    generated = "\n".join(lines) + "\n"
    return "# Generated by deploy-worker; do not edit.\n" + generated


def pages_project(settings: dict[str, Any]) -> str:
    """Pages project name: env var (same as deploy-pages.sh) wins over settings."""
    cloudflare = _section(settings, "cloudflare")
    return (
        os.environ.get("CLOUDFLARE_PAGES_PROJECT")
        or str(cloudflare.get("pages_project") or "").strip()
    )


def run_pages_deploy(root: Path, settings: dict[str, Any]) -> None:
    """Build the Hugo site and publish it to Cloudflare Pages."""
    project = pages_project(settings)
    if not project:
        raise ConfigError(
            "set cloudflare.pages_project in settings or CLOUDFLARE_PAGES_PROJECT"
        )

    # Rebuild first so a stale build/public is never published.
    run_build(root, settings)
    output_dir = _output_dir(root, settings)
    command = [
        "npx",
        "wrangler",
        "pages",
        "deploy",
        str(output_dir),
        "--project-name",
        project,
    ]
    # Run from the worker package so `npx` resolves its locally installed
    # wrangler instead of downloading one on every deploy.
    worker_dir = root / "02-cloudflare/worker"
    if not worker_dir.exists():
        raise ConfigError(f"worker directory not found: {worker_dir}")

    logger.info("[deploy-pages] %s", " ".join(command))
    try:
        subprocess.run(command, check=True, cwd=worker_dir)
    except FileNotFoundError as exc:
        raise ContentError(
            "npx not found; install Node.js to deploy to Cloudflare Pages"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise ContentError(
            f"wrangler pages deploy failed with exit code {exc.returncode}"
        ) from exc

    logger.info("[deploy-pages] published %s to Pages project %s", output_dir, project)


def run_worker_deploy(root: Path, settings: dict[str, Any]) -> None:
    """Publish the Cloudflare Worker that serves /healthz and /out/:slug."""
    worker_dir = root / "02-cloudflare/worker"
    if not worker_dir.exists():
        raise ConfigError(f"worker directory not found: {worker_dir}")
    # wrangler.toml is gitignored and holds the KV namespace id; deploy without
    # it would fail with a less helpful wrangler error.
    if not (worker_dir / "wrangler.toml").exists():
        raise ConfigError(
            "wrangler.toml is missing; copy wrangler.example.toml to wrangler.toml "
            "and fill in the KV namespace id"
        )

    name = worker_name(settings)
    if not name:
        raise ConfigError("set cloudflare.worker_name in settings")

    cloudflare = _section(settings, "cloudflare")
    binding = str(cloudflare.get("kv_namespace_binding") or "APP_KV")
    mode = str(_section(settings, "app").get("mode") or "production")
    namespace_id, namespace_env = resolve_namespace_id(settings)
    if namespace_id:
        logger.info(
            "[deploy-worker] mode=%s | worker=%s | kv=%s (%s)",
            mode,
            name,
            namespace_id,
            namespace_env,
        )
    else:
        logger.warning(
            "[deploy-worker] mode=%s has no KV namespace id configured; "
            "keeping the id from wrangler.toml for binding %s",
            mode,
            binding,
        )

    config_path = worker_dir / "wrangler.toml"
    deploy_config = worker_dir / "wrangler.deploy.toml"
    deploy_config.write_text(
        _render_worker_config(
            config_path.read_text(encoding="utf-8"),
            name=name,
            namespace_id=namespace_id,
            binding=binding,
        ),
        encoding="utf-8",
    )

    # `--var` makes the Worker itself aware of the active mode.
    command = [
        "npx",
        "wrangler",
        "deploy",
        "--config",
        deploy_config.name,
        "--var",
        f"ENVIRONMENT:{mode}",
    ]
    logger.info("[deploy-worker] %s", " ".join(command))
    try:
        subprocess.run(command, check=True, cwd=worker_dir)
    except FileNotFoundError as exc:
        raise ContentError(
            "npx not found; install Node.js to deploy the Cloudflare Worker"
        ) from exc
    except subprocess.CalledProcessError as exc:
        raise ContentError(f"wrangler deploy failed with exit code {exc.returncode}") from exc

    logger.info("[deploy-worker] published %s from %s", name, worker_dir)


def run_kv_sync(root: Path, settings: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    result = sync_affiliate_offers(root, settings, dry_run=dry_run)
    logger.info(
        "[sync-kv] processed %d offer(s), bulk file: %s, namespace: %s, synced: %s (method: %s)",
        result["total_offers"],
        result["bulk_file"],
        result["namespace_id"] or "(from wrangler.toml binding)",
        result["synced"],
        result["method"],
    )
    return result


def run_review(
    root: Path,
    settings: dict[str, Any],
    action: str,
    target: str = "",
    reviewer: str = "editorial",
    notes: str = "",
) -> None:
    data_dir = _data_dir(root, settings)
    service = ReviewService(data_dir)

    if action == "list":
        summary = service.list_summary()
        print("\n=== Review Queue ===")
        print(f"Pending ({len(summary['pending'])}):")
        for item in summary["pending"]:
            print(f"  - [{item['slug']}] {item['title']} ({item['words']} words)")
        print(f"\nPublished ({len(summary['published'])}):")
        for item in summary["published"]:
            print(f"  - [{item['slug']}] {item['title']} (published at {item['published_at']})")
        print()
    elif action == "approve":
        if not target:
            raise ContentError("approve action requires --target <slug_or_id>")
        approved = service.approve(target, reviewer=reviewer, notes=notes)
        logger.info("[review] approved %s (status=%s, reviewed=%s)", approved.slug, approved.status, approved.reviewed)
        # Re-export to update Hugo content
        build_conf = _section(settings, "build")
        site_dir = _resolve(root, str(build_conf.get("site_dir") or "03-distribution/site"))
        if site_dir.exists():
            run_export(root, settings)
    elif action == "reject":
        if not target:
            raise ContentError("reject action requires --target <slug_or_id>")
        rejected = service.reject(target, reviewer=reviewer, reason=notes)
        logger.info("[review] rejected %s (status=%s)", rejected.slug, rejected.status)
        build_conf = _section(settings, "build")
        site_dir = _resolve(root, str(build_conf.get("site_dir") or "03-distribution/site"))
        if site_dir.exists():
            run_export(root, settings)


def run_all(root: Path, settings: dict[str, Any], dry_run: bool = False) -> None:
    # Refresh derived affiliate artifacts first. Content reads the master DB
    # directly, but Hugo's affiliate shortcode builds against site/data/affiliate-map.json,
    # and sync-kv consumes config/affiliate-offers.json.
    try:
        run_map_affiliate(root, settings, dry_run=dry_run)
    except LocalWorkerError as exc:
        logger.warning("[sync-affiliate] skipped: %s", exc)
    run_scrape(root, settings)
    run_content(root, settings)
    run_validate(root, settings)
    run_export(root, settings)
    try:
        run_build(root, settings)
    except ContentError as exc:
        if "hugo binary not found" in str(exc):
            logger.warning("[build] skipped: %s", exc)
        else:
            raise
    run_kv_sync(root, settings, dry_run=dry_run)


def main() -> None:
    args = build_parser().parse_args()
    setup_logging(args.verbose)

    # Resolve settings path
    settings_path = args.settings
    if not settings_path.exists():
        example_settings = PROJECT_ROOT / "config/settings.example.yaml"
        if example_settings.exists():
            settings_path = example_settings

    try:
        settings = load_settings(settings_path, mode=args.mode)
        logger.info(
            "[config] mode=%s | scrape cap=%s | content cap=%s | model=%s",
            _section(settings, "app").get("mode"),
            _section(settings, "scraper").get("max_items_per_run", "-"),
            _section(settings, "pipeline").get("max_items_per_run", "-"),
            resolve_llm_settings(settings).get("model", "-"),
        )
        if args.auto_approve:
            if "pipeline" not in settings or not isinstance(settings["pipeline"], dict):
                settings["pipeline"] = {}
            settings["pipeline"]["auto_approve"] = True

        if args.stage == "sync-affiliate":
            run_map_affiliate(PROJECT_ROOT, settings, dry_run=args.dry_run)
        elif args.stage == "scrape":
            run_scrape(PROJECT_ROOT, settings)
        elif args.stage == "content":
            run_content(PROJECT_ROOT, settings)
        elif args.stage == "brief":
            run_brief(PROJECT_ROOT, settings)
        elif args.stage == "export":
            run_export(PROJECT_ROOT, settings)
        elif args.stage == "validate":
            run_validate(PROJECT_ROOT, settings)
        elif args.stage == "build":
            run_build(PROJECT_ROOT, settings)
        elif args.stage == "deploy-pages":
            run_pages_deploy(PROJECT_ROOT, settings)
        elif args.stage == "deploy-worker":
            run_worker_deploy(PROJECT_ROOT, settings)
        elif args.stage == "sync-kv":
            run_kv_sync(PROJECT_ROOT, settings, dry_run=args.dry_run)
        elif args.stage == "serve":
            from local_worker.server import run_server

            run_server(
                args.host,
                args.port,
                project_root=PROJECT_ROOT,
                settings_path=settings_path,
                mode=args.mode,
            )
        elif args.stage == "review":
            run_review(
                PROJECT_ROOT,
                settings,
                action=args.action,
                target=args.target,
                reviewer=args.reviewer,
                notes=args.notes,
            )
        else:
            run_all(PROJECT_ROOT, settings, dry_run=args.dry_run)
    except LocalWorkerError as exc:
        logger.error("%s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
