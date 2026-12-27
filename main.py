"""每日全球要闻推送 —— 入口脚本。

本文件刻意保持轻薄：只做"加载 .env → 主流程编排 → 异常告警"三件事。
所有业务逻辑都拆到 digest/ 包下，按职责分模块（详见 digest/__init__.py）。

为什么入口仍叫 main.py 而非 digest/cli.py：
README、.github/workflows/daily-digest.yml、运行.bat 等下游都写了
`python main.py`。重构最忌讳一次改多件事，入口点保持不变。

兼容性 re-export：
test_core.py / diagnose.py 仍可写 `from main import score_importance`
等旧调用方式。模块级 import 同时让 monkeypatch.setattr("main.requests.post", ...)
继续生效（requests 是 sys.modules 单例，patch 全局可见）。

⚠️ 字符串变量的 monkeypatch（如 TELEGRAM_BOT_TOKEN）必须 patch
   "digest.push.TELEGRAM_BOT_TOKEN" 才能影响真实行为，patch "main.X"
   只改 main 上的副本。test_core.py 中相关两处已更新。
"""

from __future__ import annotations

import argparse
import html
import os
import json
import logging
import re
import sys
import time  # 让 `main.time` 存在，支持 monkeypatch.setattr("main.time.sleep", ...)
import traceback
from datetime import datetime, timezone
from pathlib import Path

import requests  # 让 `main.requests` 存在，支持 monkeypatch.setattr("main.requests.*", ...)
from dotenv import load_dotenv

# ── 加载 .env（必须在 digest.* 模块顶层 os.getenv() 之前完成）──
load_dotenv()

# ═══════════════════════════════════════════════════
#  兼容性 re-export：保持旧 `from main import X` 可用
# ═══════════════════════════════════════════════════

from digest.config import (  # noqa: E402
    TZ,
    SENT_LOG_FILE,
    RSS_FEEDS,
    HIGH_SIGNAL_KEYWORDS,
    MEDIUM_SIGNAL_KEYWORDS,
    LOW_VALUE_KEYWORDS,
    PERSONAL_KEYWORDS,
    SOURCE_TRUST,
    CLICKBAIT_PATTERNS,
    TITLE_STOPWORDS,
    BATCH_SIZE,
    SCOUT_FINDINGS,
    SELECTION_TABLE_IN_BODY,
    _HIGH_SIGNAL_RE,
    _MEDIUM_SIGNAL_RE,
    _LOW_VALUE_RE,
    _PERSONAL_RE,
)
from digest.storage import (  # noqa: E402
    load_sent_links,
    save_sent_links,
    should_skip_session,
    load_recent_digests,
    save_digest_markdown,
    save_reps_sidecar,
    load_sent_github_repos,
    save_sent_github_repos,
)
from digest.scoring import (  # noqa: E402
    score_importance,
    title_keywords,
    extract_proper_nouns,
    same_story,
    cluster_and_boost,
    enforce_category_balance,
)
from digest.fetch import (  # noqa: E402
    parse_published,
    clean_html,
    _fetch_feed_content,
    fetch_all_feeds,
    fetch_one_fulltext,
    attach_fulltexts,
)
from digest.factcheck import (  # noqa: E402
    extract_numerical_claims,
    build_factcheck_notes,
    sanity_check_output,
)
from digest.ai import (  # noqa: E402
    apply_evidence_briefs,
    DEEPSEEK_API_KEY,
    EDITORIAL_HEADING,
    OVERVIEW_HEADING,
    _build_system_prompt,
    _articles_to_text,
    _call_deepseek_once,
    _log_sanity,
    summarize_with_deepseek,
    strip_audit_block,
)
from digest.triage import assign_article_tiers, ensure_main_news_coverage, triage_with_deepseek  # noqa: E402
from digest.critique import refine_digest  # noqa: E402
from digest.scout import scout_for_gaps  # noqa: E402
from digest.linkage import tag_progress  # noqa: E402
from digest.finalcheck import dedup_secondary, split_items, density_floor  # noqa: E402
from digest.backfill import backfill_reference_depth  # noqa: E402
from digest.bio import pick_bio_breakthrough  # noqa: E402
from digest.github import pick_github_trending  # noqa: E402
from digest.signals import SIGNALS_TOP_N, pick_signals  # noqa: E402
from digest.topics import generate_topics  # noqa: E402
from digest.evidence import build_evidence_cards, evidence_notice  # noqa: E402
from digest.numeric_evidence import legacy_am_guardrails_scope  # noqa: E402
from digest.events import save_active_events_overview, save_event_archive, update_event_archive  # noqa: E402
from digest.weekly import build_weekly_review, save_weekly_review  # noqa: E402
from digest.quality import (SOURCE_LINE_RE, compact_source_briefs, parse_main_items,  # noqa: E402
                            strip_internal_article_ids, validate_digest_layout,
                            validate_digest_layout_contract, validate_main_digest_evidence)
