import json
from pathlib import Path
from typing import Self
from unittest.mock import patch

import httpx
import pytest

from local_worker.content.generator import ContentGenerator
from local_worker.content.text import count_words
from local_worker.errors import LLMGenerationError
from local_worker.models import RawItem, utc_now


def test_content_generator_template_fallback() -> None:
    raw = RawItem(
        source_id="test",
        source_url="https://example.com/guide",
        title="Best Ergonomic Chair 2026",
        summary="A guide on choosing ergonomic chairs.",
        body="Breathable mesh, lumbar support adjustment, and 5-year warranty.",
        body_format="markdown",
        retrieved_at=utc_now(),
        category="office",
    )

    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": ""}
    ):
        generator = ContentGenerator({"enabled": True, "model": "gpt-4o-mini"})
        title, body, summary = generator.generate(raw)

    assert title == "Best Ergonomic Chair 2026"
    assert "# Best Ergonomic Chair 2026" in body
    assert "## Overview: Office Buying Guide" in body
    assert "## Pros and Cons" in body
    assert "Compliance Note" in body
    assert count_words(body) >= 200
    assert len(summary) > 10


def test_topic_lead_brief_is_not_copied_into_template() -> None:
    raw = RawItem(
        source_id="topic_search",
        source_url="https://news.example.com/condom-sizing",
        title="How to choose the right condom size",
        summary="Search snippet about sizing.",
        body="Topic lead: How to choose the right condom size\nSeed query: condom sizing",
        body_format="text",
        retrieved_at=utc_now(),
        category="health",
        tags=("health", "topic"),
    )

    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": ""}
    ):
        _, body, _summary = ContentGenerator({}).generate(raw)

    assert "# How to choose the right condom size" in body
    assert "Topic lead:" not in body
    assert "Seed query:" not in body


def test_topic_lead_raises_instead_of_falling_back_when_llm_fails() -> None:
    raw = RawItem(
        source_id="topic_health_zh",
        source_url="https://www.fda.gov.tw/TC/siteListContent.aspx?id=50981",
        title="衛生福利部食品藥物管理署",
        summary="Search snippet.",
        body="Topic lead: 衛生福利部食品藥物管理署",
        body_format="text",
        retrieved_at=utc_now(),
        category="health",
        tags=("topic", "health"),
    )

    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": "sk-test"}
    ):
        generator = ContentGenerator({"enable": True, "model": "free-model"})
        with (
            patch.object(generator, "_chat_completion", side_effect=ValueError("empty")),
            pytest.raises(LLMGenerationError, match="topic lead"),
        ):
            generator.generate(raw)


def test_non_topic_item_still_falls_back_when_llm_fails() -> None:
    raw = RawItem(
        source_id="rss_feed",
        source_url="https://example.com/guide",
        title="Best Ergonomic Chair 2026",
        summary="A guide on choosing ergonomic chairs.",
        body="Breathable mesh, lumbar support adjustment, and 5-year warranty.",
        body_format="markdown",
        retrieved_at=utc_now(),
        category="office",
    )

    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": "sk-test"}
    ):
        generator = ContentGenerator({"enable": True, "model": "free-model"})
        with patch.object(generator, "_chat_completion", side_effect=ValueError("empty")):
            _, body, _summary = generator.generate(raw)

    assert "## Overview: Office Buying Guide" in body


