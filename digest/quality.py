"""P2-D 证据优先的内容质量增强 - 质量观测与校验。"""

from __future__ import annotations

import html
import logging
import re
from collections import Counter
from urllib.parse import urlsplit
from .evidence import article_primary_source
from .numeric_evidence import card_number_evidence, numerical_claims, same_number
from .config import (
    EVIDENCE_VALIDATION_ENABLED,
    EVIDENCE_VALIDATION_MODE,
    UNSUPPORTED_NUMBER_THRESHOLD,
)

log = logging.getLogger(__name__)

ARTICLE_ID_RE = re.compile(r"(?m)^[ \t]*<!--\s*article_id:([^>\s]+)\s*-->[ \t]*\r?$")
SECTION_RE = re.compile(r"(?m)^[ \t]*##[ \t]+([^\r\n]+)")
SOURCE_LINE_RE = re.compile(r"(?m)^[ \t]*>[ \t]*📰[ \t]*来源[：:][^\r\n]*")
ANY_SOURCE_LINE_RE = re.compile(r"(?m)^[ \t]*(?:>[ \t]*|[-*][ \t]*)?📰[ \t]*来源[：:][^\r\n]*")
PLACEHOLDER_URL_RE = re.compile(r"[（(]\s*原文链接\s*[）)]")


def strip_source_lines(content: str) -> str:
    """Remove quoted or bare source lines before attaching a single canonical source."""
    lines = [line for line in content.splitlines() if not ANY_SOURCE_LINE_RE.fullmatch(line)]
    return "\n".join(lines).rstrip()


def is_empty_section_placeholder(line: str) -> bool:
    normalized = re.sub(r"[\s*（）()。.!！]", "", line).removeprefix("-")
    return normalized in {"无", "暂无"} or normalized.startswith("本批暂无")


def is_http_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.hostname) and not re.search(r"\s", url)
    except ValueError:
        return False


class DigestLayoutError(ValueError):
    """成稿结构损坏时阻止发送。"""


def validate_digest_layout(markdown_content: str, expected_article_ids: list[str] | None = None) -> None:
    """验证发送顺序和条目完整性；在移除内部 article_id 前运行。"""
    errors = []
    is_pyramid = bool(re.search(r"(?m)^##\s+(?:🔥 今日头牌|🌍 国际速览|💻 科技与 AI 速览|💰 财经速览)\b", markdown_content))
    if is_pyramid:
        ordered_sections = [
            "⏱️ 1 分钟看懂今天", "📊 今日选稿决策", "🔥 今日头牌",
            "🌍 国际速览", "💻 科技与 AI 速览", "💰 财经速览",
            "💡 信息差侦察", "🧬 生物前沿", "🔥 GitHub 热榜", "📡 信号监测",
            "🎬 今日自媒体选题", "编辑手记",
        ]
        required_sections: tuple[str, ...] = ()
    else:
        ordered_sections = [
            "⏱️ 1 分钟先读", "📊 今日选稿决策", "🌍 国际要闻", "💻 科技与 AI", "💰 财经市场",
            "💡 信息差侦察", "🧬 生物前沿", "🔥 GitHub 热榜", "📡 信号监测",
            "编辑手记", "🎬 今日自媒体选题",
        ]
        required_sections = ("🌍 国际要闻", "💻 科技与 AI", "💰 财经市场")
    positions = []
    for name in ordered_sections:
        if name == "编辑手记":
            matches = list(re.finditer(r"(?m)^(?:『编辑手记[^\n]*』|##\s+编辑手记[^\n]*)", markdown_content))
        else:
            matches = list(re.finditer(rf"(?m)^##\s+{re.escape(name)}[^\n]*$", markdown_content))
        if len(matches) > 1:
            errors.append(f"重复板块：{name}")
        if not matches and name in required_sections:
            errors.append(f"缺少板块：{name}")
        if matches:
            positions.append(matches[0].start())
    if positions != sorted(positions):
        errors.append("板块顺序错误")
    if re.search(r"自我审计|\{\{NEWS\}\}", markdown_content):
        errors.append("内部审计或占位符泄漏")
    if PLACEHOLDER_URL_RE.search(markdown_content):
        errors.append("存在未替换的原文链接占位符")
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
        # 确定每个条目的所属板块，金字塔速览条目不强制三段式。
        section_starts = [(m.start(), m.group(1).strip()) for m in SECTION_RE.finditer(markdown_content)]
        spans = main_item_spans(markdown_content)
        for item, (_, start, _) in zip(items, spans):
            content = item["content"]
            current_sec = ""
            for sec_pos, sec_name in section_starts:
                if sec_pos < start:
                    current_sec = sec_name
                else:
                    break
            is_brief_section = is_pyramid and current_sec != "🔥 今日头牌"
            if not is_brief_section and not all(label in content for label in ("【核心事实】", "【深层逻辑】", "【后市/影响】")):
                errors.append(f"新闻段落不完整：{item['article_id']}")
            if not re.search(r"(?m)^>\s*📰\s*来源[^\n]*https?://", content):
                errors.append(f"新闻来源缺失：{item['article_id']}")
    if errors:
        raise DigestLayoutError("；".join(errors))


def validate_digest_layout_contract(markdown_content: str, articles: list[dict]) -> dict:
    """Check the draft with its article IDs and measure the actual delivery text."""
    expected_urls = {article.get("article_id"): article_primary_source(article)[1] for article in articles}
    items = parse_main_items(markdown_content)
    missing_sources = []
    for item in items:
        article_id = item["article_id"]
        url = expected_urls.get(article_id)
        sources = SOURCE_LINE_RE.findall(item["content"])
        if len(sources) != 1 or (
            url and (not is_http_url(url) or not sources[0].rstrip().endswith((f"（{url}）", f"({url})")))
        ):
            missing_sources.append(article_id)

    sections = list(SECTION_RE.finditer(markdown_content))
    headers = [section.group(1).strip() for section in sections]
    empty_sections = []
    for index, section in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(markdown_content)
        body = strip_internal_article_ids(markdown_content[section.end():end]).strip()
        if not body or is_empty_section_placeholder(body.splitlines()[0]):
            empty_sections.append(headers[index])

    delivery = strip_internal_article_ids(markdown_content)
    utf8_bytes = len(delivery.encode("utf-8"))
    chinese_chars = len(re.findall(r"[\u3400-\u9fff]", delivery))
    return {
        "no_placeholder_url": not PLACEHOLDER_URL_RE.search(delivery),
        "all_sources_have_http_url": not missing_sources,
        "invalid_source_article_ids": missing_sources,
        "no_empty_section_filler": not empty_sections,
        "no_duplicate_section_headers": len(headers) == len(set(headers)),
        "chars": len(delivery),
        "chinese_chars": chinese_chars,
        "utf8_bytes": utf8_bytes,
        "within_chinese_char_goal": 3500 <= chinese_chars <= 4500,
        "within_serverchan_single_chunk": utf8_bytes <= 31000,
        "within_target_budget": utf8_bytes <= 18000,
        "within_mobile_goal": utf8_bytes <= 16_000,
    }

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
        clean_title = html.unescape(title[1])
        clean_source = html.unescape(source[1])
        replacements[aid] = (
            f"<!-- article_id:{aid} -->\n"
            f"- 📡 {clean_title}（{note}） · 来源：{clean_source} {source[2]}"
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
        claim_text = ANY_SOURCE_LINE_RE.sub("", content)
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