from digest.storage import (  # noqa: E402
    save_evidence_sidecar,
    save_quality_report,
    mark_artifact_bundle_status,
    prune_quality_artifacts
)
from digest.hermes_export import HermesExportError, export_run  # noqa: E402
from digest.hermes_intelligence_bundle import build_bundle  # noqa: E402
from digest.push import (  # noqa: E402
    SERVERCHAN_SENDKEY,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    log_push_volume,
    push_to_wechat,
    push_to_telegram,
    send_failure_alert,
    any_delivered,
    _send_alert_summary,
)

# ── 日志（与原 main.py 一致：root logger, INFO 级别）──
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════
#  渲染辅助函数（纯代码拼接，不经 AI，确保不被改写）
# ═══════════════════════════════════════════════════

def _prepend_selection_table(summary: str, articles: list[dict]) -> str:
    """在导语后、正文前插入 📊 今日选稿决策表。
    只有 triage 写回了 ai_score/ai_reason 的条目才会出现在表格里。"""
    scored = [a for a in articles if "ai_score" in a]
    if not scored:
        return summary

    rows = ["## 📊 今日选稿决策\n", "| # | 评分 | 标题 | 理由 |", "|---|------|------|------|"]
    for i, a in enumerate(scored, 1):
        title = a.get("title", "")[:40]
        score = a.get("ai_score", "")
        reason = a.get("ai_reason", "")
        rows.append(f"| {i} | {score} | {title} | {reason} |")
    table = "\n".join(rows) + "\n"
    log.info("今日选稿决策\n%s", table)
    if not SELECTION_TABLE_IN_BODY:
        return summary

    # 尝试插在「今日导语」段落之后（找第一个 ## 标题之前）
    first_section = re.search(r"(?m)^## ", summary)
    if first_section:
        position = first_section.start()
        return summary[:position] + "\n\n" + table + summary[position:]
    return table + "\n" + summary


_STANDALONE_SINGLE_SOURCE_RE = re.compile(
    r"^[ \t]*(?:>[ \t]*|[-*][ \t]*)?(?:\*\*)?[（(]?[ \t]*⚠\ufe0f?[ \t]*单一信源[ \t]*[）)]?(?:\*\*)?[。.！!]*[ \t]*$"
)


def _has_article_body(article: dict) -> bool:
    """判定条目是否已取得正文全文；无正文或 coverage.has_fulltext 为 False 一律视为无正文。"""
    card = article.get("evidence_card")
    if isinstance(card, dict) and "coverage" in card:
        if card["coverage"].get("has_fulltext") is False:
            return False
    return bool((article.get("fulltext") or "").strip())


def _filter_articles_with_body(articles: list[dict]) -> list[dict]:
    """成稿前丢弃无正文条目，避免输出『未取得正文』或仅标题快讯。"""
    kept = [a for a in articles if _has_article_body(a)]
    dropped = len(articles) - len(kept)
    if dropped:
        log.info("丢弃 %d 条无正文条目，剩余 %d 条进入成稿", dropped, len(kept))
    return kept


