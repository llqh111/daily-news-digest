import copy
import json

import pytest
from digest.morning_budget import active
from digest.morning_events import token

from digest import morning
from digest.morning_budget import Budget
from digest.morning_compare import blind_experiment, compare_ranking, summarize_v2
from digest.morning_events import choose, evidence_quality_score, prepare
from digest.morning_facts import (
    analysis_domain,
    analyze_candidates,
    edit,
    select_analysis_candidates,
)
from digest.morning_layout import HEAD, arrange, grade, render

DAY = "2026-12-13"


def make_article(i, *, category=None, title=None, fulltext=None, summary="", source="Daily", link=None, thread=None):
    cat = category or ["国际", "科技", "财经"][i % 3]
    t = title or f"Company{i} releases Project{i} update"
    body = fulltext if fulltext is not None else (
        f"{t} in December with 20% growth. Testing began in May. The release is limited to Linux. "
    ) * 2
    return dict(
        title=t,
        source=source,
        category=cat,
        link=link or f"https://example.org/story-{i}",
        event_id=f"ev_{i:02d}",
        thread=thread or f"th_{i:02d}",
        disputed=False,
        score=10 - i * 0.1,
        fulltext=body,
        summary=summary,
    )


class AnalysisBudget(Budget):
    def __init__(self, limit=30, *, analysis_reply=None, challenge_reply=None, verify_analysis=True):
        super().__init__(limit)
        self.analysis_reply = analysis_reply
        self.challenge_reply = challenge_reply
        self.verify_analysis = verify_analysis
        self.calls = []

    def ask(self, name, prompt, payload):
        self.counts["calls"] += 1
        self.counts[name] += 1
        self.calls.append((name, copy.deepcopy(payload)))
        if name == "draft":
            return {
                k: dict(
                    title="项目发布新版更新",
                    fact="项目发布新版更新，实现20%增长。",
                    detail="测试在五月开始。",
                    limit="此次发布仅支持Linux。",
                    analysis="如果从草稿偷带分析，应该被忽略。",
                )
                for k in payload
            }
        if name == "verify":
            out = {}
            for k, item in payload.items():
                out[k] = {}
                for slot in item["draft"]:
                    ok = self.verify_analysis if slot == "analysis" else True
                    out[k][slot] = dict(
                        status="supported" if ok else "partial",
                        core=(slot == "fact"),
                        refs=["s0.1"] if ok else [],
                    )
            return out
        if name == "analysis":
            if self.analysis_reply is not None:
                return self.analysis_reply(payload)
            return {
                k: dict(
                    analysis="若需在非Linux环境部署，可能面临兼容限制。",
                    fact_ids=[item["verified_facts"][0]["fact_id"], item["verified_facts"][-1]["fact_id"]],
                    falsify="如果官方宣布原生支持Windows和macOS，该限制判断不再成立。",
                )
                for k, item in payload.items()
            }
        if name == "challenge":
            if self.challenge_reply is not None:
                return self.challenge_reply(payload)
            return {
                k: dict(remove=[], reason="证据与限制一致", type="style", disputed=False)
                for k in payload
            }
        return {}


def test_analysis_v2_selects_up_to_4_with_domains_and_blind_challenge():
    rows = [
        prepare(make_article(0, category="科技", title="OpenAI releases new coding agent"), DAY),
        prepare(make_article(1, category="科技", title="Nvidia RTX GPU gaming FPS benchmark"), DAY),
        prepare(make_article(2, category="科技", title="Nature clinical trial study on mice"), DAY),
        prepare(make_article(3, category="国际", title="Senate approves funding bill"), DAY),
        prepare(make_article(4, category="国际", title="EU parliament votes on tariff"), DAY),
        prepare(make_article(5, category="财经", title="Fed holds interest rate steady"), DAY),
    ]
    for i, r in enumerate(rows):
        r["score"] = 9 - i * 0.2
    budget = AnalysisBudget(30)
    edit(rows, budget, facts_v2=True, analysis_v2=True)

    # Initial draft must not have carried analysis into check_batch
    verify_calls = [p for name, p in budget.calls if name == "verify"]
    assert all("analysis" not in item["draft"] for item in verify_calls[0].values())

    # At most 4 analysis candidates, max 2 per category, domain rubric sent
    analysis_calls = [p for name, p in budget.calls if name == "analysis"]
    assert len(analysis_calls) == 1
    assert len(analysis_calls[0]) == 4
    assert all({"domain", "focus", "avoid", "verified_facts", "sources"} <= set(v) for v in analysis_calls[0].values())
    assert analysis_domain(rows[0]) == "AI、编程、开源"
    assert analysis_domain(rows[1]) == "游戏和硬件"
    assert analysis_domain(rows[2]) == "科研"
    assert analysis_domain(rows[3]) == "国际"
    assert analysis_domain(rows[5]) == "财经"

    # Challenge reviewer must NEVER see selection scores
    challenge_calls = [p for name, p in budget.calls if name == "challenge"]
    assert challenge_calls
    for payload in challenge_calls:
        for entry in payload.values():
            for forbidden in ("score", "rank", "rank_v2_score", "public", "personal", "lead"):
                assert forbidden not in entry
            assert "sources" in entry and "sentences" in entry

    # Surviving analysis rows become grade A with traceable fact_ids and pass audit
    for r in rows:
        grade(r)
    grade_a = [r for r in rows if r["grade"] == "A"]
    assert len(grade_a) == 4
    for r in grade_a:
        analysis = r["kept"]["analysis"]
        block_ids = {c["fact_id"] for c in r["blocks"] if c["kind"] != "inference"}
        assert analysis["fact_ids"] and set(analysis["fact_ids"]) <= block_ids
        assert analysis["falsify"]
        r["section"] = HEAD
    for r in rows:
        r.setdefault("section", "💻 科技与 AI 速览")
    rows.sort(key=lambda r: r["section"] != HEAD)
    text, _, layout = render(rows, [])
    assert text and layout["within_target_budget"]


