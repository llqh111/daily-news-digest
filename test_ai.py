"""Regression tests for deterministic batch-rendering cleanup."""

import pytest

from digest import ai

from digest.ai import _is_empty_section_placeholder


def test_empty_batch_section_placeholder_is_removed():
    assert _is_empty_section_placeholder("（本批暂无符合该板块的候选新闻。）")


def test_real_news_text_is_not_treated_as_placeholder():
    assert not _is_empty_section_placeholder("国际要闻：一项新协议今日生效")


def test_normalize_generated_items_uses_primary_links_and_article_metadata():
    articles = [
        {"article_id": "one", "tier": "headline", "title": "Steam update", "progress_of": {"date": "2026-12-01"},
         "source": "CNBC", "link": "https://example.com/cnbc"},
        {"article_id": "two", "tier": "brief", "progress_of": {"date": "2026-12-01"}, "source": "Fallback",
         "evidence_card": {"sources": [
             {"role": "context", "publisher": "Context", "url": "https://example.com/context"},
             {"role": "primary", "publisher": "Primary", "url": "https://example.com/primary"},
         ]}},
        {"article_id": "unlinked", "tier": "brief", "source": "Newswire"},
    ]
    raw = (
        "<!-- article_id:one -->\n**🔥⭐⭐⭐🎯📈 工具更新**\n事实。影响。\n"
        "> 📰 来源：CNBC（原文链接）\n"
        "<!-- article_id:two -->\n**🔥⭐🎯 港口复运**\n消息。影响。\n"
        "<!-- article_id:unlinked -->\n**无链接报道**\n事实。影响。"
    )
    items = ai._normalize_generated_items([raw], articles)
    assert "**🔥🎯 工具更新**" in items["one"]
    assert items["one"].endswith("> 📰 来源：CNBC（https://example.com/cnbc）")
    assert "**•📈 港口复运**" in items["two"]
    assert items["two"].endswith("> 📰 来源：Primary（https://example.com/primary）")
    assert items["unlinked"].endswith("> 📰 来源：Newswire")


def test_assemble_pyramid_uses_input_ordering_and_category_across_batches(caplog):
    articles = [
        {"article_id": "world", "category": "国际", "tier": "headline", "ai_score": 8},
        {"article_id": "tech", "category": "科技", "tier": "headline", "ai_score": 9},
        {"article_id": "brief", "category": "科技", "tier": "brief"},
        {"article_id": "missing", "category": "财经", "tier": "brief"},
    ]
    raw = [
        "## 💰 财经市场\n无\n<!-- article_id:world -->\n**地缘新闻**\n世界要闻。\n"
        "## 💰 财经市场\n暂无\n**漏了 ID 的新闻**\n这条不能归到地缘新闻。",
        "<!-- article_id:brief -->\n**科技快讯**\n简短内容。\n## 不相关标题\n本批暂无符合该板块的候选新闻\n"
        "<!-- article_id:tech -->\n**科技头牌**\n科技要闻。",
    ]
    result = ai._assemble_pyramid_sections(ai._normalize_generated_items(raw, articles), articles)
    assert result.index("科技头牌") < result.index("地缘新闻") < result.index("## 💻 科技与 AI 速览")
    assert [line for line in result.splitlines() if line.startswith("## ")] == [
        "## 🔥 今日头牌", "## 💻 科技与 AI 速览",
    ]
    assert "漏了 ID" not in result and "暂无" not in result and "\n无\n" not in result
    assert "missing" in caplog.text


@pytest.mark.parametrize("batch_size", [7, 1])
def test_summarize_normalizes_both_model_paths(monkeypatch, batch_size):
    articles = [
        {"article_id": "one", "category": "科技", "tier": "headline", "title": "工具",
         "source": "The Verge", "link": "https://example.com/tool"},
        {"article_id": "two", "category": "财经", "tier": "brief", "title": "市场",
         "source": "CNBC", "link": "https://example.com/market"},
    ]
    intro = f"{ai.OVERVIEW_HEADING}\n\n第一句。第二句。第三句。\n\n🟡 谨慎观望"
    note = f"{ai.EDITORIAL_HEADING}\n\n看供应商的后续公告。再看交易量是否持续。"
    first = "## 错分组\n<!-- article_id:one -->\n**⭐ 工具**\n核心内容。\n> 📰 来源：媒体（原文链接）"
    second = "## 错分组\n无\n<!-- article_id:two -->\n**市场**\n事实。影响。"
    if batch_size == 1:
        outputs = iter([first, second, f"{intro}\n\n{note}"])
    else:
        outputs = iter([f"{intro}\n\n{first}\n\n{second}\n\n{note}"])
    monkeypatch.setattr(ai, "BATCH_SIZE", batch_size)
    monkeypatch.setattr(ai, "DEEPSEEK_API_KEY", "test")
    monkeypatch.setattr(ai, "load_recent_digests", lambda: "")
    monkeypatch.setattr(ai, "_call_deepseek_once", lambda *_: {"choices": [{"message": {"content": next(outputs)}}]})

    result = ai.summarize_with_deepseek(articles)
    assert result.startswith(intro)
    assert result.endswith(note)
    assert "## 🔥 今日头牌" in result and "## 💰 财经速览" in result
    assert "https://example.com/tool" in result and "https://example.com/market" in result
    assert "错分组" not in result and "原文链接" not in result


