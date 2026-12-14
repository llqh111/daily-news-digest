"""Two-pass AM selection and as-of history. Only delivered updates enter history."""

import hashlib
import re
from collections import Counter
from datetime import date, timedelta
from urllib.parse import urlsplit

from .config import _PERSONAL_RE, CATEGORY_QUOTA
from .evidence import build_article_id, normalize_url
from .morning_facts import clean, passages, source
from .numeric_evidence import numerical_claims
from .scoring import title_keywords
from .triage import assign_article_tiers, triage_with_deepseek

RANK_WEIGHTS = {
    "public": 0.25,
    "personal": 0.20,
    "novelty": 0.20,
    "evidence": 0.15,
    "decision": 0.10,
    "depth_potential": 0.10,
}

GROUP = """将同一事件用相同的 subject,action,object,time_scope 四个字段标识。区分提案、生效、不同产品和日期。
另给稳定的 thread（主体加具体产品或政策，用于跨期追踪）、disputed 布尔值、major 布尔值。
返回示例：{"1":{"subject":"主体","action":"动作","object":"对象","time_scope":"时间","thread":"稳定主题","disputed":false,"major":false}}。
每条输入编号都必须返回 JSON 对象；不确定的字段填空字符串 ""，不得返回 null、数组或裸字符串。
不同报道只在主体动作对象时间均确定时归并。disputed 仅表示本项事实被不同来源明确否认或相互矛盾，题材敏感或存在不同评论不等于事实冲突。"""
RANK = """按实际材料终选，返回 public(影响范围、实际后果和紧迫性0到10), personal(PC游戏MOD、AI编程、
Agent、本地模型、前沿技术和投资实际用途0到10), novelty(相对已送达记录prior新增的动作、数字或更正0到10，纯重复给0),
decision(有证据支持的具体用途或可改变的选择0到10，缺少用途记0), depth_potential(是否包含有意义的对照、限制或机制0到10),
new(新增事实), why(为什么值得读), disputed(布尔), promotion(只有宣传或热度的布尔值),
pure_repeat(相对prior无新增事实的布尔值), use(具体用途，没有则空)。
评级依据为实际新增事实和可影响的具体决定，不因出现热门词加分。8分以上限重大公共事件或明确改变读者当前操作的更新。
只在本项事实有明确冲突时标 disputed，不因事件本身引发争论而标记。广告、折扣码、无关体育娱乐和没有任何新增事实的导流内容标 promotion。
每项必填 same_event（同事件所有报道统一填写本次输入里最小编号字符串，单独事件填自身编号）。
例如第2、5、9项是同一事故的初报、伤亡更新和现场视频，三项都填 "2"。跨栏目转载、发布与转述同一发布也归并。
同一场峰会/同一次出访或同一公告的综合报道与单一侧重报道（例如一篇涵盖某领导人赴会的多项主张，另一篇聚焦其中一项表态）也填同一 same_event。
同一主体的不同动作或时间不合并。"""
DELTA = """比较过去成功送达事实和本次核实事实，区分新增、修正、仅重复、待核实。
返回 delta 和被修正的原句 old。只有证据明确推翻原说法时才返回修正。"""
REVIEW = """按条件核对到期判断，只能使用给定证据，返回 result(成立/未成立/部分成立/材料不足)，
quote(本次原文连续摘录)和 reason(依据或误判原因)。"""


