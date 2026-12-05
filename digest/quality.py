"""P2-D 证据优先的内容质量增强 - 质量观测与校验。"""

from __future__ import annotations

import logging
import re
from collections import Counter
from .numeric_evidence import card_number_evidence, numerical_claims, same_number
from .config import (
    EVIDENCE_VALIDATION_ENABLED,
    EVIDENCE_VALIDATION_MODE,
    UNSUPPORTED_NUMBER_THRESHOLD,
)

log = logging.getLogger(__name__)


class DigestLayoutError(ValueError):
    """成稿结构损坏时阻止发送。"""


def validate_digest_layout(markdown_content: str, expected_article_ids: list[str] | None = None) -> None:
    """验证发送顺序和条目完整性；在移除内部 article_id 前运行。"""
    errors = []
    ordered_sections = [
        "⏱️ 1 分钟先读", "📊 今日选稿决策", "🌍 国际要闻", "💻 科技与 AI", "💰 财经市场",
        "💡 信息差侦察", "🧬 生物前沿", "🔥 GitHub 热榜", "📡 信号监测",
        "编辑手记", "🎬 今日自媒体选题",
    ]
    positions = []
    for name in ordered_sections:
        if name == "编辑手记":
            matches = list(re.finditer(r"(?m)^(?:『编辑手记[^\n]*』|##\s+编辑手记[^\n]*)", markdown_content))
        else:
            matches = list(re.finditer(rf"(?m)^##\s+{re.escape(name)}[^\n]*$", markdown_content))
        if len(matches) > 1:
            errors.append(f"重复板块：{name}")
        if not matches and name in ("🌍 国际要闻", "💻 科技与 AI", "💰 财经市场"):
            errors.append(f"缺少板块：{name}")
        if matches:
            positions.append(matches[0].start())
    if positions != sorted(positions):
        errors.append("板块顺序错误")
    if re.search(r"自我审计|\{\{NEWS\}\}", markdown_content):
        errors.append("内部审计或占位符泄漏")
    if len(re.findall(r"(?m)^\s*```", markdown_content)) % 2:
        errors.append("代码围栏未闭合")
    in_code = False
    for line in markdown_content.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
        elif in_code and (line.startswith("## ") or "<!-- article_id:" in line):
            errors.append("新闻正文被包进代码块")
            break
    if expected_article_ids is not None:
        items = parse_main_items(markdown_content)
        counts = Counter(item["article_id"] for item in items)
        if counts != Counter(expected_article_ids):
            errors.append("主新闻 article_id 缺失、重复或被替换")
        for item in items:
            content = item["content"]
            if not all(label in content for label in ("【核心事实】", "【深层逻辑】", "【后市/影响】")):
                errors.append(f"新闻段落不完整：{item['article_id']}")
            if not re.search(r"(?m)^>\s*📰\s*来源[^\n]*https?://", content):
                errors.append(f"新闻来源缺失：{item['article_id']}")
    if errors:
        raise DigestLayoutError("；".join(errors))

_ARTICLE_ID_COMMENT_RE = re.compile(r"^[ \t]*<!--\s*article_id:[^>]+-->\s*\r?\n?", re.MULTILINE)


def main_item_spans(markdown_content: str) -> list[tuple[str, int, int]]:
    """Bound blocks without swallowing section headings or the editorial."""
    markers = list(re.finditer(r"<!--\s*article_id:([^>\s]+)\s*-->", markdown_content))
    spans = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(markdown_content)
        boundary = re.search(r"(?m)^##\s|^『(?:编辑手记|今日导语)", markdown_content[marker.end():end])
        if boundary:
            end = marker.end() + boundary.start()
        spans.append((marker.group(1), marker.start(), end))
    return spans


def parse_main_items(markdown_content: str) -> list[dict]:
    return [{"article_id": aid, "content": markdown_content[start:end].split("-->", 1)[1].strip()}
            for aid, start, end in main_item_spans(markdown_content)]


def replace_main_items(markdown_content: str, replacements: dict[str, str]) -> str:
    """Replace selected blocks only; preserve every byte outside their spans."""
    for aid, start, end in reversed(main_item_spans(markdown_content)):
        if aid in replacements:
            markdown_content = markdown_content[:start] + replacements[aid].rstrip() + "\n\n" + markdown_content[end:]
    return markdown_content



_BRIEF_TITLE_RE = re.compile(
    r"(?m)^\*\*📡 (?:原始来源快讯|来源快讯（仅标题或摘要）)：(.+?)\*\*[ \t]*$"
)
_BRIEF_SOURCE_RE = re.compile(
    r"(?m)^>\s*📰\s*来源[：:][ \t]*([^\n]+?)（(https?://[^\s]+)）[ \t]*$"
)


