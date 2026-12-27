"""Offline regression tests for 2026-12-27 legacy AM small fixes.

Covers:
(a) Third-party estimate vs official shipment, causal overclaiming, secondary recap
    date provenance, headline-only numbers, bilingual unit/range numeric extraction,
    and conservative source-backed fallback when rewrite ends in kept_original.
(b) Index/metric rule wording preservation, product/index scope boundaries,
    eligibility vs guaranteed inclusion, and no ungrounded investing/shopping advice.
Also verifies positive examples, non-degradation of fulltext items, and PM/weekly safety.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest
import requests

import main
from digest import ai, critique, storage
from digest.config import TZ
from digest.evidence import build_evidence_card
from digest.numeric_evidence import legacy_am_guardrails_scope, numerical_claims
from digest.quality import validate_digest_layout, validate_main_digest_evidence


STEAM_DECK_ARTICLE = {
    "title": "Price Hikes Cause Steam Deck Sales To Plummet By 75%, With Estimated Shipments Falling To Just 270,000 Units In 2026",
    "category": "科技",
    "source": "Wccftech",
    "link": "https://wccftech.com/price-hikes-cause-steam-deck-sales-to-plummet-by-75/",
    "published": "2026-12-26T13:44:06+00:00",
    "cluster_size": 1,
    "score": 9.0,
    "ai_score": 8.0,
    "ai_reason": "Steam Deck第三方销量估算",
    "summary": (
        "Boiling Steam's Data Suggest Steam Deck Handheld Sold Between 200,000 and 340,000 Units in 2026, "
        "Compared to 900,000-1.4 Million Units Sold Last Year."
    ),
    "fulltext": (
        "Boiling Steam's Data Suggest Steam Deck Handheld Sold Between 200,000 and 340,000 Units in 2026, "
        "Compared to 900,000-1.4 Million Units Sold Last Year. "
        "According to the updated analysis published by Boiling Steam on Dec 21, 2026, "
        "the publication estimates that Valve sold approximately 900,000 to 1.4 million units "
        "(1.13M as the midpoint) of the handheld in 2025, but in 2026, the number has dropped to just "
        "200,000–340,000 units, with approximately 270,000 units as the midpoint, citing higher component "
        "prices and tighter supply as possible factors."
    ),
}

SPACEX_ARTICLE = {
    "title": "SpaceX Is Worth $2 Trillion but Isn't in the S&P 500. Here's What It Needs to Get In.",
    "category": "财经",
    "source": "Yahoo Finance",
    "link": "https://www.fool.com/investing/2026/12/26/spacex-worth-usd2-trillion-isn-t-in-sp-500-what-it-needs-to-get-in/?.tsrc=rss",
    "published": "2026-12-26T20:05:02+00:00",
    "cluster_size": 2,
    "score": 8.0,
    "ai_score": 6.0,
    "ai_reason": "SpaceX入标普500的条件与路径",
    "summary": "SpaceX is already in the Nasdaq-100, but the S&P 500 is making it wait. Here's when it could finally qualify.",
    "fulltext": (
        "SpaceX Is Worth $2 Trillion but Isn't in the S&P 500. "
        "SpaceX is already in the Nasdaq-100, but the S&P 500 is making it wait. "
        "S&P said no to fast-track entry for megacap IPOs, so SpaceX still has to meet the S&P 500's standard eligibility rules. "
        "SpaceX passes on size and probably on float as well. "
        "It still fails the four-quarter profitability test and the 12-month trading requirement. "
        "The earliest SpaceX could be eligible is June 12, 2027, and eligibility does not guarantee committee selection."
    ),
}


@pytest.fixture
def block_network(monkeypatch):
    def _forbid(*args, **kwargs):
        raise AssertionError("Offline regression test attempted a real network call")

    monkeypatch.setattr(requests, "get", _forbid)
    monkeypatch.setattr(requests, "post", _forbid)
    monkeypatch.setattr(requests.Session, "request", _forbid)


def _positive_articles():
    rows = [
        ("国际", "BBC World", "Central bank holds policy rate steady at 4.25% in official release",
         "Official press release confirms the policy rate remains at 4.25% after the December meeting, with inflation at 2.3%."),
        ("国际", "Al Jazeera", "Regional summit concludes with 12 nations signing maritime corridor pact",
         "Officials from 12 nations signed the maritime corridor pact in Geneva on Dec 26, setting a joint 2027 logistics review."),
        ("国际", "The Guardian", "European grid operators publish 2026 cross-border capacity report",
         "Transmission operators published official 2026 capacity statistics covering 340 gigawatts of peak demand."),
        ("科技", "Ars Technica", "Open-source compiler release cuts build times by 18% on benchmark suite",
         "Release notes published Dec 26 report an 18% reduction in compile time across the standard C++ benchmark suite."),
        ("科技", "The Verge", "Cloud provider discloses $450 million data center expansion plan",
         "In a regulatory filing, the company confirmed a $450 million capital expenditure plan for regional power infrastructure."),
        ("财经", "CNBC", "Treasury auction draws $38 billion in bids with 4.12% high yield",
         "Official Treasury auction results show $38 billion accepted at a 4.12% high yield with steady institutional demand."),
    ]
    articles = []
    for idx, (cat, src, title, body) in enumerate(rows, 1):
        articles.append({
            "title": title,
            "category": cat,
            "source": src,
            "link": f"https://example.com/positive/{idx}",
            "published": "2026-12-26T10:00:00+00:00",
            "cluster_size": 2,
            "score": 8.5 - idx * 0.2,
            "ai_score": 8.0 - idx * 0.2,
            "ai_reason": f"正例条目 {idx}",
            "summary": body,
            "fulltext": body,
        })
    return articles


# ── 1. Bilingual unit/range numeric extraction + cross-dimension safety ───────


def test_bilingual_unit_ranges_match_source_without_false_unsupported():
    with legacy_am_guardrails_scope(True):
        card = build_evidence_card(dict(STEAM_DECK_ARTICLE), "2026-12-27")
        aid = card["article_id"]

        # Faithful Chinese summary using source's estimated ranges (no headline-only 75%)
        faithful = (
            f"<!-- article_id:{aid} -->\n"
            "**🔥🎯 第三方估算 Steam Deck 2026 年销量较上年大幅回落**\n"
            "- **【核心事实】**：Wccftech 转述 Boiling Steam 12 月 21 日估算，Steam Deck 截至当时 2026 年销量区间约 20 万–34 万台，2025 年估算区间为 90 万–140 万台。\n"
            "- **【深层逻辑】**：原文将元件涨价与供应偏紧列为可能解释，但未提供量化因果验证。\n"
            "- **【后市/影响】**：存储成本变化仍是掌机定价的观察变量。\n"
            f"> 📰 来源：Wccftech（{STEAM_DECK_ARTICLE['link']}）"
        )
        report = validate_main_digest_evidence(faithful, [card])
        assert report["items_with_unsupported_numbers"] == 0
        assert report["items_with_headline_only_numbers"] == 0

        # Headline-only 75% is still flagged as headline_only (not silently treated as body-supported)
        with_headline_pct = faithful.replace("大幅回落", "下滑 75%")
        pct_report = validate_main_digest_evidence(with_headline_pct, [card])
        assert pct_report["items_with_headline_only_numbers"] == 1

        # Genuinely fabricated figure is still caught as unsupported
        with_hallucination = faithful.replace("20 万–34 万台", "500 万台")
        bad_report = validate_main_digest_evidence(with_hallucination, [card])
        assert bad_report["items_with_unsupported_numbers"] == 1
        assert 5_000_000.0 in bad_report["items"][0]["unsupported_list"]


def test_range_extraction_preserves_dimension_and_noise_guards():
    # Default/non-AM behavior remains baseline-compatible (does not extract bare 台/units)
    assert numerical_claims("新增617台") == []
    assert numerical_claims("Sold 200,000 units") == []

    # Under legacy AM scope, units and ranges work while preserving noise/dimension guards
    with legacy_am_guardrails_scope(True):
        assert [c["value"] for c in numerical_claims("新增617台")] == [617.0]
        assert numerical_claims("RTX 5080, 4K, Qwen4-35B-A3B, 2026 https://example.com/99million") == []
        assert [c["value"] for c in numerical_claims("In 2025 to 1.4 million units")] == [1_400_000.0]
        assert [c["value"] for c in numerical_claims("S&P 500 and 300,000 units")] == [300_000.0]
        assert [c["value"] for c in numerical_claims("20–34 万台")] == [200_000.0, 340_000.0]

        # Units must not cross-validate currencies or headcounts
        card = {
            "article_id": "a1",
            "headline": "Handheld sold 200,000-340,000 units",
            "summary": "Sold between 200,000 and 340,000 units.",
            "confirmed_facts": [{"text": "Sold between 200,000 and 340,000 units.", "source_id": "source:primary"}],
            "numbers": [],
            "coverage": {"has_fulltext": True},
        }
        wrong_currency = "<!-- article_id:a1 -->\n成本为 20 万美元。"
        wrong_people = "<!-- article_id:a1 -->\n波及 20 万人。"
        assert validate_main_digest_evidence(wrong_currency, [card])["items_with_unsupported_numbers"] == 1
        assert validate_main_digest_evidence(wrong_people, [card])["items_with_unsupported_numbers"] == 1


# ── 2. Prompt & evidence rendering constraints (zero extra model calls) ───────


def test_articles_to_text_surfaces_publish_date_and_headline_only_numbers():
    # Default/PM rendering does not add the new AM-only hints
    steam_default = dict(STEAM_DECK_ARTICLE)
    steam_default["evidence_card"] = build_evidence_card(steam_default, "2026-12-27")
    steam_default["article_id"] = steam_default["evidence_card"]["article_id"]
    default_text = ai._articles_to_text([steam_default])
    assert "来源发布日期：" not in default_text
    assert "仅见来源标题" not in default_text

    with legacy_am_guardrails_scope(True):
        steam = dict(STEAM_DECK_ARTICLE)
        steam["evidence_card"] = build_evidence_card(steam, "2026-12-27")
        steam["article_id"] = steam["evidence_card"]["article_id"]

        spacex = dict(SPACEX_ARTICLE)
        spacex["evidence_card"] = build_evidence_card(spacex, "2026-12-27")
        spacex["article_id"] = spacex["evidence_card"]["article_id"]

        steam_text = ai._articles_to_text([steam])
        assert "来源发布日期：2026-12-26" in steam_text
        assert "仅见来源标题" in steam_text and "75%" in steam_text

        spacex_text = ai._articles_to_text([spacex])
        assert "来源发布日期：2026-12-27" in spacex_text or "来源发布日期：2026-12-26" in spacex_text
        # $2 Trillion appears in SpaceX fulltext as well, so it must NOT be flagged as headline-only
        assert "仅见来源标题" not in spacex_text


def test_prompts_enforce_generic_epistemic_and_scope_guardrails():
    # Default/PM prompts keep baseline wording without new AM constraints
    for is_batch in (False, True):
        base_prompt = ai._build_system_prompt(is_batch=is_batch)
        assert "区分估算与官方实测" not in base_prompt
        assert "严守指标口径" not in base_prompt

    base_judge = {}
    critique.evaluate_digest(
        "## 🔥 今日头牌\n正文",
        call=lambda s, u, **kw: base_judge.setdefault("system", s) and {"choices": [{"message": {"content": '{"overall": 8, "issues": []}'}}]},
    )
    assert "事实口径与边界" not in base_judge["system"]

    # Legacy AM scope activates the generic constraints
    with legacy_am_guardrails_scope(True):
        for is_batch in (False, True):
            prompt = ai._build_system_prompt(is_batch=is_batch)
            assert "估算" in prompt and "官方" in prompt
            assert "二手" in prompt or "转述" in prompt
            assert "主因" in prompt
            assert "仅出现在标题" in prompt or "仅见标题" in prompt
            assert "口径" in prompt
            assert "具备资格" in prompt or "资格" in prompt
            assert "购物" in prompt or "投资" in prompt
            # Must stay generic, never hardcoded to specific entities or index formulas
            assert "Steam Deck" not in prompt
            assert "SpaceX" not in prompt
            assert "标普" not in prompt

        captured = {}

        def fake_call(system, user, **kwargs):
            captured["system"] = system
            return {"choices": [{"message": {"content": '{"overall": 8, "issues": []}'}}]}

        critique.evaluate_digest("## 🔥 今日头牌\n正文", call=fake_call)
        assert "估算" in captured["system"]
        assert "口径" in captured["system"]
        assert "Steam Deck" not in captured["system"]
        assert "SpaceX" not in captured["system"]

        rev_captured = {}

        def fake_rev_call(system, user, **kwargs):
            rev_captured["system"] = system
            rev_captured["user"] = user
            return {"choices": [{"message": {"content": "ok"}}]}

        critique.revise_evidence_item(
            "<!-- article_id:a1 -->\n**标题**\n正文",
            {"headline": "H", "published_at": "2026-12-26T10:00:00+00:00"},
            ["修正口径"],
            call=fake_rev_call,
        )
        assert "速览保留两句话结构" in rev_captured["system"]
        assert "口径" in rev_captured["system"]
        assert "2026-12-26T10:00:00+00:00" in rev_captured["user"]
        assert "Steam Deck" not in rev_captured["system"]
        assert "SpaceX" not in rev_captured["system"]


# ── 3. Local repair forwards headline-only numbers so valid rewrites succeed ──


def test_local_repair_forwards_headline_only_claims_to_reviser():
    with legacy_am_guardrails_scope(True):
        steam = dict(STEAM_DECK_ARTICLE)
        card = build_evidence_card(steam, "2026-12-27")
        aid = card["article_id"]
        draft = (
            "## 🔥 今日头牌\n"
            f"<!-- article_id:{aid} -->\n"
            "**🔥🎯 涨价重创掌机：Steam Deck 2026 出货量锐减 75%**\n"
            "- **【核心事实】**：估算销量 500 万台，下滑 75%。\n"
            "- **【深层逻辑】**：涨价是主因。\n"
            "- **【后市/影响】**：等降价再买更划算。\n"
            f"> 📰 来源：Wccftech（{steam['link']}）"
        )
        report = validate_main_digest_evidence(draft, [card])
        seen_issues = []
        telemetry = {}

        def fake_revise(block, ev_card, issues):
            seen_issues.extend(issues)
            return (
                f"<!-- article_id:{aid} -->\n"
                "**🔥🎯 第三方估算 Steam Deck 2026 年销量显著回落**\n"
                "- **【核心事实】**：Wccftech 转述 Boiling Steam 12 月 21 日估算，2026 年销量区间约 20 万–34 万台，2025 年为 90 万–140 万台。\n"
                "- **【深层逻辑】**：转述文章将内存与存储涨价及供应偏紧视为可能因素，非经量化的单一因果。\n"
                "- **【后市/影响】**：存储价格周期仍是掌机硬件定价的核心观察变量。\n"
                f"> 📰 来源：Wccftech（{steam['link']}）"
            )

        out = critique.refine_digest(
            draft,
            enabled=True,
            quality_report=report,
            evidence_cards=[card],
            evaluate=lambda _: {"overall": 7, "issues": []},
            revise_item=fake_revise,
            telemetry=telemetry,
        )
        assert any("75%" in issue for issue in seen_issues)
        assert telemetry["items"] == [{"article_id": aid, "status": "accepted"}]
        assert "75%" not in out and "500 万台" not in out


# ── 4. Real legacy AM entry (main.main) offline E2E regression ────────────────


def test_legacy_am_main_offline_regression_for_steam_deck_spacex_and_positives(
    monkeypatch, tmp_path, block_network
):
    real_datetime = dt.datetime
    am_now = real_datetime(2026, 12, 27, 8, 0, tzinfo=TZ)

    class FixedClock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return am_now.astimezone(tz) if tz else am_now.replace(tzinfo=None)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AM_MODE", "legacy")
    monkeypatch.setattr(main, "datetime", FixedClock)
    monkeypatch.setattr(storage, "datetime", FixedClock)
    monkeypatch.setattr(storage, "SENT_LOG_FILE", str(tmp_path / "sent_articles.json"))
    monkeypatch.setattr(main.sys, "argv", ["main.py"])

    candidates = [dict(STEAM_DECK_ARTICLE), dict(SPACEX_ARTICLE), *_positive_articles()]
    steam_expected_id = build_evidence_card(dict(STEAM_DECK_ARTICLE), "2026-12-27")["article_id"]
    spacex_expected_id = build_evidence_card(dict(SPACEX_ARTICLE), "2026-12-27")["article_id"]

    monkeypatch.setattr(main, "should_skip_session", lambda: False)
    monkeypatch.setattr(main, "load_sent_links", lambda: set())
    monkeypatch.setattr(main, "fetch_all_feeds", lambda **kw: candidates)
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
    topic_inputs: list[list[str]] = []
    monkeypatch.setattr(
        main,
        "generate_topics",
        lambda arts, gaps: topic_inputs.append([a["article_id"] for a in arts]) or "",
    )
    monkeypatch.setattr(main, "SERVERCHAN_SENDKEY", "offline-test-key")
    monkeypatch.setattr(main, "push_to_telegram", lambda summary: False)
    monkeypatch.setattr(main, "send_failure_alert", lambda *a: None)

    delivered: list[str] = []
    monkeypatch.setattr(main, "push_to_wechat", lambda summary, keys: delivered.append(summary) or 1)

    # First draft intentionally reproduces BOTH real 2026-12-27 errors:
    # - Steam Deck has an unsupported number (500 万台) + headline-only 75%
    # - SpaceX distorts S&P 500 rule to "连续四个季度盈利" & overgeneralizes "国内 QDII 指数基金"
    # - Positive articles are accurate fulltext items
    def fake_summarize(articles):
        headlines = []
        briefs = {"国际": [], "科技": [], "财经": []}
        for art in articles:
            aid = art["article_id"]
            if aid == steam_expected_id:
                art["tier"] = "headline"
                headlines.append(
                    f"<!-- article_id:{aid} -->\n"
                    "**🔥🎯 涨价重创掌机：Steam Deck 2026 出货量预计锐减 75%**\n"
                    "- **【核心事实】**：Boiling Steam 估算 Steam Deck 今年出货 500 万台，下滑约 75%。\n"
                    "- **【深层逻辑】**：存储成本上涨推高了消费硬件价格。\n"
                    "- **【后市/影响】**：存储周期波动会继续影响掌机定价。\n"
                    f"> 📰 来源：Wccftech（{art['link']}）"
                )
            elif aid == spacex_expected_id:
                art["tier"] = "brief"
                briefs["财经"].append(
                    f"<!-- article_id:{aid} -->\n"
                    "**•🎯 SpaceX 2 万亿美元仍进不了标普 500，最早 2027 年 6 月够格**  \n"
                    "SpaceX 估值已达 2 万亿美元、也已进入纳斯达克 100，但尚未达到连续四个季度盈利和 12 个月交易记录要求，最早 2027 年 6 月 12 日够格。"
                    "国内 QDII 指数基金想要获得 SpaceX 的被动敞口至少还要再等半年，眼下只能依据一级市场消息面交易。\n"
                    f"> 📰 来源：Yahoo Finance（{art['link']}）"
                )
            elif art.get("tier") == "headline":
                headlines.append(
                    f"<!-- article_id:{aid} -->\n"
                    f"**🔥 {art['title']}**\n"
                    "- **【核心事实】**：官方文件已披露最新进展。\n"
                    "- **【深层逻辑】**：属于公开常规披露。\n"
                    "- **【后市/影响】**：后续进展值得持续跟踪。\n"
                    f"> 📰 来源：{art['source']}（{art['link']}）"
                )
            else:
                briefs[art["category"]].append(
                    f"<!-- article_id:{aid} -->\n"
                    f"**• {art['title']}**  \n"
                    "官方文件披露最新数据。对相关板块具有直接参考意义。\n"
                    f"> 📰 来源：{art['source']}（{art['link']}）"
                )
        sections = ["## 🔥 今日头牌\n" + "\n\n".join(headlines)]
        for cat, heading in (("国际", "## 🌍 国际速览"), ("科技", "## 💻 科技与 AI 速览"), ("财经", "## 💰 财经速览")):
            if briefs[cat]:
                sections.append(f"{heading}\n" + "\n\n".join(briefs[cat]))
        return "\n\n".join(sections)

    monkeypatch.setattr(main, "summarize_with_deepseek", fake_summarize)

    # Critique judge flags SpaceX rule/scope error; reviser fixes SpaceX cleanly,
    # while Steam Deck reviser fails to remove the unsupported number (triggers kept_original).
    def fake_evaluate(_summary):
        return {
            "overall": 6,
            "status": "complete",
            "issues": [
                f"{spacex_expected_id} 把标普500四季度盈利门槛误写成连续四个季度盈利，且将标普500追踪基金限制越界扩大到全部国内QDII指数基金"
            ],
        }

    def fake_revise_item(block, card, issues):
        aid = card["article_id"]
        if aid == steam_expected_id:
            # Simulate failed rewrite that still keeps the unsupported 500 万台
            return block
        if aid == spacex_expected_id:
            return (
                f"<!-- article_id:{aid} -->\n"
                "**•🎯 SpaceX 估值 2 万亿美元暂未纳入标普 500，最早 2027 年 6 月具备资格**  \n"
                "SpaceX 估值 2 万亿美元且已纳入纳斯达克 100，但因标普未开放巨型 IPO 快速通道，仍未满足四季度盈利门槛及 12 个月交易记录要求，最早 2027 年 6 月 12 日才可能具备候选资格（并非必然入选）。"
                "仅跟踪标普 500 的被动产品（含对应国内 QDII）尚无法获得敞口，不代表所有跟踪纳斯达克 100 等指数的 QDII 基金均无配置。\n"
                f"> 📰 来源：Yahoo Finance（{SPACEX_ARTICLE['link']}）"
            )
        return block

    monkeypatch.setattr(critique, "evaluate_digest", fake_evaluate)
    monkeypatch.setattr(critique, "revise_evidence_item", fake_revise_item)

    main.main()

    assert len(delivered) == 1
    md = delivered[0]

    # (a) Steam Deck kept fulltext analysis (never degraded to headline-only),
    #     AND surfaced a conservative, source-attributed unverified-number warning.
    assert "原始来源快讯" not in md
    assert "存储成本上涨推高了消费硬件价格" in md
    assert "部分数据未通过原文自动核对，请以原始来源为准" in md

    # Quality JSON must truthfully report unsupported numbers and kept_original (never fake verified)
    q_path = tmp_path / "digests" / "quality" / "2026-12-27-AM.json"
    q_report = json.loads(q_path.read_text(encoding="utf-8"))
    assert q_report["items_with_unsupported_numbers"] == 1
    steam_q = next(row for row in q_report["items"] if row["article_id"] == steam_expected_id)
    assert steam_q["has_unsupported_numbers"] is True
    assert 5_000_000.0 in steam_q["unsupported_list"]
    rewrite_by_id = {row["article_id"]: row["status"] for row in q_report["rewrite"]["items"]}
    assert rewrite_by_id[steam_expected_id] == "kept_original"
    assert rewrite_by_id[spacex_expected_id] == "accepted"

    # (b) SpaceX brief item was repaired cleanly without losing brief format
    assert "连续四个季度盈利" not in md
    assert "国内 QDII 指数基金想要获得" not in md
    assert "四季度盈利门槛" in md
    assert "并非必然入选" in md
    assert "仅跟踪标普 500" in md

    # Positive fulltext controls remain intact without spurious unverified-number notices
    assert md.count("部分数据未通过原文自动核对") == 1
    # Unresolved kept_original item is excluded from topic amplification while clean articles remain
    assert len(topic_inputs) == 1
    assert steam_expected_id not in topic_inputs[0]
    assert spacex_expected_id in topic_inputs[0]


def test_headline_only_number_gets_conservative_notice_without_deleting_fulltext():
    with legacy_am_guardrails_scope(True):
        steam = dict(STEAM_DECK_ARTICLE)
        card = build_evidence_card(steam, "2026-12-27")
        steam["evidence_card"] = card
        steam["article_id"] = card["article_id"]
        steam["evidence_notice"] = "目前仅有单一可核对信源，后续待交叉验证。"

        draft = (
            "## 🔥 今日头牌\n"
            f"<!-- article_id:{card['article_id']} -->\n"
            "**🔥🎯 第三方估算 Steam Deck 2026 年销量下滑 75%**\n"
            "- **【核心事实】**：Boiling Steam 估算 2026 年销量约 20 万–34 万台，较上年下滑 75%。\n"
            "- **【深层逻辑】**：组件成本与供应变化为可能解释。\n"
            "- **【后市/影响】**：持续观察后续披露。\n"
            f"> 📰 来源：Wccftech（{steam['link']}）"
        )
        unresolved = main._attach_unverified_number_notices(draft, [steam], [card])
        assert unresolved == set()
        assert "仅见于来源标题" in steam["evidence_notice"]
        rendered = main._insert_evidence_notices(draft, [steam])
        assert "组件成本与供应变化为可能解释" in rendered
        assert "仅见于来源标题，未在正文核对，请以原始来源为准" in rendered
        # Notice itself must not introduce fake numeric claims into quality validation
        report = validate_main_digest_evidence(rendered, [card])
        assert report["items_with_unsupported_numbers"] == 0
        assert report["items_with_headline_only_numbers"] == 1


def _run_session_with_617_units(monkeypatch, workdir, *, hour: int, cross_cutoff: bool = False):
    """Run real main() offline with the same '新增617台。' counterexample in PM or AM."""
    real_datetime = dt.datetime
    clock = [real_datetime(2026, 12, 27, hour, 55 if cross_cutoff else 0, tzinfo=TZ)]

    class SessionClock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz else clock[0].replace(tzinfo=None)

    monkeypatch.chdir(workdir)
    monkeypatch.setenv("AM_MODE", "legacy")
    monkeypatch.setattr(main, "datetime", SessionClock)
    monkeypatch.setattr(storage, "datetime", SessionClock)
    monkeypatch.setattr(storage, "SENT_LOG_FILE", str(workdir / "sent_articles.json"))
    monkeypatch.setattr(main.sys, "argv", ["main.py"])

    articles_in = _positive_articles() + [
        {
            "title": "Shipping index rises 3.2% across Asia-Europe routes",
            "category": "国际",
            "source": "DW",
            "link": "https://example.com/probe/7",
            "published": "2026-12-27T08:00:00+00:00",
            "cluster_size": 2,
            "score": 7.5,
            "ai_score": 7.5,
            "ai_reason": "航运运价",
            "summary": "Official container freight index rose 3.2% this week.",
            "fulltext": "Official container freight index rose 3.2% this week.",
        },
        {
            "title": "Semiconductor equipment shipments grow 11% in Q4",
            "category": "科技",
            "source": "MIT Tech Review",
            "link": "https://example.com/probe/8",
            "published": "2026-12-27T08:30:00+00:00",
            "cluster_size": 2,
            "score": 7.4,
            "ai_score": 7.4,
            "ai_reason": "设备出货",
            "summary": "Industry association reported 11% growth in equipment shipments.",
            "fulltext": "Industry association reported 11% growth in equipment shipments.",
        },
    ]

    monkeypatch.setattr(main, "should_skip_session", lambda: False)
    monkeypatch.setattr(main, "load_sent_links", lambda: set())
    monkeypatch.setattr(main, "fetch_all_feeds", lambda **kw: [dict(a) for a in articles_in])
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
    monkeypatch.setattr(main, "SERVERCHAN_SENDKEY", "offline-key")
    monkeypatch.setattr(main, "push_to_telegram", lambda summary: False)
    monkeypatch.setattr(main, "send_failure_alert", lambda *a: None)

    eval_calls = []
    repair_calls = []
    topic_ids = []
    sent = []
    first_headline_id = []
    prompt_flags = []

    def fake_evaluate(summary):
        eval_calls.append(summary)
        return {"overall": 9, "issues": [], "status": "complete"}

    def fake_revise(block, card, issues):
        repair_calls.append((card["article_id"], list(issues)))
        return block

    monkeypatch.setattr(critique, "evaluate_digest", fake_evaluate)
    monkeypatch.setattr(critique, "revise_evidence_item", fake_revise)
    monkeypatch.setattr(
        main,
        "generate_topics",
        lambda arts, gaps: topic_ids.extend(a["article_id"] for a in arts) or "",
    )
    monkeypatch.setattr(main, "push_to_wechat", lambda summary, keys: sent.append(summary) or 1)

    def fake_summarize(articles):
        if cross_cutoff:
            # Advance clock past 16:00 mid-run to prove entry-time AM lock holds
            clock[0] = real_datetime(2026, 12, 27, 16, 5, tzinfo=TZ)
        prompt_flags.append("区分估算与官方实测" in ai._build_system_prompt(is_batch=True))
        heads, briefs = [], []
        replaced = False
        for art in articles:
            aid = art["article_id"]
            if art.get("tier") == "headline":
                fact = "官方发布最新数据。"
                if not replaced:
                    fact = "新增617台。"
                    replaced = True
                    first_headline_id.append(aid)
                heads.append(
                    f"<!-- article_id:{aid} -->\n**🔥 {art['title']}**\n"
                    f"- **【核心事实】**：{fact}\n"
                    "- **【深层逻辑】**：反映周期变化。\n"
                    "- **【后市/影响】**：持续观察后续披露。\n"
                    f"> 📰 来源：{art['source']}（{art['link']}）"
                )
            else:
                briefs.append(
                    f"<!-- article_id:{aid} -->\n**• {art['title']}**  \n"
                    "官方报告公布最新进展。对行业具参考意义。\n"
                    f"> 📰 来源：{art['source']}（{art['link']}）"
                )
        return "## 🔥 今日头牌\n" + "\n\n".join(heads) + "\n\n## 🌍 国际速览\n" + "\n\n".join(briefs)

    monkeypatch.setattr(main, "summarize_with_deepseek", fake_summarize)
    main.main()
    return {
        "eval_calls": len(eval_calls),
        "repair_calls": repair_calls,
        "topic_ids": topic_ids,
        "first_headline_id": first_headline_id[0],
        "sent": sent[0],
        "am_prompt_active": prompt_flags[0],
    }


def test_pm_counterexample_matches_baseline_while_am_triggers_guardrails_and_locks_across_1600(
    monkeypatch, tmp_path, block_network
):
    pm_dir = tmp_path / "pm"
    pm_dir.mkdir()
    pm = _run_session_with_617_units(monkeypatch, pm_dir, hour=20)

    # PM 20:00 matches baseline: no extra unit extraction, no repair, no reader warning, headline kept in topics
    assert pm["am_prompt_active"] is False
    assert pm["eval_calls"] == 1
    assert pm["repair_calls"] == []
    assert pm["first_headline_id"] in pm["topic_ids"]
    assert "新增617台。" in pm["sent"]
    assert "部分数据未通过原文自动核对" not in pm["sent"]
    pm_quality = json.loads((pm_dir / "digests" / "quality" / "2026-12-27-PM.json").read_text(encoding="utf-8"))
    assert pm_quality["items_with_unsupported_numbers"] == 0
    assert pm_quality["rewrite"]["triggered"] is False

    # Same input in legacy AM 08:00 triggers unit extraction, repair, conservative notice, and topic exclusion
    am_dir = tmp_path / "am"
    am_dir.mkdir()
    am = _run_session_with_617_units(monkeypatch, am_dir, hour=8)
    assert am["am_prompt_active"] is True
    assert am["eval_calls"] == 1
    assert len(am["repair_calls"]) == 1
    assert am["repair_calls"][0][0] == am["first_headline_id"]
    assert am["first_headline_id"] not in am["topic_ids"]
    assert "部分数据未通过原文自动核对，请以原始来源为准" in am["sent"]
    assert "反映周期变化。" in am["sent"]
    am_quality = json.loads((am_dir / "digests" / "quality" / "2026-12-27-AM.json").read_text(encoding="utf-8"))
    assert am_quality["items_with_unsupported_numbers"] == 1
    assert am_quality["rewrite"]["triggered"] is True
    assert am_quality["rewrite"]["items"] == [{"article_id": am["first_headline_id"], "status": "kept_original"}]

    # Entry-time lock: AM run starting at 15:55 and crossing 16:05 stays locked to AM guardrails
    cross_dir = tmp_path / "am_cross"
    cross_dir.mkdir()
    crossed = _run_session_with_617_units(monkeypatch, cross_dir, hour=15, cross_cutoff=True)
    assert crossed["am_prompt_active"] is True
    assert len(crossed["repair_calls"]) == 1
    assert crossed["first_headline_id"] not in crossed["topic_ids"]
    assert "部分数据未通过原文自动核对，请以原始来源为准" in crossed["sent"]


def test_pm_and_weekly_paths_remain_intact_offline(monkeypatch, tmp_path, block_network):
    real_datetime = dt.datetime
    pm_now = real_datetime(2026, 12, 27, 20, 0, tzinfo=TZ)

    class PmClock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return pm_now.astimezone(tz) if tz else pm_now.replace(tzinfo=None)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AM_MODE", "legacy")
    monkeypatch.setattr(main, "datetime", PmClock)
    monkeypatch.setattr(storage, "datetime", PmClock)
    monkeypatch.setattr(storage, "SENT_LOG_FILE", str(tmp_path / "sent_articles.json"))
    monkeypatch.setattr(main.sys, "argv", ["main.py"])

    positives = _positive_articles() + [
        {
            "title": "Shipping index rises 3.2% across Asia-Europe routes",
            "category": "国际",
            "source": "DW",
            "link": "https://example.com/pm/7",
            "published": "2026-12-27T08:00:00+00:00",
            "cluster_size": 2,
            "score": 7.5,
            "ai_score": 7.5,
            "ai_reason": "航运运价",
            "summary": "Official container freight index rose 3.2% this week.",
            "fulltext": "Official container freight index rose 3.2% this week.",
        },
        {
            "title": "Semiconductor equipment shipments grow 11% in Q4",
            "category": "科技",
            "source": "MIT Tech Review",
            "link": "https://example.com/pm/8",
            "published": "2026-12-27T08:30:00+00:00",
            "cluster_size": 2,
            "score": 7.4,
            "ai_score": 7.4,
            "ai_reason": "设备出货",
            "summary": "Industry association reported 11% growth in equipment shipments.",
            "fulltext": "Industry association reported 11% growth in equipment shipments.",
        },
    ]

    monkeypatch.setattr(main, "should_skip_session", lambda: False)
    monkeypatch.setattr(main, "load_sent_links", lambda: set())
    monkeypatch.setattr(main, "fetch_all_feeds", lambda **kw: positives)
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
    topic_inputs: list[list[str]] = []
    monkeypatch.setattr(
        main,
        "generate_topics",
        lambda arts, gaps: topic_inputs.append([a["article_id"] for a in arts]) or "",
    )
    monkeypatch.setattr(main, "SERVERCHAN_SENDKEY", "offline-key")
    monkeypatch.setattr(main, "push_to_telegram", lambda summary: False)
    monkeypatch.setattr(main, "send_failure_alert", lambda *a: None)
    monkeypatch.setattr(critique, "evaluate_digest", lambda _: {"overall": 9, "issues": [], "status": "complete"})

    pm_sent: list[str] = []
    monkeypatch.setattr(main, "push_to_wechat", lambda summary, keys: pm_sent.append(summary) or 1)

    def fake_pm_summarize(articles):
        heads, briefs = [], []
        for art in articles:
            aid = art["article_id"]
            if art.get("tier") == "headline":
                heads.append(
                    f"<!-- article_id:{aid} -->\n**🔥 {art['title']}**\n"
                    "- **【核心事实】**：官方发布最新数据。\n"
                    "- **【深层逻辑】**：反映周期变化。\n"
                    "- **【后市/影响】**：持续观察后续披露。\n"
                    f"> 📰 来源：{art['source']}（{art['link']}）"
                )
            else:
                briefs.append(
                    f"<!-- article_id:{aid} -->\n**• {art['title']}**  \n"
                    "官方报告公布最新进展。对行业具参考意义。\n"
                    f"> 📰 来源：{art['source']}（{art['link']}）"
                )
        return "## 🔥 今日头牌\n" + "\n\n".join(heads) + "\n\n## 🌍 国际速览\n" + "\n\n".join(briefs)

    monkeypatch.setattr(main, "summarize_with_deepseek", fake_pm_summarize)
    main.main()

    assert len(pm_sent) == 1
    assert "部分数据未通过原文自动核对" not in pm_sent[0]
    assert (tmp_path / "digests" / "2026-12-27-PM.md").exists()

    # Weekly review remains unaffected
    weekly_sent: list[str] = []
    monkeypatch.setattr(main, "build_weekly_review", lambda *a: "本周复盘正文")
    monkeypatch.setattr(main, "push_to_wechat", lambda summary, keys: weekly_sent.append(summary) or 1)
    main.run_weekly()
    assert weekly_sent == ["本周复盘正文"]