def test_streaming_is_requested_from_deepseek_api(monkeypatch):
    """客户端流式读取不能代替 API 请求体中的 stream 字段。"""
    def fake_post(*args, **kwargs):
        assert kwargs["json"].get("stream") is True
        assert kwargs["stream"] is True
        return FakeResponse()

    class FakeResponse:
        headers = {"Content-Type": "text/event-stream"}

        def raise_for_status(self):
            pass

        def iter_lines(self, decode_unicode=True):
            yield 'data: {"choices": [{"delta": {"content": "简报正文"}}]}'
            yield "data: [DONE]"

    monkeypatch.setattr(ai.requests, "post", fake_post)
    result = ai._call_deepseek_once("system", "user")
    assert result["choices"][0]["message"]["content"] == "简报正文"


def test_api_error_explains_failure_without_exposing_key(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            raise ai.requests.exceptions.HTTPError("400 Bad Request", response=self)

        def json(self):
            return {"error": {"message": "Invalid parameter test-secret"}}

    monkeypatch.setattr(ai, "DEEPSEEK_API_KEY", "test-secret")
    monkeypatch.setattr(ai.requests, "post", lambda *args, **kwargs: FakeResponse())
    with pytest.raises(ai.requests.exceptions.HTTPError) as caught:
        ai._call_deepseek_once("system", "user")
    assert "Invalid parameter" in str(caught.value)
    assert "test-secret" not in str(caught.value)


def test_empty_thinking_stream_retries_without_thinking(monkeypatch):
    """推理流没有最终正文时，必须改用非思考模式重试一次。"""
    requests_payloads = []

    class FakeResponse:
        headers = {"Content-Type": "text/event-stream"}

        def raise_for_status(self):
            pass

        def iter_lines(self, decode_unicode=True):
            if len(requests_payloads) == 1:
                yield 'data: {"choices": [{"delta": {"reasoning_content": "先推理"}}]}'
            else:
                yield 'data: {"choices": [{"delta": {"content": "最终正文"}}]}'
            yield "data: [DONE]"

    def fake_post(*args, **kwargs):
        requests_payloads.append(kwargs["json"])
        return FakeResponse()

    monkeypatch.setattr(ai.requests, "post", fake_post)

    result = ai._call_deepseek_once("system", "user")

    assert result["choices"][0]["message"]["content"] == "最终正文"
    assert [payload["thinking"]["type"] for payload in requests_payloads] == [
        "enabled", "disabled"
    ]


def test_empty_non_thinking_stream_raises(monkeypatch):
    """非思考模式仍为空时，调用不能被伪装成成功。"""
    class FakeResponse:
        headers = {"Content-Type": "text/event-stream"}

        def raise_for_status(self):
            pass

        def iter_lines(self, decode_unicode=True):
            yield "data: [DONE]"

    monkeypatch.setattr(ai.requests, "post", lambda *args, **kwargs: FakeResponse())

    with pytest.raises(RuntimeError, match="空的最终正文"):
        ai._call_deepseek_once("system", "user", thinking_enabled=False)


def test_split_editorial_truncates_long_note_without_chinese_period():
    long_note = "持续关注能源与科技供应链波动，以及主要央行利率路径变化，" * 10
    _, _, editorial = ai._split_editorial(
        f"{ai.OVERVIEW_HEADING}\n\n今天主线清晰。\n\n🟡 谨慎观望\n\n{ai.EDITORIAL_HEADING}\n\n{long_note}"
    )
    assert editorial.startswith(ai.EDITORIAL_HEADING)
    body = editorial.removeprefix(ai.EDITORIAL_HEADING).strip()
    assert len(body) == 150
    assert body.endswith("…")
