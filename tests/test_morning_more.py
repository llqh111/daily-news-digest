import json

from digest.morning_budget import Budget
from digest.morning_compare import blind, summarize
from digest.morning_events import group, prepare, track
from digest.morning_facts import check_batch
from digest.morning_layout import arrange, grade, render
from digest.quality_replay import phone_preview


def test_events_only_merge_matching_actions_and_time():
    class Labels(Budget):
        def ask(self, name, prompt, payload):
            return {
                k: dict(
                    subject="Alpha",
                    action="proposed" if k in ("1", "2") else "effective",
                    object="VAT" if k != "4" else "VAT2",
                    time_scope="today",
                )
                for k in payload
            }

    rows = [dict(title=f"Alpha VAT update {i}", link=f"https://a.test/{i}", score=1) for i in range(4)]
    events = group(rows, Labels(1), True)
    assert len(events) == 3 and len(events[0]["peers"]) == 1


def test_blind_ties_count(tmp_path):
    assert summarize(tmp_path)["win_rate"] is None
    for i in range(14):
        day = f"2026-11-{i + 1:02}"
        blind(day, "old", "new", "hash", tmp_path)
        key = json.loads((tmp_path / "keys" / (day + ".json")).read_text())["new"]
        p = tmp_path / "blind" / day / "review.json"
        p.write_text(json.dumps(dict(winner=key if i < 9 else "tie", reason="usable", errors=[])))
    result = summarize(tmp_path)
    assert result["ties"] == 5 and result["preference_passed"] and result["win_rate"] == 9 / 14
    p.write_text(json.dumps(dict(winner="tie", reason="usable", errors=[], major_misses=["miss"])))
    assert summarize(tmp_path)["major_misses"] == 1
    assert not summarize(tmp_path)["preference_passed"]


def test_mobile_link_escape():
    assert 'href="https://site.test/abc?s=1&amp;b=2"' in phone_preview(
        "来源（https://site.test/abc?s=1&b=2）"
    )


def article(i):
    return dict(
        title=f"Alpha launches core package {i}",
        source="A",
        link=f"https://a.test/{i}",
        event_id=str(i),
        thread=str(i),
        disputed=False,
        category=["国际", "科技", "财经"][i % 3],
        summary="Alpha launches core package today.",
    )


def test_conflict_and_substitution_no_headlines():
    class Judge(Budget):
        def ask(self, name, prompt, payload):
            return {k: dict(fact=dict(status="conflict" if k == "1" else "supported", refs=["s0.1"])) for k in payload}

    rows = [prepare(article(i), "2026-12-10") for i in range(10)]
    for i, r in enumerate(rows):
        r["decision"] = "reserve" if i >= 8 else "selected"
    check_batch([(r, dict(fact="据报道，Alpha发布了软件包。")) for r in rows], Judge(5))
    main, problems = arrange(rows[:8], rows[8:], True, True)
    assert rows[0]["grade"] == "X" and rows[9]["decision"] == "promoted" and not problems
    text, shown, layout = render(main, [])
    assert "今日头牌" not in text and "1 分钟" not in text and len(shown) == 8
    assert "https://a.test/0" not in text and len(layout["manifest"]) == 8


def test_announcement_correction_and_cutoff():
    class Delta(Budget):
        def ask(self, name, prompt, payload):
            if name == "delta":
                return {"0": dict(delta="修正", old="原计划开放")}
            return {}

    r = prepare(article(1), "2026-12-12")
    r["kept"]["fact"] = dict(
        text="延期开放",
        evidence_refs=[dict(source_id="s0", quote="Alpha launches core package today.")],
        independent_bodies=0,
        kind="statement",
        claim_id="a",
        status="supported",
    )
    history = {
        "updates": [
            dict(
                thread="1",
                day="2026-12-10",
                event_id="announcement",
                fact="原计划开放",
                url="https://old.test/",
            )
        ]
    }
    track([r], history, "2026-12-12", Delta(2))
    grade(r)
    r["section"] = "💻 科技与 AI 速览"
    text, _, _ = render([r], [])
    assert r["prior_event_id"] == "announcement" and "原计划开放" in text and "延期开放" in text
    assert "https://old.test/" in text and "https://a.test/1" in text


def test_keywords_in_description_do_not_displace_official_releases():
    from digest.scoring import morning_score, score_importance

    keywords = "Claude Code Cursor Copilot RAG MCP LangChain agentic Ollama TypeScript"
    assert score_importance("org/agent", keywords, None, "GitHub Trending") > 30
    repo = morning_score("org/agent", keywords, None, "GitHub Trending")
    official = morning_score("OpenAI releases new GPT model", "", None, "OpenAI 博客")
    assert repo < official
    assert morning_score("RTX drivers updated", "", None, "") > morning_score("Drivers updated", "", None, "")