def test_chat_completion_falls_back_to_groq(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("LLM_API_KEY", "primary-key")
    monkeypatch.setenv("GROQ_API_KEY", "groq-key")
    generator = ContentGenerator({"model": "bad-model:free"})
    calls: list[dict] = []

    def fake_post(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise httpx.HTTPError("400 Request path cannot be relayed")
        return '{"title": "T", "summary": "S", "body_markdown": "B"}'

    with patch.object(generator, "_post_completion", side_effect=fake_post):
        content = generator._chat_completion("system", "user")

    assert content.startswith("{")
    assert calls[0]["base_url"] == generator.base_url
    assert calls[1]["base_url"] == "https://api.groq.com/openai/v1"
    assert calls[1]["model"] == "openai/gpt-oss-120b"
    assert calls[1]["api_key"] == "groq-key"


def test_chat_completion_falls_back_to_keyless_local_model(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("LLM_API_KEY", "primary-key")
    generator = ContentGenerator(
        {
            "model": "bad-model:free",
            "fallback_base_url": "http://127.0.0.1:11434/v1",
            "fallback_model": "deepseek-r1:8b",
            "fallback_api_key_env": "",
        }
    )
    calls: list[dict] = []

    def fake_post(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise httpx.HTTPError("400 Request path cannot be relayed")
        return '{"title": "T", "summary": "S", "body_markdown": "B"}'

    with patch.object(generator, "_post_completion", side_effect=fake_post):
        generator._chat_completion("system", "user")

    assert calls[1]["base_url"] == "http://127.0.0.1:11434/v1"
    assert calls[1]["api_key"] == ""


def test_chat_completion_reraises_without_fallback_key(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("LLM_API_KEY", "primary-key")
    monkeypatch.setenv("GROQ_API_KEY", "")
    generator = ContentGenerator({"model": "bad-model:free"})

    with (
        patch.object(
            generator,
            "_post_completion",
            side_effect=httpx.HTTPError("400 Request path cannot be relayed"),
        ) as post,
        pytest.raises(httpx.HTTPError),
    ):
        generator._chat_completion("system", "user")

    assert post.call_count == 1


def test_parse_llm_json_strips_markdown_fence() -> None:
    generator = ContentGenerator({})
    title, body, summary = generator._parse_llm_json(
        '```json\n{"title": "T", "summary": "S", "body_markdown": "B"}\n```'
    )

    assert (title, body, summary) == ("T", "B", "S")


def test_affiliate_tokens_loaded_once_per_generator(tmp_path: Path) -> None:
    db_path = tmp_path / "master-affiliate-db.json"
    db_path.write_text(
        json.dumps(
            {"tok-a": {"product_name": "Product A", "masked_path": "/out/a"}}
        ),
        encoding="utf-8",
    )
    first = RawItem(
        source_id="test",
        source_url="https://example.com/first",
        title="First Guide",
        summary="First summary.",
        body="First body content.",
        body_format="text",
        retrieved_at=utc_now(),
        category="guides",
    )
    second = RawItem(
        source_id="test",
        source_url="https://example.com/second",
        title="Second Guide",
        summary="Second summary.",
        body="Second body content.",
        body_format="text",
        retrieved_at=utc_now(),
        category="guides",
    )

    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": ""}
    ):
        generator = ContentGenerator({}).set_master_db_path(db_path)
        with patch.object(
            generator,
            "load_active_affiliate_tokens",
            wraps=generator.load_active_affiliate_tokens,
        ) as loader:
            generator.generate(first)
            generator.generate(second)

    assert loader.call_count == 1
    assert set(generator.valid_tokens) == {"tok-a"}


def _llm_payload(words: int = 220) -> str:
    return json.dumps(
        {
            "title": "A concise title",
            "summary": "A short summary.",
            "body_markdown": " ".join(["word"] * words),
        }
    )


def test_invalid_json_is_retried_once() -> None:
    raw = RawItem(
        source_id="test",
        source_url="https://example.com/guide",
        title="Best Ergonomic Chair 2026",
        summary="A guide on choosing ergonomic chairs.",
        body="Breathable mesh, lumbar support adjustment, and 5-year warranty.",
        body_format="markdown",
        retrieved_at=utc_now(),
        category="office",
    )

    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": "sk-test"}
    ):
        generator = ContentGenerator({"enable": True, "model": "free-model"})
        replies = ['{"title": "T", "body_markdown": "she said "hi""}', _llm_payload()]
        with patch.object(
            generator, "_chat_completion", side_effect=replies
        ) as chat:
            title, body, _summary = generator.generate(raw)

    assert chat.call_count == 2
    assert title == "A concise title"
    assert count_words(body) >= 200


def test_invalid_json_twice_uses_fallback_provider() -> None:
    raw = RawItem(
        source_id="test",
        source_url="https://example.com/guide",
        title="Best Ergonomic Chair 2026",
        summary="A guide on choosing ergonomic chairs.",
        body="Breathable mesh, lumbar support adjustment, and 5-year warranty.",
        body_format="markdown",
        retrieved_at=utc_now(),
        category="office",
    )

    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": "sk-test"}
    ):
        generator = ContentGenerator(
            {
                "model": "free-model",
                "fallback_base_url": "https://fallback.example/v1",
                "fallback_model": "fb-model",
                "fallback_api_key_env": "",
            }
        )
        with (
            patch.object(generator, "_chat_completion", return_value="not json") as chat,
            patch.object(
                generator, "_post_completion", return_value=_llm_payload()
            ) as post,
        ):
            title, _body, _summary = generator.generate(raw)

    assert chat.call_count == 2
    assert post.call_args.kwargs["base_url"] == "https://fallback.example/v1"
    assert post.call_args.kwargs["model"] == "fb-model"
    assert title == "A concise title"


def _raw_item() -> RawItem:
    return RawItem(
        source_id="test",
        source_url="https://example.com/guide",
        title="Best Ergonomic Chair 2026",
        summary="A guide on choosing ergonomic chairs.",
        body="Breathable mesh, lumbar support adjustment, and 5-year warranty.",
        body_format="markdown",
        retrieved_at=utc_now(),
        category="office",
    )


def _payload(body: str) -> str:
    return json.dumps({"title": "A concise title", "summary": "S", "body_markdown": body})


def test_chinese_body_is_regenerated() -> None:
    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": "sk-test"}
    ):
        generator = ContentGenerator({"model": "free-model"})
        replies = [
            _payload(" ".join(["word"] * 220) + " 这是一个中文句子。"),
            _payload(" ".join(["word"] * 220)),
        ]
        with patch.object(generator, "_chat_completion", side_effect=replies) as chat:
            title, body, _summary = generator.generate(_raw_item())

    assert chat.call_count == 2
    assert title == "A concise title"
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in body)


def test_truncated_shortcode_is_regenerated() -> None:
    with patch.dict(
        "os.environ", {"OPENAI_API_KEY": "", "GEMINI_API_KEY": "", "LLM_API_KEY": "sk-test"}
    ):
        generator = ContentGenerator({"model": "free-model"})
        replies = [
            _payload(" ".join(["word"] * 220) + " {{< affiliate name="),
            _payload(" ".join(["word"] * 220)),
        ]
        with patch.object(generator, "_chat_completion", side_effect=replies) as chat:
            _title, body, _summary = generator.generate(_raw_item())

    assert chat.call_count == 2
    assert "{{<" not in body


def test_truncated_finish_reason_raises() -> None:
    class _Resp:
        is_error = False

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "choices": [
                    {"message": {"content": "{}"}, "finish_reason": "length"}
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args) -> bool:
            return False

        def post(self, *args, **kwargs) -> _Resp:
            return _Resp()

    generator = ContentGenerator({"model": "free-model"})
    with (
        patch("local_worker.content.generator.httpx.Client", _Client),
        pytest.raises(ValueError, match="finish_reason=length"),
    ):
        generator._post_completion(
            base_url="https://example.invalid/v1",
            model="m",
            api_key="",
            system_prompt="s",
            user_prompt="u",
            allow_reasoning=False,
        )
