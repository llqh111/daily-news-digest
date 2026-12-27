"""证据驱动的局部修订；裁判故障单独记录，不伪造通过评分。

最多修订配置数量的条目，其余问题或失败修订退回标明来源的快讯。
无证据卡的旧调用仍保留整稿润色与来源、结构保全校验。
"""

from __future__ import annotations

import json
import logging
import math
import re

from .ai import _call_deepseek_once, strip_audit_block
from .numeric_evidence import legacy_am_guardrails_enabled, legacy_am_guardrails_scope
from .quality import (DigestLayoutError, parse_main_items, replace_main_items,
                      validate_digest_layout, validate_main_digest_evidence)
from .config import (CRITIQUE_MODEL, EVIDENCE_GUIDED_REWRITE_ENABLED,
                     EVIDENCE_REWRITE_MAX_ITEMS, REWRITE_THRESHOLD, SELF_CRITIQUE_ENABLED)
from .factcheck import sanity_check_output

log = logging.getLogger(__name__)

_SOURCE_RE = re.compile(r"📰\s*来源")
# 重写稿长度不得低于原稿的此比例，否则视为塌缩、弃用
_REWRITE_MIN_LEN_RATIO = 0.7


def _source_count(text: str) -> int:
    """数「📰 来源」标记条数——重写前后比对，防丢链接。"""
    return len(_SOURCE_RE.findall(text))


def _article_id_count(text: str) -> int:
    """数 article_id 注释数量，防止重写丢弃。"""
    return len(_article_ids(text))


def _article_ids(text: str) -> list[str]:
    """按出现顺序返回全部 article_id，用于防止重写替换或调换条目。"""
    return re.findall(r"<!--\s*article_id:([^>\s]+)\s*-->", text)


def _parse_judge_report(content: str) -> dict | None:
    """解析裁判输出；对 LLM 未转义内部引号的近似 JSON 做有限降级。"""
    match = re.search(r"\{[\s\S]*\}", content)
    if not match:
        return None

    payload = match.group(0)
    try:
        obj = json.loads(payload)
        overall = float(obj["overall"])
        if not math.isfinite(overall) or not 1 <= overall <= 10 or not isinstance(obj.get("issues", []), list):
            return None
        return {"overall": overall, "issues": [str(issue) for issue in obj.get("issues", []) if issue]}
    except (KeyError, TypeError, ValueError):
        pass

    overall_match = re.search(r'"overall"\s*:\s*(-?\d+(?:\.\d+)?)', payload)
    issues_match = re.search(r'"issues"\s*:\s*\[(.*)\]\s*\}', payload, re.DOTALL)
    if not overall_match or not issues_match:
        return None

    raw_issues = issues_match.group(1).strip()
    if not raw_issues:
        issues: list[str] = []
    else:
        if raw_issues.startswith('"') and raw_issues.endswith('"'):
            raw_issues = raw_issues[1:-1]
        issues = [part.strip() for part in re.split(r'"\s*,\s*"', raw_issues) if part.strip()]

    overall = float(overall_match.group(1))
    if not math.isfinite(overall) or not 1 <= overall <= 10:
        return None
    log.warning("自评裁判输出不是严格 JSON，已使用宽容解析保留评分与问题")
    return {"overall": overall, "issues": issues}


