"""Freeze grades, then derive overview, citations and final delivery audit."""

import re
from collections import Counter

from .push import _split_by_bytes, _split_for_telegram
from .quality import DigestLayoutError, validate_digest_layout_contract
from .quality_replay import CATEGORIES, HEAD, START
from .triage import _coverage_problems, ensure_main_news_coverage

GAME = "🎮 游戏与硬件"
OVERVIEW = "⏱️ 1 分钟看懂今天"
EXTRA = ["💡 信息差侦察", "🔥 GitHub 热榜", "🧬 生物前沿", "📡 信号监测"]


def grade(r):
    kept = r["kept"]
    fact = kept.get("fact")
    conflict = any(c["status"] == "conflict" and c["slot"] == "fact" for c in r["claims"])
    if not fact and not conflict and not r.get("facts_v2"):
        fact = kept.get("detail")
    title = kept.get("title")
    r.update(grade="D", blocks=[], title_zh="", reason="no_verified_sentence", source_ids=["s0"])
    if r["delta"] in ("仅重复", "待核实"):
        r.update(grade="X", reason=r["delta"])
        return
    if not fact:
        if conflict or (r.get("facts_v2") and r["disputed"]):
            r.update(grade="X", reason="evidence_conflict")
        elif title and title["independent_bodies"] and not r["disputed"]:
            r.update(title_zh=title["text"], reason="verified_title_only")
        return
    r.update(grade="C", blocks=[fact], reason="verified_brief")
    if r.get("extra") and not (r.get("facts_v2") and r["disputed"]):
        return
    if (not r.get("extra") and fact["independent_bodies"] and title
            and title["independent_bodies"] and title["text"] != fact["text"]):
        r.update(grade="B", title_zh=title["text"], reason="verified_body")
        for slot in ("detail", "limit", "next"):
            detail = kept.get(slot)
            if detail and detail["independent_bodies"] and not any(
                c["text"] == detail["text"] for c in r["blocks"]
            ):
                r["blocks"].append(detail)
        resolved = not r["disputed"] or min(c["independent_bodies"] for c in [title, *r["blocks"]]) >= 2
        if not resolved:
            r.update(grade="C", title_zh="", blocks=[fact], reason="unresolved_dispute")
        elif "analysis" in kept and r.get("reviewed") and kept["analysis"]["independent_bodies"]:
            analysis = kept["analysis"]
            block_ids = {c.get("fact_id") for c in r["blocks"] if c.get("fact_id")}
            traceable = (
                not r.get("analysis_v2")
                or (
                    bool(analysis.get("fact_ids"))
                    and bool(analysis.get("falsify"))
                    and set(analysis["fact_ids"]) <= block_ids
                )
            )
            if traceable:
                r.update(grade="A", reason="reviewed_analysis")
                r["blocks"].append(analysis)
    if r["disputed"] and not r.get("reviewed"):
        r.update(grade="C", blocks=[fact], title_zh="", reason="review_unavailable")
    if r.get("facts_v2") and r["disputed"] and r["grade"] == "C" and fact["kind"] != "statement":
        r.update(grade="X", blocks=[], reason="unattributed_dispute")
    r["unknowns"] = ["缺独立正文复核"] if fact["independent_bodies"] < 2 else []


def _incident_keys(row):
    """Find a second account of the same incident even when headlines differ."""
    text = " ".join(c["text"] for c in row["blocks"])
    actions = set(re.findall(r"枪击|袭击|爆炸|地震|坠机|火灾|洪灾|停电", text))
    places = re.findall(r"[一-鿿]{6}(?:中心|机场|车站|工厂|医院|学校|大楼|港口)", text)
    return {(place, action) for place in places for action in actions}


def arrange(selected, reserves, mobile, strict):
    for r in selected + reserves:
        grade(r)
    main, incidents = [], {}
    for r in selected:
        duplicate = next((incidents[k] for k in sorted(_incident_keys(r)) if k in incidents), None)
        if duplicate:
            r.update(decision="duplicate", duplicate_of=duplicate["event_id"])
        if duplicate or r["grade"] in ("D", "X"):
            alt = next(
                (
                    a
                    for a in reserves
                    if a["category"] == r["category"]
                    and a["grade"] in ("A", "B", "C")
                    and a["decision"] == "reserve"
                    and not _incident_keys(a).intersection(incidents)
                ),
                None,
            )
            if alt:
                if not duplicate:
                    r["decision"] = "replaced"
                alt["decision"] = "promoted"
                r = alt
            elif duplicate:
                continue
        if r["grade"] != "X":
            main.append(r)
            incidents.update(dict.fromkeys(_incident_keys(r), r))
    eligible = [r for r in main if r["grade"] != "D"]
    problems = _coverage_problems(eligible)
    ensure_main_news_coverage(eligible if strict else main)
    _assign_sections(main, mobile)
    return main, problems