def _prepend_one_minute(summary: str, articles: list[dict]) -> str:
    """用已成稿的三条标题补齐缺失的手机首屏总览（优先覆盖国际/科技/财经）。"""
    if OVERVIEW_HEADING in summary.splitlines():
        return summary

    by_id = {item["article_id"]: item["content"] for item in parse_main_items(summary)}
    ranked = sorted(
        (a for a in articles if a.get("summary_mode") not in ("source_only", "evidence_brief")),
        key=lambda article: article.get("ai_score", article.get("score", 0)), reverse=True,
    )
    picked = []
    for category in ("国际", "科技", "财经"):
        candidate = next(
            (a for a in ranked if a.get("category") == category and a.get("article_id") in by_id),
            None,
        )
        if candidate:
            picked.append(candidate)
    for article in ranked:
        if len(picked) == 3:
            break
        if article not in picked and article.get("article_id") in by_id:
            picked.append(article)
    lines = []
    for article in picked:
        item = by_id.get(article.get("article_id"), "")
        title_match = re.search(r"(?m)^\*\*(.+?)\*\*[ \t]*$", item)
        title = title_match.group(1).strip() if title_match else (article.get("zh") or article.get("title", ""))
        title = html.unescape(title).strip()
        if title:
            lines.append(f"- **{title}**")
    if not lines:
        return summary
    return f"{OVERVIEW_HEADING}\n\n" + "\n".join(lines) + f"\n\n{summary.lstrip()}"


def _attach_unverified_number_notices(
    summary: str, articles: list[dict], evidence_cards: list[dict]
) -> set[str]:
    """当重写未消除无依据或仅标题数字时，保留正文并附加保守的原文核对提示。"""
    report = validate_main_digest_evidence(summary, evidence_cards)
    article_map = {a["article_id"]: a for a in articles if "article_id" in a}
    unresolved_ids: set[str] = set()
    for item in report.get("items", []):
        aid = item.get("article_id")
        article = article_map.get(aid)
        if not article or article.get("summary_mode") in ("source_only", "evidence_brief"):
            continue
        extra = ""
        if item.get("has_unsupported_numbers"):
            unresolved_ids.add(aid)
            extra = "部分数据未通过原文自动核对，请以原始来源为准。"
        elif any(c.get("status") == "headline_only" for c in item.get("claim_checks", [])):
            extra = "部分数字仅见于来源标题，未在正文核对，请以原始来源为准。"
        if not extra:
            continue
        existing = (article.get("evidence_notice") or "").strip()
        if not existing:
            article["evidence_notice"] = extra
        elif extra not in existing:
            article["evidence_notice"] = f"{existing.rstrip('。')}；{extra}"
    return unresolved_ids


def _insert_evidence_notices(summary: str, articles: list[dict]) -> str:
    """把证据提示放在对应来源旁，避免新闻标题落入 Markdown 引用块。"""
    notices = {article.get("article_id"): article.get("evidence_notice") for article in articles}
    for item in parse_main_items(summary):
        notice = notices.get(item["article_id"])
        if not notice:
            continue
        marker = f"<!-- article_id:{item['article_id']} -->"
        body = item["content"]
        cleaned = body
        if "单一" in notice and "信源" in notice:
            kept_lines = [line for line in cleaned.splitlines() if not _STANDALONE_SINGLE_SOURCE_RE.fullmatch(line)]
            cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept_lines)).strip()
        source = SOURCE_LINE_RE.search(cleaned)
        warning = f"> ⚠️ 证据提示：{notice}"
        if source:
            updated = cleaned[:source.start()] + warning + "  \n" + cleaned[source.start():]
            summary = summary.replace(f"{marker}\n{body}", f"{marker}\n{updated}", 1)
        else:
            updated = f"{warning}\n{cleaned}" if cleaned else warning
            if f"{marker}\n{body}" in summary:
                summary = summary.replace(f"{marker}\n{body}", f"{marker}\n{updated}", 1)
            else:
                summary = summary.replace(marker, f"{marker}\n{warning}\n", 1)
    return summary


