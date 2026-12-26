"""scout.py — 信息差侦察兵 Agent（手写 ReAct 循环）。

LLM(大脑) + web_search(Exa→Tavily) + read_url(trafilatura) + ReAct(loop)
→ 最多 SCOUT_FINDINGS 条「低曝光高价值」发现，每条带：是什么/为何有价值/为何被低估/链接。

护栏（防烧钱/死循环）：
  · SCOUT_MAX_ROUNDS：最多循环轮数
  · SCOUT_MAX_TOOL_CALLS：工具调用总次数
  · SCOUT_TIMEOUT_S：总超时秒数（默认 180s）
  · JSON 解析失败 / 工具连续失败 → 优雅退出返回已有发现
  · SCOUT_ENABLED=False → 静默跳过
任何异常 → 返回 []，绝不拖垮主简报推送。
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .ai import _call_deepseek_once
from .config import (
    READER_PROFILE,
    SCOUT_ENABLED,
    SCOUT_FINDINGS,
    SCOUT_MAX_ROUNDS,
    SCOUT_MAX_TOOL_CALLS,
    SCOUT_MODEL,
    SCOUT_SALVAGE,
)
from .evidence import normalize_url
from .fetch import fetch_one_fulltext
from .search_provider import web_search

log = logging.getLogger(__name__)

SCOUT_TIMEOUT_S = 180  # 侦察兵单次运行总超时（秒）
SCOUT_MAX_AGE_HOURS = 48  # 只保留 48 小时内且发布时间明确的发现
_TOOL_FAIL_LIMIT = 3   # 工具连续失败超过此数 → 提前退出


# ──────────────────────────── 工具层 ────────────────────────────

def _parse_scout_published(raw: object) -> datetime | None:
    """把搜索结果中的 published 字段解析为 UTC datetime；未知或无效返回 None。"""
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    return None


def _filter_recent_findings(
    findings: list[dict],
    url_published: dict[str, object],
    *,
    now_utc: datetime | None = None,
    max_age_hours: float = SCOUT_MAX_AGE_HOURS,
) -> list[dict]:
    """仅保留搜索结果中发布时间明确且在最近 48 小时内的发现；无日期或过期一律丢弃。"""
    now = now_utc or datetime.now(timezone.utc)
    kept: list[dict] = []
    for finding in findings:
        url = (finding.get("url") or "").strip()
        raw_pub = url_published.get(url)
        if not raw_pub and url:
            raw_pub = url_published.get(normalize_url(url))
        pub_dt = _parse_scout_published(raw_pub)
        if pub_dt is None:
            log.info("侦察兵丢弃无发布时间发现：%s", url)
            continue
        age_hours = (now - pub_dt).total_seconds() / 3600
        if age_hours > max_age_hours or age_hours < -24:
            log.info("侦察兵丢弃过期发现（%.1fh）：%s", age_hours, url)
            continue
        kept.append(finding)
    return kept


def _tool_search(query: str, seen_published: dict[str, object] | None = None) -> str:
    """调 web_search，把结果格式化成 LLM 可读的文本，并记录每条 URL 的发布时间。"""
    results = web_search(query, num=6)
    if not results:
        return "【搜索结果为空，请尝试其他查询词或直接 finish】"
    lines = []
    for i, r in enumerate(results, 1):
        raw_url = (r.get("url") or "").strip()
        published = r.get("published", "")
        if seen_published is not None and raw_url and published:
            seen_published[raw_url] = published
            norm = normalize_url(raw_url)
            if norm:
                seen_published[norm] = published
        lines.append(
            f"{i}. 标题：{r['title']}\n"
            f"   URL：{r['url']}\n"
            f"   摘要：{r['snippet'][:200]}\n"
            f"   发布：{published}"
        )
    return "\n\n".join(lines)


def _tool_read(url: str) -> str:
    """用 trafilatura 抓 url 正文，返回前 800 字。"""
    art = {"link": url, "title": "", "source": "scout"}
    text = fetch_one_fulltext(art)
    if not text:
        return f"【无法抓取正文：{url}】"
    return text[:800]


# ──────────────────────────── ReAct 循环 ────────────────────────────

# RRR → 读者画像（READER_PROFILE，与 config.py 粗筛关键词共用同一份口味）
# NNN → 最多输出几条发现（SCOUT_FINDINGS）
# 两个占位符都在 _run_scout 里用 .replace 填入，避免 f-string 与 JSON 示例的花括号打架。
_SYSTEM_PROMPT = """你是一位信息差侦察兵，任务：为下面这位读者主动搜索并挖掘「主流大媒体还没放大、但有认知增量」的低曝光高价值内容。

【读者画像（你要替谁找信息差）】
RRR

