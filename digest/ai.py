"""生成新闻条目，并按稿件 ID 确定性组装晨报。"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime

import requests

from .config import TZ, BATCH_SIZE, _PERSONAL_RE
from .evidence import article_primary_source, build_article_id
from .factcheck import build_factcheck_notes, sanity_check_output
from .quality import (
    ARTICLE_ID_RE,
    PLACEHOLDER_URL_RE,
    SECTION_RE,
    is_empty_section_placeholder as _is_empty_section_placeholder,
    is_http_url,
)
from .storage import load_recent_digests

log = logging.getLogger(__name__)

# 模块加载时一次性读取——保持与原 main.py 顶部行为一致
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")


OVERVIEW_HEADING = "## ⏱️ 1 分钟看懂今天"
EDITORIAL_HEADING = "## 编辑手记 / 今日看点"
HEADLINE_HEADING = "## 🔥 今日头牌"
BRIEF_HEADINGS = {"国际": "## 🌍 国际速览", "科技": "## 💻 科技与 AI 速览", "财经": "## 💰 财经速览"}
MOODS = ("🟢 风险偏好", "🟡 谨慎观望", "🔴 避险为主")

_TITLE_RE = re.compile(r"^\*\*(.+?)\*\*$")
_TITLE_PREFIX_RE = re.compile(r"^[\s•·*#\-★☆⭐\u200d\ufe0e\ufe0f\u2300-\u27bf\U0001f000-\U0001faff]+")
_MODEL_SOURCE_RE = re.compile(r"^(?:>\s*)?(?:📰\s*)?来源\s*[：:]")
_EDITORIAL_RE = re.compile(r"(?m)^[ \t]*(?:##[ \t]+编辑手记[^\n]*|『编辑手记[^』\n]*』)[ \t]*$")
_OVERVIEW_RE = re.compile(rf"(?m)^[ \t]*{re.escape(OVERVIEW_HEADING)}[ \t]*$")


def _resolve_article_source_line(article: dict) -> str:
    publisher, url = article_primary_source(article)
    return f"> 📰 来源：{publisher}（{url}）" if is_http_url(url) else f"> 📰 来源：{publisher}"


def _normalize_generated_items(raw_texts: list[str], articles: list[dict]) -> dict[str, str]:
    """只保留可追溯到选稿 ID 的文本，来源始终取自输入。"""
    by_id = {article["article_id"]: article for article in articles if article.get("article_id")}
    items = {}
    for raw_text in raw_texts:
        parts = ARTICLE_ID_RE.split(strip_audit_block(raw_text))
        for article_id, body in zip(parts[1::2], parts[2::2]):
            article = by_id.get(article_id)
            if article is None or article_id in items:
                continue
            lines: list[str] = []
            title = ""
            for raw_line in body.splitlines():
                line = PLACEHOLDER_URL_RE.sub("", raw_line.strip())
                if _MODEL_SOURCE_RE.match(line) and title and lines:
                    break
                if (
                    SECTION_RE.match(line) or _MODEL_SOURCE_RE.match(line)
                    or _is_empty_section_placeholder(line)
                    or line.startswith(("> ⚠️ 证据提示", "📖 深度", "📡 快讯", "```"))
                ):
                    continue
                heading = _TITLE_RE.fullmatch(line)
                if heading:
                    if title:  # 下一条漏了 ID，不能把它归给上一条。
                        break
                    title = _TITLE_PREFIX_RE.sub("", heading.group(1))
                elif title and line:
                    lines.append(line)
            if not title or not lines:
                continue
            marker = "🔥" if article.get("tier") == "headline" else "•"
            if _PERSONAL_RE.search(f"{article.get('title', '')} {article.get('summary', '')}"):
                marker += "🎯"
            elif article.get("progress_of") or (article.get("event") or {}).get("is_update"):
                marker += "📈"
            title_line = f"**{marker} {title}**"
            if article.get("tier") != "headline":
                title_line += "  "  # Markdown 强制换行，使快讯标题和正文各占一行。
            items[article_id] = "\n".join([
                f"<!-- article_id:{article_id} -->", title_line,
                *lines, _resolve_article_source_line(article),
            ])
    missing = by_id.keys() - items.keys()
    if missing:
        log.warning("跳过缺少有效 ID 或正文的 %d 条成稿：%s", len(missing), ", ".join(sorted(missing)))
    return items


def _assemble_pyramid_sections(item_map: dict[str, str], articles: list[dict]) -> str:
    sections: dict[str, list[str]] = {heading: [] for heading in (HEADLINE_HEADING, *BRIEF_HEADINGS.values())}
    ranked = sorted(articles, key=lambda article: article.get("ai_score", article.get("score", 0)), reverse=True)
    for article in ranked:
        item = item_map.get(article.get("article_id"))
        heading = HEADLINE_HEADING if article.get("tier") == "headline" else BRIEF_HEADINGS.get(article.get("category"))
        if item and heading:
            sections[heading].append(item)
    return "\n\n".join(heading + "\n" + "\n\n".join(items) for heading, items in sections.items() if items)


def _build_system_prompt(is_batch: bool = False) -> str:
    """条目由模型撰写，板块由程序根据选稿分配。"""
    base = (
        "你是一位中文国际、科技与财经新闻主编，编写适合手机阅读的每日晨报。"
        "素材来自海外信源，面向身处中国、关注出海供应链、PC 游戏/硬件和 AI 编程的读者。\n"
        "核心事实只来自已确认事实及对应原始来源；材料不足时仅依据标题和摘要谨慎表述，不补写未知细节。"
        "背景来源不能冒充原始来源。着重说明具体影响，分析和预测须标明判断属性。"
        "仅当事件确实相同才写旧事进展，交代此前、当前变化和意义。\n"
        "每条按输入标注的写法撰写。第一行原样复制 article_id 注释，第二行用 **中文标题**，不加星级或 emoji。"
        "末行用 > 📰 来源： 格式，使用本条素材给出的真实来源 URL；程序会校验并补全来源。没有 URL 就只写媒体名。\n"
        "【深度头牌】正文 200–260 字，证据充足时力争 240–260 字，用三段 Markdown 列表：\n"
        "- **【核心事实】**：1–2 句，最多 60 字。\n"
        "- **【深层逻辑】**：动机、博弈或多方立场差异，最多 100 字。\n"
        "- **【后市/影响】**：对中国市场或上述读者的具体影响，最多 100 字。\n"
        "【两句话快讯】正文只写两句，事实一句、直接影响或下一步看点一句，合计 80–110 字，"
        "证据充足时力争 100–110 字，不加小标题。\n"
        "逐条写全，按给定档位写。条目之间空一行，不输出分组标题、空板块、信息密度标签或额外证据提示。"
        "写完后在内部核对事实、进展和个人相关性，不输出审计过程。"
    )
    if is_batch:
        return base + "\n本批只写新闻条目，不写开头总览和结尾。"
    return base + "\n" + _editorial_instructions("将新闻条目放在总览和编辑手记之间。")


def _editorial_instructions(middle: str) -> str:
    return (
        f"以 {OVERVIEW_HEADING} 为首行，用 3–5 句讲明当天主线（约 260–320 字），最后另起一行市场情绪温度计，"
        f"从 {' / '.join(MOODS)} 中选一项原样输出。\n"
        f"{middle}\n"
        f"以 {EDITORIAL_HEADING} 引出最后 2–3 句前瞻（最多 150 字），写明接下来可验证的看点。"
        "总览和手记均不重复单条新闻原文，不添加链接、额外标题或诊断信息。"
    )


def _split_editorial(raw_text: str) -> tuple[str, str, str]:
    """截取模型的总览与手记，忽略夹带的其他板块和重复内容。"""
    text = strip_audit_block(raw_text)
    note_heading = _EDITORIAL_RE.search(text)
    if note_heading:
        intro, end = text[:note_heading.start()], text[note_heading.end():]
    else:
        intro, end = text, ""
    overview_heading = _OVERVIEW_RE.search(intro)
    overview = ""
    if overview_heading:
        prose = intro[overview_heading.end():].split("{{NEWS}}", 1)[0]
        prose = ARTICLE_ID_RE.split(prose, maxsplit=1)[0]
        prose = SECTION_RE.split(prose, maxsplit=1)[0].strip()
        lines = [line.strip() for line in prose.splitlines() if line.strip()]
        mood = next((mood for mood in MOODS if lines and mood in lines[-1]), "")
        if mood and len(lines) > 1:
            overview = f"{OVERVIEW_HEADING}\n\n" + "\n".join(lines[:-1]) + f"\n\n{mood}"
    note = SECTION_RE.split(ARTICLE_ID_RE.split(end, maxsplit=1)[0], maxsplit=1)[0].strip()
    note = PLACEHOLDER_URL_RE.sub("", note)
    if len(note) > 150:
        boundary = max(note.rfind(mark, 0, 150) for mark in "。！？")
        note = note[:boundary + 1] if boundary != -1 else note[:149].rstrip() + "…"
    editorial = f"{EDITORIAL_HEADING}\n\n{note}" if note else ""
    return PLACEHOLDER_URL_RE.sub("", overview), intro, editorial


def _articles_to_text(articles: list[dict]) -> str:
    """把文章列表转成发给 AI 的文本块。优先渲染 evidence_card。"""
    parts = []
    for i, art in enumerate(articles, 1):
        tier_label = "深度头牌" if art.get("tier") == "headline" else "两句话快讯"
        p = [f"{i}. [{tier_label}] [{art['category']}] {art['title']}"]
        p.append(f"   应使用的来源行: {_resolve_article_source_line(art)}")

        # Article ID 必须作为注释让 AI 原样输出
        if "article_id" in art:
            p.append(f"   内部ID(必须输出为注释): <!-- article_id:{art['article_id']} -->")

        cluster_size = art.get("cluster_size", 1)
        if cluster_size >= 2:
            p.append(f"   热度: 被 {cluster_size} 家媒体同时报道")

        cluster_titles = art.get("cluster_titles", [])
        if cluster_titles:
            p.append(f"   各家标题: {' / '.join(cluster_titles)}")

        # 个人雷达命中判断
        text_to_check = f"{art['title']} {art.get('summary', '')}".lower()
        hits = set(_PERSONAL_RE.findall(text_to_check))
        if hits:
            p.append(f"   🎯 个人雷达命中: {', '.join(hits)}")

        # 跨期事件串联
        po = art.get("progress_of")
        if po:
            p.append(
                f"   📈 此事曾于 {po['date']} 报道为「{po['prev_zh']}」，"
                f"请按\"进展\"写（此前→现在→变化意味着什么）"
            )

        event = art.get("event")
        if event:
            kind = "持续事件的新进展" if event.get("is_update") else "新建事件档案"
            p.append(
                f"   事件档案：{kind}，首见 {event.get('first_seen')}，"
                f"事件 ID {event.get('id')}。"
            )
            if event.get("open_questions"):
                p.append(f"   仍待观察：{' / '.join(event['open_questions'])}")

        # 优先渲染 evidence_card
        card = art.get("evidence_card")
        if card:
            # 渲染来源角色
            p.append("   来源角色：")
            for src in card.get("sources", []):
                role_zh = "原始消息" if src["role"] == "primary" else ("背景补充" if src["role"] == "context" else "其他佐证")
                p.append(f"   - {role_zh}: {src['publisher']} {src['url']}")

            # 渲染证据等级
            fulltext_status = "有全文" if card["coverage"]["has_fulltext"] else "仅摘要/标题"
            p.append(f"   证据等级：{fulltext_status}")

            # 渲染已确认事实
            confirmed_facts = card.get("confirmed_facts", [])
            if confirmed_facts:
                p.append("   已确认事实 (confirmed_facts)：")
                for fact in confirmed_facts:
                    p.append(f"   - {fact['text']}")
            else:
                p.append("   已确认事实 (confirmed_facts)：无提取到的核心事实，请严格根据标题/摘要谨慎描述")

            # 渲染事实锚点
            anchors = card.get("entities", []) + card.get("numbers", []) + card.get("dates", [])
            if anchors:
                p.append(f"   事实锚点：{' / '.join(anchors[:10])}")

            # 渲染 unknowns
            unknowns = card.get("unknowns", [])
            if unknowns:
                p.append(f"   材料未说明 (unknowns)：{' / '.join(unknowns)}")
        else:
            # 兼容模式
            fulltext = art.get("fulltext", "")
            if fulltext:
                p.append(f"   正文: {fulltext}")
                backfill_source = art.get("backfill_source") or (art.get("backfill") and art["backfill"].get("url"))
                if backfill_source:
                    p.append(
                        f"   ⚠️ 正文据 {backfill_source} 同题报道；"
                        f"原报道来源 {art['source']}（{art.get('link', '')}）"
                    )
            elif art.get("summary"):
                p.append(f"   摘要(仅导语，正文未抓到): {art['summary']}")
            p.append(f"   来源: {art['source']}")
            if art.get("link"):
                p.append(f"   原文链接: {art['link']}")

        parts.append("\n".join(p))
    return "\n\n".join(parts)


def _call_deepseek_once(system_prompt: str, user_prompt: str,
                        max_tokens: int = 8000,
                        model: str = "deepseek-v4-pro",
                        thinking_enabled: bool = True) -> dict:
    """单次调用 DeepSeek（流式 + 自动重试）。

    思考模式若只消耗在 ``reasoning_content`` 而没有最终 ``content``，会用
    非思考模式再试一次；非思考模式仍为空时视为调用失败。
    返回 {"choices": [{"message": {"content": ...}}], ...} 或抛异常。"""
    RETRYABLE = (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
    )
    MAX_RETRIES = 3

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(
                "https://api.deepseek.com/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "max_tokens": max_tokens,
                    # 这是服务端的流式开关；requests 的 stream=True 只控制客户端读取。
                    "stream": True,
                    # V4 思考模式开关（v4-flash/v4-pro 通用）。对于只返回推理而
                    # 未返回正文的响应，下一次会显式关闭思考模式重试。
                    "thinking": {
                        "type": "enabled" if thinking_enabled else "disabled"
                    },
                },
                timeout=(60, 300),
                stream=True,
            )
            try:
                resp.raise_for_status()
            except requests.exceptions.HTTPError as exc:
                # 保留 API 的失败原因，避免告警只剩 400/402；不回显密钥。
                try:
                    detail = resp.json().get("error", {}).get("message", "")
                except (ValueError, AttributeError, TypeError):
                    detail = ""
                if isinstance(detail, str) and detail:
                    detail = detail.replace(DEEPSEEK_API_KEY or "", "[redacted]") if DEEPSEEK_API_KEY else detail
                    exc.args = (f"{exc}: {detail[:500]}",)
                raise
            ct = resp.headers.get("Content-Type", "")

            # ── 兼容返回 application/json 的服务端响应。
            if "application/json" in ct:
                data = resp.json()
                content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                usage = data.get("usage", {"total_tokens": "?"})
                if content.strip():
                    return {
                        "choices": [{"message": {"content": content}}],
                        "usage": usage,
                    }
                return _retry_empty_final_content(
                    system_prompt, user_prompt, max_tokens, model,
                    thinking_enabled,
                )

            # ── 流式：手动拼接 SSE 流式响应
            chunks: list[str] = []
            for line in resp.iter_lines(decode_unicode=True):
                if not line:
                    continue
                if not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break
                try:
                    delta = json.loads(data_str)
                    choice = delta.get("choices", [{}])[0]
                    chunk_text = choice.get("delta", {}).get("content", "")
                    if chunk_text:
                        chunks.append(chunk_text)
                except Exception:
                    continue
            content = "".join(chunks)
            if content.strip():
                return {
                    "choices": [{"message": {"content": content}}],
                    "usage": {"total_tokens": "?"},
                }
            return _retry_empty_final_content(
                system_prompt, user_prompt, max_tokens, model,
                thinking_enabled,
            )
        except RETRYABLE as e:
            if attempt == MAX_RETRIES:
                raise
            wait = 5 * (2 ** (attempt - 1))
            log.warning(
                f"DeepSeek 第 {attempt}/{MAX_RETRIES} 次失败（{type(e).__name__}），"
                f"{wait}s 后重试..."
            )
            time.sleep(wait)


def _retry_empty_final_content(system_prompt: str, user_prompt: str,
                               max_tokens: int, model: str,
                               thinking_enabled: bool) -> dict:
    """对空最终正文做一次非思考模式重试，避免静默生成半份简报。"""
    if not thinking_enabled:
        raise RuntimeError("DeepSeek 返回空的最终正文")

    log.warning("DeepSeek 思考模式未返回最终正文，改用非思考模式重试一次")
    return _call_deepseek_once(
        system_prompt,
        user_prompt,
        max_tokens=max_tokens,
        model=model,
        thinking_enabled=False,
    )


def _log_sanity(content: str) -> None:
    """输出端轻量扫描：检测常见幻觉模式，在日志中提醒。"""
    warnings = sanity_check_output(content, require_audit=False)
    if warnings:
        log.warning(f"⚠️ 幻觉风险提示（{len(warnings)} 项）:")
        for w in warnings:
            log.warning(f"  {w}")


def summarize_with_deepseek(articles: list[dict]) -> str:
    """单批和分批共用条目清洗和确定性板块组装。"""
    if not DEEPSEEK_API_KEY:
        raise RuntimeError("❌ 没有设置 DEEPSEEK_API_KEY，请检查 .env 文件")
    if not articles:
        return ""

    today_str = datetime.now(TZ).strftime("%Y年%m月%d日 %A")
    recent_digests = load_recent_digests()
    for article in articles:
        if not article.get("article_id"):
            article["article_id"] = build_article_id(article)

    batches = [articles[i:i + BATCH_SIZE] for i in range(0, len(articles), BATCH_SIZE)]
    is_batch = len(batches) > 1
    log.info("发送 %d 条候选到 DeepSeek（%d 批）", len(articles), len(batches))
    item_map = {}
    overview = editorial = ""
    for index, batch in enumerate(batches, 1):
        factcheck_notes = build_factcheck_notes(batch)
        user_prompt = "\n\n".join(filter(None, [
            f"今天是 {today_str}。第 {index}/{len(batches)} 批，共 {len(batch)} 条。",
            recent_digests, _articles_to_text(batch), factcheck_notes,
        ]))
        data = _call_deepseek_once(_build_system_prompt(is_batch), user_prompt)
        raw_text = data["choices"][0]["message"]["content"]
        log.info("DeepSeek 第 %d 批返回 %d 字", index, len(raw_text))
        if not is_batch:
            overview, raw_text, editorial = _split_editorial(raw_text)
        item_map.update(_normalize_generated_items([raw_text], batch))

    all_news = _assemble_pyramid_sections(item_map, articles)
    if not all_news:
        raise RuntimeError("DeepSeek 成稿没有可追溯到选稿 ID 的主新闻")

    if is_batch:
        merge_prompt = _editorial_instructions("总览后单独输出 {{NEWS}}，由程序插入新闻正文。")
        try:
            data = _call_deepseek_once(merge_prompt, all_news)
            overview, _, editorial = _split_editorial(data["choices"][0]["message"]["content"])
        except Exception as exc:
            log.warning("生成总览与手记失败，将沿用已排好的正文：%s", exc)

    final = "\n\n".join(filter(None, (overview, all_news, editorial)))
    _log_sanity(final)
    return final


def strip_audit_block(text: str) -> str:
    """删除 AI 自我审计代码块，该块仅供 AI 内部自检，不应出现在推送内容里。"""
    return re.sub(r"```自我审计[\s\S]*?```", "", text).strip()