def evaluate_digest(
    summary: str, call=None, *, model: str | None = None, am_guardrails: bool | None = None
) -> dict:
    """让 DeepSeek 当裁判给成稿打分。返回 {"overall": float, "issues": [str, ...]}。

    调用/解析失败时 overall=None，status 记录失败类型。
    call 可注入（测试用），默认走真实 _call_deepseek_once。
    """
    call = call or _call_deepseek_once
    use_am = legacy_am_guardrails_enabled(am_guardrails)
    am_dimension = (
        "5. 来源：每条是否带「📰 来源」；\n"
        "6. 事实口径与边界：是否把第三方估算写成官方数据、把二手转述时间冒充数据时间、把解释因素夸大成主因、"
        "擅自改写或补充原文未说明的规则/指标口径、将单一指数或产品限制越界扩大到全部同类、"
        "混淆「具备资格」与「必然入选」、或给出无依据的购物/投资时机建议。\n"
        if use_am else
        "5. 来源：每条是否带「📰 来源」。\n"
    )

    system = (
        "你是一位严格的中文新闻主编质检员，审阅一份已成稿的深度晨报。\n"
        "按以下维度找问题（不是夸奖，是挑刺）：\n"
        "1. 信息密度：有没有空话/正确的废话，是否落到具体事实、数据、因果；\n"
        "2. 今日头牌必须保留【核心事实】【深层逻辑】【后市/影响】三段式，正文 200–260 字；"
        "分领域速览只写事实和影响两句话，约 80–110 字，不能因快讯简短而扣分；\n"
        "3. 本土化与个人雷达：对中国/读者的影响是否具体（非泛泛「利好行业」）；\n"
        "4. 重复：是否有两条在讲同一件事；\n"
        f"{am_dimension}"
        "每条问题必须注明对应的 article_id，无法定位的全局问题说明为全局。\n"
        "\n"
        "【输出要求】只输出纯 JSON，不要任何其他文字或代码块：\n"
        '{"overall": 7, "issues": ["问题一", "问题二"]}\n'
        "overall 为 1-10 整体质量分（10=极佳）；issues 列出最该改的问题，最多 5 条，无问题给空数组。"
    )
    user = f"以下是待审阅的晨报全文：\n\n{summary}"

    try:
        data = call(system, user, model=model or CRITIQUE_MODEL)
        content = data["choices"][0]["message"]["content"]
    except Exception as e:
        log.warning(f"自评裁判调用失败，记录失败：{type(e).__name__}: {e}")
        return {"overall": None, "issues": [], "status": "call_failed"}

    if not isinstance(content, str):
        return {"overall": None, "issues": [], "status": "parse_failed"}
    content = re.sub(r"<think>[\s\S]*?</think>", "", content).strip()
    report = _parse_judge_report(content)
    if report is not None:
        return {**report, "status": "complete"}
    log.warning(f"自评裁判输出无法解析为 JSON，记录失败。原始输出前 200 字：{content[:200]!r}")
    return {"overall": None, "issues": [], "status": "parse_failed"}


def revise_evidence_item(
    block: str, card: dict, issues: list[str], call=None, *, am_guardrails: bool | None = None
) -> str:
    """Only the flagged article and its evidence enter a bounded repair call."""
    call = call or _call_deepseek_once
    use_am = legacy_am_guardrails_enabled(am_guardrails)
    keys = ("headline", "confirmed_facts", "summary", "number_evidence", "numbers", "unknowns", "sources")
    if use_am:
        keys = (*keys, "published_at")
    evidence = {key: card.get(key) for key in keys}
    if use_am:
        system = (
            "你是中文新闻编辑，只修订这一条新闻。保留内部 article_id 注释、标题、原有体裁结构"
            "（头牌保留【核心事实】【深层逻辑】【后市/影响】，速览保留两句话结构）和来源行；来源行一字不改。"
            "只使用给定证据，删除没有依据或仅见来源标题而正文未核实的数字，删除无依据的购物或投资时机建议；"
            "第三方估算须保留估算主体、区间和原文时间口径，不写成官方实测或强行取精确中值；"
            "不把解释因素夸大为经证实的主因，不擅自改写或补充原文未说明的规则/指标口径，"
            "不把单一指数或产品的限制越界扩大到同类全部，区分具备资格与必然入选；推断必须用可能、尚待确认等措辞。"
            "不得添加数字、人名、引语、新闻或板块，不要写导语和手记。直接输出单条完整正文。"
        )
    else:
        system = (
            "你是中文新闻编辑，只修订这一条新闻。保留内部 article_id 注释、标题、"
            "【核心事实】【深层逻辑】【后市/影响】和来源行；来源行一字不改。"
            "只使用给定证据，删除没有依据的数字和结论；推断必须用可能、尚待确认等措辞。"
            "不得添加数字、人名、引语、新闻或板块，不要写导语和手记。直接输出单条完整正文。"
        )
    prompt = f"问题：{json.dumps(issues, ensure_ascii=False)}\n证据：{json.dumps(evidence, ensure_ascii=False)}\n原稿：\n{block}"
    data = call(system, prompt, model=CRITIQUE_MODEL, max_tokens=2000)
    return data["choices"][0]["message"]["content"]