def _assign_sections(main, mobile):
    counts = Counter()
    for r in sorted(main, key=lambda r: r["score"], reverse=True):
        cat = r["category"]
        if r["grade"] == "A" and sum(counts.values()) < 4 and counts[cat] < 2:
            r["section"] = HEAD
            counts[cat] += 1
        else:
            r["section"] = CATEGORIES[cat]
            if (
                mobile
                and cat == "科技"
                and re.search(
                    r"game|gaming|mod\b|steam|gpu|geforce|radeon|xbox|fps|游戏|显卡",
                    r["article"]["title"],
                    re.I,
                )
            ):
                r["section"] = GAME
    order = [HEAD, CATEGORIES["国际"], CATEGORIES["科技"], GAME, CATEGORIES["财经"]]
    main.sort(key=lambda r: (order.index(r["section"]), r["grade"], -r["score"]))


def used(r):
    return ([r["kept"]["title"]] if r["title_zh"] else []) + r["blocks"]


def links(r):
    ids = list(dict.fromkeys(["s0"] + [ref["source_id"] for c in used(r) for ref in c["evidence_refs"]]))
    r["source_ids"] = ids
    return [r["sources"][i]["url"] for i in ids]


def _github_prefix(r):
    if r.get("section") != "🔥 GitHub 热榜" or r.get("disputed"):
        return ""
    article = r.get("article") or {}
    full_name = str(article.get("full_name") or "").strip()
    if not full_name:
        return ""
    meta = []
    stars = article.get("stargazers_count", article.get("stars"))
    if isinstance(stars, int) and not isinstance(stars, bool) and stars > 0:
        meta.append(f"⭐ {stars / 1000:.1f}k" if stars >= 1000 else f"⭐ {stars}")
    if lang := str(article.get("language") or "").strip():
        meta.append(lang)
    if kind := article.get("kind"):
        meta.append("🚀新晋" if kind == "rising" else "🏛️老牌")
    suffix = f"（{' · '.join(meta)}）" if meta else ""
    return f"**{full_name}**{suffix} — "


def block(r):
    urls = links(r)
    primary = r["sources"]["s0"]
    citation = " · ".join(f"{r['sources'][i]['publisher']}（{url}）" for i, url in zip(r["source_ids"], urls))
    if r["grade"] == "D":
        if r["title_zh"]:
            return f"- 📡 {r['title_zh']}（仅标题通过核验） · 来源：{citation}"
        return f"- 📡 {primary['title']}（仅据标题） · 来源：{citation}"
    facts = [("编辑判断 · " if c["kind"] == "inference" else "") + c["text"] for c in r["blocks"]]
    if r["delta"] == "修正":
        facts[0] = f"更正 · 上期曾写「{r['prior']['fact']}」（{r['prior']['url']}）。本期核实，" + facts[0]
    if r["grade"] == "C":
        label = "据摘要，" if not r["blocks"][0]["independent_bodies"] and "摘要" not in facts[0] else ""
        if r["disputed"]:
            label = f"争议待核 · 据{r['sources'][r['blocks'][0]['evidence_refs'][0]['source_id']]['publisher']}，"
        prefix = _github_prefix(r)
        return f"- 📝 {prefix}{label}{facts[0]} · 来源：{citation}"
    return f"**{r['title_zh']}**\n" + "\n".join(facts) + "\n> 📰 来源：" + citation


