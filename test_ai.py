"""Regression tests for deterministic batch-rendering cleanup."""

import pytest

from digest import ai

from digest.ai import _is_empty_section_placeholder


def test_empty_batch_section_placeholder_is_removed():
    assert _is_empty_section_placeholder("（本批暂无符合该板块的候选新闻。）")


def test_real_news_text_is_not_treated_as_placeholder():
    assert not _is_empty_section_placeholder("国际要闻：一项新协议今日生效")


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


def test_repair_batch_output_builds_pyramid_and_replaces_placeholder_url():
    articles = [
        {
            "article_id": "a1", "title": "Headline", "category": "国际",
            "tier": "headline", "ai_score": 10, "source": "Reuters",
            "link": "https://reuters.com/world/a1",
        },
        {
            "article_id": "a2", "title": "Steam Deck OLED", "category": "科技",
            "tier": "brief", "ai_score": 8, "source": "The Verge",
            "link": "https://theverge.com/a2",
        },
    ]
    raw = (
        "## 💰 财经市场\n无\n"
        "<!-- article_id:a1 -->\n"
        "**🔥⭐⭐⭐🎯📈 国际头牌**\n"
        "- **【核心事实】**：事实一。\n"
        "- **【深层逻辑】**：逻辑一。\n"
        "- **【后市/影响】**：影响一。\n"
        "> 📰 来源：Reuters（原文链接）\n\n"
        "<!-- article_id:a2 -->\n"
        "**⭐⭐⭐ Steam 新动向**\n"
        "事实一句。影响一句。\n"
        "> 📰 来源：The Verge（原文链接）\n"
    )
    rendered = ai._repair_batch_output(raw, articles)
    assert "## 🔥 今日头牌" in rendered
    assert "## 💻 科技与 AI 速览" in rendered
    assert "## 💰 财经速览" not in rendered
    assert "（原文链接）" not in rendered
    assert "https://reuters.com/world/a1" in rendered
    assert "https://theverge.com/a2" in rendered
    assert "**🔥 国际头牌**" in rendered
    assert "**•🎯 Steam 新动向**  " in rendered


def test_truncate_editorial_handles_no_chinese_period():
    long_note = "持续关注能源与科技供应链波动，以及主要央行利率路径变化，" * 10
    truncated = ai._truncate_editorial(long_note)
    assert len(truncated) == 150
    assert truncated.endswith("…")
