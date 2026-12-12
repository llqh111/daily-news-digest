"""Blinded writing comparison. Only invoked by the explicitly budgeted shadow run."""

import json
import math
import secrets
from copy import deepcopy
from pathlib import Path
from datetime import date

from .ai import _build_system_prompt, _call_deepseek_once
from .morning_budget import active, save
from .morning_events import token
from .morning_facts import material
from .quality import (
    parse_main_items,
    strip_internal_article_ids,
    validate_digest_layout,
)


def pair(day, rows, new_text, output):
    # Freeze primary and supplementary material in memory, archive only fingerprints.
    frozen = {
        r["article_id"]: dict(
            title=r["article"]["title"],
            category=r["category"],
            publisher=r["sources"]["s0"]["publisher"],
            url=r["sources"]["s0"]["url"],
            tier="headline" if r["section"] == "🔥 今日头牌" else "brief",
            sources=material(r),
        )
        for r in rows
    }
    payload = json.dumps(frozen, ensure_ascii=False)
    response = _call_deepseek_once(
        _build_system_prompt(is_batch=True),
        day
        + " 上海晨报，只使用以下冻结素材。每条标题前输出 <!-- article_id:完整键 -->，保留原始来源行。\n"
        + payload,
        thinking_enabled=False,
    )
    old = response["choices"][0]["message"]["content"]
    validate_digest_layout(old, list(frozen))
    for item in parse_main_items(old):
        if frozen[item["article_id"]]["url"] not in item["content"]:
            raise ValueError("control source mismatch")
    ids = [r["event_id"] for r in rows]
    return blind_experiment(day, "writing", strip_internal_article_ids(old), new_text,
                            token(payload), output, meta=dict(total_items=len(ids),
                            baseline_ids=ids, candidate_ids=ids))


def blind(day, old, new, fingerprint, output):
    folder = output / "blind" / day
    folder.mkdir(parents=True, exist_ok=False)
    version = secrets.choice(["A", "B"])
    for name in ("A", "B"):
        (folder / (name + ".md")).write_text(new if name == version else old, encoding="utf8")
    save(output / "keys" / (day + ".json"), dict(new=version, input_hash=fingerprint))
    save(
        folder / "review.json",
        dict(
            winner="",
            reason="",
            errors=[],
            major_misses=[],
            criteria=["准确性", "信息增量", "个人用途", "分析依据", "阅读负担"],
        ),
    )


def summarize(folder=Path("reports/shadow")):
    wins = ties = valid = errors = misses = 0
    for path in folder.glob("blind/*/review.json"):
        row = json.loads(path.read_text(encoding="utf8"))
        if row["winner"] not in ("A", "B", "tie") or not row["reason"].strip():
            continue
        version = json.loads((folder / "keys" / (path.parent.name + ".json")).read_text(encoding="utf8"))[
            "new"
        ]
        valid += 1
        wins += row["winner"] == version
        ties += row["winner"] == "tie"
        errors += len(row["errors"])
        misses += len(row.get("major_misses", []))
    runs = [json.loads(path.read_text(encoding="utf8")) for path in folder.glob("????-??-??-AM.json")]
    elapsed = sorted(r["run"]["timings"]["ready"] for r in runs)
    failed = len(list(folder.glob("????-??-??-AM-failure.json")))
    return dict(
        observed=len(runs),
        failures=failed,
        ready_p95=elapsed[math.ceil(len(elapsed) * 0.95) - 1] if elapsed else None,
        valid=valid,
        wins=wins,
        ties=ties,
        errors=errors,
        win_rate=wins / valid if valid else None,
        major_misses=misses,
        preference_passed=valid >= 14 and wins / valid >= 0.6 and not errors and not misses,
    )


def blind_experiment(day, track, baseline_text, candidate_text, fingerprint, output, meta=None):
    """Create a blinded A/B pair under blind/<track>/<day> for v2 7-day evaluation."""
    if track not in ("writing", "ranking"):
        raise ValueError(f"unsupported track: {track}")
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("invalid comparison date")
    folder = Path(output) / "blind" / track / day
    folder.mkdir(parents=True, exist_ok=False)
    version = secrets.choice(["A", "B"])
    for name in ("A", "B"):
        (folder / (name + ".md")).write_text(
            candidate_text if name == version else baseline_text, encoding="utf8"
        )
    save(
        Path(output) / "keys" / track / (day + ".json"),
        dict(new=version, track=track, day=day, input_hash=fingerprint, meta=meta or {},
             hashes={k: token((folder / (k + ".md")).read_text(encoding="utf8")) for k in ("A", "B")}),
    )
    save(
        folder / "review.json",
        dict(
            track=track,
            major_events=[],
            instructions="独立列出重大事件，再逐项填写 event 名称和 A、B 是否覆盖（布尔值）。确认真实日期和独立评阅后填写 independent_review。",
            independent_review=False,
            duplicate_regressions=None,
            winner="",
            reason="",
            errors=[],
            major_misses=[],
            duplicate_items=None,
            total_items=(meta or {}).get("total_items", 0),
            criteria=["准确性", "可读性", "信息增量", "实用性"],
        ),
    )
    return dict(day=day, track=track, input_hash=fingerprint, folder=str(folder))


