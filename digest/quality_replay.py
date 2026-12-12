"""Read-only archived quality replay and optional same-input model comparison.

Default mode is offline. --models explicitly opts into API calls; neither mode
imports the delivery pipeline or rewrites archived digests/quality reports.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from .quality import (
    ARTICLE_ID_RE,
    SECTION_RE,
    parse_main_items,
    strip_internal_article_ids,
    validate_digest_layout,
    validate_main_digest_evidence,
)

_SECTIONS = {"🌍 国际要闻", "💻 科技与 AI", "💰 财经市场"}


def load_archive(root: Path, run_key: str) -> tuple[str, list[dict], dict]:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}-(?:AM|PM)", run_key):
        raise ValueError("run_key must be YYYY-MM-DD-AM or YYYY-MM-DD-PM")
    old = json.loads((root / "digests" / "quality" / f"{run_key}.json").read_text(encoding="utf-8"))
    cards = json.loads((root / "digests" / "meta" / f"{run_key}-evidence.json").read_text(encoding="utf-8"))[
        "items"
    ]
    markdown = (root / "digests" / f"{run_key}.md").read_text(encoding="utf-8")
    rows = align(markdown, cards, old)
    body = ""
    last = None
    for section, aid, content in rows:
        if section != last:
            body += f"## {section}\n"
            last = section
        body += f"<!-- article_id:{aid} -->\n{content}\n\n"
    return body, cards, old


def replay(root: Path, run_key: str) -> dict:
    body, cards, old = load_archive(root, run_key)
    return {
        "run_key": run_key,
        "archived_schema_version": old.get("schema_version", 1),
        "archived_unsupported_ratio": old.get("unsupported_ratio"),
        "replayed": validate_main_digest_evidence(body, cards),
    }


def compare_models(body: str, cards: list[dict], models: list[str], *, call=None) -> list[dict]:
    """Writers share evidence; judges score the same frozen historical draft.

    No repair retries or model-generated source backfill can confound comparison.
    A failed provider call is an error, never a passing quality score.
    """
    from .ai import (
        _articles_to_text,
        _build_system_prompt,
        _call_deepseek_once,
        strip_audit_block,
    )
    from .critique import evaluate_digest

    call = call or _call_deepseek_once
    articles = []
    for card in cards:
        primary = next(source for source in card["sources"] if source["role"] == "primary")
        articles.append(
            {
                "article_id": card["article_id"],
                "title": card["headline"],
                "category": card["category"],
                "source": primary["publisher"],
                "link": primary["url"],
                "evidence_card": card,
            }
        )
    system = _build_system_prompt(is_batch=True)
    prompt = "以下为固定历史素材，只依这些证据逐条写稿，不使用今天的日期或外部知识。\n" + _articles_to_text(
        articles
    )
    results = []
    for model in models:
        row = {"model": model}
        try:
            response = call(system, prompt, model=model, max_tokens=8000)
            draft = strip_audit_block(response["choices"][0]["message"]["content"])
            validate_digest_layout(draft, [card["article_id"] for card in cards])
            items = {item["article_id"]: item["content"] for item in parse_main_items(draft)}
            for article in articles:
                citations = re.findall(r"(?m)^>\s*📰\s*来源[^\n]*", items[article["article_id"]])
                if not any(
                    re.search(re.escape(article["link"]) + r"(?=[）)\s]|$)", line) for line in citations
                ):
                    raise ValueError("writer substituted a selected article's citation")
            row["writer"] = {"status": "complete", "quality": validate_main_digest_evidence(draft, cards)}
        except Exception as exc:
            row["writer"] = {"status": "failed", "error_type": type(exc).__name__}
        row["judge_on_frozen_draft"] = evaluate_digest(body, call=call, model=model)
        results.append(row)
    return results


HEAD = "🔥 今日头牌"
CATEGORIES = {"国际": "🌍 国际速览", "科技": "💻 科技与 AI 速览", "财经": "💰 财经速览"}
MAIN = _SECTIONS | {HEAD, *CATEGORIES.values(), "🎮 游戏与硬件"}
START = re.compile(r"(?m)^(?:\*\*(?!【).+?\*\*[ \t]*$|- [📡📝] .+$)")


def align(markdown, cards, old):
    ids = {item["article_id"] for item in old["items"]}
    if old.get("schema_version") == 3:
        expected = {row["article_id"]: row["urls"] for row in old["layout_contract"]["manifest"]}
    urls = {}
    for card in cards:
        for src in card["sources"]:
            if src.get("url"):
                urls.setdefault(src["url"], set()).add(card["article_id"])
    rows = []
    sections = list(SECTION_RE.finditer(markdown))
    for i, section in enumerate(sections):
        name = section[1].strip()
        if name not in MAIN:
            continue
        part = markdown[section.end() : sections[i + 1].start() if i + 1 < len(sections) else None]
        markers = list(ARTICLE_ID_RE.finditer(part))
        starts = markers or list(START.finditer(part))
        if not markers and name in _SECTIONS:
            starts = list(re.finditer(r"(?m)^[^\n]+\n\s*(?=(?:[-*]\s+)?(?:\*\*)?【核心事实】)", part))
        for j, m in enumerate(starts):
            block = strip_internal_article_ids(
                part[m.start() : starts[j + 1].start() if j + 1 < len(starts) else None]
            ).strip()
            links = re.findall(r"https?://[^\s）]+", block.split("来源：")[-1])
            matches = urls.get(links[0], set()) & ids if links else set()
            if markers:
                matches &= {m[1]}
            if len(matches) != 1:
                raise ValueError(f"ambiguous source: {name} #{j + 1}")
            aid = matches.pop()
            if old.get("schema_version") == 3 and links != expected.get(aid):
                raise ValueError("archived citations do not match manifest")
            rows.append((name, aid, block))
    if not rows or Counter(a for _, a, _ in rows) != Counter(item["article_id"] for item in old["items"]):
        raise ValueError(f"unaligned items: {len(rows)}/{len(ids)}")
    return rows


def inspect_day(root, key):
    body, cards, old = load_archive(root, key)
    raw = (root / "digests" / (key + ".md")).read_text(encoding="utf8")
    rows = align(raw, cards, old)
    by_id = {c["article_id"]: c for c in cards}
    outside = {r["article_id"] for r in (old.get("rewrite") or {}).get("items", [])[3:]}
    stats = Counter()
    changes, groups, overview = [], {}, []
    for section, aid, block in rows:
        c = by_id[aid]
        full = c["coverage"]["has_fulltext"]
        short = block.startswith("- 📡")
        lead = section == HEAD
        stats.update(
            dict(
                items=1,
                fulltext=int(full),
                titles=int(short),
                lost=int(short and full),
                multi=int(c["coverage"]["has_multiple_sources"]),
                lead_titles=int(short and lead),
                inferred_over_budget=int(short and full and aid in outside),
            )
        )
        dest = CATEGORIES[c["category"]] if short else section
        reason = "标题快讯移出头牌" if short and lead else "保留原栏目"
        if short:
            reason += "，待生成并核验中文事实" if full else "，缺可用正文"
            if aid in outside:
                reason += "（推算超出修订预算）"
        elif lead:
            lines = block.splitlines()
            facts = [line for line in lines if "【核心事实】" in line]
            if facts:
                block = "\n\n".join([lines[0], facts[0], *[x for x in lines if x.startswith(">")]])
                overview.append(re.split(r"(?<=。)", re.split("【核心事实】", facts[0])[1].lstrip("*： "))[0])
                reason = "只保留核心事实和来源，分析与预测缺逐句核验"
        if block.count("⚠️") > 1:
            block = "\n".join(
                x.split("⚠️")[0].strip() if "证据提示" not in x else x for x in block.splitlines()
            )
            reason += "，删除重复风险提示"
        block = re.sub(r"\n{2,}", "\n", block)
        groups.setdefault(dest, []).append((short, block))
        changes.append(
            dict(
                article_id=aid,
                title=c["headline"],
                before=section,
                after=dest,
                source=c["sources"][0]["url"],
                has_body=full,
                title_only=short,
                excerpts=[f["text"][:240] for f in c.get("confirmed_facts", [])[:2]]
                if short and full and key in ("2026-12-11-AM", "2026-12-12-AM")
                else [],
                reason=reason,
                missing="独立正文及逐句核验" if full else "正文及逐句核验",
            )
        )
    parts = []
    if overview:
        parts.append("## ⏱️ 1 分钟看懂今天\n\n- " + "\n- ".join(overview[:5]))
    for name in [HEAD, *CATEGORIES.values(), *sorted(_SECTIONS), "🎮 游戏与硬件"]:
        if name in groups:
            parts.append(
                "## " + name + "\n" + "\n\n".join(b for _, b in sorted(groups[name], key=lambda x: x[0]))
            )
    preview = "\n\n".join(parts)
    from .push import _split_by_bytes, _split_for_telegram
    from .quality import validate_main_digest_evidence

    replayed = validate_main_digest_evidence(body, cards)
    return dict(
        key=key,
        aligned=replayed.get("validation_complete"),
        duplicate_ids=len(rows) - len({aid for _, aid, _ in rows}),
        archived_unsupported=old.get("items_with_unsupported_numbers"),
        replayed_unsupported=replayed.get("items_with_unsupported_numbers"),
        telegram=[len(chunk) for chunk in _split_for_telegram(preview)],
        serverchan=[len(chunk.encode()) for chunk in _split_by_bytes(preview, 31000)],
        schema=old.get("schema_version"),
        format="legacy" if rows[0][0] in _SECTIONS else "pyramid",
        counts=dict(stats),
        changes=changes,
        bytes=len(raw.encode()),
        preview_bytes=len(preview.encode()),
    ), preview


def phone_preview(preview):
    lines = []
    for raw in preview.splitlines():
        line = html.escape(html.unescape(raw.strip()))
        if not line:
            continue
        if line.startswith("## "):
            lines.append("<h2>" + line[3:] + "</h2>")
        elif line.startswith("**") and line.endswith("**"):
            lines.append("<h3>" + line.strip("*") + "</h3>")
        else:
            line = re.sub(r"https?://[^\s）]+", r'<a href="\g<0>">原文 ↗</a>', line.replace("**", ""))
            lines.append("<p>" + line.removeprefix("&gt; ") + "</p>")
    return (
        """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>晨报 · 离线重排</title><style>