def test_analysis_v2_rejections_and_challenge_removal_keep_grade_b():
    # 1. Invalid fact_ids rejected -> grade B
    row = prepare(make_article(0, category="科技"), DAY)
    b1 = AnalysisBudget(
        30,
        analysis_reply=lambda p: {
            k: dict(analysis="若继续推广，可能受限。", fact_ids=["nonexistent_id"], falsify="若放开则不成立。")
            for k in p
        },
    )
    edit([row], b1, facts_v2=True, analysis_v2=True)
    grade(row)
    assert row["grade"] == "B" and row["analysis_status"] == "invalid_fact_ids"

    # 2. Missing falsify rejected -> grade B
    row2 = prepare(make_article(1, category="财经"), DAY)
    b2 = AnalysisBudget(
        30,
        analysis_reply=lambda p: {
            k: dict(analysis="若继续推广，可能受限。", fact_ids=[p[k]["verified_facts"][0]["fact_id"]], falsify="")
            for k in p
        },
    )
    edit([row2], b2, facts_v2=True, analysis_v2=True)
    grade(row2)
    assert row2["grade"] == "B" and row2["analysis_status"] == "missing_falsify"

    # 3. Challenge removes analysis -> only analysis removed, core/detail/limit stay (grade B)
    row3 = prepare(make_article(2, category="国际"), DAY)
    b3 = AnalysisBudget(
        30,
        challenge_reply=lambda p: {
            k: dict(remove=["analysis"], reason="将临时措施写成长期安排", type="inference", disputed=False)
            for k in p
        },
    )
    edit([row3], b3, facts_v2=True, analysis_v2=True)
    grade(row3)
    assert row3["grade"] == "B" and row3["analysis_status"] == "challenge_removed"
    assert "fact" in row3["kept"] and "limit" in row3["kept"] and "analysis" not in row3["kept"]

    # 4. Challenge removes limit that analysis depended on -> grade() drops analysis, keeps grade B
    row4 = prepare(make_article(3, category="科技"), DAY)
    b4 = AnalysisBudget(
        30,
        challenge_reply=lambda p: {
            k: dict(remove=["limit"], reason="限制条件缺少对照", type="fact", disputed=False)
            for k in p
        },
    )
    edit([row4], b4, facts_v2=True, analysis_v2=True)
    grade(row4)
    assert row4["grade"] == "B" and all(c["kind"] != "inference" for c in row4["blocks"])


def test_analysis_v2_requires_facts_v2_and_budget_guard():
    row = prepare(make_article(0, category="科技"), DAY)
    b = AnalysisBudget(30)
    edit([row], b, facts_v2=False, analysis_v2=True)
    assert not row.get("analysis_v2")
    assert not any(name == "analysis" for name, _ in b.calls)

    # Tight budget blocks analyze_candidates cleanly
    row2 = prepare(make_article(1, category="科技"), DAY)
    row2["facts_v2"] = True
    row2["kept"] = dict(
        fact=dict(fact_id="f1", role="core", text="A发布更新。", independent_bodies=1, evidence_refs=[dict(passage="s0.1")]),
        title=dict(fact_id="t1", role="title", text="A更新", independent_bodies=1, evidence_refs=[dict(passage="s0.1")]),
    )
    tight = AnalysisBudget(limit=2)
    analyze_candidates([row2], tight)
    assert row2["analysis_status"] == "budget_exhausted"
    assert not tight.calls