def test_morning_source_diversity_and_thin_pool():
    from digest.scoring import enforce_category_balance

    pool = [dict(source="GitHub Trending", score=11, category="科技", title=str(i)) for i in range(8)]
    pool += [dict(source="Outlet " + str(i), score=10, category="科技") for i in range(12)]
    pool.append(dict(source="OpenAI 博客", score=9, category="科技"))
    new = enforce_category_balance(pool, morning=True)
    assert len(new) == 12 and pool[-1] in new
    assert sum(r["source"] == "GitHub Trending" for r in new) == 2
    assert sum(r["source"] == "GitHub Trending" for r in enforce_category_balance(pool)) == 8
    refs = [dict(source="Agency", category="财经", score=10, reference=True) for _ in range(9)]
    direct = [dict(source=str(i), category="财经", score=9) for i in range(9)]
    picked = enforce_category_balance(refs + direct, morning=True)
    assert len(picked) == 9 and sum(bool(r.get("reference")) for r in picked) == 3
    assert len(enforce_category_balance(refs, morning=True)) == 9


def test_unlabelled_alternative_rejoins_unique_exact_title():
    class Partial(Budget):
        def ask(self, *args):
            return {"1": dict(subject="Alpha", action="publishes", object="news", time_scope="today")}

    a = article(1)
    a["alternates"] = [dict(a, link="https://peer.test/a")]
    result = group([a], Partial(1), True)
    assert len(result) == 1 and len(result[0]["peers"]) == 1


def test_translation_requires_matching_passage_from_original_source():
    class Reviewer(Budget):
        def ask(self, name, prompt, payload):
            return {"1": dict(fact=dict(status="supported", refs=[self.ref]))}

    reviewer = Reviewer(1)
    claim = "据报道，阿尔法发布软件包。"
    for ref, accepted in [("s0.1", True), ("s0.9", False), ("s1.1", False), ("", False)]:
        reviewer.ref = ref
        r = prepare(article(1), "2026-12-12")
        check_batch([(r, dict(fact=claim))], reviewer)
        assert bool(r["kept"]) is accepted
        if accepted:
            assert r["kept"]["fact"]["evidence_refs"][0]["quote"] == r["article"]["summary"]


def test_repair_batches_leave_capacity_for_verification():
    from digest.morning_facts import repair

    class Repairs(Budget):
        def ask(self, name, prompt, payload):
            self.request()
            if name == "repair":
                return {k: dict(fact="据报道，Alpha发布软件包。") for k in payload}
            return {k: dict(fact=dict(status="supported", refs=["s0.1"])) for k in payload}

    rows = [prepare(article(i), "2026-12-12") for i in range(13)]
    budget = Repairs(5)
    repair(rows, budget)
    assert budget.counts["calls"] == 4
    assert sum("fact" in r["kept"] for r in rows) == 8
    assert sum(r["repair"] == "budget_exhausted" for r in rows) == 5


def test_adjacent_passages_merge_verbatim_and_challenge_prompt_has_json_example():
    from digest.morning_facts import CHALLENGE, passages

    class SpanReviewer(Budget):
        def ask(self, name, prompt, payload):
            return {"1": dict(fact=dict(status="supported", refs=self.refs))}

    assert '{"1":' in CHALLENGE and '"remove"' in CHALLENGE
    body = (
        "Alpha launches core package 1 with 12 million users in early beta testing. "
        + ("Detailed architecture notes explain how the runtime schedules tasks safely. " * 8)
        + "Pricing starts at 49 dollars per month for enterprise deployments. "
        + ("Additional migration guidelines cover backward compatibility and audit logs. " * 8)
        + "Benchmarks report 3 times faster throughput under peak load."
    )
    chunks = passages(body)
    assert len(chunks) >= 3 and len(chunks["1"]) <= 650

    a = article(1)
    a["fulltext"] = body
    reviewer = SpanReviewer(2)
    reviewer.refs = ["s0.1", "s0.2"]
    r = prepare(a, "2026-12-12")
    check_batch([(r, dict(fact="Alpha发布核心包，早期测试用户达1200万，企业版月费49美元。"))], reviewer)
    assert "fact" in r["kept"]
    quote = r["kept"]["fact"]["evidence_refs"][0]["quote"]
    assert quote in r["sources"]["s0"]["text"]
    assert r["kept"]["fact"]["evidence_refs"][0]["passage"] == "s0.1+s0.2"

    # Non-adjacent passages (s0.1 and s0.3) must not be merged.
    reviewer.refs = ["s0.1", "s0.3"]
    r2 = prepare(a, "2026-12-12")
    check_batch([(r2, dict(fact="Alpha早期测试用户达1200万，峰值吞吐提升3倍。"))], reviewer)
    assert "fact" not in r2["kept"]
