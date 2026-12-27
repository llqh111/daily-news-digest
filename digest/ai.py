"""AI 层：prompt 构建 + DeepSeek 流式调用 + 分批合并。

为什么分批：单批喂太多条 → prompt 大 → 服务端流式超时掐断。
分批策略：每批独立写"新闻条目"（不含导语/编辑手记），最后合并阶段
让 AI 只写 JSON 导语+结语，新闻正文用代码拼接（避免 AI 漏抄）。
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

import requests

from .config import TZ, BATCH_SIZE, DEEPSEEK_MODEL, _PERSONAL_RE
from .evidence import article_primary_source, resolve_publisher_label
from .factcheck import build_factcheck_notes, sanity_check_output
from .numeric_evidence import legacy_am_guardrails_enabled, same_number
from .storage import load_recent_digests
from .quality import (
    ANY_SOURCE_LINE_RE,
    DigestLayoutError,
    PLACEHOLDER_URL_RE,
    is_http_url,
    parse_main_items,
    replace_main_items,
    strip_source_lines,
    validate_digest_layout,
)

log = logging.getLogger(__name__)

# 模块加载时一次性读取——保持与原 main.py 顶部行为一致
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

OVERVIEW_HEADING = "## ⏱️ 1 分钟看懂今天"
EDITORIAL_HEADING = "## 编辑手记 / 今日看点"
HEADLINE_HEADING = "## 🔥 今日头牌"
BRIEF_HEADINGS = {"国际": "## 🌍 国际速览", "科技": "## 💻 科技与 AI 速览", "财经": "## 💰 财经速览"}

_TITLE_RE = re.compile(r"^\*\*(.+?)\*\*[ \t]*$")
_TITLE_PREFIX_RE = re.compile(r"^[\s•·*#\-★☆⭐\u200d\ufe0e\ufe0f\u2300-\u27bf\U0001f000-\U0001faff]+")


def _format_card_publish_date(value: object) -> str:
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


def _resolve_article_source_line(article: dict) -> str:
    publisher, url = article_primary_source(article)
    return f"> 📰 来源：{_plain_source_text(publisher)}（{url}）" if is_http_url(url) else f"> 📰 来源：{_plain_source_text(publisher)}"


def _truncate_editorial(note: str, limit: int = 150) -> str:
    note = PLACEHOLDER_URL_RE.sub("", note).strip()
    if len(note) > limit:
        boundary = max(note.rfind(mark, 0, limit) for mark in "。！？")
        note = note[:boundary + 1] if boundary != -1 else note[:limit - 1].rstrip() + "…"
    return note


def _normalize_item_heading(content: str, article: dict) -> str:
    """清理标题堆砌的 emoji 噪点，按档位统一为最多 2 枚标识，并解码标题中的 HTML 实体。"""
    lines = content.splitlines()
    for idx, line in enumerate(lines):
        match = _TITLE_RE.fullmatch(line.strip())
        if match:
            raw_title = html.unescape(match.group(1))
            if not article.get("tier"):
                if raw_title != match.group(1):
                    lines[idx] = f"**{raw_title}**"
                break
            if raw_title.startswith("📡 "):
                if raw_title != match.group(1):
                    lines[idx] = f"**{raw_title}**"
                return "\n".join(lines)  # 保留原始来源快讯标题格式，供 compact_source_briefs 识别
            clean_title = _TITLE_PREFIX_RE.sub("", raw_title).strip() or raw_title.strip()
            marker = "🔥" if article.get("tier") == "headline" else "•"
            if _PERSONAL_RE.search(f"{article.get('title', '')} {article.get('summary', '')}"):
                marker += "🎯"
            elif article.get("progress_of") or (article.get("event") or {}).get("is_update"):
                marker += "📈"
            suffix = "  " if article.get("tier") != "headline" else ""
            lines[idx] = f"**{marker} {clean_title}**{suffix}"
            break
    return "\n".join(lines)


class DeepSeekContentRejected(requests.exceptions.HTTPError):
    """服务商内容审核拒绝；不得当作网络错误重试。"""


def _is_empty_section_placeholder(line: str) -> bool:
    """Discard model filler such as 'this batch has no candidate' before merging sections."""
    normalized = re.sub(r"[\s（）()。.!！]", "", line)
    return "本批暂无符合该板块的候选新闻" in normalized


def _build_system_prompt(is_batch: bool = False, *, am_guardrails: bool | None = None) -> str:
    """构建系统提示词。is_batch=True 时省略「导语」和「编辑手记」——仅写新闻条目。"""
    use_am = legacy_am_guardrails_enabled(am_guardrails)
    am_rules = (
        "· 区分估算与官方实测：第三方估算、模型推算或区间预测必须在标题与正文注明估算主体并保留区间与限定词，不得写成官方实测/实际出货，不要把宽区间强行浓缩为看似精确的单点中值。\n"
        "· 区分原始数据与二手转述及时间口径：二手转述引用早期研究或估算时，须注明原始来源与原文数据时间/截至口径，不得把转述文章发布时间冒充数据统计时间或全年定论。\n"
        "· 禁止因果夸大与仅标题数字入正文：不得把标题耸动归因或单一解释因素写成经证实的「主因/导致」，因果解释须标明为来源观点或可能因素；仅出现在标题而正文未核实的数字不得作为确认事实写入正文。\n"
        "· 严守指标口径、适用范围与资格边界：不得擅自改写、收紧或自行展开原文未逐条说明的规则与指标定义（例如原文仅提多季度盈利门槛/合规测试而未展开细则时，须保留原口径，不得自行曲解为「连续每季均须达标」或补充原文未给出的计算规则）；描述影响时严格限定于来源涉及的具体指数、产品或群体，不得越界扩大到全部同类基金或全市场，且不得与同条已陈述事实矛盾；必须区分「具备资格/最早可能时点」与「必然入选/落地」。\n"
        "· 禁止无依据的投资、交易或购物时机建议：【后市/影响】与快讯只分析传导机制、约束条件与观察变量，不得给出买入/卖出/观望/等降价再买/按消息面交易等无证据操作建议。\n"
        if use_am else ""
    )
    base = (
        "你是一位资深的中文财经科技新闻主编，每天为一位高知读者撰写深度『晨报』。\n"
        "你的风格像《财新》《FT中文网》：冷静专业，敢下判断、点出影响与看点，绝不做无观点的复述。\n"
        "\n"
        "【读者画像——决定什么对他重要、影响该往哪落】\n"
        "· 硬核 PC 游戏 / MOD 玩家：关注 Steam 与 Valve 动向、游戏引擎（Unreal/Unity）、显卡（RTX/Radeon/DLSS）与硬件价格。\n"
        "· 正在学 AI 编程：关注大模型发布、开源模型、AI 编程工具（Claude Code/Cursor/Copilot）、API 价格与本地部署。\n"
        "· 身处中国：所有国际/科技/财经事件都要主动评估「对中国市场、出海企业、国内供应链、本地玩家/开发者」的具体影响。\n"
        "\n"
        "【深度思考要求（在正式输出前的内部推理中完成）】\n"
        "1. 交叉比对：核对各篇素材之间的数据是否冲突，冲突时取多数或最权威来源并注明。\n"
        "2. 选稿已由上游完成：本次只负责写稿，不得再次筛选或删除条目。\n"
        "3. 连续性判断：对照我附上的「近期已报道事件清单」，判断今天哪些是旧事件的新进展。\n"
        "4. 本土化与个人相关性：评估每条对「中国」和「上述读者画像」的具体意义。\n"
        "\n"
        "【怎么用素材——这条最重要】\n"
        "· “核心事实”只能来自 `confirmed_facts` 和对应来源。\n"
        "· “深层逻辑”允许推断，但必须使用分析性措辞，不得伪装成来源结论。\n"
        "· `材料未说明` (unknowns) 中的内容不得自行补齐。\n"
        "· 同题补充来源只能作为背景，不得冒充原始来源。\n"
        "· 无全文条目必须收缩表述，不得输出精确引语或材料中不存在的细节。\n"
        f"{am_rules}"
        "· 看到「各家标题」列出多家媒体对同一事件的不同标题时：若措辞/归因/立场明显不同，在【深层逻辑】里点出\"谁在怎么说\"。\n"
        "· 看到「近期已报道」清单中出现过的事件：以「📈 进展」开头，一句话交代\"此前→现在→变化意味着什么\"，不要当新事件从头讲。仅当确为同一事件时才这样做，不确定就当新事件。\n"
        "· 看到「🎯 个人雷达命中」标记的条目：【后市/影响】必须落到对上述读者画像的具体影响（显卡价格、工具链变化、可上手的新东西、出海/合规影响），不许写泛泛的\"利好行业\"。\n"
        "\n"
        "【每条新闻的标记与格式】\n"
        "标题行（必须包含隐藏的 article_id 注释）：\n"
        "<!-- article_id:a1_0123456789abcdef01234567 -->\n"
        "**中文标题**（不加星级或多余 emoji，标识由程序统一补齐）\n"
        "若条目标注为【深度头牌】：严格保留三段小标题，总字数 200~260 字：\n"
        "- **【核心事实】**：1-2 句概括\"发生了什么\"及核心数据（60字内）。\n"
        "- **【深层逻辑】**：一针见血指出事件背后的动机/商业逻辑/争议点；多家框架不同处点出立场差异（100字内）。\n"
        "- **【后市/影响】**：主编判断。结合本土化视角与读者画像，点明对国内市场/出海产业/宏观/该读者的潜在影响（100字内）。\n"
        "若条目标注为【两句话快讯】：正文只写两句（一句核心事实 + 一句直接影响或看点），合计 80~110 字，不加三段小标题。\n"
        "末行来源（不可省略）：按素材给出的「应使用的来源行」原样输出，严禁写字面量「原文链接」。\n"
        "\n"
        "【硬性要求】\n"
        "· 输入的每个内部 ID 必须原样输出且只出现一次；不得省略、替换或新增 ID。\n"
        "· 全程中文，专有名词首次出现可附英文原名。\n"
        "· 三段式结构严格保持，点评要有信息增量和观点。\n"
        "· 每条「📰 来源」必须写明媒体名和原文链接，一条都不能省。\n"
        "· 仅单一来源的独家报道，在点评末尾注明「⚠️ 单一信源」。\n"
    )

    if is_batch:
        return (
            base
            + "\n【输出结构】用 Markdown 严格按以下三大板块分类输出新闻（即使某板块只有 1 条也**必须**写出该板块标题，三大标题缺一不可——它们是后端代码解析板块归属的唯一锚点）：\n"
              "## 🌍 国际要闻\n"
              "## 💻 科技与 AI\n"
              "## 💰 财经市场\n"
              "\n"
              "【任务】我会给你一批已确定入选的新闻。必须逐条全部写出，分类沿用输入分类。绝对不要输出今日导语、编辑手记等其他内容！\n"
        )
    else:
        return (
            base
            + "\n【输出结构】用 Markdown：\n"
              "1. 顶部『今日导语』（3-4 句）概括今天全球主线与基调，末尾加一行市场情绪温度计：🟢 风险偏好 / 🟡 谨慎观望 / 🔴 避险为主（三选一）。\n"
              "2. 分三组（哪组没料就省略）：## 🌍 国际要闻 / ## 💻 科技与 AI / ## 💰 财经市场\n"
              "3. 每条严格按【核心事实】【深层逻辑】【后市/影响】三段写。\n"
              "4. 结尾『编辑手记 / 今日看点』（3-5 句）串联脉络，给出前瞻或提醒。\n"
              "5. 最末加『自我审计』代码块，逐条回答：\n"
              "   - 有无编造未在素材中出现的数字/人名/引语？（应为\"无\"）\n"
              "   - 标 📈 进展的条目，是否确与「近期已报道」清单中同一事件？\n"
              "   - 标 🎯 个人雷达的条目，影响是否落到了读者画像的具体层面？\n"
              "\n"
              "【任务】我会给你一批已确定入选的新闻（已按重要性排序），请先在内部完成推理与事实审计，然后逐条全部写成今天的深度晨报，不得再次筛选。\n"
        )


def _articles_to_text(articles: list[dict], *, am_guardrails: bool | None = None) -> str:
    """把文章列表转成发给 AI 的文本块。优先渲染 evidence_card。"""
    use_am = legacy_am_guardrails_enabled(am_guardrails)
    parts = []
    for i, art in enumerate(articles, 1):
        tier_prefix = ""
        if art.get("tier") == "headline":
            tier_prefix = "[深度头牌] "
        elif art.get("tier") == "brief":
            tier_prefix = "[两句话快讯] "
        p = [f"{i}. {tier_prefix}[{art['category']}] {art['title']}"]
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

            if use_am:
                pub_date = _format_card_publish_date(card.get("published_at") or art.get("published"))
                if pub_date:
                    p.append(
                        f"   来源发布日期：{pub_date}（仅代表该来源发文时间，若文中转述更早研究/估算须保留原文数据时间口径）"
                    )

                num_ev = card.get("number_evidence") or []
                body_ev = [e for e in num_ev if e.get("content_level") != "headline"]
                headline_only_nums = []
                for entry in num_ev:
                    if entry.get("content_level") == "headline" and not any(same_number(entry, b) for b in body_ev):
                        if entry["text"] not in headline_only_nums:
                            headline_only_nums.append(entry["text"])
                if headline_only_nums:
                    p.append(
                        f"   仅见来源标题、正文未核实的数字（勿当作正文确认事实）：{' / '.join(headline_only_nums)}"
                    )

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
            notice = art.get("evidence_notice")
            if notice:
                p.append(f"   读者证据提示（必须原样保留）：⚠️ {notice}")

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
                        model: str = DEEPSEEK_MODEL,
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
    from .morning_budget import active
    budget = active.get()
    MAX_RETRIES = 1 if budget else 3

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
                    "stream": not budget,
                    # V4 思考模式开关（v4-flash/v4-pro 通用）。对于只返回推理而
                    # 未返回正文的响应，下一次会显式关闭思考模式重试。
                    "thinking": {
                        "type": "enabled" if thinking_enabled else "disabled"
                    },
                },
                timeout=budget.request() if budget else (60, 300),
                stream=not budget,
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
                    if getattr(resp, "status_code", None) == 400 and "content exists risk" in detail.lower():
                        if budget:
                            budget.rejected = True
                        raise DeepSeekContentRejected(str(exc), response=resp) from exc
                raise
            ct = resp.headers.get("Content-Type", "")

            # ── 兼容返回 application/json 的服务端响应。
            if "application/json" in ct:
                data = resp.json()
                try:
                    content = data["choices"][0]["message"]["content"]
                    if not isinstance(content, str):
                        raise TypeError("content must be a string")
                except (KeyError, IndexError, TypeError) as exc:
                    raise RuntimeError("DeepSeek 返回无效的正文数据结构") from exc
                usage = data.get("usage", {"total_tokens": "?"})
                if budget:
                    for field in ("prompt_tokens", "completion_tokens"):
                        budget.counts[field] += usage.get(field, 0)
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
                    if isinstance(chunk_text, str) and chunk_text:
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
    warnings = sanity_check_output(content)
    if warnings:
        log.warning(f"⚠️ 幻觉风险提示（{len(warnings)} 项）:")
        for w in warnings:
            log.warning(f"  {w}")


def summarize_with_deepseek(articles: list[dict]) -> str:
    """AI 服务无法成稿时提供来源快讯，不编造分析。"""
    try:
        return apply_evidence_briefs(_summarize_with_deepseek(articles), articles)
    except DeepSeekContentRejected:
        log.warning("DEEPSEEK_CONTENT_REJECTED: 改用原始来源快讯，跳过后续 AI 改写")
        reason = "部分素材未通过 AI 服务内容审核"
    except (requests.exceptions.RequestException, RuntimeError) as exc:
        log.warning("DEEPSEEK_UNAVAILABLE: %s，改用原始来源快讯", type(exc).__name__)
        reason = "AI 服务暂不可用"
    result = _render_source_digest(articles, reason=reason)
    for article in articles:
        article["summary_mode"] = "source_only"
    return result


def _render_source_digest(articles: list[dict], *, reason: str = "部分素材未通过 AI 服务内容审核") -> str:
    """保留选稿、来源和内部 ID；事实段仅引用来源标题，不生成推断。"""
    parts = [
        f"『今日导语』\n{reason}，本期改为原始来源快讯。"
        "以下保留来源原文标题（可能为英文）及链接，未生成 AI 分析。"
    ]
    for category, section in (("国际", "🌍 国际要闻"), ("科技", "💻 科技与 AI"), ("财经", "💰 财经市场")):
        parts.append(f"## {section}")
        for article in articles:
            if article["category"] != category:
                continue
            parts.append(_render_source_item(article))
    return "\n\n".join(parts)


def _plain_source_text(value: str) -> str:
    value = " ".join(html.unescape(value).split())
    return re.sub(r"([\\`*_{}\[\]])", r"\\\1", value)


def _article_has_fulltext(article: dict) -> bool:
    if (article.get("fulltext") or "").strip():
        return True
    return bool((article.get("evidence_card") or {}).get("coverage", {}).get("has_fulltext"))


def _render_source_item(article: dict) -> str:
    """只用上游选稿元数据构造一条标明局限的快讯。"""
    if not all(article.get(field) for field in ("title", "source", "link")):
        raise DigestLayoutError(f"条目 {article['article_id']} 缺少原始来源元数据，无法安全回退")
    title = _plain_source_text(article["title"])
    publisher = resolve_publisher_label(article["source"], article["link"])
    return (
        f"<!-- article_id:{article['article_id']} -->\n"
        f"**📡 原始来源快讯：{title}**\n"
        f"- **【核心事实】**：来源原文标题：{title}。\n"
        "- **【深层逻辑】**：本条未生成 AI 分析，请阅读原文了解报道背景。\n"
        "- **【后市/影响】**：本条不作影响判断。\n"
        f"> 📰 来源：{_plain_source_text(publisher)}（{article['link']}）"
    )


def apply_evidence_briefs(summary: str, articles: list[dict]) -> str:
    """No fulltext means an attributed bulletin, never a three-paragraph inference."""
    replacements = {}
    for article in articles:
        card = article.get("evidence_card", {})
        if article.get("summary_mode") == "source_only" or card.get("coverage", {}).get("has_fulltext") is not False:
            continue
        article["summary_mode"] = "evidence_brief"
        replacements[article["article_id"]] = _render_source_item(article).replace(
            "原始来源快讯：", "来源快讯（仅标题或摘要）：")
    if not replacements:
        return summary
    summary = replace_main_items(summary, replacements)
    # A generated lead/editorial may have amplified the discarded thin analysis.
    first_section = re.search(r"(?m)^##\s", summary)
    if first_section:
        summary = summary[first_section.start():]
    return re.split(r"(?m)^(?:『编辑手记[^\n]*』|##\s+编辑手记[^\n]*)", summary, maxsplit=1)[0].rstrip()


def _repair_batch_output(text: str, articles: list[dict]) -> str:
    """由原始选稿数据提供来源；损坏正文补写一次，失败时回退来源快讯。"""
    parsed = parse_main_items(strip_audit_block(text))
    grouped: dict[str, list[str]] = {}
    for item in parsed:
        grouped.setdefault(item["article_id"], []).append(item["content"])
    is_pyramid = any(article.get("tier") for article in articles)
    sections = {"国际": "🌍 国际要闻", "科技": "💻 科技与 AI", "财经": "💰 财经市场"}
    rendered = {category: [] for category in sections}
    pyramid_rendered: dict[str, list[str]] = {
        heading: [] for heading in (HEADLINE_HEADING, *BRIEF_HEADINGS.values())
    }

    def checked_block(article: dict, candidates: list[str]) -> str:
        aid = article["article_id"]
        if len(candidates) != 1:
            raise DigestLayoutError(f"条目 {aid} 缺失或重复")
        content = re.split(r"(?m)^(?:『(?:今日导语|编辑手记)[^\n]*』|##\s+编辑手记[^\n]*)", candidates[0], maxsplit=1)[0].strip()
        content = PLACEHOLDER_URL_RE.sub("", content)
        content = _normalize_item_heading(content, article)
        source_line = _resolve_article_source_line(article)
        if article.get("source") or article.get("link") or (article.get("evidence_card") or {}).get("sources"):
            # Citation provenance belongs to the selected article, never the model.
            content = strip_source_lines(content)
            content += f"\n{source_line}"
        block = f"<!-- article_id:{aid} -->\n{content}"
        if is_pyramid:
            sec_heading = HEADLINE_HEADING if article.get("tier") == "headline" else BRIEF_HEADINGS.get(article["category"], "## 🌍 国际速览")
            validate_digest_layout(f"{sec_heading}\n{block}", [aid])
        else:
            scaffold = "\n\n".join(f"## {section}" for section in sections.values())
            validate_digest_layout(scaffold + "\n" + block, [aid])
        _, expected_url = article_primary_source(article)
        source_lines = re.findall(r"(?m)^>\s*📰\s*来源[^\n]*", block)
        if expected_url and not re.search(re.escape(expected_url) + r"(?=[）)\s]|$)", "\n".join(source_lines)):
            raise DigestLayoutError(f"条目 {aid} 来源链接被替换")
        return block

    def _preserve_fulltext_block(
        article: dict,
        original_candidates: list[str],
        repaired_items: list[dict],
        repair_raw: str,
    ) -> str | None:
        if not _article_has_fulltext(article):
            return None
        aid = article["article_id"]
        pool: list[str] = []
        for item in repaired_items:
            if item.get("article_id") == aid and (item.get("content") or "").strip():
                pool.append(item["content"])
        pool.extend(c for c in original_candidates if (c or "").strip())
        if repair_raw and len(repair_raw.strip()) >= 20 and "没有新闻正文" not in repair_raw:
            pool.append(re.sub(r"<!--\s*article_id:[^>]+-->", "", repair_raw).strip())
        source_line = _resolve_article_source_line(article)
        is_brief = is_pyramid and article.get("tier") != "headline"
        for raw_candidate in pool:
            content = re.split(
                r"(?m)^(?:『(?:今日导语|编辑手记)[^\n]*』|##\s+编辑手记[^\n]*)",
                strip_audit_block(raw_candidate),
                maxsplit=1,
            )[0].strip()
            content = PLACEHOLDER_URL_RE.sub("", content)
            content = content.replace("{{NEWS}}", "")
            content = re.sub(r"(?m)^[ \t]*```[^\n]*\n?", "", content)
            content = re.sub(r"(?m)^[ \t]*##[ \t]+", "", content)
            content = strip_source_lines(content).strip()
            if not content:
                continue
            if not any(_TITLE_RE.fullmatch(line.strip()) for line in content.splitlines()):
                fallback_title = _plain_source_text(article.get("zh") or article.get("title") or "")
                if fallback_title:
                    content = f"**{fallback_title}**\n{content}"
            content = _normalize_item_heading(content, article)
            if not is_brief:
                for label in ("【核心事实】", "【深层逻辑】", "【后市/影响】"):
                    if label not in content:
                        content += f"\n- **{label}**：详见上文分析。"
            content = f"{content.rstrip()}\n{source_line}"
            block = f"<!-- article_id:{aid} -->\n{content}"
            try:
                if is_pyramid:
                    sec_heading = HEADLINE_HEADING if article.get("tier") == "headline" else BRIEF_HEADINGS.get(article["category"], "## 🌍 国际速览")
                    validate_digest_layout(f"{sec_heading}\n{block}", [aid])
                else:
                    scaffold = "\n\n".join(f"## {section}" for section in sections.values())
                    validate_digest_layout(scaffold + "\n" + block, [aid])
                return block
            except DigestLayoutError:
                continue
        return None

    ranked = (
        sorted(articles, key=lambda a: a.get("ai_score", a.get("score", 0)), reverse=True)
        if is_pyramid else articles
    )
    for article in ranked:
        aid = article["article_id"]
        original_candidates = grouped.get(aid, [])
        try:
            block = checked_block(article, original_candidates)
        except DigestLayoutError as exc:
            log.warning("补写不完整条目 %s：%s", aid, exc)
            tier_hint = "两句话快讯（事实+影响）" if article.get("tier") == "brief" else "三段正文"
            prompt = (
                f"只写以下这一条已入选新闻，保留内部 ID、{tier_hint}及原始来源链接。"
                "不要筛选，不写导语或手记。\n" + _articles_to_text([article])
            )
            repaired: list[dict] = []
            repair_raw = ""
            try:
                reply = _call_deepseek_once(
                    _build_system_prompt(is_batch=True), prompt,
                    max_tokens=4000, thinking_enabled=False,
                )
                repair_raw = strip_audit_block(reply["choices"][0]["message"]["content"]).strip()
                repaired = parse_main_items(repair_raw)
                if len(repaired) != 1 or repaired[0]["article_id"] != aid:
                    raise DigestLayoutError(f"补写后条目 {aid} 的 ID 仍不完整")
                block = checked_block(article, [repaired[0]["content"]])
            except DeepSeekContentRejected:
                raise
            except (DigestLayoutError, requests.exceptions.RequestException, RuntimeError) as repair_exc:
                preserved = _preserve_fulltext_block(article, original_candidates, repaired, repair_raw)
                if preserved is not None:
                    log.warning("条目 %s 补写失败但已有全文，保留原分析：%s", aid, repair_exc)
                    block = preserved
                else:
                    if not isinstance(repair_exc, DigestLayoutError):
                        raise
                    log.warning("条目 %s 补写仍不完整，改用原始来源快讯：%s", aid, repair_exc)
                    block = _render_source_item(article)
                    article["summary_mode"] = "source_only"
        if is_pyramid:
            heading = HEADLINE_HEADING if article.get("tier") == "headline" else BRIEF_HEADINGS.get(article["category"])
            if heading:
                pyramid_rendered[heading].append(block)
        else:
            rendered[article["category"]].append(block)
    if is_pyramid:
        return "\n\n".join(
            f"{heading}\n" + "\n\n".join(blocks)
            for heading, blocks in pyramid_rendered.items()
            if blocks
        )
    return "\n\n".join(
        f"## {section}\n" + "\n\n".join(rendered[category])
        for category, section in sections.items()
    )


def _summarize_with_deepseek(articles: list[dict]) -> str:
    """把新闻列表发给 DeepSeek，让它用中文总结成每日简报。
    超过 BATCH_SIZE 条时自动拆批，每批独立写，最后拼成完整晨报。"""
    if not DEEPSEEK_API_KEY:
        raise RuntimeError("❌ 没有设置 DEEPSEEK_API_KEY，请检查 .env 文件")

    n = len(articles)
    today_str = datetime.now(TZ).strftime("%Y年%m月%d日 %A")

    # ── 不分批：直接一次调用 ──
    if n <= BATCH_SIZE:
        log.info(f"发送 {n} 条候选到 DeepSeek（单批）...")
        system_prompt = _build_system_prompt(is_batch=False)
        articles_text = _articles_to_text(articles)

        recent_digests = load_recent_digests()

        factcheck_notes = build_factcheck_notes(articles)
        if factcheck_notes:
            articles_text = articles_text + "\n\n---\n\n" + factcheck_notes

        user_prompt = (
            f"今天是 {today_str}。以下是已初筛的候选新闻（共 {n} 条），"
            f"请按要求逐条全部编成今天的深度晨报，不得再次筛选。"
            f"每条新闻末尾务必附上「📰 来源：媒体名（原文链接）」。\n"
        )
        if recent_digests:
            user_prompt += f"\n{recent_digests}\n"
        user_prompt += f"\n{articles_text}"

        data = _call_deepseek_once(system_prompt, user_prompt)
        content = data["choices"][0]["message"]["content"]
        log.info(f"DeepSeek 返回 {len(content)} 字")
        _log_sanity(content)
        content = strip_audit_block(content)
        try:
            validate_digest_layout(content, [article["article_id"] for article in articles])
            items = {item["article_id"]: item["content"] for item in parse_main_items(content)}
            for article in articles:
                aid = article["article_id"]
                item_content = items[aid]
                if len(ANY_SOURCE_LINE_RE.findall(item_content)) != 1:
                    raise DigestLayoutError("单批成稿包含重复或裸来源行")
                expected_source_line = _resolve_article_source_line(article)
                quoted_sources = re.findall(r"(?m)^>\s*📰\s*来源[^\n]*", item_content)
                if quoted_sources != [expected_source_line]:
                    raise DigestLayoutError("单批成稿来源链接与选稿不一致")
                if re.search(r"(?m)^\*\*[^\n]*&(?:#x?[0-9a-fA-F]+|[a-zA-Z]+);[^\n]*\*\*$", item_content):
                    raise DigestLayoutError("单批成稿标题含未解码 HTML 实体")
        except DigestLayoutError:
            content = _repair_batch_output(content, articles)
        return content

    # ── 分批模式：拆成多批，每批独立写新闻条目，最后拼起来 ──
    batches = [articles[i:i + BATCH_SIZE] for i in range(0, n, BATCH_SIZE)]
    log.info(f"候选 {n} 条 → 分 {len(batches)} 批发送（每批 ≤{BATCH_SIZE} 条）")

    batch_outputs: list[str] = []
    for bi, batch in enumerate(batches, 1):
        log.info(f"  发送第 {bi}/{len(batches)} 批（{len(batch)} 条）...")
        system_prompt = _build_system_prompt(is_batch=True)
        articles_text = _articles_to_text(batch)

        user_prompt = (
            f"今天是 {today_str}。以下是今天新闻的第 {bi} 批（共 {len(batch)} 条）。\n"
            f"请仔细阅读并将其分类输出（必须且只能放入 🌍 国际要闻、💻 科技与 AI、💰 财经市场 这三个标题下）。"
            f"不要输出导语和编辑手记。每条末尾附「📰 来源：媒体名（原文链接）」。\n"
        )

        recent_digests = load_recent_digests()
        if recent_digests:
            user_prompt += f"\n{recent_digests}\n"
        user_prompt += f"\n{articles_text}"

        data = _call_deepseek_once(system_prompt, user_prompt, max_tokens=8000)
        text = strip_audit_block(data["choices"][0]["message"]["content"])
        text = _repair_batch_output(text, batch)
        log.info(f"  第 {bi} 批返回 {len(text)} 字")
        batch_outputs.append(text)

    # ── 拼合：用代码将各批次按板块归类 ──
    if any(article.get("tier") for article in articles):
        all_news = _repair_batch_output("\n\n".join(batch_outputs), articles)
    else:
        sections_data: dict[str, list[str]] = {"🌍 国际要闻": [], "💻 科技与 AI": [], "💰 财经市场": [], "未分类": []}
        for text in batch_outputs:
            current_sec = "未分类"
            for line in text.split('\n'):
                line_s = line.strip()
                if _is_empty_section_placeholder(line_s):
                    continue
                if "🌍 国际要闻" in line_s and line_s.startswith("##"):
                    current_sec = "🌍 国际要闻"
                elif "💻 科技与 AI" in line_s and line_s.startswith("##"):
                    current_sec = "💻 科技与 AI"
                elif "💰 财经市场" in line_s and line_s.startswith("##"):
                    current_sec = "💰 财经市场"
                else:
                    sections_data[current_sec].append(line)

        grouped_parts = []
        for sec in ["🌍 国际要闻", "💻 科技与 AI", "💰 财经市场", "未分类"]:
            content = "\n".join(sections_data[sec]).strip()
            if content or sec != "未分类":
                if sec != "未分类":
                    grouped_parts.append(f"## {sec}\n{content}")
                else:
                    grouped_parts.append(content)

        all_news = "\n\n".join(grouped_parts)

        # ── 安全网：AI 分批时漏写了板块标题（通常是 🌍 国际要闻），未分类桶里有实料就自动补标题 ──
        uncategorized = "\n".join(sections_data["未分类"]).strip()
        if uncategorized:
            missing_secs: list[str] = []
            for sec in ["🌍 国际要闻", "💻 科技与 AI", "💰 财经市场"]:
                if not sections_data[sec] or not "\n".join(sections_data[sec]).strip():
                    missing_secs.append(sec)
            if missing_secs:
                promoted_sec = missing_secs[0]
                log.warning(f"分批合并：检测到未分类桶有 {len(uncategorized)} 字内容，自动补为「{promoted_sec}」标题")
                all_news = all_news.replace(uncategorized, f"## {promoted_sec}\n{uncategorized}")

    # A source-only item has no AI analysis to summarize; keep the validated
    # article body without asking the model to infer a lead from it.
    if any(article.get("summary_mode") == "source_only" for article in articles):
        log.warning("本期含原始来源快讯，跳过 AI 导语与编辑手记")
        return all_news

    log.info(f"各批合计 {sum(len(o) for o in batch_outputs)} 字，已通过代码完成板块归类合并。准备补导语...")

    merge_prompt = (
        "你是一位资深中文新闻主编。以下是我已经通过程序排版好的今天的新闻简报正文。\n"
        "【任务】：请你仔细阅读这些新闻内容，然后专门为它写一段『今日导语』和一段『编辑手记 / 今日看点』。\n"
        "【特别警告】：绝对不要重写、复述或包含任何新闻条目的正文内容！新闻正文我会在程序里自己插入。\n"
        "\n"
        "阅读材料：\n\n"
        f"{all_news}\n\n"
        '只输出 JSON 对象：{"lead": "导语正文", "editorial": "编辑手记正文"}。\n'
        "lead 用 3-4 句概括全球主线，末尾加市场情绪温度计；editorial 用 3-5 句串联脉络与前瞻。\n"
        "两个字段必须是字符串，不含标题、新闻正文、占位符、代码围栏或自我审计。审计只在内部完成。\n"
    )

    # 事实核查笔记也在合并阶段注入
    factcheck_notes = build_factcheck_notes(articles)
    if factcheck_notes:
        merge_prompt = merge_prompt + "\n\n---\n\n⚠️ 事前核查提醒，供参考撰写编辑手记：\n" + factcheck_notes

    log.info("  发送合并请求...")
    data = _call_deepseek_once(
        "你是资深新闻主编，只输出含 lead 和 editorial 两个字符串字段的 JSON 对象。不要输出新闻正文或自我审计。",
        merge_prompt,
        max_tokens=8000,
    )
    final_output = data["choices"][0]["message"]["content"]

    final = _compose_batch_digest(all_news, final_output)

    log.info(f"合并后最终成文 {len(final)} 字")
    _log_sanity(final)
    return final


def _compose_batch_digest(all_news: str, narrative: str) -> str:
    """只拼入已解析的导语/手记；新闻正文原样插入一次，不做全局占位符替换。"""
    payload = re.sub(r"\A\s*```(?:json)?\s*\n|\n\s*```\s*\Z", "", narrative).strip()
    try:
        sections = json.loads(payload)
        lead, editorial = sections["lead"], sections["editorial"]
        if not all(isinstance(value, str) and value.strip() for value in (lead, editorial)):
            raise ValueError("导语和手记必须是非空字符串")
        for value in (lead, editorial):
            if re.search(r"```|自我审计|\{\{NEWS\}\}|article_id:|(?m:^##\s)|📰\s*来源", value):
                raise ValueError("导语或手记包含正文/内部格式")
    except (ValueError, KeyError, TypeError):
        log.warning("AI 导语/手记格式无效，保留完整新闻正文，不拼入模型的排版文本。")
        return all_news.strip()
    return f"{OVERVIEW_HEADING}\n\n{lead.strip()}\n\n{all_news.strip()}\n\n{EDITORIAL_HEADING}\n\n{_truncate_editorial(editorial)}"


def strip_audit_block(text: str) -> str:
    """清理带围栏或独立标题的内部审计，且不吞掉后续独立板块。"""
    wrapper = re.fullmatch(r"\s*```(?:markdown|md)?[ \t]*\n([\s\S]*?)\n```\s*", text)
    if wrapper:
        text = wrapper.group(1)
    text = re.sub(
        r"(?ms)^[ \t]*```[ \t]*自我审计[^\n]*\n.*?(?:^[ \t]*```[ \t]*(?:\n|$)|\Z)",
        "", text,
    )
    return re.sub(
        r"(?ms)^[ \t]*(?:#{1,6}\s*)?『?自我审计』?[:：]?[ \t]*\n.*?(?=^##\s|\Z)",
        "", text,
    ).strip()
