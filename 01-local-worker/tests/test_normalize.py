import json
from unittest.mock import MagicMock, patch

from local_worker.content.normalize import normalize_raw_items
from local_worker.errors import LLMGenerationError
from local_worker.models import RawItem, content_id, utc_now

SETTINGS = {
    "app": {"default_locale": "en"},
    "pipeline": {"max_items_per_run": 10},
    "compliance": {"default_content_rating": "general"},
}


def make_raw(**overrides: object) -> RawItem:
    values: dict[str, object] = {
        "source_id": "test",
        "source_url": "https://example.com/post",
        "title": "Example Post",
        "summary": "A short summary.",
        "body": "A body paragraph with enough words to be useful.",
        "body_format": "text",
        "retrieved_at": utc_now(),
        "category": "guides",
        "tags": ("guide",),
        "keywords": ("example",),
    }
    values.update(overrides)
    return RawItem(**values)  # type: ignore[arg-type]


def test_normalize_creates_draft_content_item() -> None:
    items = normalize_raw_items([make_raw()], SETTINGS)

    assert len(items) == 1
    item = items[0]
    assert item.slug == "example-post"
    assert item.status == "draft"
    assert item.reviewed is False
    assert item.seo.noindex is True
    assert item.sources[0].url == "https://example.com/post"
    assert item.word_count > 0


def test_normalize_deduplicates_urls() -> None:
    items = normalize_raw_items(
        [
            make_raw(),
            make_raw(title="Duplicate Post"),
        ],
        SETTINGS,
    )

    assert len(items) == 1


def test_normalize_adds_suffix_for_duplicate_slugs() -> None:
    items = normalize_raw_items(
        [
            make_raw(source_url="https://example.com/one"),
            make_raw(source_url="https://example.com/two"),
        ],
        SETTINGS,
    )

    assert [item.slug for item in items] == ["example-post", "example-post-2"]


def test_normalize_passes_merged_llm_settings_to_generator() -> None:
    settings = {
        "content": {"model": "custom-model", "temperature": 0.5, "max_words": 900},
        "llm": {"enable": True},
    }
    fake_generator = MagicMock()
    fake_generator.has_llm_credentials = True
    fake_generator.set_master_db_path.return_value = fake_generator
    fake_generator.set_health_mode.return_value = fake_generator
    fake_generator.generate.return_value = ("Generated Title", "word " * 320, "Generated summary.")

    with patch(
        "local_worker.content.normalize.ContentGenerator", return_value=fake_generator
    ) as ctor:
        items = normalize_raw_items([make_raw()], settings, "config/master-affiliate-db.json")

    llm_config = ctor.call_args.kwargs["config"]
    assert llm_config["model"] == "custom-model"
    assert llm_config["temperature"] == 0.5
    assert llm_config["max_words"] == 900
    assert llm_config["enable"] is True
    assert items[0].body_markdown == "word " * 320



def _generator_returning(result: object) -> MagicMock:
    fake_generator = MagicMock()
    fake_generator.has_llm_credentials = True
    fake_generator.set_master_db_path.return_value = fake_generator
    fake_generator.set_health_mode.return_value = fake_generator
    fake_generator.generate.return_value = result
    return fake_generator


def test_normalize_prefers_llm_title_over_lead_title() -> None:
    settings = {"pipeline": {"max_items_per_run": 10}, "llm": {"enable": True}}
    fake_generator = _generator_returning(
        ("避孕套选购指南：尺寸与材质", "word " * 320, "摘要")
    )

    with patch("local_worker.content.normalize.ContentGenerator", return_value=fake_generator):
        items = normalize_raw_items([make_raw(title="衛生福利部食品藥物管理署")], settings, "")

    assert items[0].title == "避孕套选购指南：尺寸与材质"
    # Dedupe id still derives from the source lead title.
    assert items[0].id == content_id("https://example.com/post", "衛生福利部食品藥物管理署")


def test_normalize_falls_back_to_lead_title_when_llm_title_missing() -> None:
    settings = {"pipeline": {"max_items_per_run": 10}, "llm": {"enable": True}}
    fake_generator = _generator_returning(("", "word " * 320, "摘要"))

    with patch("local_worker.content.normalize.ContentGenerator", return_value=fake_generator):
        items = normalize_raw_items([make_raw(title="Lead Title")], settings, "")

    assert items[0].title == "Lead Title"


def test_normalize_skips_item_when_llm_generation_fails() -> None:
    settings = {"pipeline": {"max_items_per_run": 10}, "llm": {"enable": True}}
    fake_generator = MagicMock()
    fake_generator.has_llm_credentials = True
    fake_generator.set_master_db_path.return_value = fake_generator
    fake_generator.set_health_mode.return_value = fake_generator
    fake_generator.generate.side_effect = LLMGenerationError("429 Too Many Requests")

    with patch("local_worker.content.normalize.ContentGenerator", return_value=fake_generator):
        items = normalize_raw_items(
            [make_raw(tags=("topic", "health"), category="health")], settings, ""
        )

    assert items == []


def test_normalize_reports_failed_lead_ids() -> None:
    settings = {"pipeline": {"max_items_per_run": 10}, "llm": {"enable": True}}
    fake_generator = MagicMock()
    fake_generator.has_llm_credentials = True
    fake_generator.set_master_db_path.return_value = fake_generator
    fake_generator.set_health_mode.return_value = fake_generator
    fake_generator.generate.side_effect = LLMGenerationError("429 Too Many Requests")
    deferred: list[str] = []
    raw = make_raw(tags=("topic", "health"), category="health")

    with patch("local_worker.content.normalize.ContentGenerator", return_value=fake_generator):
        items = normalize_raw_items([raw], settings, "", deferred_out=deferred)

    assert items == []
    assert deferred == [content_id(raw.source_url, raw.title)]


def test_normalize_converts_html_body_to_text() -> None:
    items = normalize_raw_items(
        [
            make_raw(
                body="<p>Hello</p><script>ignore me</script><p>World</p>",
                body_format="html",
            )
        ],
        SETTINGS,
    )

    assert items[0].body_markdown == "Hello\n\nWorld"


def test_normalize_uses_external_draft(tmp_path) -> None:
    drafts = tmp_path / "drafts"
    drafts.mkdir()
    item_id = content_id("https://example.com/post", "Example Post")
    (drafts / f"{item_id}.json").write_text(
        json.dumps(
            {
                "title": "Draft Written By Hand",
                "summary": "A hand-written summary.",
                "body_markdown": "word " * 220,
            }
        ),
        encoding="utf-8",
    )

    items = normalize_raw_items(
        [make_raw()], {"pipeline": {"max_items_per_run": 10}}, "", drafts_dir=drafts
    )

    assert items[0].title == "Draft Written By Hand"
    assert items[0].word_count == 220


def test_normalize_ignores_draft_that_fails_validation(tmp_path) -> None:
    drafts = tmp_path / "drafts"
    drafts.mkdir()
    item_id = content_id("https://example.com/post", "Example Post")
    (drafts / f"{item_id}.json").write_text(
        json.dumps(
            {
                "title": "Bad Draft",
                "summary": "Bad summary.",
                "body_markdown": "这是一段中文正文。" * 60,
            }
        ),
        encoding="utf-8",
    )

    items = normalize_raw_items(
        [make_raw()], {"pipeline": {"max_items_per_run": 10}}, "", drafts_dir=drafts
    )

    # The rejected draft is not used; the raw lead body is kept instead.
    assert items[0].title == "Example Post"
    assert "\u4e2d\u6587" not in items[0].body_markdown