class RankBudget(Budget):
    def __init__(self, reply, *, inject_unknown=False):
        super().__init__(30)
        self.reply = reply
        self.inject_unknown = inject_unknown
        self.last_payload = None

    def ask(self, name, prompt, payload):
        self.last_payload = copy.deepcopy(payload)
        if self.inject_unknown:
            self.failures.append([name, "unknown_id_or_format", "999"])
        return self.reply(payload)


def test_rank_v2_dual_list_shadow_readonly_history_and_displaced():
    # Build 6 tech articles (quota for 科技 is 4), so 2 are below cutoff
    rows = [prepare(make_article(i, category="科技", thread=f"th_{i}"), DAY) for i in range(6)]
    history = {
        "updates": [
            dict(day="2026-12-12", thread="th_0", event_id="old_0", fact="Company0 old fact", url="https://old/0"),
        ]
    }
    history["updates"].extend(
        dict(day="2026-12-12", thread=f"th_{i}", fact="prior", url="https://old/1") for i in range(1, 6)
    )
    history_snapshot = copy.deepcopy(history)

    def reply(payload):
        out = {}
        for k in payload:
            idx = int(k) - 1
            if idx == 0:
                # High baseline public=7, but pure repeat against prior -> filtered in v2
                out[k] = dict(public=7, personal=2, novelty=0, decision=2, depth_potential=3,
                              new="旧闻", why="跟进", use="开发", pure_repeat=True)
            elif idx in (1, 2, 3):
                # Baseline picks these (public=7, no use -> decision must be forced to 0)
                out[k] = dict(public=7, personal=5, novelty=4, decision=9, depth_potential=3,
                              new="常规更新", why="普通", use="")
            else:
                # idx 4, 5: lower baseline public=6, but strong personal+novelty+decision+depth -> promoted in v2
                out[k] = dict(public=6, personal=9, novelty=9, decision=9, depth_potential=9,
                              new="重大开源工具", why="直接改变工作流", use="本地Agent部署")
        return out

    meta = {}
    selected, _ = choose(rows, RankBudget(reply), False, history=history, day=DAY, rank_v2=False, report_meta=meta)

    # History must remain completely read-only
    assert history == history_snapshot
    # Shadow mode (rank_v2=False) keeps baseline selection untouched
    cmp_data = meta["ranking_comparison"]
    assert cmp_data["active_mode"] == "baseline" and cmp_data["fallback"] is None
    assert [r["event_id"] for r in selected] == cmp_data["baseline_ids"]
    # Pure repeat ev_00 is displaced in v2, and ev_04/ev_05 enter v2_ids
    assert "ev_00" in cmp_data["baseline_ids"] and "ev_00" not in cmp_data["rank_v2_ids"]
    assert "ev_04" in cmp_data["rank_v2_ids"] and "ev_05" in cmp_data["rank_v2_ids"]
    assert any(d["displaced_event_id"] == "ev_00" and d["reason"] == "pure_repeat" for d in cmp_data["displaced"])
    # Missing use forces decision=0.0
    assert rows[1]["rank_v2_scores"]["decision"] == 0.0
    assert rows[1]["rank_v2_scores"]["personal"] == 5
    assert rows[4]["rank_v2_scores"]["decision"] == 9.0

    # Switching rank_v2=True activates v2 selection
    rows_v2 = [prepare(make_article(i, category="科技", thread=f"th_{i}"), DAY) for i in range(6)]
    meta_v2 = {}
    selected_v2, _ = choose(rows_v2, RankBudget(reply), False, history=history, day=DAY, rank_v2=True, report_meta=meta_v2)
    assert meta_v2["ranking_comparison"]["active_mode"] == "rank_v2"
    assert [r["event_id"] for r in selected_v2] == meta_v2["ranking_comparison"]["rank_v2_ids"]
    assert "ev_00" not in [r["event_id"] for r in selected_v2]