def _unsupported_claims(report: dict) -> set[tuple]:
    return {(item["article_id"], claim["unit"], claim["value"])
            for item in report.get("items", []) for claim in item.get("claim_checks", [])
            if claim["status"] == "unsupported"}


def _repair_evidence_items(summary: str, quality_report: dict, cards: list[dict],
                           telemetry: dict, revise_item=None, protected_ids=()) -> str:
    revise_item = revise_item or revise_evidence_item
    card_map = {card["article_id"]: card for card in cards}
    content_map = {item["article_id"]: item["content"] for item in parse_main_items(summary)}
    replacements = {}
    targets = [item for item in quality_report.get("items", [])
               if item.get("has_unsupported_numbers") and item["article_id"] not in protected_ids]
    telemetry.update(mode="evidence_items", triggered=bool(targets), items=[])
    scaffold = "## 🌍 国际要闻\n\n## 💻 科技与 AI\n\n## 💰 财经市场\n"
    for index, item in enumerate(targets):
        aid = item["article_id"]
        outcome = {"article_id": aid, "status": "budget_exhausted"}
        telemetry["items"].append(outcome)
        card = card_map.get(aid)
        if not card or aid not in content_map:
            outcome["status"] = "missing_evidence"
            continue
        original = f"<!-- article_id:{aid} -->\n{content_map[aid]}"
        before = validate_main_digest_evidence(original, [card])
        try:
            if index >= EVIDENCE_REWRITE_MAX_ITEMS:
                raise RuntimeError("局部修订预算已耗尽")
            repair_issues = list(item.get("judge_issues", []))
            if item.get("unsupported_list"):
                repair_issues.append(f"移除或按证据修正无依据数字：{item['unsupported_list']}")
            if legacy_am_guardrails_enabled():
                headline_only = list(dict.fromkeys(
                    claim["text"] for claim in item.get("claim_checks", [])
                    if claim.get("status") == "headline_only"
                ))
                if headline_only:
                    repair_issues.append(f"移除或改写仅见来源标题、正文未核实的数字：{headline_only}")
            rewritten = strip_audit_block(revise_item(original, card, repair_issues)).strip()
            item_scaffold = scaffold if "【核心事实】" in original else "## 🌍 国际速览\n"
            validate_digest_layout(item_scaffold + rewritten, [aid])
            if re.search(r"(?m)^##\s|^『", rewritten):
                raise DigestLayoutError("单条修订包含额外板块")
            source_pattern = r"(?m)^>\s*📰\s*来源[^\n]*"
            if re.findall(source_pattern, rewritten) != re.findall(source_pattern, original):
                raise DigestLayoutError("单条修订改动来源行")
            after = validate_main_digest_evidence(rewritten, [card])
            if (after["items_with_unsupported_numbers"] or after["items_with_headline_only_numbers"] or
                _unsupported_claims(after) - _unsupported_claims(before)):
                raise DigestLayoutError("修订仍含无依据数字")
            replacements[aid] = rewritten
            outcome["status"] = "accepted"
        except Exception as exc:
            if (card.get("coverage") or {}).get("has_fulltext"):
                log.warning("条目 %s 修订未完成（已有全文，保留原分析）：%s", aid, type(exc).__name__)
                outcome["status"] = "budget_exhausted" if index >= EVIDENCE_REWRITE_MAX_ITEMS else "kept_original"
                continue
            log.warning("条目 %s 修订失败，尝试来源快讯：%s", aid, type(exc).__name__)
            # Deterministic fallback removes unsupported analysis instead of
            # silently republishing the rejected draft. Metadata must be real.
            from .ai import _render_source_item
            primary = next((source for source in card.get("sources", []) if source.get("role") == "primary"), {})
            article = {"article_id": aid, "title": card.get("headline"),
                       "source": primary.get("publisher"), "link": primary.get("url")}
            try:
                fallback = _render_source_item(article)
                # Preserve the exact citation already validated by the pipeline.
                source_pattern = r"(?m)^>\s*📰\s*来源[^\n]*"
                source_lines = re.findall(source_pattern, original)
                if source_lines:
                    fallback = re.sub(source_pattern, lambda _: source_lines[0], fallback)
                validate_digest_layout(scaffold + fallback, [aid])
                replacements[aid] = fallback
                outcome["status"] = "source_fallback"
            except DigestLayoutError:
                outcome["status"] = "unresolved"
    result = replace_main_items(summary, replacements)
    if replacements:
        # The old narrative may repeat a corrected claim.
        first_section = re.search(r"(?m)^##\s", result)
        if first_section:
            result = result[first_section.start():]
        result = re.split(r"(?m)^(?:『编辑手记[^\n]*』|##\s+编辑手记[^\n]*)", result, maxsplit=1)[0].rstrip()
    return result