body{margin:24px 0;max-width:354px;padding:0 18px;font:16px/1.65 system-ui;color:#162838;
overflow-wrap:anywhere;background:#fffefa}h2{font-size:19px;color:#005d55;border-bottom:2px solid;
padding-bottom:6px}h3{font-size:18px}p{margin:12px 0}a{color:#00615a}small{color:#546575}
</style><small>历史晨报 · 离线重排 · 未重新核实</small>"""
        + "\n".join(lines)
        + "</html>"
    )


def baseline(root, output, end=date(2026, 12, 12)):
    if output.resolve().is_relative_to((root / "digests").resolve()):
        raise ValueError("report must be outside digests")
    output.mkdir(exist_ok=True, parents=True)
    days, missing, totals = [], {}, Counter()
    for n in reversed(range(30)):
        key = str(end - timedelta(days=n)) + "-AM"
        try:
            day, preview = inspect_day(root, key)
        except (OSError, KeyError, ValueError) as exc:
            missing[key] = Path(exc.filename).name if isinstance(exc, OSError) else str(exc)
            continue
        days.append(day)
        if "2026-12-06-AM" <= key <= "2026-12-12-AM":
            totals.update(day["counts"])
        if key in ("2026-12-11-AM", "2026-12-12-AM"):
            (output / (key + ".md")).write_text(preview, encoding="utf8", newline="\n")
            (output / (key + ".html")).write_text(phone_preview(preview), encoding="utf8")
    report = dict(fixed=dict(totals), measurable=len(days), missing=missing, days=days)
    (output / "baseline.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    summary = [
        "# 晨报离线回放 · 2026-12-06 至 12-12",
        "只使用当期归档。预览只保留主新闻，移除旧总览、手记和未复核附栏。原文中的陈述未经重新核实。"
        "多源沿用旧标记，不代表独立证实。超额按每期修订队列第三项之后推算，无法确认当时失败原因。",
        f"30 天中可对齐 {len(days)} 期。缺失或无法对齐的期次为 {missing or '无'}。",
        "| 日期 | 主新闻 | 有正文 | 仅标题 | 有正文仅标题 | 标为多源 | 头牌仅标题 | 推算超额 |\n"
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for day in [*days, dict(key="合计", counts=totals)]:
        if day["key"] == "合计" or "2026-12-06-AM" <= day["key"] <= "2026-12-12-AM":
            summary[-1] += (
                "\n| "
                + day["key"]
                + " | "
                + " | ".join(
                    str(day["counts"].get(k, 0))
                    for k in (
                        "items",
                        "fulltext",
                        "titles",
                        "lost",
                        "multi",
                        "lead_titles",
                        "inferred_over_budget",
                    )
                )
                + " |"
            )
    for day in days:
        key = day["key"]
        if key not in ("2026-12-11-AM", "2026-12-12-AM"):
            continue
        summary.extend(
            [
                f"## [{key} 手机预览]({key}.html)",
                f"预览 {day['preview_bytes']} 字节。Server 酱各段字节数 {day['serverchan']}，Telegram 各段字符数 {day['telegram']}。",
                "| 原文 | 原位置 → 预览 | 处理原因 | 尚缺证据 |\n|---|---|---|---|",
            ]
        )
        for item in day["changes"]:
            title = item["title"].replace("|", "／")
            summary[-1] += (
                f"\n| [{title}]({item['source']}) | {item['before']} → {item['after']} | {item['reason']} | {item['missing']} |"
            )
    (output / "README.md").write_text("\n\n".join(summary) + "\n", encoding="utf8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_keys", nargs="*", help="e.g. 2026-11-29-AM")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument(
        "--models", nargs="+", help="Explicit opt-in: make writer and judge API calls per model/run"
    )
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    if args.baseline:
        if args.models or args.run_keys:
            parser.error("--baseline is offline and uses the fixed window")
        print(baseline(args.root, args.baseline)["fixed"])
        return
    if not args.run_keys:
        parser.error("provide a run key or --baseline")
    if args.models and not os.getenv("DEEPSEEK_API_KEY"):
        parser.error("--models requires DEEPSEEK_API_KEY; offline replay needs no key")
    rows = []
    for run_key in args.run_keys:
        row = replay(args.root, run_key)
        if args.models:
            body, cards, _ = load_archive(args.root, run_key)
            row["model_comparison"] = compare_models(body, cards, args.models)
        rows.append(row)
    print(json.dumps(rows, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