def test_rank_v2_fallbacks_and_evidence_quality_score():
    rows = [prepare(make_article(i, category="国际"), DAY) for i in range(3)]
    full_reply = lambda p: {
        k: dict(public=7, personal=5, novelty=8, decision=6, depth_potential=7, new="n", why="w", use="u")
        for k in p
    }
    # 1. Missing history -> novelty unknown, fallback to baseline even when rank_v2=True
    meta = {}
    choose(rows, RankBudget(full_reply), False, history={}, day=DAY, rank_v2=True, report_meta=meta)
    assert meta["ranking_comparison"]["fallback"] == "missing_history"
    assert meta["ranking_comparison"]["active_mode"] == "baseline"
    assert all(r["rank_v2_scores"]["novelty_status"] == "unknown" for r in rows)

    # 2. Invalid schema (missing novelty) -> fallback
    history = {"updates": [dict(day="2026-12-12", thread="other", event_id="o", fact="old", url="https://o")]}
    rows2 = [prepare(make_article(i, category="国际"), DAY) for i in range(3)]
    meta2 = {}
    choose(rows2, RankBudget(lambda p: {k: dict(public=7, personal=5, new="n", why="w") for k in p}),
           False, history=history, day=DAY, rank_v2=True, report_meta=meta2)
    assert meta2["ranking_comparison"]["fallback"] == "invalid_rank_schema"

    # 3. Unknown ID -> fallback
    rows3 = [prepare(make_article(i, category="国际"), DAY) for i in range(3)]
    meta3 = {}
    choose(rows3, RankBudget(full_reply, inject_unknown=True),
           False, history=history, day=DAY, rank_v2=True, report_meta=meta3)
    assert meta3["ranking_comparison"]["fallback"] == "unknown_id"

    # 4. Programmatic evidence quality distinguishes fulltext > summary > headline
    r_full = prepare(make_article(0), DAY)
    r_sum = prepare(make_article(1, fulltext="", summary="Brief summary of the update."), DAY)
    r_head = prepare(make_article(2, fulltext="", summary=""), DAY)
    assert evidence_quality_score(r_full) > evidence_quality_score(r_sum) > evidence_quality_score(r_head)


def test_supplement_collision_merges_fulltext_source_into_main():
    main_row = prepare(make_article(0, title="Alpha releases Orion 2.0", fulltext="", summary="Alpha announced Orion 2.0."), DAY)
    assert main_row["sources"]["s0"]["content_level"] == "summary"
    extra = dict(
        make_article(
            99,
            title="Alpha releases Orion 2.0",
            link="https://other.org/orion-2",
            source="OtherNews",
            fulltext="Alpha releases Orion 2.0 with full benchmark details and Linux support. " * 4,
        ),
        extra="🔥 GitHub 热榜",
    )
    remaining = list(morning.supplements([extra], [main_row], DAY))
    assert remaining == []
    assert main_row["sources"]["s0"]["content_level"] == "fulltext"
    assert main_row["sources"]["s0"]["url"] == "https://other.org/orion-2"
    assert len(main_row["sources"]) == 2
    assert main_row["merged_supplements"] == ["https://other.org/orion-2"]
    main_row.update(source_ids=["s0"], blocks=[], title_zh="")
    archived = morning.archive_article(main_row, DAY)
    assert archived["evidence_card"]["sources"][0]["url"] == extra["link"]
    assert archived["article_id"] == archived["evidence_card"]["article_id"]
    assert archived["fulltext"] == extra["fulltext"]


