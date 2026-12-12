"""Opt-in AM pipeline. The caller owns delivery and receipt persistence."""

import json
import os
import random
from collections import Counter
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from .config import DEEPSEEK_MODEL, TZ
from .evidence import build_evidence_card, normalize_url
from .fetch import fetch_all_feeds
from .morning_budget import Budget, active, save
from .morning_events import investigate, prepare, record, token, track
from .morning_facts import edit, source
from .morning_layout import EXTRA, HEAD, arrange, grade, render, used
from .numeric_evidence import numerical_claims
from .quality import validate_main_digest_evidence
from .storage import load_sent_github_repos, load_sent_links

HISTORY = Path("digests/meta/morning-history.json")


def enabled(key):
    return os.getenv("AM_" + key) == "1"


def extra_candidates(budget):
    from .bio import _collect_bio_candidates
    from .github import _collect_candidates, _select_repos
    from .search_provider import web_search
    from .signals import _collect_signal_candidates

    def tools():
        return [
            dict(a, title=a["full_name"], summary=a["description"], source="GitHub")
            for a in _select_repos(*_collect_candidates(), load_sent_github_repos())[:2]
        ]

    def scout():
        if not enabled("SEARCH"):
            return []
        return [
            dict(a, summary=a.get("snippet", ""))
            for a in web_search("AI coding agent open source release benchmarks today", num=2)
        ]

    for section, collect in zip(EXTRA, [scout, tools, _collect_bio_candidates, _collect_signal_candidates]):
        if budget.left() < 90:
            break
        try:
            for a in sorted(collect(), key=lambda x: x.get("score", 0), reverse=True)[:2]:
                yield dict(
                    a,
                    extra=section,
                    category="科技",
                    link=a.get("link") or a.get("url", ""),
                    source=a.get("source") or "原文",
                )
        except Exception as exc:
            budget.failures.append([section, type(exc).__name__])


def supplements(candidates, selected, day):
    from .backfill import _same_event

    seen = {normalize_url(s["url"]) for r in selected for s in r["sources"].values()}
    titles = [r["article"]["title"] for r in selected]
    for a in candidates:
        if (
            not source(a, 0)
            or normalize_url(a["link"]) in seen
            or any(_same_event(a["title"], t) for t in titles)
        ):
            continue
        seen.add(normalize_url(a["link"]))
        titles.append(a["title"])
        key = token(a["title"])
        r = prepare(dict(a, event_id="ev_" + key, thread=key, disputed=False), day)
        r.update(extra=True, section=a["extra"], decision="supplement")
        yield r


def archive_article(r, day):
    a = dict(r["article"])
    if r["sources"]["s0"]["content_level"] != "fulltext":
        a["fulltext"] = ""
    a.pop("cluster_titles", None)
    card = build_evidence_card(a, day)
    card["sources"] = [card["sources"][0]]
    card["sources"][0]["source_id"] = "s0"
    for key in ("content_level", "captured_at", "publisher", "content_hash", "origin_group"):
        card["sources"][0][key] = r["sources"]["s0"][key]
    for sid in r["source_ids"][1:]:
        s = r["sources"][sid]
        card.setdefault("number_evidence", []).extend(
            dict(n, source_id=sid, origin="text", content_level=s["content_level"])
            for n in numerical_claims(s["text"])
        )
        card["sources"].append(
            dict(
                id=sid,
                source_id=sid,
                origin_group=s["origin_group"],
                role="corroboration",
                url=s["url"],
                publisher=s["publisher"],
                content_level=s["content_level"],
                captured_at=s["captured_at"],
                content_sha256=s["content_hash"],
            )
        )
    card["coverage"].update(
        has_multiple_sources=len(card["sources"]) > 1,
        independent_fact_bodies=r["blocks"][0]["independent_bodies"] if r["blocks"] else 0,
        has_fulltext=any(s["content_level"] == "fulltext" for s in card["sources"]),
    )
    a.update(
        evidence_card=card,
        article_id=r["article_id"],
        zh=r["title_zh"] or a["title"],
        published_facts=[c["text"] for c in r["blocks"] if c["kind"] != "inference"],
        open_questions=r.get("unknowns", []),
    )
    return a