def audit(text, rows, overview):
    if not text or re.search(r"<!--|article_id:|a1_[0-9a-f]{24}", text):
        raise DigestLayoutError("internal marker or empty")
    sections = re.split(r"(?m)^## ", text)[1:]
    actual, headers = [], []
    for section in sections:
        name, _, content = section.partition("\n")
        headers.append(name)
        if not content.strip():
            raise DigestLayoutError("empty section")
        if name == OVERVIEW:
            if content.strip().splitlines() != ["- " + c["text"] for c in overview]:
                raise DigestLayoutError("stale overview")
            continue
        for item in content.strip().split("\n\n"):
            if not START.match(item) or "来源：" not in item:
                raise DigestLayoutError("orphan block")
            actual.append((name, re.findall(r"https?://[^\s）]+", item.split("来源：")[-1]), item))
    if len(actual) != len(rows) or len({r["event_id"] for r in rows}) != len(rows):
        raise DigestLayoutError("missing or duplicate event")
    if headers != ([OVERVIEW] if overview else []) + list(dict.fromkeys(r["section"] for r in rows)):
        raise DigestLayoutError("wrong sections")
    manifest = []
    for (name, urls, item), r in zip(actual, rows):
        if (
            name != r["section"]
            or (r.get("facts_v2") and r["grade"] != "D" and (
                not r["blocks"] or r["blocks"][0].get("role") != "core"
                or r["blocks"][0] != r["kept"].get("fact")
            ))
            or (r.get("analysis_v2") and any(
                c["kind"] == "inference" and (
                    not c.get("fact_ids")
                    or not c.get("falsify")
                    or not set(c["fact_ids"]) <= {b.get("fact_id") for b in r["blocks"] if b["kind"] != "inference"}
                )
                for c in used(r)
            ))
            or urls != links(r)
            or (name == HEAD and r["grade"] != "A")
            or any(
                c["status"] != "supported" or c["text"] not in item or not c["evidence_refs"] for c in used(r)
            )
            or any(
                ref["quote"] not in r["sources"][ref["source_id"]]["text"]
                for c in used(r)
                for ref in c["evidence_refs"]
            )
            or item != block(r)
        ):
            raise DigestLayoutError("invalid final claim or source")
        manifest.append(
            dict(
                section=name,
                article_id=r["article_id"],
                urls=urls,
                grade=r["grade"],
                bytes=len(item.encode()),
                claim_ids=[c["claim_id"] for c in used(r)],
            )
        )
    for c in overview:
        if not any(r["grade"] in ("A", "B") and c in used(r) for r in rows):
            raise DigestLayoutError("overview missing body")
    layout = validate_digest_layout_contract(text, [])
    layout.update(
        manifest=manifest,
        overview=[c["claim_id"] for c in overview],
        telegram=[len(p) for p in _split_for_telegram(text)],
        serverchan=[len(p.encode()) for p in _split_by_bytes(text, 31000)],
        within_long_goal=3500 <= layout["chinese_chars"] <= 5500,
    )
    if (
        not layout["within_target_budget"]
        or max(layout["telegram"]) > 3500
        or max(layout["serverchan"]) > 31000
    ):
        raise DigestLayoutError("delivery size exceeded")
    return layout


def _overview(main):
    # Use verified headlines: the first surviving paragraph may be background.
    eligible = sorted((r for r in main if r["grade"] in ("A", "B") and r["delta"] != "修正"),
                      key=lambda r: (r["grade"], -r["score"]))
    first = {}
    for r in eligible:
        first.setdefault(r["category"], r)
    ordered = [*first.values(), *(r for r in eligible if first[r["category"]] is not r)]
    return [r["kept"]["title"] for r in ordered[:5]]


def _optional(row):
    required = set(row["kept"].get("analysis", {}).get("fact_ids", [])) if row["grade"] == "A" else set()
    return [c for c in row["blocks"][1:] if c["slot"] in ("detail", "next")
            and c.get("fact_id") not in required]


def render(main, extras, target=16000, *, mobile=False):
    rows = main + sorted(extras, key=lambda r: EXTRA.index(r["section"]))
    overview = _overview(main)
    while True:
        parts = []
        if overview:
            parts.append("## " + OVERVIEW + "\n\n" + "\n".join("- " + c["text"] for c in overview))
        for name in dict.fromkeys(r["section"] for r in rows):
            parts.append("## " + name + "\n" + "\n\n".join(block(r) for r in rows if r["section"] == name))
        text = "\n\n".join(parts)
        if len(text.encode()) <= target:
            break
        if len(rows) > len(main):
            rows.pop()
        elif compress := next((r for r in reversed(main) if _optional(r)), None):
            remove = _optional(compress)
            compress["blocks"] = [c for c in compress["blocks"] if c not in remove]
        elif downgrade := next((r for r in reversed(main) if r["grade"] == "A" and r.get("analysis_v2")), None):
            downgrade["kept"].pop("analysis")
            downgrade.update(grade="B", reason="verified_body", analysis_status="size_removed",
                             blocks=[c for c in downgrade["blocks"] if c["kind"] != "inference"])
            _assign_sections(main, mobile)
            rows = list(main)
            overview = _overview(main)
        elif overview and len(text.encode()) > 18000:
            overview.pop()
        else:
            break
    return text, rows, audit(text, rows, overview)
