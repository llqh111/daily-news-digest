"""topics.py — 每日自媒体选题生成（3 个，基于今日新闻 + 侦察兵发现）。

调 R1 生成 ## 🎬 今日自媒体选题，强调时效性 + 留住观众的钩子 + 质量保障。
失败返回空串，绝不中断主推送。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime

from .ai import _call_deepseek_once
from .config import TRIAGE_MODEL, TZ, TOPIC_PLATFORM

log = logging.getLogger(__name__)


def _build_topics_user_prompt(articles: list[dict], gaps: list[dict]) -> str:
    """构建选题生成的 user prompt。"""
    today_str = datetime.now(TZ).strftime("%Y年%m月%d日")
    lines = [f"今天是 {today_str}。请基于以下今日真实新闻和侦察发现，生成 3 个自媒体选题。\n"]

    if articles:
        lines.append("【今日精选新闻】")
        for i, art in enumerate(articles[:13], 1):
            reason = art.get("ai_reason", "")
            reason_str = f"（{reason}）" if reason else ""
            lines.append(f"{i}. [{art.get('category','')}] {art.get('title','')}{reason_str}")
            if art.get("summary"):
                lines.append(f"   {art['summary'][:100]}")
        lines.append("")

    if gaps:
        lines.append("【侦察兵发现（低曝光高价值内容）】")
        for i, g in enumerate(gaps, 1):
            lines.append(f"{i}. {g.get('title','')}")
            lines.append(f"   为何有价值：{g.get('why_valuable','')}")
            lines.append(f"   链接：{g.get('url','')}")
        lines.append("")

    return "\n".join(lines)


TOPICS_HEADING = "## 🎬 今日自媒体选题"
_TOPIC_CARD_RE = re.compile(
    r"^\d+[.、]\s+(\*\*[^*\n]+\*\*)\s*(?:——|—|–|-|[：:])\s*(.+?)\s*[（(]依据[：:]\s*([^）)]+)[）)]$"
)
_TOPICS_SYSTEM = """你是一位短视频/公众号内容策划专家。基于今日真实新闻，生成 3 个自媒体选题。

【平台口吻】{platform}

按以下格式输出，总共约 250 字，每条一行，基于素材中的真实短标题标明依据。
## 🎬 今日自媒体选题
1. **[高冲突感标题]** — 一句话切入点（依据：对应今日新闻短标题）
2. **[高冲突感标题]** — 一句话切入点（依据：对应今日新闻短标题）
3. **[高冲突感标题]** — 一句话切入点（依据：对应今日新闻短标题）

不要输出脚本大纲、额外说明、链接或代码块。标题需有冲突感、好奇心或利益点。"""


def generate_topics(articles: list[dict], gaps: list[dict]) -> str:
    """调 R1 生成 3 个自媒体选题。失败返回空串，绝不抛异常。"""
    if not articles and not gaps:
        return ""

    try:
        system_prompt = _TOPICS_SYSTEM.format(platform=TOPIC_PLATFORM)
        user_prompt = _build_topics_user_prompt(articles, gaps)

        data = _call_deepseek_once(system_prompt, user_prompt,
                                   max_tokens=800, model=TRIAGE_MODEL, thinking_enabled=False)
        content = data["choices"][0]["message"]["content"].strip()

        cards = []
        for line in content.splitlines():
            match = _TOPIC_CARD_RE.fullmatch(line.strip())
            if match:
                title, angle, basis = (part.strip() for part in match.groups())
                card = f"{title} — {angle}（依据：{basis}）"
                if angle and basis and "原文链接" not in card:
                    cards.append(card)
        if len(cards) != 3 or len(set(cards)) != 3:
            log.warning("自媒体选题未返回 3 条有效卡片，已跳过")
            return ""

        section = "\n".join(f"{index}. {card}" for index, card in enumerate(cards, 1))
        log.info("自媒体选题生成完成（%d 字）", len(section))
        return f"\n\n{TOPICS_HEADING}\n\n{section}"

    except Exception as e:
        log.warning(f"⚠️ 自媒体选题生成失败（{type(e).__name__}: {e}），已跳过")
        return ""
