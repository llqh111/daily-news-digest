import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

import main
from digest import morning
from digest import morning_facts as facts
from digest.morning_budget import Budget, active, reserve_search
from digest.morning_events import prepare, track
from digest.morning_layout import audit, grade
from digest.push import _split_by_bytes, _split_for_telegram
from digest.quality import DigestLayoutError
from digest.quality_replay import align

DAY = "2026-12-12"


def fixture(i):
    title = f"Company{i} launches Project{i} software update"
    return dict(
        title=title,
        link=f"https://news.test/{i}",
        source="News",
        score=10 - i / 10,
        category=["国际", "科技", "财经"][i % 3],
        fulltext=(title + " in December with 20% growth. ") * 3,
        event_id=str(i),
        thread=str(i),
        disputed=False,
    )


def draft(text):
    name = text.split()[0]

    return dict(fact=name + "发布软件更新。", title=name + "新版发布",
                analysis="如果" + name + "继续更新，可能需要重新测试。")


class Fake(Budget):
    def ask(self, name, prompt, payload):
        self.counts[name] += 1
        if name == "draft":
            return {k: draft(v[0]["text"]) for k, v in payload.items()}
        if name == "verify":
            return {k: {slot: dict(status="supported", refs=["s0.1"]) for slot in v["draft"]}
                    for k, v in payload.items()}
        if name == "challenge":
            return {k: dict(remove=[], type="style", disputed=False, reason="无需删改") for k in payload}
        if name == "rank":
            return {k: dict(public=8, personal=1, new="新版", why="改进") for k in payload}
        return {}


def make():
    return morning.build(
        [fixture(i) for i in range(18)],
        DAY,
        Fake(40),
        {},
        p1=True,
        flex=True,
        strict=True,
        mobile=True,
        tracking=True,
        frozen=True,
        extras=[dict(fixture(0), extra="🔥 GitHub 热榜")],
    )


def test_pipeline_and_archive():
    result = make()
    report = result["report"]
    assert report["schema_version"] == 3 and report["total_items"] == 13
    assert len(report["stories"]) == len(result["links"]) == 13
    assert len(report["layout_contract"]["overview"]) == 5
    assert len(result["history"]["updates"]) == 13
    assert len(align(result["summary"], [a["evidence_card"] for a in result["articles"]], report)) == 13
    assert report["layout_contract"]["utf8_bytes"] == len(result["summary"].encode())
    assert "article_id" not in result["summary"]
    assert len([s for s in report["stories"] if s["section"] == "🔥 今日头牌"]) == 4
    json.dumps(report)


def test_eight_repairs_preserve_verified_fact():
    rows = [prepare(fixture(i), DAY) for i in range(8)]
    b = Fake(50)
    for r in rows:
        d = draft(r["sources"]["s0"]["text"])
        d["title"] = "新版本提高99%"
        d["analysis"] = "计费变更将在6至12个月出现"
        facts.check_batch([(r, d)], b)
    rows[-1]["disputed"] = True
    facts.repair(rows, b)
    assert b.counts["repair"] == 2
    assert rows[-1]["repair"] == "invalid_output"
    assert all(r["repair"] == "invalid_output" for r in rows)
    for r in rows:
        grade(r)
        assert r["grade"] == "C" and len(r["blocks"]) == 1
        assert "计费" not in r["blocks"][0]["text"]


def test_claim_scope_and_origin():
    a = fixture(1)
    assert (
        facts.source(dict(a, fulltext="Sign in to read " + a["fulltext"]), 0)["content_level"] == "headline"
    )
    assert (
        facts.source(dict(a, fulltext="Different unrelated story. " * 10), 0)["content_level"] == "headline"
    )
    c = dict(
        text="收入增长20%", subject="Company1", time_scope="December", baseline="", conditions="", kind="fact"
    )
    assert facts.consistent(c, a["fulltext"])
    assert not facts.consistent(dict(c, subject="Company2"), a["fulltext"])
    assert not facts.consistent(dict(c, time_scope="January"), a["fulltext"])
    sources = {"s0": facts.source(a, 0), "s1": facts.source(dict(a, link="https://second.test/a"), 1)}
    refs = [dict(source_id=k, origin=k, independent=True) for k in sources]
    assert facts.independent_count(refs, sources, "fact") == 1
    sources["s1"]["content_hash"] = "different"
    assert facts.independent_count(refs, sources, "fact") == 2
    assert facts.independent_count(refs, sources, "statement") == 1
    refs[1]["origin"] = "s0"
    assert facts.independent_count(refs, sources, "fact") == 1
    sources["s1"]["content_level"] = "headline"
    assert facts.independent_count(refs, sources, "fact") == 1