def revise_digest(summary: str, issues: list[str], call=None) -> str:
    """带着问题清单把成稿重写一遍。返回重写后的全文。

    强约束写进 prompt：保留每条「📰 来源」行原样、不准引入素材外的新事实。
    """
    call = call or _call_deepseek_once
    issues_text = "\n".join(f"- {x}" for x in issues) or "- （未列出具体问题，整体提升信息密度与观点）"

    system = (
        "你是资深中文新闻主编，正在按质检意见修订一份已成稿的晨报。\n"
        "【铁律】\n"
        "· 逐条保留每则新闻末尾的「> 📰 来源：…」行，一字不改，绝不删除或合并；\n"
        "· 逐条保留每则新闻开头的「<!-- article_id:... -->」HTML 注释，绝对不要删改；\n"
        "· 保持三大板块标题（## 🌍 国际要闻 / ## 💻 科技与 AI / ## 💰 财经市场）与条目数量不变；\n"
        "· 不准引入原稿/素材里没有的数字、人名、引语——修订是打磨表达与观点，不是再创作；\n"
        "· 只改进点评文字，让其更扎实、更有信息增量、更落到本土化与读者影响。\n"
        "直接输出修订后的完整晨报全文，不要任何额外说明。"
    )
    user = f"【质检意见，请逐条改进】\n{issues_text}\n\n【原稿全文】\n{summary}"

    data = call(system, user, model=CRITIQUE_MODEL, max_tokens=8000)
    return data["choices"][0]["message"]["content"]


def refine_digest(summary: str, *, quality_report: dict | None = None,
                  evidence_cards: list[dict] | None = None,
                  enabled: bool | None = None,
                  evaluate=None, revise=None, revise_item=None,
                  telemetry: dict | None = None, protected_ids=(),
                  am_guardrails: bool | None = None) -> str:
    """自评重写主流程：评分/事实校验 → 触发重写 → 保全校验 → 采用或回退。

    enabled / evaluate / revise 可注入（测试用），默认读 config + 真实实现。
    """
    use_am = legacy_am_guardrails_enabled(am_guardrails)
    with legacy_am_guardrails_scope(use_am):
        return _refine_digest_body(
            summary,
            quality_report=quality_report,
            evidence_cards=evidence_cards,
            enabled=enabled,
            evaluate=evaluate,
            revise=revise,
            revise_item=revise_item,
            telemetry=telemetry,
            protected_ids=protected_ids,
        )


