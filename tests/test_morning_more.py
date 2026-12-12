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
            return {k: dict(status="conflict" if k == "1" else "supported") for k in payload}

    rows = [prepare(article(i), "2026-12-10") for i in range(10)]
    for i, r in enumerate(rows):
        r["decision"] = "reserve" if i >= 8 else "selected"
    check_batch(
        [
            (
                r,
                dict(
                    fact=dict(
                        subject="Alpha",
                        text="据报道，Alpha发布了软件包。",
                        kind="statement",
                        refs={"s0": r["sources"]["s0"]["text"]},
                    )
                ),
            )
            for r in rows
        ],
        Judge(5),
    )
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