def test_compare_ranking_and_summarize_v2(tmp_path):
    candidates = [make_article(i) for i in range(18)]
    history = {
        "updates": [
            dict(day="2026-12-12", thread=token("th_00"), event_id="old_0", fact="Company0 old", url="https://old/0")
        ]
    }

    class EndToEndFake(Budget):
        def ask(self, name, prompt, payload):
            assert active.get() is self
            if name == "group":
                self.counts[name] += 1
                return {k: dict(thread=f"th_{int(k)-1:02d}") for k in payload}
            if name == "delta":
                return {k: dict(delta="新增") for k in payload}
            self.counts["calls"] += 1
            self.counts[name] += 1
            if name == "rank":
                return {
                    k: dict(
                        public=8 if int(k) <= 6 else 6,
                        personal=8 if int(k) > 10 else 2,
                        novelty=0 if k == "1" else 8,
                        decision=8 if int(k) > 10 else 1,
                        depth_potential=8 if int(k) > 10 else 3,
                        new="新版更新",
                        why="值得关注",
                        use="本地开发" if int(k) > 10 else "",
                        pure_repeat=(k == "1"),
                    )
                    for k in payload
                }
            if name == "draft":
                return {
                    k: dict(
                        title=f"{v[0]['text'].split()[0]}发布更新",
                        fact=f"{v[0]['text'].split()[0]}发布更新，实现20%增长。",
                        backup=f"{v[0]['text'].split()[0]}发布软件更新。",
                    )
                    for k, v in payload.items()
                }
            if name == "verify":
                return {
                    k: {slot: dict(status="supported", core=(slot in ("fact", "backup")), refs=["s0.1"])
                        for slot in item["draft"]}
                    for k, item in payload.items()
                }
            if name == "challenge":
                return {k: dict(remove=[], reason="原文支持", type="style", disputed=False) for k in payload}
            return {}

    res = compare_ranking(DAY, candidates, history, lambda: EndToEndFake(30), tmp_path, facts_v2=True)
    assert (tmp_path / "blind" / "ranking" / DAY / "A.md").exists()
    assert (tmp_path / "blind" / "ranking" / DAY / "B.md").exists()
    assert res["meta"]["baseline_ids"] != res["meta"]["rank_v2_ids"]
    for stage in ("rank", "group"):
        assert res["candidate"]["run"]["counters"][stage] == 1
    assert res["meta"]["baseline_ids"] == [r["event_id"] for r in res["baseline"]["stories"]]
    assert res["meta"]["complete"]

    # Before any human review, summarize_v2 reports engineering_only
    pre = summarize_v2(tmp_path, track="ranking")
    assert pre["status"] == "engineering_only" and pre["preference_passed"] is False

    # Create 7 days of writing blind pairs: 5 wins + 2 ties -> passes (>=70%, 5/7)
    for i in range(7):
        d = f"2026-12-{i + 1:02d}"
        ids = [str(n) for n in range(12)]
        blind_experiment(d, "writing", "base", "cand", f"h{i}", tmp_path,
                         meta=dict(total_items=12, baseline_ids=ids, candidate_ids=ids))
        ver = json.loads((tmp_path / "keys" / "writing" / f"{d}.json").read_text(encoding="utf8"))["new"]
        rev = tmp_path / "blind" / "writing" / d / "review.json"
        review = json.loads(rev.read_text(encoding="utf8"))
        review.update(winner=ver if i < 5 else "tie", reason="ok", independent_review=True,
                      duplicate_items=0, duplicate_regressions=0,
                      major_events=[dict(event="major", A=True, B=True)])
        rev.write_text(json.dumps(review), encoding="utf8")
    summary = summarize_v2(tmp_path, track="writing")
    assert summary["status"] == "evaluated"
    assert summary["valid"] == 7 and summary["wins"] == 5 and summary["ties"] == 2
    assert summary["preference_passed"] is True

    # 1 extra tie (4 wins / 7) -> fails
    d0 = "2026-12-01"
    path = tmp_path / "blind" / "writing" / d0 / "review.json"
    first = json.loads(path.read_text(encoding="utf8"))
    for change in (dict(winner="tie"), dict(major_events=[]), dict(total_items=0),
                   dict(duplicate_regressions=1), dict(duplicate_items=5),
                   dict(major_events=[dict(event="major", A=first["winner"] != "A", B=first["winner"] != "B")])):
        path.write_text(json.dumps(dict(first, **change)), encoding="utf8")
        assert not summarize_v2(tmp_path, "writing")["preference_passed"]
    path.write_text(json.dumps(first), encoding="utf8")
    (path.parent / "A.md").write_text("changed", encoding="utf8")
    assert summarize_v2(tmp_path, "writing")["valid"] == 6


def test_env_switches_gate_analysis_on_facts_v2():
    candidates = [make_article(i) for i in range(12)]

    class MinimalFake(Budget):
        def ask(self, name, prompt, payload):
            self.counts["calls"] += 1
            self.counts[name] += 1
            if name == "draft":
                return {k: dict(title=f"公司{k}更新", fact=f"公司{k}发布软件更新。") for k in payload}
            if name == "verify":
                return {k: {slot: dict(status="supported", core=(slot == "fact"), refs=["s0.1"])
                            for slot in item["draft"]} for k, item in payload.items()}
            if name == "rank":
                return {k: dict(public=8, personal=1, new="新", why="重要") for k in payload}
            return {}

    res = morning.build(candidates, DAY, MinimalFake(30), {}, p1=True, frozen=True,
                        facts_v2=False, analysis_v2=True, rank_v2=False)
    assert res["report"]["run"]["facts_v2"] is False
    assert res["report"]["run"]["analysis_v2"] is False
    assert res["report"]["run"]["rank_v2"] is False


def test_compress_analysis_dependency():
    def analysis(payload):
        return {k: dict(analysis="如果测试在五月开始，可能晚于四月。",
                        fact_ids=[x["fact_id"] for x in v["verified_facts"] if x["role"] == "context"],
                        falsify="如果测试提前") for k, v in payload.items()}

    row = prepare(make_article(0), DAY)
    edit([row], AnalysisBudget(analysis_reply=analysis), facts_v2=True, analysis_v2=True)
    grade(row)
    row["section"] = HEAD
    original = render([row], [])[0]
    assert row["grade"] == "A"
    text, _, audit = render([row], [], len(original.encode()) - 1)
    assert row["grade"] == audit["manifest"][0]["grade"] == "B"
    assert HEAD not in text and "编辑判断" not in text
    assert "analysis" not in row["kept"] and row["kept"]["fact"]["text"] in text
    assert row["kept"]["detail"]["text"] in text