def _refine_digest_body(summary: str, *, quality_report: dict | None = None,
                        evidence_cards: list[dict] | None = None,
                        enabled: bool | None = None,
                        evaluate=None, revise=None, revise_item=None,
                        telemetry: dict | None = None, protected_ids=()) -> str:
    enabled = SELF_CRITIQUE_ENABLED if enabled is None else enabled
    telemetry = telemetry if telemetry is not None else {}
    telemetry.update(triggered=False, status="skipped", mode="none")
    if not enabled or not summary:
        return summary

    evaluate = evaluate or evaluate_digest
    revise = revise or revise_digest

    try:
        report = evaluate(summary)
    except Exception as e:
        log.warning("自评评分异常，仍执行确定性证据校验：%s", type(e).__name__)
        report = {"overall": None, "issues": [], "status": "call_failed"}

    overall = report.get("overall")
    issues = list(report.get("issues", []))
    telemetry.update(judge_status=report.get("status", "complete"), judge_score=overall,
                     judge_model=CRITIQUE_MODEL, status="not_needed")
    log.info(f"📝 自评得分：{overall}（阈值 {REWRITE_THRESHOLD}）")

    if EVIDENCE_GUIDED_REWRITE_ENABLED and evidence_cards and quality_report:
        repair_report = {**quality_report, "items": [dict(item) for item in quality_report.get("items", [])]}
        if overall is not None and overall <= REWRITE_THRESHOLD and issues:
            for item in repair_report["items"]:
                mapped_issues = [issue for issue in issues if re.search(
                    r"(?<![\w])" + re.escape(item["article_id"]) + r"(?![\w])", issue)]
                if mapped_issues:
                    item["has_unsupported_numbers"] = True  # Select this block, not the whole digest.
                    item["judge_issues"] = mapped_issues
        summary = _repair_evidence_items(summary, repair_report, evidence_cards,
                                         telemetry, revise_item, protected_ids)
        if telemetry["items"]:
            telemetry["status"] = "complete" if all(item["status"] in ("accepted", "source_fallback")
                for item in telemetry["items"]) else "partial"
        else:
            telemetry["status"] = "judge_unavailable" if overall is None else "not_needed"
        telemetry["unmapped_judge_issues"] = [issue for issue in issues if not any(
            item["article_id"] in issue for item in repair_report["items"])]
        # Thin/source-only items and unaffected articles must not enter a full
        # rewrite after a targeted repair. The numeric score is observational.
        return summary

    if overall is None:
        telemetry["status"] = "judge_unavailable"
        return summary

    # 将质量报告发现的事实幻觉注入到 issues
    has_hallucination = False
    if (
        EVIDENCE_GUIDED_REWRITE_ENABLED
        and quality_report
        and quality_report.get("items_with_unsupported_numbers", 0) > 0
    ):
        has_hallucination = True
        for item in quality_report.get("items", []):
            if item.get("has_unsupported_numbers"):
                issues.append(
                    f"条目 <!-- article_id:{item['article_id']} --> 包含无证据支撑的数字 {item['unsupported_list']}，请移除或修正该表述。"
                )

    # 只要低于分数阈值，或者有事实幻觉，就触发重写
    if overall >= REWRITE_THRESHOLD and not has_hallucination:
        return summary

    log.info(f"触发重写。问题：{issues}")
    telemetry.update(triggered=True, mode="whole_digest", status="rejected")
    try:
        rewritten = revise(summary, issues)
    except Exception as e:
        log.warning(f"重写调用失败，回退原稿：{type(e).__name__}: {e}")
        return summary

    # ── 保全校验：破格式就弃用重写 ──
    if _article_ids(summary):
        rewritten = strip_audit_block(rewritten)
        try:
            validate_digest_layout(rewritten, _article_ids(summary))
        except DigestLayoutError as exc:
            log.warning("重写后结构损坏，回退原稿：%s", exc)
            return summary
        source_lines = r"(?m)^>\s*📰\s*来源[^\n]*"
        if re.findall(source_lines, rewritten) != re.findall(source_lines, summary):
            log.warning("重写后来源行被改动，回退原稿")
            return summary
    if _source_count(rewritten) < _source_count(summary):
        log.warning("重写后「📰 来源」标记减少，疑似丢链接 → 回退原稿")
        return summary
    if _article_ids(rewritten) != _article_ids(summary):
        log.warning("重写后 article_id 标记发生变化 → 回退原稿")
        return summary
    if len(rewritten) < len(summary) * _REWRITE_MIN_LEN_RATIO:
        log.warning("重写后长度暴跌（<70%）→ 回退原稿")
        return summary

    # ── 事实幻觉倒退校验（如果传入了 evidence_cards）──
    if evidence_cards:
        new_qreport = validate_main_digest_evidence(rewritten, evidence_cards)
        new_unsupported = new_qreport.get("items_with_unsupported_numbers", 0)
        old_unsupported = quality_report.get("items_with_unsupported_numbers", 0) if quality_report else 0
        if new_unsupported > old_unsupported:
            log.warning(f"重写后无支撑数字反而增多 (旧 {old_unsupported} -> 新 {new_unsupported}) → 回退原稿")
            return summary

    for w in sanity_check_output(rewritten):
        log.warning(f"重写稿 sanity 提示：{w}")
    log.info("✅ 重写稿通过保全校验，采用")
    telemetry["status"] = "accepted"
    return rewritten
