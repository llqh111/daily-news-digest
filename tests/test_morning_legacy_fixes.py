"""Focused regression tests for legacy morning pipeline fixes."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import main
from digest import ai, bio, config, critique, fetch, scout, signals, triage
from digest.evidence import build_evidence_card, resolve_publisher_label
from digest.quality import ANY_SOURCE_LINE_RE, strip_source_lines, validate_digest_layout, validate_main_digest_evidence


# ── 1. Overview titles only, no 谨慎观望, single-source warning dedup ──────────


def test_overview_lists_titles_only_without_hardcoded_sentiment():
    articles = [
        {"article_id": "a1", "title": "World raw", "category": "国际", "ai_score": 9},
        {"article_id": "a2", "title": "Tech raw", "category": "科技", "ai_score": 8},
        {"article_id": "a3", "title": "Finance raw", "category": "财经", "ai_score": 7},
    ]
    body = (
        "## 🔥 今日头牌\n"
        "<!-- article_id:a1 -->\n"
        "**🔥 国际大事件**\n"
        "- **【核心事实】**：核心事实不应在总览重复。\n"
        "- **【深层逻辑】**：逻辑。\n"
        "- **【后市/影响】**：影响句也不应重复。\n"
        "> 📰 来源：BBC World（https://example.com/1）\n\n"
        "<!-- article_id:a2 -->\n"
        "**🔥 Tom&#x27;s Hardware 实测新卡**\n"
        "- **【核心事实】**：实测细节。\n"
        "- **【深层逻辑】**：逻辑。\n"
        "- **【后市/影响】**：显卡影响。\n"
        "> 📰 来源：Tom's Hardware（https://example.com/2）\n\n"
        "<!-- article_id:a3 -->\n"
        "**🔥 S&amp;P 500 收涨**\n"
        "- **【核心事实】**：市场数据。\n"
        "- **【深层逻辑】**：逻辑。\n"
        "- **【后市/影响】**：债市影响。\n"
        "> 📰 来源：CNBC（https://example.com/3）\n"
    )
    rendered = main._prepend_one_minute(body, articles)
    overview, rest = rendered.split("\n## 🔥 今日头牌", 1)
    assert overview.splitlines()[0] == "## ⏱️ 1 分钟看懂今天"
    bullets = [line for line in overview.splitlines() if line.startswith("- ")]
    assert bullets == [
        "- **🔥 国际大事件**",
        "- **🔥 Tom's Hardware 实测新卡**",
        "- **🔥 S&P 500 收涨**",
    ]
    assert "核心事实不应在总览重复" not in overview
    assert "影响句也不应重复" not in overview
    assert "🟡 谨慎观望" not in overview
    assert "<!-- article_id:a1 -->" in rest


def test_single_source_warning_keeps_only_one_when_both_exist_and_keeps_model_only():
    articles = [
        {"article_id": "both", "evidence_notice": "目前仅有单一可核对信源，后续待交叉验证。"},
        {"article_id": "model_only", "evidence_notice": ""},
    ]
    draft = (
        "## 🔥 今日头牌\n"
        "<!-- article_id:both -->\n"
        "**🔥 双重提示条目**\n"
        "- **【核心事实】**：事实。\n"
        "- **【深层逻辑】**：逻辑。\n"
        "- **【后市/影响】**：影响。\n\n"
        "⚠️ 单一信源\n"
        "> 📰 来源：Tom's Hardware（https://example.com/both）\n\n"
        "<!-- article_id:model_only -->\n"
        "**🔥 仅模型提示条目**\n"
        "- **【核心事实】**：事实。\n"
        "- **【深层逻辑】**：逻辑。\n"
        "- **【后市/影响】**：影响。\n"
        "⚠️ 单一信源\n"
        "> 📰 来源：SCMP（https://example.com/only）\n"
    )
    rendered = main._insert_evidence_notices(draft, articles)
    both_block, model_only_block = rendered.split("<!-- article_id:model_only -->", 1)
    assert "> ⚠️ 证据提示：目前仅有单一可核对信源，后续待交叉验证。" in both_block
    assert "\n⚠️ 单一信源\n" not in both_block
    assert both_block.count("单一") == 1
    assert "⚠️ 单一信源" in model_only_block
    assert "证据提示" not in model_only_block


# ── 2. HTML entities decoded without html.escape ─────────────────────────────


def test_html_entities_decoded_and_markdown_escaped():
    assert ai._plain_source_text("Tom's Hardware") == "Tom's Hardware"
    assert ai._plain_source_text("Tom&#x27;s Hardware") == "Tom's Hardware"
    assert ai._plain_source_text("S&amp;P 500 &quot;Rally&quot;") == 'S&P 500 "Rally"'
    assert ai._plain_source_text("A *bold* [link] _sub_") == r"A \*bold\* \[link\] \_sub\_"

    art = {
        "article_id": "a1",
        "category": "科技",
        "tier": "brief",
        "title": "Every S&amp;P 500 Sector &amp; Tom&#x27;s Hardware",
        "source": "Tom's Hardware",
        "link": "https://www.tomshardware.com/news/test",
    }
    raw = (
        "<!-- article_id:a1 -->\n"
        "**Every S&amp;P 500 &amp; Tom&#x27;s Hardware**\n"
        "事实一句。影响一句。\n"
        "> 📰 来源：Tom&#x27;s Hardware（https://www.tomshardware.com/news/test）\n"
    )
    repaired = ai._repair_batch_output(raw, [art])
    assert "Tom's Hardware" in repaired
    assert "S&P 500 & Tom's Hardware" in repaired
    assert "&#x27;" not in repaired
    assert "&amp;" not in repaired


# ── 3. GitHub Trending excluded from main news ───────────────────────────────


def test_github_trending_excluded_from_fetch_and_triage(monkeypatch):
    rss_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        b"<title>Feed</title>"
        b"<item><title>OpenAI launches major AI model</title>"
        b"<link>https://example.com/news/1</link><description>Body</description></item>"
        b"</channel></rss>"
    )
    fetched_names = []
    monkeypatch.setattr(
        fetch,
        "RSS_FEEDS",
        [
            {"name": "GitHub Trending", "url": "https://example.com/gh.xml", "category": "科技"},
            {"name": "The Verge", "url": "https://example.com/verge.xml", "category": "科技"},
        ],
    )
    monkeypatch.setattr(fetch, "SEMANTIC_DEDUP_ENABLED", False)

    def fake_fetch(fi):
        fetched_names.append(fi["name"])
        return rss_xml

    monkeypatch.setattr(fetch, "_fetch_feed_content", fake_fetch)
    items = fetch.fetch_all_feeds()
    assert fetched_names == ["The Verge"]
    assert all(item["source"] != "GitHub Trending" for item in items)

    # Triage also excludes GitHub Trending if passed directly.
    mixed = [
        {"title": "org/repo", "source": "GitHub Trending", "category": "科技", "score": 99},
        {"title": "Real tech story", "source": "The Verge", "category": "科技", "score": 5},
    ]
    monkeypatch.setattr(
        triage,
        "_call_deepseek_once",
        lambda *a, **k: {
            "choices": [{"message": {"content": json.dumps([{"id": 1, "keep": True, "score": 9, "reason": "ok"}])}}]
        },
    )
    selected = triage.triage_with_deepseek(mixed)
    assert [item["source"] for item in selected] == ["The Verge"]

    # Dedicated GitHub Hot section still renders cleanly.
    rendered = main._insert_github_section(
        "## 🔥 今日头牌\n正文",
        [{"full_name": "org/repo", "stargazers_count": 1200, "language": "Rust", "url": "https://github.com/org/repo"}],
    )
    assert "## 🔥 GitHub 热榜 · 今日 1 选" in rendered


# ── 4. Fulltext keeps analysis on repair failure; no-body items dropped ──────


def test_first_draft_layout_repair_keeps_fulltext_analysis(monkeypatch):
    art = {
        "article_id": "a1",
        "category": "国际",
        "tier": "headline",
        "ai_score": 9,
        "title": "Major policy bill passed",
        "source": "BBC World",
        "link": "https://www.bbc.co.uk/news/a1",
        "fulltext": "Full body text of the report with detailed facts and quotes.",
        "evidence_card": {"coverage": {"has_fulltext": True}},
    }
    # First draft has real written analysis but omitted the 【后市/影响】 heading.
    first_draft = (
        "<!-- article_id:a1 -->\n"
        "**重大政策法案通过**\n"
        "- **【核心事实】**：议会正式通过法案。\n"
        "- **【深层逻辑】**：背后反映供应链重构博弈。\n"
        "> 📰 来源：BBC World（https://www.bbc.co.uk/news/a1）\n"
    )
    monkeypatch.setattr(ai, "_articles_to_text", lambda _: "素材")
    monkeypatch.setattr(
        ai,
        "_call_deepseek_once",
        lambda *a, **k: {"choices": [{"message": {"content": "没有新闻正文"}}]},
    )
    repaired = ai._repair_batch_output(first_draft, [art])
    validate_digest_layout(repaired, ["a1"])
    assert "议会正式通过法案" in repaired
    assert "背后反映供应链重构博弈" in repaired
    assert "原始来源快讯" not in repaired
    assert art.get("summary_mode") != "source_only"


def test_rewrite_budget_exhausted_keeps_fulltext_analysis(monkeypatch):
    monkeypatch.setattr(critique, "EVIDENCE_REWRITE_MAX_ITEMS", 1)
    arts = []
    cards = []
    blocks = []
    for idx in (1, 2):
        aid = f"a{idx}"
        art = {
            "article_id": aid,
            "title": f"Headline {idx}",
            "category": "财经",
            "source": "CNBC",
            "link": f"https://cnbc.com/{aid}",
            "summary": "Revenue rose $20 million.",
            "fulltext": "Detailed fulltext reporting $20 million revenue.",
        }
        card = build_evidence_card(art)
        card["article_id"] = aid
        art["evidence_card"] = card
        arts.append(art)
        cards.append(card)
        blocks.append(
            f"<!-- article_id:{aid} -->\n**新闻 {idx}**\n"
            f"- **【核心事实】**：提到 999 亿美元。\n"
            f"- **【深层逻辑】**：保留完整分析 {idx}。\n"
            f"- **【后市/影响】**：保留影响判断 {idx}。\n"
            f"> 📰 来源：CNBC（https://cnbc.com/{aid}）"
        )
    digest = "## 🌍 国际要闻\n\n## 💻 科技与 AI\n\n## 💰 财经市场\n" + "\n\n".join(blocks)
    report = validate_main_digest_evidence(digest, cards)
    telemetry = {}
    out = critique.refine_digest(
        digest,
        enabled=True,
        quality_report=report,
        evidence_cards=cards,
        evaluate=lambda _: {"overall": 8, "issues": []},
        revise_item=lambda item, c, issues: item.replace("999 亿美元", "2000 万美元"),
        telemetry=telemetry,
    )
    assert [row["status"] for row in telemetry["items"]] == ["accepted", "budget_exhausted"]
    assert "保留完整分析 2" in out
    assert "原始来源快讯" not in out


def test_no_body_items_dropped_before_summarization(monkeypatch, tmp_path):
    from digest import storage

    selected = [
        {
            "title": f"Body story {i}",
            "category": cat,
            "source": "BBC World",
            "link": f"https://example.com/body/{i}",
            "summary": "Summary",
            "fulltext": f"Full text body for story {i} with concrete details.",
            "score": 10 - i,
        }
        for i, cat in enumerate(("国际", "科技", "财经", "国际", "科技", "财经", "国际", "科技"))
    ] + [
        {
            "title": "No body headline",
            "category": "财经",
            "source": "Reuters",
            "link": "https://example.com/nobody",
            "summary": "Only headline snippet",
            "fulltext": "",
            "score": 99,
        }
    ]

    summarized_ids = []
    sent = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.sys, "argv", ["main.py"])
    monkeypatch.setattr(storage, "SENT_LOG_FILE", str(tmp_path / "sent_articles.json"))
    monkeypatch.setattr(main, "should_skip_session", lambda: False)
    monkeypatch.setattr(main, "load_sent_links", lambda: set())
    monkeypatch.setattr(main, "fetch_all_feeds", lambda **kw: selected)
    monkeypatch.setattr(main, "triage_with_deepseek", lambda items: items)
    for name in ("scout_for_gaps", "pick_github_trending", "pick_signals"):
        monkeypatch.setattr(main, name, lambda: [])
    monkeypatch.setattr(main, "pick_bio_breakthrough", lambda: None)
    monkeypatch.setattr(main, "dedup_secondary", lambda titles, gaps, bio: (gaps, bio))
    for name in ("attach_fulltexts", "backfill_reference_depth", "tag_progress"):
        monkeypatch.setattr(main, name, lambda _: None)
    monkeypatch.setattr(main, "update_event_archive", lambda *a, **k: {})
    for name in ("save_event_archive", "save_active_events_overview"):
        monkeypatch.setattr(main, name, lambda _: None)
    for name in ("export_run", "build_bundle"):
        monkeypatch.setattr(main, name, lambda *a: "ok")
    monkeypatch.setattr(main, "refine_digest", lambda summary, **kw: summary)
    monkeypatch.setattr(main, "generate_topics", lambda *a: "")
    monkeypatch.setattr(main, "SERVERCHAN_SENDKEY", "key")
    monkeypatch.setattr(main, "push_to_wechat", lambda summary, keys: sent.append(summary) or 1)
    monkeypatch.setattr(main, "push_to_telegram", lambda summary: False)
    monkeypatch.setattr(main, "send_failure_alert", lambda *a: None)

    def fake_summarize(articles):
        summarized_ids.extend(a["article_id"] for a in articles)
        assert all(a["link"] != "https://example.com/nobody" for a in articles)
        headlines = []
        briefs = []
        for a in articles:
            if a.get("tier") == "headline":
                headlines.append(
                    f"<!-- article_id:{a['article_id']} -->\n**🔥 {a['title']}**\n"
                    "- **【核心事实】**：事实。\n- **【深层逻辑】**：逻辑。\n- **【后市/影响】**：影响。\n"
                    f"> 📰 来源：BBC World（{a['link']}）"
                )
            else:
                briefs.append(
                    f"<!-- article_id:{a['article_id']} -->\n**• {a['title']}**  \n"
                    f"一句事实。一句影响。\n> 📰 来源：BBC World（{a['link']}）"
                )
        return "## 🔥 今日头牌\n" + "\n\n".join(headlines) + "\n\n## 🌍 国际速览\n" + "\n\n".join(briefs)

    monkeypatch.setattr(main, "summarize_with_deepseek", fake_summarize)
    main.main()

    assert len(summarized_ids) == 8
    assert len(sent) == 1
    assert "No body headline" not in sent[0]
    assert "未取得正文" not in sent[0]


# ── 5. Scout drops undated/stale findings and salvage is disabled ────────────


def test_scout_drops_undated_and_stale_and_never_calls_salvage(monkeypatch):
    assert config.SCOUT_SALVAGE is False
    assert scout.SCOUT_SALVAGE is False

    now = datetime.now(timezone.utc)
    fresh_iso = (now - timedelta(hours=10)).isoformat().replace("+00:00", "Z")
    stale_iso = (now - timedelta(hours=72)).isoformat().replace("+00:00", "Z")

    monkeypatch.setattr(
        scout,
        "web_search",
        lambda q, num=6: [
            {"title": "Fresh", "url": "https://example.com/fresh", "snippet": "s", "published": fresh_iso},
            {"title": "Stale", "url": "https://example.com/stale", "snippet": "s", "published": stale_iso},
            {"title": "Undated", "url": "https://example.com/undated", "snippet": "s", "published": ""},
        ],
    )
    replies = iter([
        json.dumps({"thought": "search", "action": "search", "args": {"query": "ai agent"}}),
        json.dumps({
            "thought": "done",
            "action": "finish",
            "args": {
                "findings": [
                    {"title": "Stale", "why_valuable": "v", "why_underreported": "u", "url": "https://example.com/stale"},
                    {"title": "Undated", "why_valuable": "v", "why_underreported": "u", "url": "https://example.com/undated"},
                    {"title": "Fresh", "why_valuable": "v", "why_underreported": "u", "url": "https://example.com/fresh"},
                ]
            },
        }),
    ])
    llm_calls = []
    monkeypatch.setattr(
        scout,
        "_call_deepseek_once",
        lambda *a, **k: llm_calls.append(1) or {"choices": [{"message": {"content": next(replies)}}]},
    )
    monkeypatch.setattr(scout, "_salvage_pick", lambda *a, **k: pytest.fail("salvage LLM must not be called"))

    findings = scout.scout_for_gaps()
    assert [f["url"] for f in findings] == ["https://example.com/fresh"]
    assert len(llm_calls) == 2

    # When finish returns empty list, salvage must NOT be called either.
    empty_replies = iter([
        json.dumps({"thought": "search", "action": "search", "args": {"query": "ai"}}),
        json.dumps({"thought": "none", "action": "finish", "args": {"findings": []}}),
    ])
    empty_calls = []
    monkeypatch.setattr(
        scout,
        "_call_deepseek_once",
        lambda *a, **k: empty_calls.append(1) or {"choices": [{"message": {"content": next(empty_replies)}}]},
    )
    assert scout.scout_for_gaps() == []
    assert len(empty_calls) == 2


# ── 6. Bio and signals render Asia/Shanghai YYYY-MM-DD publish date ──────────


def test_bio_passes_published_and_renders_shanghai_date(monkeypatch):
    # 2026-12-23 18:00 UTC == 2026-12-24 02:00 Asia/Shanghai
    pub_utc = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        bio,
        "_collect_bio_candidates",
        lambda: [{
            "title": "New vaccine",
            "summary": "Summary",
            "link": "https://www.statnews.com/story",
            "source": "STAT News",
            "published": pub_utc,
            "score": 10.0,
        }],
    )
    monkeypatch.setattr(bio, "_summarize_bio_zh", lambda art: "一句话概括")

    picked = bio.pick_bio_breakthrough()
    assert picked is not None
    assert picked["published"] == pub_utc

    rendered = main._insert_bio_section("## 🔥 今日头牌\n正文", picked)
    assert "STAT News · 2026-12-24（https://www.statnews.com/story）" in rendered

    # Missing published omits date instead of inventing one.
    undated = main._insert_bio_section(
        "## 🔥 今日头牌\n正文",
        {"title": "No date", "summary_zh": "概括", "source": "Nature", "url": "https://nature.com/1"},
    )
    assert "> 📰 来源：Nature（https://nature.com/1）" in undated


def test_signals_renders_publish_date_when_present_and_omits_when_missing():
    pub_utc = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
    rendered = main._insert_signals_section(
        "## 🔥 今日头牌\n正文",
        [
            {
                "title": "Show HN: Tool A",
                "summary_zh": "工具 A",
                "source": "Hacker News Show HN",
                "url": "https://example.com/a",
                "published": pub_utc,
            },
            {
                "title": "Show HN: Tool B",
                "summary_zh": "工具 B",
                "source": "Hacker News Show HN",
                "url": "https://example.com/b",
            },
        ],
    )
    assert "（Hacker News Show HN · 2026-12-24）" in rendered
    assert "（Hacker News Show HN）" in rendered


# ── 7. 247wallst.com labeled as 24/7 Wall St ─────────────────────────────────


@pytest.mark.parametrize("url", [
    "https://247wallst.com/investing/2026/12/25/sp-500-sector/",
    "https://www.247wallst.com/investing/2026/12/25/vix-drop/",
])
def test_247wallst_labeled_deterministically(url):
    assert resolve_publisher_label("Yahoo Finance", url) == "24/7 Wall St"
    art = {
        "article_id": "a1",
        "title": "Every S&amp;P 500 Sector Is Up",
        "source": "Yahoo Finance",
        "link": url,
    }
    assert ai._resolve_article_source_line(art) == f"> 📰 来源：24/7 Wall St（{url}）"
    rendered = ai._render_source_item(art)
    assert f"> 📰 来源：24/7 Wall St（{url}）" in rendered
    assert "Yahoo Finance" not in rendered
    assert "S&P 500" in rendered


def test_non_247wallst_yahoo_finance_keeps_label():
    url = "https://finance.yahoo.com/news/markets-today-123456.html"
    assert resolve_publisher_label("Yahoo Finance", url) == "Yahoo Finance"


# ── 8. Bare duplicate source line removed ────────────────────────────────────


def test_bare_and_list_source_lines_stripped_before_canonical_source():
    text = (
        "**🔥 以太坊基金会报告**\n"
        "- **【核心事实】**：事实。\n"
        "- **【深层逻辑】**：逻辑。\n"
        "- **【后市/影响】**：影响。\n\n"
        "📰 来源：Decrypt（https://decrypt.co/385298/test）⚠️ 单一信源\n"
        "- 📰 来源：Decrypt（https://decrypt.co/385298/test）\n"
        "> 📰 来源：Decrypt（https://decrypt.co/385298/test）\n"
    )
    cleaned = strip_source_lines(text)
    assert "📰" not in cleaned

    art = {
        "article_id": "a1",
        "category": "财经",
        "tier": "headline",
        "title": "Ethereum report",
        "source": "Decrypt",
        "link": "https://decrypt.co/385298/test",
    }
    raw = f"<!-- article_id:a1 -->\n{text}"
    repaired = ai._repair_batch_output(raw, [art])
    matches = ANY_SOURCE_LINE_RE.findall(repaired)
    assert matches == ["> 📰 来源：Decrypt（https://decrypt.co/385298/test）"]
