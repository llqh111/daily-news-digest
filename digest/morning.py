"""Opt-in AM pipeline. The caller owns delivery and receipt persistence."""

import json
import os
import random
from collections import Counter
from copy import deepcopy
from datetime import date, datetime
from pathlib import Path

from .config import DEEPSEEK_MODEL, TZ
from .evidence import build_article_id, build_evidence_card, normalize_url
from .fetch import fetch_all_feeds
from .morning_budget import Budget, active, save
from .morning_events import investigate, prepare, record, token, track
from .morning_facts import edit, source
from .morning_layout import EXTRA, HEAD, _incident_keys, arrange, grade, render, used
from .numeric_evidence import numerical_claims
from .quality import validate_main_digest_evidence
from .storage import load_sent_github_repos, load_sent_links

HISTORY = Path("digests/meta/morning-history.json")
MAX_AM_MODEL_LIMIT = 120


def enabled(key):
    return os.getenv("AM_" + key) == "1"


def extra_candidates(budget, sent=None):
    from .bio import _collect_bio_candidates
    from .github import _collect_candidates, _select_repos
    from .search_provider import web_search
    from .signals import _collect_signal_candidates

    sent_urls = {normalize_url(u) for u in (sent or ()) if u}

    def tools():
        items = []
        for a in _select_repos(*_collect_candidates(), load_sent_github_repos())[:2]:
            desc = (a.get("description") or "").strip()
            name = a["full_name"]
            summary = desc if name.lower() in desc.lower() else (f"{name}: {desc}" if desc else name)
            items.append(dict(a, title=name, summary=summary, source="GitHub"))
        return items

    def scout():
        if not enabled("SEARCH"):
            return []
        return [
            dict(a, summary=a.get("snippet", ""))
            for a in web_search("AI coding agent open source release benchmarks today", num=2)
        ]

    def signals():
        return _collect_signal_candidates(skip_links=sent)

    for section, collect in zip(EXTRA, [scout, tools, _collect_bio_candidates, signals]):
        if budget.left() < 90:
            break
        try:
            emitted = 0
            for a in sorted(collect(), key=lambda x: x.get("score", 0), reverse=True):
                link = a.get("link") or a.get("url", "")
                if section != "🔥 GitHub 热榜" and link and normalize_url(link) in sent_urls:
                    continue
                yield dict(
                    a,
                    extra=section,
                    category="科技",
                    link=link,
                    source=a.get("source") or "原文",
                )
                emitted += 1
                if emitted >= 2:
                    break
        except Exception as exc:
            budget.failures.append([section, type(exc).__name__])


def _merge_source(row, extra_src):
    """Merge a colliding supplement source into the main row, keeping the fuller body as s0."""
    urls = {normalize_url(s["url"]) for s in row["sources"].values()}
    order = {"headline": 0, "summary": 1, "fulltext": 2}
    url = normalize_url(extra_src["url"])
    existing = next((key for key, src in row["sources"].items() if normalize_url(src["url"]) == url), None)
    if existing and order[extra_src["content_level"]] > order[row["sources"][existing]["content_level"]]:
        row["sources"][existing] = dict(extra_src, source_id=existing)
    if url not in urls:
        if order[extra_src["content_level"]] > order[row["sources"]["s0"]["content_level"]]:
            old_s0 = row["sources"]["s0"]
            row["sources"]["s0"] = dict(extra_src, source_id="s0")
            if len(row["sources"]) < 3:
                sid = next(key for key in ("s1", "s2") if key not in row["sources"])
                row["sources"][sid] = dict(old_s0, source_id=sid)
        elif len(row["sources"]) < 3:
            sid = next(key for key in ("s1", "s2") if key not in row["sources"])
            row["sources"][sid] = dict(extra_src, source_id=sid)
    if "depth" in row:
        row["depth"] = max(order[s["content_level"]] for s in row["sources"].values())
    row.setdefault("merged_supplements", []).append(extra_src["url"])