def test_history_cutoff_and_due():
    r = prepare(fixture(1), DAY)
    r["kept"]["fact"] = {"text": "旧事实", "evidence_refs": []}
    history = {
        "updates": [
            dict(thread="1", day=day, event_id=day, fact=fact)
            for day, fact in [("2026-12-10", "旧事实"), ("2026-12-13", "未来事实")]
        ],
        "judgments": [dict(day="2026-12-10", thread="1", review_date=DAY)],
    }
    due = track([r], history, DAY, Fake(10))
    assert due[0]["result"] == "材料不足" and r["delta"] == "仅重复"
    grade(r)
    assert r["grade"] == "X"


def test_unknown_ids_empty_and_rejection(monkeypatch):
    from digest import ai

    b = Budget(5)
    answers = iter(["", '{"1a":{"remove":["fact"]},"2":{"remove":[]}}'])
    monkeypatch.setattr(
        ai, "_call_deepseek_once", lambda *a, **kw: {"choices": [{"message": {"content": next(answers)}}]}
    )
    assert b.ask("judge", "", {"1": {}, "2": {}}) == {"2": {"remove": []}}
    assert len(b.failures) == 2

    def reject(*args, **kwargs):
        raise ai.DeepSeekContentRejected()

    monkeypatch.setattr(ai, "_call_deepseek_once", reject)
    assert not b.ask("verify", "", {"1": {}}) and b.rejected
    assert not b.ask("repair", "", {"1": {}}) and not b.counts["repair"]