def run_weekly() -> None:
    """Create and deliver the weekly review without fetching fresh RSS data."""
    now = datetime.now(TZ)
    weekly_path = Path.cwd() / "digests" / "weekly" / f"{now.strftime('%G-W%V')}.md"
    if weekly_path.exists():
        log.info("本周周报已送达，跳过重复执行")
        return
    summary = build_weekly_review(Path.cwd(), now)
    wechat_ok = 0
    if SERVERCHAN_SENDKEY:
        sendkeys = [key.strip() for key in SERVERCHAN_SENDKEY.split(",") if key.strip()]
        wechat_ok = push_to_wechat(summary, sendkeys)
    tg_ok = push_to_telegram(summary)
    if not any_delivered(wechat_ok, tg_ok):
        raise RuntimeError("周报所有推送渠道均失败，未保存周报归档")
    path = save_weekly_review(Path.cwd(), summary, now)
    log.info("周报已归档：%s", path)
    print(summary)


def _insert_before_editorial(summary: str, section: str) -> str:
    if not section:
        return summary
    section = section.strip().replace("\n\n", "\n", 1)
    for marker in (EDITORIAL_HEADING, "『编辑手记", "```自我审计", "## 编辑手记"):
        index = summary.find(marker)
        if index != -1:
            return f"{summary[:index].rstrip()}\n\n{section}\n\n{summary[index:]}"
    return f"{summary.rstrip()}\n\n{section}"


def _card_line(text: str | None) -> str:
    return " ".join(html.unescape(text or "").split())


def _format_publish_date(value: object) -> str:
    """把原始发布时间转为上海时区 YYYY-MM-DD；缺失或无法解析则返回空串。"""
    if value is None or value == "":
        return ""
    dt: datetime | None = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            return raw
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            dt = None
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ).strftime("%Y-%m-%d")


def _insert_gap_section(summary: str, gaps: list[dict]) -> str:
    if not gaps:
        return summary
    cards = []
    for index, gap in enumerate(gaps[:SCOUT_FINDINGS], 1):
        title = _card_line(gap.get("title"))
        why = _card_line(gap.get("why_valuable"))
        underreported = _card_line(gap.get("why_underreported"))
        detail = " ".join(filter(None, (why, underreported)))
        hook = f" — {detail}" if detail else ""
        url = f"\n🔗 {gap['url']}" if gap.get("url") else ""
        cards.append(f"**{index}. {title}**{hook}{url}")
    return _insert_before_editorial(summary, "\n\n".join(["## 💡 信息差侦察", *cards]))


def _insert_bio_section(summary: str, bio: dict | None) -> str:
    if not bio:
        return summary
    title = _card_line(bio.get("title"))
    detail = _card_line(bio.get("summary_zh"))
    publisher = _card_line(bio.get("source")) or "未知来源"
    pub_date = _format_publish_date(bio.get("published"))
    publisher_label = f"{publisher} · {pub_date}" if pub_date else publisher
    url = bio.get("url")
    source = f"{publisher_label}（{url}）" if url else publisher_label
    hook = f" — {detail}" if detail else ""
    return _insert_before_editorial(summary, f"## 🧬 生物前沿\n\n**{title}**{hook}\n> 📰 来源：{source}")


def _insert_github_section(summary: str, repos: list[dict] | None) -> str:
    if not repos:
        return summary
    cards = []
    for index, repo in enumerate(repos, 1):
        stars = repo.get("stargazers_count", 0)
        stars_label = f"{stars / 1000:.1f}k" if stars >= 1000 else str(stars)
        lang = f" · {repo['language']}" if repo.get("language") else ""
        badge = "🚀新晋" if repo.get("kind", "rising") == "rising" else "🏛️老牌"
        detail = _card_line(repo.get("description_zh"))
        hook = f" — {detail}" if detail else ""
        url = repo.get("url") or repo.get("html_url", "")
        cards.append(f"**{index}. {repo['full_name']}** ⭐ {stars_label}{lang} {badge}{hook}\n🔗 {url}")
    heading = f"## 🔥 GitHub 热榜 · 今日 {len(cards)} 选"
    return _insert_before_editorial(summary, "\n\n".join([heading, *cards]))


