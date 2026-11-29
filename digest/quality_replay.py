"""Read-only archived quality replay and optional same-input model comparison.

Default mode is offline. --models explicitly opts into API calls; neither mode
imports the delivery pipeline or rewrites archived digests/quality reports.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re

from .quality import parse_main_items, validate_digest_layout, validate_main_digest_evidence

_SECTIONS = {"🌍 国际要闻", "💻 科技与 AI", "💰 财经市场"}


def load_archive(root: Path, run_key: str) -> tuple[str, list[dict], dict]:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}-(?:AM|PM)", run_key):
        raise ValueError("run_key must be YYYY-MM-DD-AM or YYYY-MM-DD-PM")
    old = json.loads((root / "digests" / "quality" / f"{run_key}.json").read_text(encoding="utf-8"))
    cards = json.loads((root / "digests" / "meta" / f"{run_key}-evidence.json").read_text(encoding="utf-8"))["items"]
    markdown = (root / "digests" / f"{run_key}.md").read_text(encoding="utf-8")
    sections = list(re.finditer(r"(?m)^##\s+([^\n]+)", markdown))
    main_sections = [section for section in sections if section.group(1).strip() in _SECTIONS]
    if len(main_sections) != 3:
        raise ValueError("archive does not contain all three main sections")
    start = main_sections[0].start()
    end = next((section.start() for section in sections if section.start() > main_sections[-1].start()
                and section.group(1).strip() not in _SECTIONS), len(markdown))
    body = markdown[start:end]
    # Stored quality items are emitted in final Markdown order. Refuse ambiguous
    # archives rather than assigning article IDs to a different news item.
    if "<!-- article_id:" not in body:
        facts = list(re.finditer(r"(?m)^(?:[-*]\s+)?(?:\*\*)?【核心事实】", body))
        if len(facts) != len(old["items"]):
            raise ValueError("archive heading count does not match quality item order")
        headings = []
        for fact in facts:
            prefix = body[:fact.start()].rstrip()
            position = prefix.rfind("\n") + 1
            if prefix[position:].startswith(("#", ">", "-")):
                raise ValueError("archive title is ambiguous")
            headings.append(position)
        for position, item in reversed(list(zip(headings, old["items"]))):
            body = body[:position] + f"<!-- article_id:{item['article_id']} -->\n" + body[position:]
    validate_digest_layout(body, [item["article_id"] for item in old["items"]])
    return body, cards, old


def replay(root: Path, run_key: str) -> dict:
    body, cards, old = load_archive(root, run_key)
    return {"run_key": run_key, "archived_schema_version": old.get("schema_version", 1),
            "archived_unsupported_ratio": old["unsupported_ratio"],
            "replayed": validate_main_digest_evidence(body, cards)}


def compare_models(body: str, cards: list[dict], models: list[str], *, call=None) -> list[dict]:
    """Writers share evidence; judges score the same frozen historical draft.

    No repair retries or model-generated source backfill can confound comparison.
    A failed provider call is an error, never a passing quality score.
    """
    from .ai import _articles_to_text, _build_system_prompt, _call_deepseek_once, strip_audit_block
    from .critique import evaluate_digest

    call = call or _call_deepseek_once
    articles = []
    for card in cards:
        primary = next(source for source in card["sources"] if source["role"] == "primary")
        articles.append({"article_id": card["article_id"], "title": card["headline"],
                         "category": card["category"], "source": primary["publisher"],
                         "link": primary["url"], "evidence_card": card})
    system = _build_system_prompt(is_batch=True)
    prompt = "以下为固定历史素材，只依这些证据逐条写稿，不使用今天的日期或外部知识。\n" + _articles_to_text(articles)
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
                if not any(re.search(re.escape(article["link"]) + r"(?=[）)\s]|$)", line) for line in citations):
                    raise ValueError("writer substituted a selected article's citation")
            row["writer"] = {"status": "complete", "quality": validate_main_digest_evidence(draft, cards)}
        except Exception as exc:
            row["writer"] = {"status": "failed", "error_type": type(exc).__name__}
        row["judge_on_frozen_draft"] = evaluate_digest(body, call=call, model=model)
        results.append(row)
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_keys", nargs="+", help="e.g. 2026-11-29-AM")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--models", nargs="+", help="Explicit opt-in: make writer and judge API calls per model/run")
    args = parser.parse_args()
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