def test_search_month(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ctx = active.set(Budget(1))
    try:
        monkeypatch.delenv("AM_SEARCH_USED", raising=False)
        assert not reserve_search("exa")
        monkeypatch.setenv("AM_SEARCH_USED", "799")
        assert reserve_search("exa") and not reserve_search("tavily")
        active.set(Budget(1))
        assert not reserve_search("exa")
    finally:
        active.reset(ctx)


def test_delivery(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("digest.storage.SENT_LOG_FILE", str(tmp_path / "sent_articles.json"))

    class AM(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 12, 8, tzinfo=tz)

    monkeypatch.setattr(main, "datetime", AM)
    monkeypatch.setattr(sys, "argv", ["main.py"])
    calls = []
    result = make()
    monkeypatch.setattr(morning, "generate", lambda *args, **kw: result)
    monkeypatch.setattr(main, "push_to_telegram", lambda *args: calls.append("tg"))
    monkeypatch.setattr(main, "push_to_wechat", lambda *args: calls.append("wc") or 0)
    monkeypatch.setattr(main, "SERVERCHAN_SENDKEY", "test")
    monkeypatch.setattr(main, "send_failure_alert", lambda *args: None)
    monkeypatch.setenv("AM_MODE", "shadow")
    main.main()
    assert not calls
    monkeypatch.setenv("AM_MODE", "live")
    with pytest.raises(RuntimeError, match="所有推送渠道"):
        main.main()
    assert not Path("sent_articles.json").exists()
    monkeypatch.setattr(main, "push_to_telegram", lambda *args: calls.append("tg") or True)

    def broken(*args):
        raise OSError("disk")

    monkeypatch.setattr(main, "save_event_archive", broken)
    with pytest.raises(OSError):
        main.main()
    main.main()
    assert calls == ["wc", "tg"] * 2
    assert Path("digests/meta/2026-12-12-AM-receipt.json").exists()


def test_long_chunks_and_stale_overview():
    text = ("中文📡" + "https://news.test/" + "a" * 500 + "\n\n") * 95
    assert max(len(c.encode()) for c in _split_by_bytes(text, 31000)) <= 31000
    assert max(map(len, _split_for_telegram(text))) <= 3500
    with pytest.raises(DigestLayoutError):
        audit("## ⏱️ 1 分钟看懂今天\n\n- 旧稿99%", [], [])


@pytest.mark.parametrize("v2,shadow,day,trial", [
    (False, True, DAY, None), (True, True, "2026-12-14", None),
    (True, False, "2026-12-13", None), (True, False, "2026-12-14", 1),
    (True, False, "2026-12-20", 7), (True, False, "2026-12-21", None),
])
def test_morning_real_adapter_offline(tmp_path, monkeypatch, v2, shadow, day, trial):
    from digest import ai, fetch

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AM_MODEL_LIMIT", "24" if shadow else "90")
    monkeypatch.setenv("AM_TRIAL_START", "2026-12-14")
    monkeypatch.setenv("AM_ANALYSIS_V2", "0")
    monkeypatch.setenv("AM_RANK_V2", "0")
    monkeypatch.setenv("AM_FACTS_V2", "1" if v2 else "0")
    monkeypatch.setenv("AM_P1", "1")
    monkeypatch.setenv("AM_TRACK", "1")
    for flag in ("SEARCH", "EXTRAS", "COMPARE", "FLEX"):
        monkeypatch.delenv("AM_" + flag, raising=False)
    monkeypatch.setattr(morning, "fetch_all_feeds", lambda **kw: [fixture(i) for i in range(12)])
    monkeypatch.setattr(fetch, "attach_fulltexts", lambda docs: None)
    calls = []

    class Response:
        headers = {"Content-Type": "application/json"}

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [{"message": {"content": json.dumps(self.answer)}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            }

    def post(url, **kwargs):
        data = kwargs["json"]
        calls.append(data["model"])
        system, payload = [m["content"] for m in data["messages"]]
        entries = json.loads(payload)
        kind = next(
            (
                k
                for k, prefix in [
                    ("verify", "独立逐句"),
                    ("verify", "逐项独立"),
                    ("draft", "每个编号"),
                    ("draft", "每项是一条独立"),
                    ("challenge", "独立反方"),
                    ("rank", "按实际"),
                ]
                if system.startswith(prefix)
            ),
            None,
        )
        resp = Response()
        resp.answer = Fake(99).ask(kind, system, entries) if kind else {k: {} for k in entries}
        if v2 and kind == "verify":
            for slots in resp.answer.values():
                slots["fact"]["core"] = True
        return resp

    monkeypatch.setattr(ai.requests, "post", post)
    result = morning.generate(set(), day, shadow)
    run = result["report"]["run"]
    assert run.get("trial_day") == trial
    assert run["analysis_v2"] == run["rank_v2"] == bool(trial)
    assert run["model_limit"] == (24 if shadow else 60 if trial else 90)
    if trial:
        assert result["report"]["ranking_comparison"]["fallback"] == "missing_history"
        assert result["history"]["updates"]
    if v2:
        report = result["report"]
        assert report["metrics"]["missing_core"] == 0
        assert all(s["core_origin"] == "primary" for s in report["stories"])
        # Four per category supplied, finance capped at three.
        aligned = align(result["summary"], [a["evidence_card"] for a in result["articles"]], report)
        assert len(aligned) == len(result["articles"]) == 11
    assert result["report"]["run"]["counters"]["calls"] == len(calls)
    assert set(calls) == {"deepseek-flash"}
    assert result["report"]["run"]["counters"]["prompt_tokens"] == len(calls) * 3
    if shadow:
        assert (tmp_path / f"reports/shadow/{day}-AM.md").read_text(encoding="utf8") == result["summary"]
    else:
        assert not (tmp_path / "reports/shadow").exists()
    assert not (tmp_path / "digests").exists()
    assert not (tmp_path / "sent_articles.json").exists()


@pytest.mark.parametrize("hour", [3, 16, 22])
def test_default_morning_never_starts_evening_digest(monkeypatch, hour):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 14, hour, tzinfo=tz)

    monkeypatch.setattr(main, "datetime", Clock)
    monkeypatch.setattr(sys, "argv", ["main.py", "--morning-only"])
    monkeypatch.setenv("AM_MODE", "live")
    monkeypatch.setattr(main, "should_skip_session", lambda: pytest.fail("entered delivery path"))
    main.main()


def test_live_always_requires_verified_coverage(tmp_path, monkeypatch):
    from digest.triage import SelectionCoverageError

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AM_P1", "1")
    monkeypatch.setenv("AM_MODEL_LIMIT", "1")
    monkeypatch.delenv("AM_STRICT", raising=False)
    monkeypatch.setattr(morning, "fetch_all_feeds", lambda **kw: [fixture(i) for i in range(15)])
    monkeypatch.setattr("digest.fetch.attach_fulltexts", lambda rows: None)
    monkeypatch.setattr(Budget, "ask", lambda *args: {})
    with pytest.raises(SelectionCoverageError, match="主新闻仅 0 条"):
        morning.generate(set(), DAY, False)
    preview = morning.generate(set(), DAY, True)
    assert preview["report"]["coverage_problems"]
    assert not list(tmp_path.rglob("*receipt*"))


def test_shadow_never_dispatches_weekly(monkeypatch):
    monkeypatch.setenv("AM_MODE", "shadow")
    monkeypatch.setattr(sys, "argv", ["main.py", "--weekly", "--force"])
    monkeypatch.setattr(main, "run_weekly", lambda: pytest.fail("sent a weekly digest"))
    main.main()


def test_disputed_single_origin_removed_from_overview():
    from digest.morning_layout import arrange, render

    rows = [prepare(fixture(i), DAY) for i in range(9)]
    for r in rows:
        facts.check_batch([(r, draft(r["sources"]["s0"]["text"]))], Fake(30))
        r.update(reviewed=True, disputed=True)
    main_rows, _ = arrange(rows, [], False, True)
    text, _, layout = render(main_rows, [])
    assert not layout["overview"] and "今日头牌" not in text
    assert text.count("争议待核") == 9
    assert all(s["grade"] == "C" for s in layout["manifest"])


def test_old_history_cannot_suppress_new_verified_report():
    row = prepare(fixture(1), DAY)
    facts.check_batch([(row, draft(row["sources"]["s0"]["text"]))], Fake(5))
    history = dict(updates=[dict(day="2025-01-01", thread="1", event_id="old",
                                 fact="旧闻", url="https://old.test/")])
    track([row], history, DAY, Fake(3))
    grade(row)
    assert row["grade"] == "B" and row["delta"] == "新增"
    assert row["prior_evidence"] == "不可复核"


def test_amount_conversion_preserves_unit_and_date():
    def valid(text, quote):
        return facts.consistent(dict(subject="Alpha", text=text, kind="fact",
                                     time_scope="", baseline="", conditions=""), quote)

    assert valid("Alpha成本为10亿美元。", "Alpha costs $1 billion.")
    assert valid("Alpha营收增长1.5%。", "Alpha revenue grew 1.50%.")
    assert not valid("Alpha营收增长5%。", "Alpha revenue grew 5.05%.")
    assert not valid("Alpha成本为10亿元。", "Alpha costs $1 billion.")
    assert not valid("Alpha在2027年投资10亿美元。", "Alpha invested $1 billion in 2026.")


def test_insufficient_judgment_can_be_reopened():
    class Later(Fake):
        def ask(self, name, prompt, payload):
            if name == "judgments":
                return {"0": dict(result="成立", quote="new evidence", reason="known")}
            return {}

    r = prepare(fixture(1), DAY)
    r["kept"]["fact"] = dict(text="新进展", evidence_refs=[dict(quote="new evidence")])
    history = dict(judgments=[dict(day="2026-12-01", thread="1", review_date="2026-12-10",
                                   reviewed_at="2026-12-11", result="材料不足")])
    assert track([r], history, DAY, Later(4))[0]["result"] == "成立"
    assert not track([r], history, DAY, Later(4))


def test_successful_live_receipt_roundtrip(tmp_path, monkeypatch):
    from digest import events, storage
    from digest.quality_replay import replay
    from digest.weekly import collect_weekly_items
    from digest.config import TZ

    class AM(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 12, 8, tzinfo=tz)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("socket.socket.connect", lambda *_: pytest.fail("network"))
    monkeypatch.setattr(storage, "SENT_LOG_FILE", str(tmp_path / "sent_articles.json"))
    for mod in (main, events, storage):
        monkeypatch.setattr(mod, "datetime", AM)
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setenv("AM_MODE", "live")
    monkeypatch.setattr(main, "SERVERCHAN_SENDKEY", "")
    monkeypatch.setattr(main, "export_run", lambda *args: None)
    monkeypatch.setattr(main, "build_bundle", lambda *args: None)
    path = str(tmp_path / "digests/events.json")
    monkeypatch.setattr(main, "update_event_archive",
                        lambda rows, persist: events.update_event_archive(rows, persist=persist, path=path))
    monkeypatch.setattr(main, "save_event_archive", lambda data: events.save_event_archive(data, path))
    monkeypatch.setattr(main, "save_active_events_overview",
                        lambda data: events.save_active_events_overview(data, path=path))
    calls = []
    result = make()
    monkeypatch.setattr(morning, "generate", lambda *args, **kw: result)
    monkeypatch.setattr(main, "push_to_telegram", lambda text: calls.append(text) or True)
    monkeypatch.setattr(main, "send_failure_alert", lambda *_: pytest.fail("unexpected alert"))
    main.main()
    monkeypatch.setattr(sys, "argv", ["main.py", "--force"])
    main.main()
    assert calls == [result["summary"]]
    assert replay(tmp_path, DAY + "-AM")["replayed"]["total_items"] == 13
    assert len(collect_weekly_items(tmp_path, AM.now(TZ))) == 13
    assert (tmp_path / "digests/meta/morning-history.json").exists()
    assert json.loads((tmp_path / "digests/quality/2026-12-12-AM.json").read_text(
        encoding="utf8"))["run"]["outcome"] == "delivered"