class _FrozenSelection:
    """Use one physical request budget and replay only the identical selection inputs."""

    def __init__(self, budget):
        self.budget = budget
        self.answers = {}
        self.replay = False

    def __getattr__(self, name):
        return getattr(self.budget, name)

    def ask(self, name, prompt, payload):
        if name not in ("group", "rank"):
            return self.budget.ask(name, prompt, payload)
        key = (name, prompt, json.dumps(payload, sort_keys=True, ensure_ascii=False))
        if self.replay:
            answer, failures = self.answers[key]
            self.failures.extend(deepcopy(failures))
            return deepcopy(answer)
        start = len(self.failures)
        answer = self.budget.ask(name, prompt, payload)
        self.answers[key] = deepcopy((answer, self.failures[start:]))
        return answer


def compare_ranking(
    day,
    candidates,
    history,
    budget_factory,
    output,
    *,
    facts_v2=True,
    analysis_v2=False,
    mobile=True,
    strict=True,
    extras=None,
):
    """Run baseline vs rank_v2 on the exact same frozen candidates and writing logic."""
    from .morning import build

    frozen_candidates = deepcopy(candidates)
    frozen_history = deepcopy(history)
    frozen_extras = deepcopy(extras) if extras is not None else []
    fingerprint = token(json.dumps(
        dict(day=day, candidates=frozen_candidates, history=frozen_history, extras=frozen_extras,
             facts_v2=facts_v2, analysis_v2=analysis_v2, mobile=mobile, strict=strict),
        sort_keys=True, ensure_ascii=False, default=str,
    ))
    common = dict(
        p1=True,
        flex=False,
        tracking=True,
        mobile=mobile,
        strict=strict,
        search=False,
        frozen=True,
        facts_v2=facts_v2,
        analysis_v2=analysis_v2,
    )
    budget = budget_factory()
    shared = _FrozenSelection(budget)

    def run(use_v2):
        shared.replay = use_v2
        context = active.set(budget)
        try:
            return deepcopy(build(
                deepcopy(frozen_candidates), day, shared, deepcopy(frozen_history),
                extras=deepcopy(frozen_extras), rank_v2=use_v2, **common,
            ))
        finally:
            active.reset(context)

    base_res = run(False)
    v2_res = run(True)
    ranking_cmp = v2_res["report"]["ranking_comparison"]

    def final_ids(result):
        return [r["event_id"] for r in result["report"]["stories"] if not r.get("extra")]

    baseline = final_ids(base_res)
    candidate = final_ids(v2_res)
    major = {r["event_id"] for r in v2_res["report"]["events"] if r.get("public", 0) >= 8}
    major.update(ranking_cmp["major_baseline"] + ranking_cmp["major_rank_v2"])
    meta = dict(
        baseline_ids=baseline, candidate_ids=candidate, rank_v2_ids=candidate,
        active_mode=ranking_cmp["active_mode"], fallback=ranking_cmp["fallback"],
        displaced=ranking_cmp["displaced"],
        major_baseline=sorted(major.intersection(baseline)),
        major_rank_v2=sorted(major.intersection(candidate)),
        major_dropped_by_v2=sorted(major.intersection(baseline).difference(candidate)),
        total_items=len(v2_res["report"]["stories"]),
        calls=budget.counts["calls"], limit=budget.limit,
        complete=strict and not budget.rejected and not any(
            "budget_exhausted" in failure for failure in budget.failures),
    )
    pair_info = blind_experiment(
        day, "ranking", base_res["summary"], v2_res["summary"], fingerprint, output, meta=meta
    )
    return dict(pair_info, baseline=base_res["report"], candidate=v2_res["report"], meta=meta)