def test_ranking_counts_physical_requests_and_resets_context(monkeypatch, tmp_path):
    from digest import ai
    from digest.triage import SelectionCoverageError

    budget = Budget(1)
    calls = []

    def stop(*args, **kwargs):
        calls.append((active.get(), kwargs["stream"]))
        raise RuntimeError("offline")

    monkeypatch.setattr(ai.requests, "post", stop)
    previous = active.get()
    with pytest.raises(SelectionCoverageError):
        compare_ranking(DAY, [make_article(i) for i in range(12)], {}, lambda: budget, tmp_path)
    assert active.get() is previous
    assert calls == [(budget, False)] and budget.counts["calls"] == 1


def test_partial_history_and_syndication():
    rows = [prepare(make_article(i, category="科技"), DAY) for i in range(6)]
    updates = [dict(day="2026-12-12", thread=r["thread"], fact="old", url="https://old.test")
               for r in rows[:3]]
    updates[1]["day"] = "2025-12-01"
    updates[2]["url"] = ""

    def rank(payload):
        return {k: dict(public=6, personal=8, novelty=10, decision=5, depth_potential=3,
                        new="更新", why="有用", use="") for k in payload}

    selected, _ = choose(rows, RankBudget(rank), False, day=DAY, history=dict(updates=updates), rank_v2=True)
    assert selected == rows[:4]
    assert rows[0]["rank_v2_scores"]["novelty_status"] == "known"
    assert all(r["rank_v2_score"] is None for r in rows[1:])
    item = rows[0]
    original = evidence_quality_score(item)
    src = item["sources"]["s0"]
    other = item["sources"]["s1"] = dict(src, source_id="s1", url="https://other.test/news")
    assert evidence_quality_score(item) == original
    src["origin_group"], other["origin_group"] = "one", "two"
    assert evidence_quality_score(item) == original
    other.update(content_hash="different", text=src["text"] + " Independent report.")
    assert evidence_quality_score(item) > original


def test_invalid_blind_pairs_never_pass(tmp_path):
    for i in range(7):
        day = f"2026-12-0{i + 1}"
        blind_experiment(day, "ranking", "same", "same", "sameinput", tmp_path,
                         meta=dict(major_dropped_by_v2=["news"]))
        version = json.loads((tmp_path / "keys/ranking" / f"{day}.json").read_text())["new"]
        (tmp_path / "blind/ranking" / day / "review.json").write_text(
            json.dumps(dict(winner=version, reason="check")))
    result = summarize_v2(tmp_path, "ranking")
    assert result["valid"] == 0 and not result["preference_passed"]


def test_budget_thinking_mode_fenced_json_and_relaxed_limit(tmp_path, monkeypatch):
    from digest import ai
    from digest.morning_budget import _parse_json_object

    # 1. Fenced JSON & prose-wrapped JSON parse cleanly
    assert _parse_json_object('```json\n{"1": {"ok": true}}\n```') == {"1": {"ok": True}}
    assert _parse_json_object('Result:\n{"1": {"ok": true}}\nDone.') == {"1": {"ok": True}}

    # 2. Selective thinking mode: enabled on high-judgment steps, off on draft/retry/AM_THINKING=0
    seen = []
    responses = iter([
        "not json",
        '```json\n{"1": {"status": "supported"}}\n```',
        '{"1": {"fact": "ok"}}',
        '{"1": {"status": "supported"}}',
    ])

    def fake_call(system_prompt, user_prompt, **kwargs):
        seen.append(kwargs["thinking_enabled"])
        return {"choices": [{"message": {"content": next(responses)}}]}

    monkeypatch.setattr(ai, "_call_deepseek_once", fake_call)
    monkeypatch.delenv("AM_THINKING", raising=False)
    b = Budget(60)
    # verify attempt 0 -> thinking=True (fails JSON) -> attempt 1 retry -> thinking=False (fenced JSON succeeds)
    assert b.ask("verify", "check", {"1": "x"}) == {"1": {"status": "supported"}}
    # draft -> thinking=False
    assert b.ask("draft", "write", {"1": "x"}) == {"1": {"fact": "ok"}}
    # AM_THINKING=0 disables thinking on verify
    monkeypatch.setenv("AM_THINKING", "0")
    assert b.ask("verify", "check", {"1": "x"}) == {"1": {"status": "supported"}}
    assert seen == [True, False, False, False]

    # 3. AM_MODEL_LIMIT above 30 is honored up to MAX_AM_MODEL_LIMIT (120)
    captured = {}

    def fake_build(candidates, day, budget, history, **kwargs):
        captured["limit"] = budget.limit
        return dict(summary="ok", report=dict(run=dict(model_limit=budget.limit)))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(morning, "fetch_all_feeds", lambda **kw: [])
    monkeypatch.setattr(morning, "build", fake_build)
    monkeypatch.setenv("AM_MODEL_LIMIT", "60")
    morning.generate(set(), DAY, shadow=True)
    assert captured["limit"] == 60
    monkeypatch.setenv("AM_MODEL_LIMIT", "999")
    morning.generate(set(), DAY, shadow=True)
    assert captured["limit"] == morning.MAX_AM_MODEL_LIMIT