def token(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def group(articles, budget, expanded):
    pool = {}
    for art in articles:
        for a in [art, *(art.get("alternates", [])[:3] if expanded else [])]:
            if source(a, 0):
                pool.setdefault(normalize_url(a["link"]), a)
    numbered = {str(i): a for i, a in enumerate(pool.values(), 1)}
    labels = {}
    if expanded:
        for i in range(0, len(numbered), 25):
            batch = list(numbered.items())[i : i + 25]
            labels.update(
                budget.ask(
                    "group",
                    GROUP,
                    {k: [a["title"], str(a.get("published")), a.get("summary", "")[:200]] for k, a in batch},
                )
            )
    events = {}
    # Unlabelled alternatives from the same upstream cluster can straddle batches.
    # Only merge on exact titles when one side has no complete event identity.
    identities, by_title = {}, {}
    for k, d in labels.items():
        identity = tuple(clean(d.get(f)).casefold() for f in ("subject", "action", "object", "time_scope"))
        if all(identity) and k in numbered:
            identities[k] = identity
            by_title.setdefault(clean(numbered[k]["title"]).casefold(), set()).add(identity)
    for k, a in numbered.items():
        d = labels.get(k, {})
        title = clean(a["title"]).casefold()
        matches = by_title.get(title, set())
        key = identities.get(k, (title,))
        if k not in identities and len(matches) == 1:
            key = next(iter(matches))
        if not expanded:
            key = (normalize_url(a["link"]),)
        if key not in events:
            events[key] = dict(
                a,
                peers=[],
                disputed=d.get("disputed") is True,
                major=d.get("major") is True,
                thread=token(clean(d.get("thread")) or key[0] + a["title"]),
                event_id="ev_" + token(str(key)),
            )
        else:
            events[key]["peers"].append(a)
            events[key]["disputed"] |= d.get("disputed") is True
            events[key]["major"] |= d.get("major") is True
    return list(events.values())


def score(value):
    return max(0, min(10, value)) if type(value) in (float, int) else 0


def _valid_dim(value):
    return type(value) in (float, int) and 0 <= value <= 10


def evidence_quality_score(row):
    """Programmatic 0-10 evidence quality from readable body, verifiable detail and source independence."""
    sources = list(row["sources"].values())
    if not sources:
        return 0.0
    levels = [s["content_level"] for s in sources]
    total = 5.0 if "fulltext" in levels else (2.0 if "summary" in levels else 0.0)
    fulltexts = [s for s in sources if s["content_level"] == "fulltext"]
    if fulltexts:
        longest = max(fulltexts, key=lambda s: len(s["text"]))
        if len(passages(longest["text"])) >= 2:
            total += 1.5
        elif len(longest["text"]) >= 200:
            total += 0.75
        if any(numerical_claims(s["text"]) for s in fulltexts):
            total += 1.0
        origins = []
        for src in fulltexts:
            host = (urlsplit(src["url"]).hostname or "").removeprefix("www.")
            group = clean(src.get("origin_group")).casefold()
            digest = src.get("content_hash")
            if not host or not digest or group in ("", "unknown", "未知"):
                continue
            if any(host != h and group != g and digest != d and src["text"] != text
                   for h, g, d, text in origins):
                total += 2.5
                break
            origins.append((host, group, digest, src["text"]))
    return round(min(10.0, max(0.0, total)), 2)


def prior_by_thread(history, day):
    if not isinstance(history, dict) or not day:
        return {}
    latest = {}
    for old in history.get("updates", []) or []:
        if not isinstance(old, dict) or not old.get("thread"):
            continue
        try:
            age = (date.fromisoformat(day) - date.fromisoformat(old["day"])).days
        except (ValueError, KeyError, TypeError):
            continue
        thread = old["thread"]
        if 0 < age <= 180 and old["day"] > latest.get(thread, {}).get("day", ""):
            latest[thread] = old
    return {k: v for k, v in latest.items() if clean(v.get("url")) and clean(v.get("fact"))}


def prepare(a, day):
    sources = {}
    for i, doc in enumerate([a, *a.get("peers", [])[:2]]):
        s = source(doc, i)
        if s:
            sources[s["source_id"]] = s
    return dict(
        article=a,
        article_id=build_article_id(a, day),
        category=a["category"],
        article_ids=[build_article_id(x, day) for x in [a, *a.get("peers", [])]],
        event_id=a["event_id"],
        thread=a["thread"],
        disputed=a["disputed"],
        sources=sources,
        score=a.get("ai_score", a.get("score", 0)),
        lead=a.get("tier") == "headline",
        claims=[],
        issues=[],
        kept={},
        delta="新增",
        prior_event_id=None,
        decision="candidate",
    )


def _duplicate_title(a, b, aligned):
    def normalize(title):
        title = title.casefold().replace("‑", "-")
        title = re.sub(r"\b(?:blasts?|explosions?)\b", "blast", title)
        title = re.sub(r"\binjur(?:ed|es|ies)\b", "injured", title)
        return title

    left, right = (normalize(r["article"]["title"]) for r in (a, b))
    # Preserve version numbers, which title_keywords otherwise discards.
    if re.findall(r"\d+(?:\.\d+)+", left) != re.findall(r"\d+(?:\.\d+)+", right):
        return False
    if re.sub(r"^(?:introducing|announcing) ", "", left) == re.sub(r"^(?:introducing|announcing) ", "", right):
        return True
    words = title_keywords(left) & title_keywords(right)
    if aligned and len(words) >= 2:
        return True
    # The same thread can cover proposals, votes and enactment. Require a
    # shared action as well as overlap before using it without a model vote.
    if a["thread"] == b["thread"] and len(words) >= 3 and words & {
        "blast", "earthquake", "crash", "outage", "passes", "approves", "signs", "launches"
    }:
        return True
    return len(words) >= 4 and bool(words & {"blast", "earthquake", "outage", "crash"}) and bool(
        words & {"factory", "facility", "airport", "hospital", "station", "plant"}
    )


def _consolidate(ordered, numbered, ranks):
    """Keep the strongest draft candidate when a topic spans classification batches."""
    groups, kept, members = {}, [], {}
    for key, row in numbered.items():
        target = str(ranks[key].get("same_event", "")) if isinstance(ranks.get(key), dict) else ""
        if target in numbered and target != key:
            groups[row["event_id"]] = numbered[target]["event_id"]
    for row in ordered:
        group = groups.get(row["event_id"], row["event_id"])
        for other in kept:
            cluster = members[other["event_id"]]
            if not any(_duplicate_title(row, peer, group == groups.get(peer["event_id"], peer["event_id"]))
                       for peer in cluster):
                continue
            cluster.append(row)
            row.update(decision="duplicate", duplicate_of=other["event_id"])
            other["disputed"] |= row["disputed"]
            # A second report is only a lead. It must still pass per-claim verification.
            urls = {normalize_url(s["url"]) for s in other["sources"].values()}
            for src in row["sources"].values():
                if len(other["sources"]) >= 3 or normalize_url(src["url"]) in urls:
                    continue
                sid = next(key for key in ("s1", "s2") if key not in other["sources"])
                other["sources"][sid] = dict(src, source_id=sid)
                urls.add(normalize_url(src["url"]))
            other["article_ids"] = list(dict.fromkeys(other["article_ids"] + row["article_ids"]))
            break
        else:
            kept.append(row)
            members[row["event_id"]] = [row]
    return kept


def choose(rows, budget, flex, *, history=None, day=None, rank_v2=False, report_meta=None):
    numbered = {str(i): r for i, r in enumerate(rows, 1)}
    previous = prior_by_thread(history, day)
    has_history = bool(previous)
    before_failures = len(budget.failures)
    rank_payload = {}
    for k, r in numbered.items():
        item = dict(
            title=r["article"]["title"],
            category=r["category"],
            published=str(r["article"].get("published") or ""),
            sources=[[s["publisher"], s["content_level"], s["text"][:600]] for s in r["sources"].values()],
        )
        if old := previous.get(r["thread"]):
            item["prior"] = dict(day=old["day"], fact=old.get("fact", ""))
            r["prior_preview"] = dict(day=old["day"], event_id=old.get("event_id"), fact=old.get("fact", ""))
        rank_payload[k] = item
    ranks = budget.ask("rank", RANK, rank_payload)
    had_unknown = bool(ranks.keys() - numbered.keys()) or any(
        len(f) >= 2 and f[0] == "rank" and f[1] == "unknown_id_or_format"
        for f in budget.failures[before_failures:]
    )
    v2_dims = ("public", "personal", "novelty", "decision", "depth_potential")
    schema_ok = bool(numbered) and all(
        isinstance(ranks.get(k), dict) and all(_valid_dim(ranks[k].get(dim)) for dim in v2_dims)
        for k in numbered
    )
    fallback = (
        "missing_history" if not has_history
        else "unknown_id" if had_unknown
        else "invalid_rank_schema" if not schema_ok
        else None
    )
    if not fallback and not any(r["thread"] in previous for r in rows):
        fallback = "missing_history"
    for k, r in numbered.items():
        d = ranks.get(k) if isinstance(ranks.get(k), dict) else {}
        a = r["article"]
        r.update(
            new=clean(d.get("new"))[:140],
            why=clean(d.get("why"))[:140],
            use=clean(d.get("use"))[:140],
            public=score(d.get("public")),
            personal=score(d.get("personal")) if clean(d.get("use")) else 0,
        )
        r["disputed"] |= d.get("disputed") is True
        r["depth"] = max(
            ["headline", "summary", "fulltext"].index(s["content_level"]) for s in r["sources"].values()
        )
        if d.get("promotion") is True or ("github trending" in a["source"].lower() and not r["use"]):
            r["decision"] = "tool_only"
        has_update = bool(r["new"] and r["why"])
        if not has_update:
            r["new"] = a["title"]
            r["why"] = "材料有限，按原始重要性评分候补"
            r["personal"] = 0
        r["score"] = max(r["public"], r["personal"]) if d else score(r["score"])
        r["rank"] = (
            r["depth"] > 0,
            r["public"] >= 8,
            has_update,
            r["score"] + (1 if r["depth"] == 2 else 0),
            r["depth"],
            bool(r["use"]),
            str(a.get("published") or ""),
        )
    ordered = sorted((r for r in rows if r["decision"] == "candidate"), key=lambda r: r["rank"], reverse=True)
    ordered = _consolidate(ordered, numbered, ranks)
    for k, r in numbered.items():
        d = ranks.get(k, {})
        r["evidence_quality"] = evidence_quality_score(r)
        r["depth"] = max(["headline", "summary", "fulltext"].index(s["content_level"])
                         for s in r["sources"].values())
        if fallback is None and r["thread"] in previous:
            pub = float(d["public"])
            per = float(d["personal"])
            nov = float(d["novelty"])
            ev = r["evidence_quality"]
            dec = float(d["decision"]) if r["use"] else 0.0
            dep = float(d["depth_potential"])
            weighted = round(
                pub * RANK_WEIGHTS["public"]
                + per * RANK_WEIGHTS["personal"]
                + nov * RANK_WEIGHTS["novelty"]
                + ev * RANK_WEIGHTS["evidence"]
                + dec * RANK_WEIGHTS["decision"]
                + dep * RANK_WEIGHTS["depth_potential"],
                4,
            )
            pure_repeat = bool(previous.get(r["thread"]) and (d.get("pure_repeat") is True or nov == 0))
            r["rank_v2_scores"] = dict(
                public=pub, personal=per, novelty=nov, evidence=ev,
                decision=dec, depth_potential=dep, weighted=weighted,
                novelty_status="known", pure_repeat=pure_repeat,
            )
            r["rank_v2_score"] = weighted
            r["rank_v2_key"] = (
                -int(r["depth"] > 0), -int(pub >= 8), -weighted, -r["depth"], -ev, r["event_id"],
            )
        else:
            r["rank_v2_scores"] = dict(
                evidence=r["evidence_quality"], novelty_status="unknown", fallback=fallback or "missing_history",
            )
            r["rank_v2_score"] = None
            r["rank_v2_key"] = None
    for cat, quota in CATEGORY_QUOTA.items():
        for pos, row in enumerate(r for r in ordered if r["category"] == cat):
            row["fixed_quota_pick"] = pos < quota
    baseline_selected = []
    for cat, limit in ({"国际": 3, "财经": 2, "科技": 1} if flex else CATEGORY_QUOTA).items():
        baseline_selected.extend([r for r in ordered if r["category"] == cat][:limit])
    if flex:
        baseline_selected.extend([r for r in ordered if r not in baseline_selected][: 13 - len(baseline_selected)])
    else:
        alternate = []
        for cat, floor in {"国际": 3, "财经": 2, "科技": 1}.items():
            alternate.extend([r for r in ordered if r["category"] == cat][:floor])
        alternate.extend([r for r in ordered if r not in alternate][: 13 - len(alternate)])
    for row in ordered:
        row["flex_quota_pick"] = row in (baseline_selected if flex else alternate)
    if fallback is None:
        v2_pool = [r for r in ordered if not r["rank_v2_scores"].get("pure_repeat")]
        # Keep incomparable stories in their baseline slots within each category.
        comparable = {
            cat: iter(sorted((r for r in v2_pool if r["category"] == cat and r["rank_v2_key"]),
                             key=lambda r: r["rank_v2_key"]))
            for cat in CATEGORY_QUOTA
        }
        v2_ordered = [next(comparable[r["category"]]) if r["rank_v2_key"] else r for r in v2_pool]
        v2_selected = []
        for cat, limit in CATEGORY_QUOTA.items():
            v2_selected.extend([r for r in v2_ordered if r["category"] == cat][:limit])
    else:
        v2_ordered = ordered
        v2_selected = list(baseline_selected)
    for row in ordered:
        row["baseline_pick"] = row in baseline_selected
        row["rank_v2_pick"] = row in v2_selected
    baseline_ids = {r["event_id"] for r in baseline_selected}
    v2_ids = {r["event_id"] for r in v2_selected}
    displaced = []
    for cat in CATEGORY_QUOTA:
        out_rows = [r for r in baseline_selected if r["category"] == cat and r["event_id"] not in v2_ids]
        in_rows = [r for r in v2_selected if r["category"] == cat and r["event_id"] not in baseline_ids]
        for idx in range(max(len(out_rows), len(in_rows))):
            out_r = out_rows[idx] if idx < len(out_rows) else None
            in_r = in_rows[idx] if idx < len(in_rows) else None
            reason = (
                "pure_repeat" if (out_r and out_r["rank_v2_scores"].get("pure_repeat"))
                else "higher_weighted_score" if (out_r and in_r)
                else "unfilled_slot" if in_r
                else "filtered_out"
            )
            displaced.append(dict(
                category=cat,
                displaced_event_id=out_r["event_id"] if out_r else None,
                displaced_title=out_r["article"]["title"] if out_r else None,
                displaced_public=out_r["public"] if out_r else None,
                displaced_rank_v2=out_r["rank_v2_score"] if out_r else None,
                replaced_by_event_id=in_r["event_id"] if in_r else None,
                replaced_by_title=in_r["article"]["title"] if in_r else None,
                replaced_by_public=in_r["public"] if in_r else None,
                replaced_by_rank_v2=in_r["rank_v2_score"] if in_r else None,
                reason=reason,
            ))
    major_baseline = [r["event_id"] for r in baseline_selected if r["public"] >= 8 or r["article"].get("major")]
    major_v2 = [r["event_id"] for r in v2_selected if r["public"] >= 8 or r["article"].get("major")]
    if report_meta is not None:
        report_meta["ranking_comparison"] = dict(
            active_mode="rank_v2" if (rank_v2 and fallback is None) else "baseline",
            fallback=fallback,
            baseline_ids=[r["event_id"] for r in baseline_selected],
            rank_v2_ids=[r["event_id"] for r in v2_selected],
            displaced=displaced,
            major_baseline=major_baseline,
            major_rank_v2=major_v2,
            major_dropped_by_v2=[eid for eid in major_baseline if eid not in major_v2],
            major_added_by_v2=[eid for eid in major_v2 if eid not in major_baseline],
        )
    use_v2 = bool(rank_v2 and fallback is None)
    selected = list(v2_selected if use_v2 else baseline_selected)
    if use_v2:
        selected = [r for r in v2_ordered if r in selected]
    else:
        selected.sort(key=lambda r: r["rank"], reverse=True)
    reserves = []
    reserve_pool = v2_ordered if use_v2 else ordered
    for cat in CATEGORY_QUOTA:
        reserves.extend([r for r in reserve_pool if r not in selected and r["category"] == cat and r["depth"]][:2])
    for i, r in enumerate(selected):
        r.update(lead=i < 4, decision="selected")
    for r in reserves:
        r["decision"] = "reserve"
    for r in ordered:
        if r["decision"] == "candidate":
            r["decision"] = "below_cutoff"
    return selected, reserves


def investigate(articles, day, budget, p1, flex, search, frozen=False, *,
                history=None, rank_v2=False, report_meta=None, enrich=None):
    from .backfill import backfill_reference_depth
    from .fetch import attach_fulltexts

    events = group(articles, budget, p1)
    if not p1:
        events = assign_article_tiers(triage_with_deepseek(events))
    events.sort(key=lambda a: (a["disputed"], a["major"], a["score"]), reverse=True)
    if not frozen:
        docs = [a for event in events[:39] for a in [event, *event["peers"][:2]]]
        for i in range(0, len(docs), 10):
            if budget.left() < 45:
                break
            attach_fulltexts(docs[i : i + 10])
        if search:
            targets = [
                a
                for a in events[:39]
                if a["major"] or a["disputed"] or _PERSONAL_RE.search(a["title"]) or not a.get("fulltext")
            ]
            for a in targets[:3]:
                if budget.left() < 65:
                    break
                probe = dict(a, fulltext="", ai_score=10)
                backfill_reference_depth([probe])
                if probe.get("backfill"):
                    b = probe["backfill"]
                    a["expanded"] = True
                    a["peers"].insert(
                        0,
                        dict(
                            title=b["candidate_title"],
                            source=b["publisher"],
                            link=b["url"],
                            fulltext=probe["fulltext"],
                        ),
                    )
    if search:
        probes = {
            str(i): [
                a["title"],
                str(a.get("published")),
                a["peers"][0]["title"],
                a["peers"][0].get("fulltext", "")[:700],
            ]
            for i, a in enumerate(events)
            if a.get("expanded")
        }
        matches = budget.ask(
            "match",
            "对照原标题日期与补查标题正文。仅主体、动作、对象、日期都确认相同返回 {same:true}，否则 {same:false}",
            probes,
        )
        for k in probes:
            if matches.get(k, {}).get("same") is not True:
                events[int(k)]["peers"].pop(0)
    budget.phase("writing", 22)
    rows = [prepare(a, day) for a in events[:39]]
    if enrich:
        enrich(rows)
    if p1:
        selected, reserves = choose(rows, budget, flex, history=history, day=day,
                                    rank_v2=rank_v2, report_meta=report_meta)
    else:
        selected, reserves = rows, []
        for r in rows:
            r["decision"] = "selected"
    for a in events[39:]:
        r = prepare(a, day)
        r["decision"] = "investigation_cap"
        rows.append(r)
    return rows, selected, reserves


def track(rows, history, day, budget):
    previous = {
        x["thread"]: x for x in sorted(history.get("updates", []), key=lambda x: x["day"]) if x["day"] < day
    }
    pairs = {}
    for i, r in enumerate(rows):
        old = previous.get(r["thread"])
        if not old:
            continue
        r["prior_event_id"] = old["event_id"]
        if (date.fromisoformat(day) - date.fromisoformat(old["day"])).days > 180 or not old.get("url"):
            r["prior_evidence"] = "不可复核"
            current = r["kept"].get("fact", {}).get("text")
            r["delta"] = "仅重复" if current == old["fact"] else ("新增" if current else "待核实")
            continue
        r["prior"] = old
        fact = r["kept"].get("fact", {}).get("text")
        if not fact or fact == old["fact"]:
            r["delta"] = "仅重复" if fact else "待核实"
        else:
            pairs[str(i)] = dict(previous=old, current=fact)
    results = budget.ask("delta", DELTA, pairs)
    for k, pair in pairs.items():
        r = rows[int(k)]
        delta = results.get(k, {}).get("delta")
        r["delta"] = delta if delta in ("新增", "仅重复", "修正") else "待核实"
        if delta == "修正" and results[k].get("old") != pair["previous"]["fact"]:
            r["delta"] = "待核实"
    due = {
        str(i): j
        for i, j in enumerate(history.get("judgments", []))
        if j["day"] < day and j["review_date"] <= day
        and j.get("result") in (None, "材料不足") and j.get("reviewed_at", "") < day
    }
    evidence = {}
    for r in rows:
        for claim in r["kept"].values():
            if claim.get("kind") != "inference":
                evidence.setdefault(r["thread"], []).extend(claim["evidence_refs"])
    answers = budget.ask(
        "judgments",
        REVIEW,
        {
            k: dict(judgment=j, refs=evidence[j["thread"]])
            for k, j in due.items()
            if evidence.get(j["thread"])
        },
    )
    for k, j in due.items():
        ans = answers.get(k, {})
        quotes = [ref["quote"] for ref in evidence.get(j["thread"], [])]
        valid = ans.get("result") in ("成立", "未成立", "部分成立") and ans.get("quote") in quotes
        j.update(
            result=ans["result"] if valid else "材料不足",
            reviewed_at=day,
            reason=clean(ans.get("reason"))[:150] if valid else "无可定位新证据",
            quote=ans.get("quote") if valid else "",
        )
    return list(due.values())


def record(rows, history, day):
    for r in rows:
        if r["grade"] == "D":
            continue
        fact = r["blocks"][0]
        history.setdefault("updates", []).append(
            dict(
                day=day,
                thread=r["thread"],
                event_id=r["event_id"],
                fact=fact["text"],
                url=r["sources"][fact["evidence_refs"][0]["source_id"]]["url"],
                delta=r["delta"],
                prior_event_id=r["prior_event_id"],
                unknowns=r.get("unknowns", []),
            )
        )
        for c in r["blocks"]:
            if c["kind"] != "inference" or not c["condition"] or c["condition"] not in c["text"]:
                continue
            try:
                if date.fromisoformat(c["review_date"]) <= date.fromisoformat(day):
                    continue
            except ValueError:
                continue
            history.setdefault("judgments", []).append(
                dict(
                    day=day,
                    thread=r["thread"],
                    judgment_id=token(c["claim_id"] + day),
                    judgment=c["text"],
                    basis=fact["text"],
                    url=history["updates"][-1]["url"],
                    condition=c["condition"],
                    review_date=c["review_date"],
                    result=None,
                )
            )
    cutoff = str(date.fromisoformat(day) - timedelta(days=6))
    history["week"] = dict(
        Counter(
            j["result"] for j in history.get("judgments", []) if cutoff <= j.get("reviewed_at", "") <= day
        )
    )