def _review(folder, track, path):
    day = path.parent.name
    if date.fromisoformat(day).isoformat() != day:
        return
    row = json.loads(path.read_text(encoding="utf8"))
    key = json.loads((folder / "keys" / track / (day + ".json")).read_text(encoding="utf8"))
    version = key["new"]
    meta = key["meta"]
    texts = {k: (path.parent / (k + ".md")).read_text(encoding="utf8") for k in ("A", "B")}
    if (key["day"] != day or key["track"] != track or row["track"] != track
            or version not in ("A", "B") or not isinstance(key["input_hash"], str)
            or not key["input_hash"].strip() or row["independent_review"] is not True
            or row["winner"] not in ("A", "B", "tie") or not isinstance(row["reason"], str)
            or not row["reason"].strip() or not all(t.strip() for t in texts.values())
            or texts["A"].strip() == texts["B"].strip()
            or key["hashes"] != {k: token(t) for k, t in texts.items()}):
        return
    for field in ("baseline_ids", "candidate_ids"):
        ids = meta[field]
        if (not isinstance(ids, list) or not ids or len(set(ids)) != len(ids)
                or not all(isinstance(i, str) and i.strip() for i in ids)):
            return
    same = set(meta["baseline_ids"]) == set(meta["candidate_ids"])
    if track == "writing" and (not same or meta["total_items"] != len(meta["candidate_ids"])):
        return
    if track == "ranking" and (same or meta["active_mode"] != "rank_v2" or meta["fallback"]
            or meta["complete"] is not True or not 0 < meta["calls"] <= meta["limit"]
            or meta["rank_v2_ids"] != meta["candidate_ids"]):
        return
    if (not all(isinstance(row[k], list) for k in ("errors", "major_misses", "major_events"))
            or not row["major_events"]
            or any(type(row[k]) is not int or row[k] < 0
                   for k in ("duplicate_items", "duplicate_regressions", "total_items"))
            or not row["duplicate_items"] <= row["total_items"] == meta["total_items"]
            or row["total_items"] < len(meta["candidate_ids"])):
        return
    coverage = {"A": 0, "B": 0}
    seen = set()
    for event in row["major_events"]:
        name = event["event"].strip()
        if not name or name in seen:
            return
        seen.add(name)
        for side in coverage:
            if type(event[side]) is not bool:
                return
            coverage[side] += event[side]
    other = "B" if version == "A" else "A"
    return row, version, coverage[other], coverage[version], len(seen)


def summarize_v2(folder=Path("reports/shadow"), track="writing"):
    """Summarize v2 7-day blinded evaluation (ties count in denominator; >=70% win rate, >=7 days)."""
    folder = Path(folder)
    wins = ties = valid = errors = misses = dup_items = total_items = 0
    if track not in ("writing", "ranking"):
        raise ValueError("unsupported track")
    invalid = regressions = major_count = base_hits = new_hits = 0
    for path in sorted(folder.glob(f"blind/{track}/*/review.json")):
        try:
            result = _review(folder, track, path)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            result = None
        if not result:
            invalid += 1
            continue
        row, version, base, new, count = result
        valid += 1
        wins += row["winner"] == version
        ties += row["winner"] == "tie"
        errors += len(row["errors"])
        misses += len(row["major_misses"])
        regressions += row["duplicate_regressions"]
        dup_items += row["duplicate_items"]
        total_items += row["total_items"]
        base_hits += base
        new_hits += new
        major_count += count
    runs = [json.loads(path.read_text(encoding="utf8")) for path in folder.glob("????-??-??-AM.json")]
    elapsed = sorted(r["run"]["timings"]["ready"] for r in runs if "ready" in r.get("run", {}).get("timings", {}))
    calls = [r["run"]["counters"].get("calls", 0) for r in runs]
    failed = len(list(folder.glob("????-??-??-AM-failure.json")))
    dup_rate = dup_items / total_items if total_items else None
    win_rate = wins / valid if valid else None
    passed = (
        valid >= 7
        and win_rate is not None
        and win_rate >= 0.7
        and not errors
        and not misses
        and not regressions
        and new_hits >= base_hits
        and dup_rate is not None and dup_rate < 0.05
    )
    return dict(
        track=track,
        incomplete_or_invalid=invalid,
        duplicate_regressions=regressions,
        baseline_major_coverage=base_hits / major_count if major_count else None,
        candidate_major_coverage=new_hits / major_count if major_count else None,
        status="evaluated" if valid else "engineering_only",
        observed=len(runs),
        failures=failed,
        ready_p95=elapsed[math.ceil(len(elapsed) * 0.95) - 1] if elapsed else None,
        max_calls=max(calls) if calls else None,
        valid=valid,
        wins=wins,
        ties=ties,
        errors=errors,
        major_misses=misses,
        duplicate_items=dup_items,
        total_items=total_items,
        duplicate_rate=dup_rate,
        win_rate=win_rate,
        preference_passed=passed,
    )


if __name__ == "__main__":
    print(json.dumps({t: summarize_v2(track=t) for t in ("writing", "ranking")}, ensure_ascii=False))