def _insert_signals_section(summary: str, signals: list[dict] | None) -> str:
    if not signals:
        return summary
    cards = []
    for index, signal in enumerate(signals[:SIGNALS_TOP_N], 1):
        title = _card_line(signal.get("title"))
        detail = _card_line(signal.get("summary_zh"))
        publisher = _card_line(signal.get("source"))
        pub_date = _format_publish_date(signal.get("published"))
        meta_parts = [part for part in (publisher, pub_date) if part]
        hook = f" — {detail}" if detail else ""
        source = f"（{' · '.join(meta_parts)}）" if meta_parts else ""
        url = f"\n🔗 {signal['url']}" if signal.get("url") else ""
        cards.append(f"**{index}. {title}**{hook}{source}{url}")
    return _insert_before_editorial(summary, "\n\n".join(["## 📡 信号监测", *cards]))


# ═══════════════════════════════════════════════════
#  主流程
# ═══════════════════════════════════════════════════

def main() -> None:
    parser = argparse.ArgumentParser(description="每日全球要闻推送")
    parser.add_argument("--force", action="store_true", help="强制执行，跳过去重检查")
    parser.add_argument("--weekly", action="store_true", help="只生成并推送周度变化复盘")
    parser.add_argument("--morning-only", action="store_true", help="仅在上海时间晨报时段运行，不转入晚报")
    args = parser.parse_args()

    # 让控制台输出统一走 UTF-8，遇到无法显示的字符（如 emoji）就替换而非崩溃。
    # 主要是兼容 Windows 默认的 GBK 终端；Linux/GitHub Actions 本就是 UTF-8，无副作用。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass  # 某些环境下流不支持 reconfigure，忽略即可

    mode = os.getenv("AM_MODE", "legacy")
    if mode not in ("legacy", "live", "shadow"):
        raise ValueError("invalid AM_MODE")
    if args.weekly and mode == "shadow":
        log.info("旁路模式不发送周报")
        return
    if args.weekly:
        run_weekly()
        return

    now_am = datetime.now(TZ)
    day = now_am.date().isoformat()
    is_am_session = 4 <= now_am.hour < 16
    if not is_am_session:
        if mode == "shadow" or args.morning_only:
            return
        mode = "legacy"
    is_legacy_am = mode == "legacy" and is_am_session
    receipt = Path("digests/meta") / (day + "-AM-receipt.json")
    if mode == "shadow":
        from digest.morning import generate
        generate(load_sent_links(), day, shadow=True)
        return
    if is_am_session and receipt.exists():
        log.info("已收到晨报送达回执，跳过发送")
        return
    morning = None
    # 同日同时段去重：防止多个 cron 触发导致重复推送
    if not args.force and should_skip_session():
        log.info("🎉 本次运行已跳过（同日同时段已完成推送）")
        return

    # 加载跨天推送记录，用于去重
    sent_links = load_sent_links()

    try:
        if mode == "live":
            from digest.morning import generate
            from digest.morning_budget import save
            morning = generate(sent_links, day, shadow=False)
            articles, repos = morning["articles"], morning["repos"]
            summary, final_quality_report = morning["summary"], morning["report"]
            event_payload = update_event_archive(articles, persist=False)
        else:
            with legacy_am_guardrails_scope(is_legacy_am):
                log.info("=" * 50)
                log.info("📡 开始抓取 RSS 新闻...")
                articles = [
                    a for a in fetch_all_feeds(skip_links=sent_links)
                    if a.get("source") != "GitHub Trending"
                ]
                log.info(f"共抓到 {len(articles)} 条有效新闻（已跳过 {len(sent_links)} 条历史已推送）")

                if not articles:
                    raise RuntimeError("没有抓到任何新闻——所有 RSS 源均无新内容或全部被过滤/去重跳过")

                log.info("🧠 R1 决策精选（triage）...")
                articles = triage_with_deepseek(articles)
                log.info(f"triage 后保留 {len(articles)} 条")
                ensure_main_news_coverage(articles)
                assign_article_tiers(articles)

                log.info("🔍 信息差侦察兵启动（scout）...")
                gaps = scout_for_gaps()
                log.info(f"侦察兵发现 {len(gaps)} 条低曝光内容")

                log.info("🧬 生物前沿单槽挑选（bio）...")
                bio = pick_bio_breakthrough()
                log.info("生物板块：" + ("已选中 1 条" if bio else "本期无"))

                log.info("🔥 GitHub 热榜挑选（github）...")
                repos = pick_github_trending()
                log.info("GitHub 板块：" + (f"已选 {len(repos)} 条" if repos else "本期无"))

                log.info("📡 信号监测（signals）...")
                signals = pick_signals()
                log.info("信号板块：" + (f"已选 {len(signals)} 条" if signals else "本期无"))

                log.info("📰 抓取精选新闻的正文全文（仅 triage 选中条目）...")
                attach_fulltexts(articles)

                # ── #3 所有来源的重要条目无全文时，搜同题全文源回填 ──
                log.info("📚 无全文条目回填（backfill）...")
                backfill_reference_depth(articles)

                # ── #1 跨期事件串联：给确定是「旧事进展」的条目打 progress_of 标记 ──
                log.info("📈 跨期事件串联（linkage）...")
                tag_progress(articles)

                # ── P2-A 证据提取：在生成提示词前，提取每条文章的结构化证据 ──
                log.info("📑 构建事实证据卡片 (evidence)...")
                build_evidence_cards(articles)
                articles = _filter_articles_with_body(articles)
                if not articles:
                    raise RuntimeError("所有精选新闻均未取得正文，取消成稿与推送")
                assign_article_tiers(articles)
                for article in articles:
                    article["evidence_notice"] = evidence_notice(article)
                # 成稿先使用本期事件上下文；只有送达成功才将它写入磁盘。
                event_payload = update_event_archive(articles, persist=False)

                log.info("🤖 调用 DeepSeek 生成中文简报...")
                summary = strip_audit_block(summarize_with_deepseek(articles))
                expected_article_ids = [article["article_id"] for article in articles]
                validate_digest_layout(summary, expected_article_ids)

                # ── 自评重写环：DeepSeek 给成稿打分，低于阈值带问题清单重写一次 ──
                # ── P2-E 质量校验：根据 evidence cards 发现无支撑数字并要求重写 ──
                log.info("📝 自评重写与事实幻觉校验 (critique & quality)...")
                evidence_cards = [a["evidence_card"] for a in articles if "evidence_card" in a]
                quality_report = validate_main_digest_evidence(summary, evidence_cards)
                source_only = any(article.get("summary_mode") == "source_only" for article in articles)
                rewrite_status = {}
                protected_ids = [a["article_id"] for a in articles if a.get("summary_mode") in ("source_only", "evidence_brief")]
                if not source_only and len(protected_ids) < len(articles):
                    summary = refine_digest(summary, quality_report=quality_report, evidence_cards=evidence_cards,
                                            telemetry=rewrite_status, protected_ids=protected_ids)
                else:
                    rewrite_status.update(status="skipped", reason="source_only_or_all_briefs", triggered=False)
                fallback_ids = {item["article_id"] for item in rewrite_status.get("items", [])
                                if item["status"] == "source_fallback"}
                for article in articles:
                    if article["article_id"] in fallback_ids and not _has_article_body(article):
                        article["summary_mode"] = "source_only"
                source_only = source_only or any(
                    article.get("summary_mode") == "source_only" for article in articles
                )
                summary = apply_evidence_briefs(summary, articles)
                # 重写后先清理内部审计，避免附加板块插入到审计或错误位置。
                summary = strip_audit_block(summary)
                validate_digest_layout(summary, expected_article_ids)

                # ── #4-A 信息密度地板（观察期：只记日志摸阈值，暂不改稿）──
                thin = density_floor([item for item in split_items(summary) if item["title"].startswith("🔥")])
                if thin:
                    log.info(f"密度地板：{len(thin)} 条点评偏薄 → {thin}")

                # ── #2 成稿近重复终检：以主新闻标题为基准，剔除 scout/bio 撞题条目 ──
                news_titles = [a["title"] for a in articles]
                gaps, bio = dedup_secondary(news_titles, gaps, bio)

                # ── 仅 legacy AM：重写后仍残留未核对数字时，保留全文分析并叠加保守的来源核对提示 ──
                unresolved_number_ids = (
                    _attach_unverified_number_notices(summary, articles, evidence_cards)
                    if is_legacy_am else set()
                )

                # ── 插入首屏总览与副板块卡片 ──
                summary = _prepend_one_minute(summary, articles)
                summary = _prepend_selection_table(summary, articles)
                summary = _insert_gap_section(summary, gaps)
                summary = _insert_bio_section(summary, bio)
                summary = _insert_github_section(summary, repos)
                summary = _insert_signals_section(summary, signals)
                # ── 追加自媒体选题 ──
                topic_articles = [
                    a for a in articles
                    if a.get("summary_mode") not in ("source_only", "evidence_brief")
                    and a.get("article_id") not in unresolved_number_ids
                ]
                if not topic_articles:
                    topic_articles = [a for a in articles if a.get("summary_mode") not in ("source_only", "evidence_brief")]
                if not source_only and topic_articles:
                    summary = _insert_before_editorial(summary, generate_topics(topic_articles, gaps))
                summary = _insert_evidence_notices(summary, articles)

                # ── 去除 AI 自我审计块（内部自检用，读者无需看到）──
                summary = strip_audit_block(summary)
                validate_digest_layout(summary, expected_article_ids)

                # ── 在最终成稿上重新生成质量报告用于持久化 ──
                final_quality_report = validate_main_digest_evidence(summary, evidence_cards)
                final_quality_report["rewrite"] = rewrite_status
                layout = validate_digest_layout_contract(summary, articles)
                final_quality_report["layout_contract"] = layout
                checks = (
                    "no_placeholder_url", "all_sources_have_http_url", "no_empty_section_filler",
                    "no_duplicate_section_headers", "within_serverchan_single_chunk", "within_target_budget",
                    "within_mobile_goal", "within_chinese_char_goal",
                )
                warnings = [check for check in checks if not layout[check]]
                log.info("成稿版式：%d 字（汉字 %d） / %d UTF-8 字节，契约告警：%s",
                         layout["chars"], layout["chinese_chars"], layout["utf8_bytes"],
                         "、".join(warnings) or "无")

                # article_id is an internal validation marker and must never reach readers.
                summary = strip_internal_article_ids(compact_source_briefs(summary, articles))
        log_push_volume(summary)

        # ── 多渠道推送 ──────────────────────────────────
        # Server酱（国内 → 微信）：GitHub Actions 海外 runner 可能被墙
        wechat_ok = 0
        if SERVERCHAN_SENDKEY:
            sendkeys = [k.strip() for k in SERVERCHAN_SENDKEY.split(",") if k.strip()]
            log.info(f"📲 推送到微信 Server酱（共 {len(sendkeys)} 人）...")
            try:
                wechat_ok = push_to_wechat(summary, sendkeys)
            except Exception as exc:
                log.warning("微信通道异常：%s", type(exc).__name__)
        else:
            log.info("📲 Server酱 未配置，跳过微信推送")

        # Telegram：海外 runner 直连，不受 GFW 影响
        try:
            tg_ok = push_to_telegram(summary)
        except Exception as exc:
            # 微信可能已经送达，备用通道异常不能阻断去重台账保存。
            log.warning("Telegram 通道异常：%s", type(exc).__name__)
            tg_ok = False

        # ── 送达判定 ──────────────────────────────────
        # 只有至少一个渠道成功送达，才保存去重记录；全部失败则抛错，
        # 触发失败告警且【不】保存——确保这批新闻下次还能重试，不被永久跳过。
        if not any_delivered(wechat_ok, tg_ok):
            raise RuntimeError(
                "所有推送渠道均失败（微信全部失败，Telegram 失败或未配置）——"
                "本次简报未送达，已跳过保存推送记录以便下次重试"
            )

        # 保存本次候选链接，跨天去重
        candidate_links = [a["link"] for a in articles if a.get("link")]
        if morning:
            save(receipt, dict(wechat=wechat_ok, telegram=tg_ok, time=datetime.now(TZ).isoformat()))
            final_quality_report["run"]["outcome"] = "delivered"
            candidate_links = morning["links"]
        save_sent_links(candidate_links)
        if morning and morning["history"] is not None:
            from digest.morning import HISTORY
            save(HISTORY, morning["history"])
        save_event_archive(event_payload)
        save_active_events_overview(event_payload)

        # 保存 GitHub 热榜去重记录（独立于新闻）
        if repos:
            save_sent_github_repos([r["full_name"] for r in repos])

        # 存档最终生成的简报
        save_digest_markdown(summary)
        # 存档本期 reps 的 sidecar（英文原标题），供下期跨期串联英↔英比对（#1）
        save_reps_sidecar(articles)

        # ── P2-C/D 存储 evidence sidecar 与质量报告 ──
        now = datetime.now(TZ)
        session = "AM" if 4 <= now.hour < 16 else "PM"
        run_key = now.strftime(f"%Y-%m-%d-{session}")

        evidence_ok = save_evidence_sidecar(articles)
        quality_ok = save_quality_report(final_quality_report)
        mark_artifact_bundle_status(run_key, evidence_ok, quality_ok)
        if evidence_ok and quality_ok:
            try:
                export_path = export_run(Path.cwd(), run_key)
                log.info("Hermes AI 情报导出完成: %s", export_path)
            except HermesExportError as exc:
                log.warning("HERMES_EXPORT_SKIPPED: %s", exc)
        try:
            bundle_path = build_bundle(Path.cwd())
            log.info("Hermes AI 情报汇总完成: %s", bundle_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            log.warning("HERMES_INTELLIGENCE_BUNDLE_SKIPPED: %s", exc)
        prune_quality_artifacts(now)

        log.info("=" * 50)
        log.info("🎉 全部完成！")

        # 打印摘要到日志（方便在 GitHub Actions 里查看）
        print("\n" + "=" * 50)
        print(summary)
        print("=" * 50)

    except Exception as e:
        # ── 失败告警：推送简短告警到所有可用通道 ──
        err_msg = f"{type(e).__name__}: {e}"
        log.error(f"💥 流水线失败: {err_msg}")
        log.error(traceback.format_exc())

        # 推断失败阶段
        stage_map = {
            "fetch_all_feeds": "RSS抓取",
            "triage_with_deepseek": "Flash决策精选",
            "ensure_main_news_coverage": "主新闻覆盖质检",
            "scout_for_gaps": "信息差侦察",
            "pick_bio_breakthrough": "生物前沿挑选",
            "pick_github_trending": "GitHub热榜",
            "pick_signals": "信号监测",
            "attach_fulltexts": "正文抓取",
            "backfill_reference_depth": "参考源回填",
            "tag_progress": "跨期事件串联",
            "summarize_with_deepseek": "DeepSeek AI总结",
            "refine_digest": "自评重写环",
            "dedup_secondary": "成稿近重复终检",
            "generate_topics": "自媒体选题生成",
            "push_to_wechat": "微信推送",
            "push_to_telegram": "Telegram推送",
            "save_sent_links": "记录保存",
        }
        stage = "未知环节"
        tb = traceback.format_exc()
        for func, label in stage_map.items():
            if func in tb:
                stage = label
                break

        try:
            if not (morning and receipt.exists()):
                send_failure_alert(err_msg, stage)
            else:
                log.error("晨报已送达，需修复归档，请勿重发")
        except Exception as alert_err:
            log.error(f"发送失败告警本身也失败了: {alert_err}")

        # 重新抛出，让 GitHub Actions 知道这次运行失败了
        raise


if __name__ == "__main__":
    main()