def report_row(r):
    data = {k: v for k, v in r.items() if k not in ("article", "sources", "kept", "blocks", "prior")}
    data.update(
        primary_article_id=r["article_id"],
        sources=[{k: v for k, v in s.items() if k != "text"} for s in r["sources"].values()],
    )
    if r.get("grade") and r["grade"] != "X":
        data.update(
            blocks=[dict(text=c["text"], claim_id=c["claim_id"]) for c in used(r)],
            used_claim_ids=[c["claim_id"] for c in used(r)],
            decision_reason=r["reason"],
        )
    return data


def build(
    candidates,
    day,
    budget,
    history,
    *,
    p1=False,
    flex=False,
    tracking=False,
    mobile=False,
    strict=False,
    search=False,
    frozen=False,
    extras=None,
    comparison=None,
    long_preview=None,
    facts_v2=False,
):
    history = deepcopy(history)
    rows, selected, reserves = investigate(candidates, day, budget, p1, flex, search, frozen)
    additional = list(supplements(extras or [], rows, day))
    edit(selected + reserves + additional, budget, p1, facts_v2=facts_v2)
    due = track(selected + reserves, history, day, budget) if tracking else []
    main, problems = arrange(selected, reserves, mobile, strict or facts_v2)
    for r in additional:
        grade(r)
    extras_ready = [r for r in additional if r["grade"] == "C"]
    if long_preview:
        expanded, _, _ = render(deepcopy(main), deepcopy(extras_ready), target=18000)
        long_preview.mkdir(parents=True, exist_ok=True)
        (long_preview / (day + "-AM-long.md")).write_text(expanded, encoding="utf8")
    text, shown, layout = render(main, extras_ready)
    if tracking:
        record(main, history, day)
    articles = [archive_article(r, day) for r in main]
    marked = "\n\n".join(
        f"<!-- article_id:{r['article_id']} -->\n" + "\n".join(c["text"] for c in used(r)) for r in main
    )
    report = validate_main_digest_evidence(marked, [a["evidence_card"] for a in articles])
    if not report.get("validation_complete"):
        raise ValueError("incomplete final evidence mapping")
    disputed = [r for r in rows if r["disputed"] and r["decision"] != "investigation_cap"]
    verified = sum(r["kept"].get("fact", {}).get("independent_bodies", 0) >= 2 for r in disputed)
    if comparison and not budget.rejected and budget.left() > 5:
        from .morning_compare import pair

        try:
            pair(day, main, render(main, [])[0], comparison)
            report["blind_pair"] = "created"
        except Exception as exc:
            report["blind_pair"] = type(exc).__name__
    budget.phase("ready", 30)
    if budget.left() <= 0:
        raise TimeoutError("AM generation deadline")
    other = [r["article_id"] for r in main if r["section"] != HEAD]
    with_body = [r for r in main if any(s["content_level"] == "fulltext" for s in r["sources"].values())]
    lost = sum(r["grade"] == "D" for r in with_body)
    metrics = dict(
        body_selected=len(with_body),
        title_only_with_body=lost,
        title_only_rate=lost / len(with_body) if with_body else None,
        dropped=sum(r.get("grade") == "X" for r in rows),
        replaced=sum(r.get("decision") == "replaced" for r in rows),
        selected_events=len(main),
        extra_events=len(shown) - len(main),
        claimed=sum(len(used(r)) for r in shown) + len(layout["overview"]),
        independent=sum(r["kept"].get("fact", {}).get("independent_bodies", 0) >= 2 for r in main),
    )
    if facts_v2:
        metrics.update(
            core_origins=Counter(r.get("core_origin", "missing") for r in main if r["grade"] != "D"),
            initial_missing_core=sum("fact" not in r["kept"] for r in selected),
            missing_core=sum("fact" not in r["kept"] for r in main),
            effective_events=sum(r["grade"] in ("A", "B", "C") for r in main),
            events_with_rejections=sum(any("reason_code" in c for c in r["claims"])
                                       for r in selected + reserves + additional),
            rejected_claims=Counter(c["reason_code"] for r in selected + reserves + additional
                                    for c in r["claims"] if "reason_code" in c),
        )
    report.update(
        schema_version=3,
        metrics=metrics,
        uninvestigated_disputes=sum(r["disputed"] and r["decision"] == "investigation_cap" for r in rows),
        layout_contract=layout,
        coverage_problems=problems,
        events=[report_row(r) for r in rows + additional],
        stories=[report_row(r) for r in shown],
        review_sample=[r["article_id"] for r in main if r["section"] == HEAD]
        + random.Random(day).sample(other, min(len(other), max(2, (len(other) + 4) // 5))),
        due=due,
        disputes=dict(investigated=len(disputed), verified=verified, unresolved=len(disputed) - verified),
        rewrite=dict(
            items=[
                dict(article_id=r["article_id"], status=r.get("repair", "not_needed"))
                for r in selected + reserves
            ]
        ),
        run=dict(
            run_key=day + "-AM",
            pipeline_version=3,
            prompt_version="AM-7" if facts_v2 else "AM-6",
            facts_v2=facts_v2,
            model=DEEPSEEK_MODEL,
            counters=budget.counts,
            timings=budget.timings,
            failures=budget.failures,
            outcome="ready",
        ),
    )
    return dict(
        summary=text,
        report=report,
        articles=articles,
        history=history if tracking else None,
        links=list(dict.fromkeys(r["sources"][sid]["url"] for r in shown for sid in r["source_ids"])),
        repos=[r["article"] for r in shown if r["article"].get("full_name")],
    )


def generate(sent, day, shadow):
    budget = Budget(min(30, int(os.getenv("AM_MODEL_LIMIT", "0"))))
    if enabled("FLEX") and not enabled("P1"):
        raise ValueError("AM_FLEX requires AM_P1")
    if budget.limit <= 0:
        raise ValueError("AM_MODEL_LIMIT must be explicitly positive")
    context = active.set(budget)
    output = Path("reports/shadow") if shadow else Path("digests/quality/diagnostics")
    try:
        candidates = fetch_all_feeds(skip_links=sent, retain_candidates=True)
        history = (
            json.loads(HISTORY.read_text(encoding="utf8")) if enabled("TRACK") and HISTORY.exists() else {}
        )
        extras = list(extra_candidates(budget)) if enabled("EXTRAS") else []
        result = build(
            candidates,
            day,
            budget,
            history,
            p1=enabled("P1"),
            flex=enabled("FLEX"),
            mobile=enabled("MOBILE"),
            tracking=enabled("TRACK"),
            strict=not shadow or enabled("STRICT"),
            facts_v2=enabled("FACTS_V2"),
            search=enabled("SEARCH"),
            extras=extras,
            long_preview=output if shadow and enabled("MOBILE") else None,
            comparison=output if shadow and enabled("COMPARE") else None,
        )
        if shadow:
            result["report"]["run"]["outcome"] = "shadow"
            save(output / (day + "-AM.json"), result["report"])
            (output / (day + "-AM.md")).write_text(result["summary"], encoding="utf8", newline="\n")
        return result
    except Exception as exc:
        save(
            output / (day + "-AM-failure.json"),
            dict(
                error=type(exc).__name__,
                counters=budget.counts,
                failures=budget.failures,
                timings=budget.timings,
            ),
        )
        if shadow:
            print(json.dumps(dict(error=type(exc).__name__, counters=budget.counts,
                                  failures=[x[:2] for x in budget.failures])))
        raise
    finally:
        active.reset(context)


if __name__ == "__main__":
    # Explicit preflight, independent of the AM scheduling window. Never enter main().
    if os.getenv("AM_MODE") != "shadow" or enabled("SEARCH"):
        raise SystemExit("Preview requires shadow mode with search disabled")
    result = generate(load_sent_links(), datetime.now(TZ).date().isoformat(), shadow=True)
    report = result["report"]
    print(json.dumps(dict(
        counts=report["run"]["counters"], timings=report["run"]["timings"],
        failures=[x[:2] for x in report["run"]["failures"]],
        grades=Counter(s["grade"] for s in report["stories"]),
        main_grades=Counter(s["grade"] for s in report["stories"] if not s.get("extra")),
        overview=len(report["layout_contract"]["overview"]),
        metrics=report["metrics"], coverage=report["coverage_problems"],
        chars=report["layout_contract"]["chinese_chars"],
        disputes=report["disputes"],
        reasons=Counter(s["reason"] for s in report["stories"]),
        claim_status=Counter(c["status"] for s in report["events"] for c in s["claims"]),
        repair=Counter(s["status"] for s in report["rewrite"]["items"]),
    ), ensure_ascii=False))
    if report["coverage_problems"]:
        raise SystemExit("Preview did not pass live coverage")