def test_analysis_v2_accepts_flat_and_multi_passage_reviews_and_rejects_fabricated_numbers():
    from digest.morning_facts import CHECK_FACTS, check_batch, passages

    assert '"title"' in CHECK_FACTS and '"analysis"' in CHECK_FACTS

    # Construct an article with 3 passages so s0.1 (105.4) and s0.3 (150) are non-adjacent.
    p1 = (
        "Developer Alexey Fateev boots Qwen3.5-9B from a 16 GB USB stick on an RTX 3090 "
        "reaching 105.4 tokens per second with no OS. "
    ) + ("Context filler sentence about UEFI firmware boot flow. " * 12)
    p2 = ("Intermediate engineering notes describing bootloader memory layout details. " * 13)
    p3 = (
        "The project README states early testing reached 150 tokens per second on Qwen4-35B-A3B, "
        "and the tool remains experimental."
    )
    art = make_article(10, category="科技", title="Developer boots Qwen3.5-9B from USB stick on RTX 3090")
    art["fulltext"] = p1 + "\n\n" + p2 + "\n\n" + p3

    # 1. Flat single-slot verify response + non-adjacent multi-passage synthesis succeeds -> Grade A
    row = prepare(art, DAY)
    row["facts_v2"] = True
    row["analysis_v2"] = True
    passages_keys = sorted(passages(row["sources"]["s0"]["text"]).keys(), key=int)
    assert len(passages_keys) >= 3
    first_ref, last_ref = f"s0.{passages_keys[0]}", f"s0.{passages_keys[-1]}"

    def flat_verify(payload):
        out = {}
        for k, item in payload.items():
            if list(item["draft"].keys()) == ["analysis"]:
                out[k] = dict(status="supported", refs=[first_ref, last_ref])
            else:
                out[k] = {
                    slot: dict(status="supported", refs=[first_ref], kind="fact", core=True)
                    for slot in item["draft"]
                }
        return out

    b = AnalysisBudget(
        30,
        analysis_reply=lambda p: {
            k: dict(
                analysis="本次演示为105.4 tokens/秒，文档早期测试为150 tokens/秒，若普通玩家照搬可能受实验性限制。",
                fact_ids=[p[k]["verified_facts"][0]["fact_id"]],
                falsify="若后续发布稳定版安装包并经独立复测，则限制不再成立。",
            )
            for k in p
        },
    )
    # Override draft/verify for this custom article
    orig_ask = b.ask

    def custom_ask(name, prompt, payload):
        if name == "draft":
            return {
                k: dict(
                    title="开发者无系统运行Qwen3.5-9B",
                    fact="开发者在RTX 3090上无操作系统运行Qwen3.5-9B达到105.4 tokens/秒。",
                    backup="开发者无操作系统运行Qwen3.5-9B。",
                    detail="项目仍属实验性，文档称早期测试可达150 tokens/秒。",
                    limit="项目仍属实验性。",
                )
                for k in payload
            }
        if name == "verify":
            return flat_verify(payload)
        return orig_ask(name, prompt, payload)

    b.ask = custom_ask
    edit([row], b, facts_v2=True, analysis_v2=True)
    grade(row)
    assert row["analysis_status"] == "verified"
    assert row["grade"] == "A"
    row["section"] = HEAD
    text, _, _ = render([row], [])
    assert "编辑判断 · 本次演示为105.4 tokens/秒" in text

    # 2. Fabricated number in analysis is STILL rejected even with status=supported
    row_bad = prepare(art, DAY)
    row_bad["facts_v2"] = True
    row_bad["analysis_v2"] = True
    b_bad = AnalysisBudget(30)
    b_bad.ask = lambda name, prompt, payload: {
        k: dict(inference=dict(status="supported", refs=[first_ref, last_ref])) for k in payload
    }
    check_batch(
        [(row_bad, dict(analysis="若升到999 tokens/秒，可能改变普通玩家配置。"))],
        b_bad,
        ".a1",
    )
    assert "analysis" not in row_bad["kept"]
    assert row_bad["claims"][-1]["reason_code"] == "number_mismatch"


