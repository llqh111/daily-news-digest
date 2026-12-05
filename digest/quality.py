"""P2-D 证据优先的内容质量增强 - 质量观测与校验。"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlsplit

from .config import (
    EVIDENCE_VALIDATION_ENABLED,
    EVIDENCE_VALIDATION_MODE,
    UNSUPPORTED_NUMBER_THRESHOLD,
)
from .factcheck import extract_numerical_claims
from .evidence import article_primary_source

log = logging.getLogger(__name__)

ARTICLE_ID_RE = re.compile(r"(?m)^[ \t]*<!--\s*article_id:([^>\s]+)\s*-->[ \t]*\r?$")
SECTION_RE = re.compile(r"(?m)^[ \t]*##[ \t]+([^\r\n]+)")
SOURCE_LINE_RE = re.compile(r"(?m)^[ \t]*>[ \t]*📰[ \t]*来源[：:][^\r\n]*")
PLACEHOLDER_URL_RE = re.compile(r"[（(]\s*原文链接\s*[）)]")


def is_empty_section_placeholder(line: str) -> bool:
    normalized = re.sub(r"[\s*（）()。.!！]", "", line).removeprefix("-")
    return normalized in {"无", "暂无"} or normalized.startswith("本批暂无")


def is_http_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.hostname) and not re.search(r"\s", url)
    except ValueError:
        return False


def parse_main_items(markdown_content: str) -> list[dict]:
    """
    从主新闻 Markdown 中提取每条新闻的 article_id 和正文内容。
    返回列表，每个元素形如 {"article_id": "...", "content": "..."}
    """
    parts = ARTICLE_ID_RE.split(markdown_content)
    return [
        {"article_id": article_id, "content": SECTION_RE.split(content, maxsplit=1)[0].strip()}
        for article_id, content in zip(parts[1::2], parts[2::2])
    ]



def strip_internal_article_ids(markdown_content: str) -> str:
    """Remove hidden IDs from the delivery text."""
    return re.sub(ARTICLE_ID_RE.pattern + r"\n?", "", markdown_content)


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


def extract_and_normalize_numbers(text: str) -> list[float]:
    """
    从文本提取数字并进行规范化，转成浮点数，方便进行比较。
    依赖 factcheck.extract_numerical_claims
    """
    claims = extract_numerical_claims(text)
    nums = []

    for c in claims:
        if c["type"] in ("数量", "金额", "百分比"):
            val_str = c["claim"]
            # 提取数字部分
            m = re.search(r"(\d+(?:\.\d+)?)", val_str.replace(",", ""))
            if m:
                try:
                    num_val = float(m.group(1))

                    # 处理量级
                    val_lower = val_str.lower()
                    if "billion" in val_lower or "十亿" in val_lower:
                        num_val *= 1e9
                    elif "million" in val_lower or "百万" in val_lower:
                        num_val *= 1e6
                    elif "trillion" in val_lower or "万亿" in val_lower:
                        num_val *= 1e12
                    elif "万" in val_lower:
                        num_val *= 1e4
                    elif "亿" in val_lower:
                        num_val *= 1e8

                    nums.append(num_val)
                except ValueError:
                    pass
    return nums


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

    for item in items:
        aid = item["article_id"]
        content = item["content"]

        # 提取成稿数字
        draft_nums = extract_and_normalize_numbers(content)

        # 找对应的 card
        card = card_map.get(aid)
        if not card:
            report_items.append({
                "article_id": aid,
                "has_unsupported_numbers": False,
                "unsupported_list": [],
                "error": "evidence_card_missing"
            })
            continue

        # 提取卡片数字
        evidence_num_texts = card.get("numbers", [])
        evidence_nums = []
        for text in evidence_num_texts:
            evidence_nums.extend(extract_and_normalize_numbers(text))

        # 比较
        unsupported = []
        for dnum in draft_nums:
            # 判断 dnum 是否在 evidence_nums 中（允许 1% 误差）
            found = False
            for enum in evidence_nums:
                if enum == 0 and dnum == 0:
                    found = True
                    break
                elif enum != 0 and abs(dnum - enum) / abs(enum) < 0.01:
                    found = True
                    break
            if not found:
                unsupported.append(dnum)

        if len(unsupported) > UNSUPPORTED_NUMBER_THRESHOLD:
            total_unsupported += 1
            if EVIDENCE_VALIDATION_MODE == "enforce":
                log.warning(f"ENFORCE 阻断: 条目 {aid} 发现无证据支撑的数字: {unsupported}")

        report_items.append({
            "article_id": aid,
            "has_unsupported_numbers": len(unsupported) > 0,
            "unsupported_list": unsupported
        })

    return {
        "total_items": len(items),
        "items_with_unsupported_numbers": total_unsupported,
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

    return {
        "window_reports": len(reports),
        "total_items": total,
        "total_unsupported": unsupported,
        "overall_unsupported_ratio": unsupported / total if total else 0.0
    }