【挖掘方向】（紧扣读者画像，越契合越好）
· 主流大媒体还没放大、但有认知增量的技术/产业/市场新动态
· 藏在小众博客/论文/论坛/一手公告里、值得关注的低曝光发现
· 与读者画像高度相关的硬核内容：游戏硬件、AI 编程与 Agent、前沿 CS，以及币圈/投资机会

【可用工具】每轮必须输出一个纯 JSON 动作（不要有任何其他文字）：
搜索：{"thought":"…","action":"search","args":{"query":"…"}}
读取：{"thought":"…","action":"read","args":{"url":"…"}}
完成：{"thought":"…","action":"finish","args":{"findings":[{"title":"…","why_valuable":"…","why_underreported":"…","url":"…"}]}}

【完成条件】发现至少 1 条（最多 NNN 条）有价值内容后输出 finish。若搜索无果也请 finish（findings 为空列表）。
【禁止幻觉】url 必须是搜索/读取中真实出现的链接，不要编造。"""


def _parse_action(text: str) -> dict | None:
    """从 LLM 输出中抠 JSON 动作，失败返回 None。"""
    text = re.sub(r"<think>[\s\S]*?</think>", "", text).strip()
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


# 保底挑选提示：放宽「低曝光」标准，从已搜到的真实结果里强挑最贴画像的 1 条。
_SALVAGE_PROMPT = """你已经搜了多轮，但没挑出任何「低曝光高价值」内容。现在放宽标准：
从你前面【搜索结果】里**真实出现过的链接**中，挑出对该读者画像最有价值的**恰好 1 条**（即便它不算特别冷门也行），按 finish 格式输出，findings 里只放这 1 条。
只有当前面搜索结果确实一条能用的都没有时，才输出 findings 为空列表。
严格只输出一个纯 JSON finish 动作，不要任何解释、前后缀或 markdown 代码块。"""


def _salvage_pick(system_prompt: str, history_lines: list[str],
                  start_ts: float) -> list[dict]:
    """保底挑选：放宽标准，从历史搜索结果里强挑 1 条。带反幻觉校验。
    任何失败 → 返回 []，不抛异常。
    """
    if time.time() - start_ts > SCOUT_TIMEOUT_S:
        log.warning("侦察兵保底挑选前已超时，跳过")
        return []

    user_prompt = "\n\n".join(history_lines + [_SALVAGE_PROMPT])
    try:
        data = _call_deepseek_once(system_prompt, user_prompt,
                                   max_tokens=1200, model=SCOUT_MODEL)
        llm_output = data["choices"][0]["message"]["content"]
    except Exception as e:
        log.warning(f"侦察兵保底挑选 LLM 调用失败：{e}")
        return []

    action = _parse_action(llm_output)
    if not action or action.get("action") != "finish":
        log.warning("侦察兵保底挑选未返回合法 finish 动作，放弃")
        return []

    # 反幻觉：放宽标准后更易编链接，挑中的 url 必须在历史搜索结果里真出现过
    history_blob = "\n".join(history_lines)
    picked: list[dict] = []
    for f in action.get("args", {}).get("findings", []):
        if not (isinstance(f, dict) and f.get("url") and f.get("title")):
            continue
        if f["url"] not in history_blob:
            log.warning(f"侦察兵保底跳过疑似编造链接：{f.get('url')}")
            continue
        picked.append({
            "title":            str(f.get("title", "")),
            "why_valuable":     str(f.get("why_valuable", "")),
            "why_underreported": str(f.get("why_underreported", "")),
            "url":              str(f.get("url", "")),
        })

    log.info(f"侦察兵保底挑选：补 {len(picked)} 条")
    return picked[:1]


def scout_for_gaps() -> list[dict]:
    """侦察兵入口。返回 [{title, why_valuable, why_underreported, url}, ...]，最多 SCOUT_FINDINGS 条。
    任何失败 → 返回 []，绝不抛异常。
    """
    if not SCOUT_ENABLED:
        log.info("ℹ️ 侦察兵已关闭（SCOUT_ENABLED=False），跳过")
        return []

    try:
        return _run_scout()
    except Exception as e:
        log.warning(f"⚠️ 侦察兵整体失败（{type(e).__name__}: {e}），已跳过")
        return []


def _run_scout() -> list[dict]:
    """内部 ReAct 循环，异常向上传递给 scout_for_gaps 捕获。"""
    start_ts = time.time()
    system_prompt = (
        _SYSTEM_PROMPT
        .replace("RRR", READER_PROFILE)
        .replace("NNN", str(SCOUT_FINDINGS))
    )

    # 对话历史：拍平成 user 消息的累积块，每轮追加 assistant 动作 + observation
    history_lines: list[str] = []
    history_lines.append("请开始侦察，逐步搜索并发现有价值的低曝光内容。")

    tool_call_count = 0
    consecutive_tool_fails = 0
    parse_fail_count = 0
    findings: list[dict] = []
    url_published: dict[str, object] = {}

    for round_i in range(1, SCOUT_MAX_ROUNDS + 1):
        # 超时检查
        if time.time() - start_ts > SCOUT_TIMEOUT_S:
            log.warning(f"⏱️ 侦察兵超时（>{SCOUT_TIMEOUT_S}s），用已有 {len(findings)} 条结果收尾")
            break

        # 快到上限时催 finish，防止模型一直探索不收尾
        rounds_left = SCOUT_MAX_ROUNDS - round_i
        if rounds_left == 1:
            history_lines.append(
                "⚠️ 还剩最后 2 轮，请在下一轮直接输出 finish 动作，"
                "把已找到的内容填入 findings（确实没有则用空列表）。"
            )
        elif rounds_left == 0:
            history_lines.append(
                "⚠️ 这是最后一轮，必须立即输出 finish 动作。"
            )

        user_prompt = "\n\n".join(history_lines)

        try:
            # 1800 而非 1000：finish 动作可能带多条中文 findings，1000 token 易截断成残缺 JSON
            data = _call_deepseek_once(system_prompt, user_prompt,
                                       max_tokens=1800, model=SCOUT_MODEL)
            llm_output = data["choices"][0]["message"]["content"]
        except Exception as e:
            log.warning(f"侦察兵第 {round_i} 轮 LLM 调用失败：{e}，提前退出")
            break

        history_lines.append(f"[助手动作 Round {round_i}]\n{llm_output}")

        action = _parse_action(llm_output)
        if action is None:
            parse_fail_count += 1
            # 记录原始输出，否则无法诊断模型到底吐了什么（之前的可观测性盲区）
            log.warning(
                f"侦察兵第 {round_i} 轮 JSON 解析失败（第 {parse_fail_count} 次）。"
                f"模型原始输出（前 300 字）：{llm_output[:300]!r}"
            )
            if parse_fail_count >= 2:
                log.warning("侦察兵连续 2 轮无法解析 JSON，提前退出")
                break
            # 给模型一次纠错机会，而非一次格式抖动就让整个信息差板块归零
            history_lines.append(
                "⚠️ 你上一条输出不是合法 JSON，无法解析。请严格只输出一个纯 JSON 动作对象"
                "（search / read / finish 三选一），不要任何解释、前后缀或 markdown 代码块。"
            )
            continue

        # 成功解析 → 重置失败计数（只惩罚「连续」失败）
        parse_fail_count = 0

        act_type = action.get("action", "")
        args = action.get("args", {})
        thought = action.get("thought", "")
        log.info(f"侦察兵 Round {round_i}: action={act_type}  thought={thought[:60]}")

        # ── finish ──────────────────────────────────
        if act_type == "finish":
            raw_findings = args.get("findings", [])
            for f in raw_findings:
                if isinstance(f, dict) and f.get("url") and f.get("title"):
                    findings.append({
                        "title":            str(f.get("title", "")),
                        "why_valuable":     str(f.get("why_valuable", "")),
                        "why_underreported": str(f.get("why_underreported", "")),
                        "url":              str(f.get("url", "")),
                    })
            findings = _filter_recent_findings(findings, url_published)
            log.info(f"侦察兵完成，时效过滤后保留 {len(findings)} 条")
            return findings[:SCOUT_FINDINGS]

        # ── search ──────────────────────────────────
        elif act_type == "search":
            if tool_call_count >= SCOUT_MAX_TOOL_CALLS:
                log.warning("侦察兵工具调用次数达上限，强制 finish")
                break
            query = args.get("query", "")
            tool_call_count += 1
            observation = _tool_search(query, seen_published=url_published)
            if observation.startswith("【搜索结果为空"):
                consecutive_tool_fails += 1
            else:
                consecutive_tool_fails = 0
            history_lines.append(f"[搜索结果 query={query!r}]\n{observation}")

        # ── read ────────────────────────────────────
        elif act_type == "read":
            if tool_call_count >= SCOUT_MAX_TOOL_CALLS:
                log.warning("侦察兵工具调用次数达上限，强制 finish")
                break
            url = args.get("url", "")
            tool_call_count += 1
            observation = _tool_read(url)
            if observation.startswith("【无法抓取"):
                consecutive_tool_fails += 1
            else:
                consecutive_tool_fails = 0
            history_lines.append(f"[页面正文 url={url!r}]\n{observation}")

        else:
            log.warning(f"侦察兵第 {round_i} 轮未知 action={act_type!r}，跳过")
            consecutive_tool_fails += 1

        # 连续工具失败上限
        if consecutive_tool_fails >= _TOOL_FAIL_LIMIT:
            log.warning(f"侦察兵连续工具失败 {consecutive_tool_fails} 次，提前退出")
            break

    # 不再调用保底挑选 LLM（SCOUT_SALVAGE 已停用），直接按 48h 时效过滤返回。
    findings = _filter_recent_findings(findings, url_published)
    return findings[:SCOUT_FINDINGS]