def test_github_extra_block_preserves_metadata_and_passes_audit():
    art = dict(
        make_article(20, category="科技", title="anshpay/simbox"),
        full_name="anshpay/simbox",
        url="https://github.com/anshpay/simbox",
        link="https://github.com/anshpay/simbox",
        description="Run Apple ecosystem on Linux at near-native speed",
        summary="anshpay/simbox: Run Apple ecosystem on Linux at near-native speed",
        fulltext="",
        stargazers_count=12700,
        stars=12700,
        language="Rust",
        kind="rising",
        source="GitHub",
    )
    extra = prepare(art, DAY)
    extra.update(extra=True, section="🔥 GitHub 热榜", decision="supplement", facts_v2=True)
    quote = extra["sources"]["s0"]["text"]
    claim = dict(
        text="anshpay/simbox称可在Linux上近原生运行苹果生态。",
        kind="statement",
        slot="fact",
        role="core",
        claim_id=extra["article_id"] + ":fact",
        fact_id=extra["article_id"] + ":fact",
        fact_ids=[extra["article_id"] + ":fact"],
        status="supported",
        independent_bodies=0,
        evidence_refs=[dict(source_id="s0", passage="s0.1", quote=quote, origin="", independent=False)],
    )
    extra["kept"]["fact"] = claim
    extra["claims"].append(claim)
    grade(extra)
    assert extra["grade"] == "C"

    main = prepare(make_article(21, category="国际"), DAY)
    main["facts_v2"] = True
    m_quote = main["sources"]["s0"]["text"]
    m_fact = dict(
        text="主体发布重要更新并启动审查。",
        kind="fact",
        slot="fact",
        role="core",
        claim_id=main["article_id"] + ":fact",
        fact_id=main["article_id"] + ":fact",
        fact_ids=[main["article_id"] + ":fact"],
        status="supported",
        independent_bodies=1,
        evidence_refs=[dict(source_id="s0", passage="s0.1", quote=m_quote, origin="", independent=False)],
    )
    m_title = dict(m_fact, slot="title", role="title", text="主体发布重要更新", claim_id=main["article_id"] + ":title")
    main["kept"].update(fact=m_fact, title=m_title)
    main["claims"].extend([m_fact, m_title])
    grade(main)
    main["section"] = "🌍 国际速览"

    text, shown, _ = render([main], [extra])
    assert len(shown) == 2
    assert "**anshpay/simbox**（⭐ 12.7k · Rust · 🚀新晋） — " in text


def test_signals_filters_stale_entries_and_sent_links(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from digest import signals

    now = datetime.now(timezone.utc)
    fresh_pub = (now - timedelta(hours=6)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    old_pub = (now - timedelta(days=30)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Signals</title>
      <item>
        <title>Old 2022 blog post with open source benchmark</title>
        <link>http://karpathy.github.io/2022/03/14/lecun1989/</link>
        <description>Open source benchmark release</description>
      </item>
      <item>
        <title>Old published entry with open source release</title>
        <link>https://example.com/old-release</link>
        <pubDate>{old_pub}</pubDate>
        <description>New tool launch</description>
      </item>
      <item>
        <title>Already sent fresh open source tool</title>
        <link>https://example.com/already-sent?utm_source=rss</link>
        <pubDate>{fresh_pub}</pubDate>
        <description>Open source launch</description>
      </item>
      <item>
        <title>Fresh new tool release for AI agent</title>
        <link>https://example.com/fresh-tool</link>
        <pubDate>{fresh_pub}</pubDate>
        <description>Open source AI agent benchmark launch</description>
      </item>
    </channel></rss>""".encode("utf-8")

    monkeypatch.setattr(signals, "_load_signal_feeds", lambda: [{"name": "TestFeed", "url": "https://example.com/rss"}])
    monkeypatch.setattr(signals, "_fetch_feed_content", lambda fi: rss_xml)
    got = signals._collect_signal_candidates(skip_links={"https://example.com/already-sent"})
    assert [item["url"] for item in got] == ["https://example.com/fresh-tool"]


def test_group_prompt_has_schema_example_and_uses_25_item_batches():
    from digest.morning_events import GROUP, group

    assert '{"1":{' in GROUP and "null" in GROUP
    seen_sizes = []

    class DummyBudget(Budget):
        def ask(self, name, instruction, payload):
            seen_sizes.append(len(payload))
            return {k: dict(subject="", action="", object="", time_scope="", thread="", disputed=False, major=False)
                    for k in payload}

    arts = [make_article(i, category="国际", title=f"Unique headline {i}") for i in range(52)]
    group(arts, DummyBudget(30), expanded=True)
    assert seen_sizes == [25, 25, 2]