def compact_source_briefs(markdown_content: str, articles: list[dict]) -> str:
    """Render only marked source briefs more compactly after layout/evidence checks."""
    brief_articles = {
        article["article_id"]: article
        for article in articles
        if article.get("summary_mode") in ("source_only", "evidence_brief")
    }
    replacements = {}
    for item in parse_main_items(markdown_content):
        aid = item["article_id"]
        article = brief_articles.get(aid)
        if article is None:
            continue
        title = _BRIEF_TITLE_RE.search(item["content"])
        source = _BRIEF_SOURCE_RE.search(item["content"])
        if not title or not source:
            continue  # Keep the validated block if its citation cannot be preserved.
        has_fulltext = (article.get("evidence_card") or {}).get("coverage", {}).get("has_fulltext")
        note = "未取得正文" if has_fulltext is False or article["summary_mode"] == "evidence_brief" else "仅据标题"
        replacements[aid] = (
            f"<!-- article_id:{aid} -->\n"
            f"- 📡 {title[1]}（{note}） · 来源：{source[1]} {source[2]}"
        )
    return replace_main_items(markdown_content, replacements)


def strip_internal_article_ids(markdown_content: str) -> str:
    """Remove internal article IDs before delivery."""
    return _ARTICLE_ID_COMMENT_RE.sub("", markdown_content)


def extract_and_normalize_numbers(text: str) -> list[float]:
    """Normalize supported bilingual quantities; compatibility API for callers."""
    return [claim["value"] for claim in numerical_claims(text)]


def validate_main_digest_evidence(markdown_content: str, evidence_cards: list[dict]) -> dict:
    """
    校验成稿中的事实与证据卡片的一致性。
    生成质量报告。
    """
    if not EVIDENCE_VALIDATION_ENABLED:
        return {}

    items = parse_main_items(markdown_content)
    card_map = {c["article_id"]: c for c in evidence_cards}

    report_items = []
    total_unsupported = 0
    missing_evidence = 0
    seen_ids = set()
    status_counts = Counter()
    limited_items = 0
    headline_only_items = 0

    for item in items:
        aid = item["article_id"]
        seen_ids.add(aid)
        content = item["content"]

        # 提取成稿数字
        claim_text = re.sub(r"(?m)^>\s*📰\s*来源[^\n]*", "", content)
        draft_claims = numerical_claims(claim_text)

        # 找对应的 card
        card = card_map.get(aid)
        if not card:
            missing_evidence += 1
            report_items.append({
                "article_id": aid,
                "has_unsupported_numbers": False,
                "unsupported_list": [],
                "error": "evidence_card_missing"
            })
            continue

        evidence = card_number_evidence(card)
        checks = []
        for claim in draft_claims:
            matches = [entry for entry in evidence if same_number(claim, entry)]
            substantive = [entry for entry in matches if entry.get("content_level") != "headline"]
            if substantive:
                status = "supported" if any(entry.get("origin") == "numbers" for entry in substantive) else "extraction_miss"
            else:
                status = "headline_only" if matches else "unsupported"
            status_counts[status] += 1
            checks.append({**claim, "status": status,
                           "evidence": [{k: entry.get(k) for k in ("text", "source_id", "content_level")} for entry in (substantive or matches)[:3]]})
        unsupported = [c["value"] for c in checks if c["status"] == "unsupported"]
        has_fulltext = card.get("coverage", {}).get("has_fulltext")
        if has_fulltext is False:
            limited_items += 1
        if any(c["status"] == "headline_only" for c in checks):
            headline_only_items += 1

        if len(unsupported) > UNSUPPORTED_NUMBER_THRESHOLD:
            total_unsupported += 1
            if EVIDENCE_VALIDATION_MODE == "enforce":
                log.warning(f"ENFORCE 阻断: 条目 {aid} 发现无证据支撑的数字: {unsupported}")

        report_items.append({
            "article_id": aid,
            "has_unsupported_numbers": len(unsupported) > 0,
            "unsupported_list": unsupported,
            "claim_checks": checks,
            "has_fulltext": has_fulltext,
        })

    unmatched_evidence_ids = sorted(set(card_map) - seen_ids)
    return {
        "schema_version": 2,
        "total_items": len(items),
        "items_without_fulltext": limited_items,
        "limited_evidence_ratio": limited_items / len(items) if items else 0.0,
        "items_with_headline_only_numbers": headline_only_items,
        "number_check_counts": dict(status_counts),
        "items_with_unsupported_numbers": total_unsupported,
        "items_with_missing_evidence": missing_evidence,
        "unmatched_evidence_ids": unmatched_evidence_ids,
        "validation_complete": not missing_evidence and not unmatched_evidence_ids,
        "unsupported_ratio": total_unsupported / len(items) if items else 0.0,
        "items": report_items
    }


def summarize_quality_window(reports: list[dict]) -> dict:
    """统计一定时间窗口内的质量报告。"""
    total = 0
    unsupported = 0

    for r in reports:
        total += r.get("total_items", 0)
        unsupported += r.get("items_with_unsupported_numbers", 0)

    versions = sorted({report.get("schema_version", 1) for report in reports})
    comparable = len(versions) <= 1
    return {
        "schema_versions": versions,
        "comparable": comparable,
        "window_reports": len(reports),
        "total_items": total,
        "total_unsupported": unsupported,
        "overall_unsupported_ratio": (unsupported / total if total else 0.0) if comparable else None
    }