def supplements(candidates, selected, day, *, merge=True):
    from .backfill import _same_event

    seen_url = {normalize_url(s["url"]): r for r in selected for s in r["sources"].values()}
    seen_extra_urls = set()
    extra_titles = []
    for a in candidates:
        extra_src = source(a, 0)
        if not extra_src:
            continue
        norm_url = normalize_url(a["link"])
        if norm_url in seen_extra_urls or any(_same_event(a["title"], t) for t in extra_titles):
            continue
        matched = seen_url.get(norm_url) or next(
            (r for r in selected if _same_event(a["title"], r["article"]["title"])), None
        )
        if matched is not None:
            if merge:
                primary = matched["sources"]["s0"]
                _merge_source(matched, extra_src)
                if primary is not matched["sources"]["s0"]:
                    # Keep the archived evidence card and the rendered primary source aligned.
                    article = matched["article"].copy()
                    for field in ("backfill", "backfill_source", "canonical_url", "published"):
                        article.pop(field, None)
                    article.update(title=a["title"], link=a["link"], source=extra_src["publisher"],
                                   published=a.get("published"), summary=a.get("summary", ""),
                                   fulltext=a.get("fulltext", ""))
                    matched["article"] = article
                    matched["article_id"] = build_article_id(article, day)
                    matched["article_ids"] = list(dict.fromkeys([matched["article_id"], *matched["article_ids"]]))
            seen_url[norm_url] = matched
            continue
        seen_extra_urls.add(norm_url)
        extra_titles.append(a["title"])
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
    data = {k: v for k, v in r.items() if k not in ("article", "sources", "kept", "blocks", "prior", "rank_v2_key")}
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
    analysis_v2=False,
    rank_v2=False,
):
    analysis_v2 = bool(analysis_v2 and facts_v2)
    history = deepcopy(history)
    report_meta = {}
    extras = list(extras or [])

    def enrich(pool):
        # Merge before scoring. Only actual writing candidates can suppress a sidebar item.
        list(supplements(extras, pool, day))

    rows, selected, reserves = investigate(
        candidates, day, budget, p1, flex, search, frozen,
        history=history, rank_v2=rank_v2, report_meta=report_meta, enrich=enrich if extras else None,
    )
    additional = list(supplements(extras, selected + reserves, day, merge=False))
    due = []

    def check_history():
        due.extend(track(selected + reserves, history, day, budget))

    edit(selected + reserves + additional, budget, p1, facts_v2=facts_v2, analysis_v2=analysis_v2,
         before_analysis=check_history if tracking and analysis_v2 else None)
    if tracking and not analysis_v2:
        check_history()
    main, problems = arrange(selected, reserves, mobile, strict or facts_v2)
    for r in additional:
        grade(r)
    main_incidents = {k for r in main for k in _incident_keys(r)}
    main_urls = {normalize_url(s["url"]) for r in main for s in r["sources"].values()}
    extras_ready = []
    duplicate_supplements = 0
    for r in additional:
        if r["grade"] != "C":
            continue
        if (
            normalize_url(r["sources"]["s0"]["url"]) in main_urls
            or bool(_incident_keys(r) & main_incidents)
        ):
            r.update(decision="duplicate_supplement", grade="X")
            duplicate_supplements += 1
            continue
        extras_ready.append(r)
    if long_preview:
        expanded, _, _ = render(deepcopy(main), deepcopy(extras_ready), target=18000, mobile=mobile)
        long_preview.mkdir(parents=True, exist_ok=True)
        (long_preview / (day + "-AM-long.md")).write_text(expanded, encoding="utf8")
    text, shown, layout = render(main, extras_ready, mobile=mobile)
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
            pair(day, main, render(deepcopy(main), [], mobile=mobile)[0], comparison)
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
    if analysis_v2:
        metrics.update(
            analysis_candidates=sum(bool(r.get("analysis_candidate")) for r in selected + reserves),
            analysis_kept=sum("analysis" in r["kept"] and r["grade"] == "A" for r in main),
            analysis_statuses=Counter(
                r["analysis_status"] for r in selected + reserves if r.get("analysis_status")
            ),
        )
    metrics.update(
        merged_supplements=sum(len(r.get("merged_supplements", [])) for r in rows),
        duplicate_supplements_dropped=duplicate_supplements,
    )
    report.update(
        schema_version=3,
        metrics=metrics,
        ranking_comparison=report_meta.get("ranking_comparison"),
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
            prompt_version="AM-8" if analysis_v2 else ("AM-7" if facts_v2 else "AM-6"),
            facts_v2=facts_v2,
            analysis_v2=analysis_v2,
            rank_v2=rank_v2,
            model=DEEPSEEK_MODEL,
            model_limit=budget.limit,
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


def trial_day(day, shadow):
    """One seven-day live window, measured by the Shanghai date used for the receipt."""
    start = os.getenv("AM_TRIAL_START")
    if shadow or not start or not all(enabled(k) for k in ("P1", "FACTS_V2", "TRACK")):
        return None
    try:
        first = date.fromisoformat(start)
    except ValueError:
        return None
    offset = (date.fromisoformat(day) - first).days
    return offset + 1 if first.isoformat() == start and 0 <= offset < 7 else None


def generate(sent, day, shadow):
    trial = trial_day(day, shadow)
    budget = Budget(min(MAX_AM_MODEL_LIMIT, int(os.getenv("AM_MODEL_LIMIT", "0"))))
    if trial:
        budget.limit = min(budget.limit, 60)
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
        extras = list(extra_candidates(budget, sent=sent)) if enabled("EXTRAS") else []
        facts_v2 = enabled("FACTS_V2")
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
            facts_v2=facts_v2,
            analysis_v2=facts_v2 and (trial is not None or enabled("ANALYSIS_V2")),
            rank_v2=trial is not None or enabled("RANK_V2"),
            search=enabled("SEARCH"),
            extras=extras,
            long_preview=output if shadow and enabled("MOBILE") else None,
            comparison=output if shadow and enabled("COMPARE") else None,
        )
        if trial:
            result["report"]["run"]["trial_day"] = trial
            ranking = result["report"]["ranking_comparison"]
            print(json.dumps(dict(trial_day=trial, ranking=ranking["active_mode"],
                                  fallback=ranking["fallback"], calls=budget.counts["calls"],
                                  analysis_kept=result["report"]["metrics"]["analysis_kept"])))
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
        ranking={k: v for k, v in (report.get("ranking_comparison") or {}).items()
                 if k in ("active_mode", "fallback")},
    ), ensure_ascii=False))
    if report["coverage_problems"]:
        raise SystemExit("Preview did not pass live coverage")
