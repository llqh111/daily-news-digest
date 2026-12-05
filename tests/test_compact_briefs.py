from digest.ai import _render_source_item
from digest.quality import (
    compact_source_briefs,
    parse_main_items,
    strip_internal_article_ids,
    validate_digest_layout,
)
from main import _prepend_one_minute


def article(aid, title, *, mode="evidence_brief", fulltext=False, score=99):
    return {
        "article_id": aid,
        "title": title,
        "link": f"https://example.org/{aid}?a=1&b=2",
        "source": "测试来源",
        "summary_mode": mode,
        "evidence_card": {"coverage": {"has_fulltext": fulltext}},
        "category": "国际",
        "ai_score": score,
    }


def test_compact_after_validation_keeps_links_and_full_items():
    thin = article("a1_thin", "一条无需长评的消息")
    fallback = article("a1_fallback", "另一条标题", mode="source_only", fulltext=True)
    deep = article("a1_deep", "深度条目", mode="deep", fulltext=True)
    thin_text = _render_source_item(thin).replace(
        "原始来源快讯：", "来源快讯（仅标题或摘要）："
    ).replace("\n**", "\n> ⚠️ 证据提示：目前只有标题或摘要，具体细节仍待确认。\n**", 1)
    deep_text = _render_source_item(deep).replace("原始来源快讯：", "")
    digest = (
        f"## 🌍 国际要闻\n{thin_text}\n\n{deep_text}\n\n"
        f"## 💻 科技与 AI\n{_render_source_item(fallback)}\n\n## 💰 财经市场\n"
    )
    validate_digest_layout(digest, [thin["article_id"], deep["article_id"], fallback["article_id"]])
    final = compact_source_briefs(digest, [thin, deep, fallback])
    parsed = {item["article_id"]: item["content"] for item in parse_main_items(final)}
    assert parsed[thin["article_id"]] == f"- 📡 一条无需长评的消息（未取得正文） · 来源：测试来源 {thin['link']}"
    assert parsed[fallback["article_id"]] == f"- 📡 另一条标题（仅据标题） · 来源：测试来源 {fallback['link']}"
    assert parsed[deep["article_id"]] == parse_main_items(deep_text)[0]["content"]
    assert "<!-- article_id:" not in strip_internal_article_ids(final)


def test_do_not_compact_if_source_line_cannot_be_parsed():
    thin = article("a1_thin", "快讯")
    digest = _render_source_item(thin).replace("来源：", "来源无法识别：")
    assert compact_source_briefs(digest, [thin]) == digest


def test_top_picks_do_not_repeat_briefs_or_fill_with_empty_fact_labels():
    thin = article("a1_thin", "标题快讯")
    deep = article("a1_deep", "有正文", mode="deep", fulltext=True, score=1)
    body = f"## 🌍 国际要闻\n{_render_source_item(thin)}\n\n{_render_source_item(deep)}"
    lead, _ = _prepend_one_minute(body, [thin, deep]).split("\n## 🌍 国际要闻", 1)
    assert "有正文" in lead
    assert "标题快讯" not in lead
    assert _prepend_one_minute(body, [thin]) == body
