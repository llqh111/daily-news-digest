from digest.morning_budget import Budget
from digest.morning_events import prepare
from digest.morning_facts import check_batch, edit, mismatch
from digest.morning_layout import grade, used


def example():
    return prepare(dict(title="Alpha releases Project Orion", source="Daily", category="科技",
                        link="https://example.org/alpha", event_id="alpha", thread="t", disputed=False,
                        fulltext=("Alpha releases Project Orion. Alpha sales rose 10%. Beta sales fell 20%. "
                                  "Testing began in May. The release is limited to Linux. ") * 2),
                   "2026-12-13")


class Judge(Budget):
    def __init__(self, **draft):
        super().__init__(30)
        self.draft = dict(title="Alpha推出Orion", detail="测试在五月开始。", **draft)
        self.requests = []
        self.revision = {}

    def ask(self, name, prompt, payload):
        self.requests.append((name, payload))
        if name == "verify":
            return {k: {slot: dict(status="supported", refs=["s0.1"], core="推出" in text)
                        for slot, text in item["draft"].items()} for k, item in payload.items()}
        if name == "repair":
            return {k: self.revision for k in payload}
        return {k: self.draft for k in payload}


def run(judge):
    row = example()
    edit([row], judge, facts_v2=True)
    grade(row)
    return row


def test_background_cannot_stand_in_for_news():
    row = run(Judge(fact="测试在五月开始。"))
    assert row["grade"] == "D" and not row["blocks"]
    assert row["claims"][0]["reason"] == "incomplete_core"


def test_background_is_not_a_cause_in_title_or_body():
    row = example()
    row["facts_v2"] = True
    row["sources"]["s0"]["text"] = "Talks stalled against a backdrop of new restrictions, sources said."

    class Reviewer(Judge):
        def ask(self, name, prompt, payload):
            return {"1": {k: dict(status="supported", core=True, refs=["s0.1"])
                          for k in payload["1"]["draft"]}}

    check_batch([(row, dict(title="磋商因新限制停滞", fact="磋商因新限制而停滞。",
                            backup="消息人士称磋商已停滞。"))], Reviewer())
    grade(row)
    assert row["grade"] == "C" and row["core_origin"] == "backup"
    assert [c["text"] for c in used(row)] == ["消息人士称磋商已停滞。"]
    assert mismatch(dict(kind="fact", text="磋商因限制而停滞。"), "Talks stalled because of restrictions.") is None


def test_vote_direction_not_just_presence_of_digits():
    quote = "In an 82-14 vote the Senate approved the bill."
    assert mismatch(dict(kind="fact", text="参议院以82票赞成、14票反对通过法案。"), quote) is None
    assert mismatch(dict(kind="fact", text="参议院以14票赞成、82票反对通过法案。"), quote) == "vote_mismatch"


def test_independent_core_and_details_survive_wrong_number():
    judge = Judge(fact="Alpha推出Orion，销售额下降20%。", backup="Alpha正式推出Orion。",
                  limit="此次发布仅支持Linux。", next="销售额增长99%。")
    row = run(judge)
    assert row["grade"] == "B" and row["blocks"][0]["text"] == "Alpha正式推出Orion。"
    assert row["blocks"][0]["slot"] == "fact"
    assert [c["role"] for c in row["blocks"]] == ["core", "context", "limit"]
    assert all(c["fact_ids"] and c["evidence_refs"] for c in used(row))
    assert not any(name == "repair" for name, _ in judge.requests)


def test_repair_only_core_needs_fresh_evidence():
    judge = Judge(fact="测试在五月开始。")
    judge.revision = dict(fact="Alpha正式推出Orion。", detail="偷偷改写。")
    row = run(judge)
    assert row["repair"] == "accepted" and row["grade"] == "B"
    assert row["blocks"][1]["text"] == "测试在五月开始。"
    assert row["blocks"][0]["claim_id"].endswith(".r1")
    assert [v["1"]["slots"] for k, v in judge.requests if k == "repair"] == [["fact"]]
    judge.revision["fact"] = "Alpha推出Orion，销量增长99%。"
    assert run(judge)["grade"] == "D"


def test_joint_citation_must_be_contiguous():
    class Pair(Judge):
        def ask(self, name, prompt, payload):
            return {"1": {"fact": dict(status="supported", core=True, refs=self.refs)}}

    for second, ok in (("s0.2", True), ("s0.3", False), ("s9.1", False)):
        row = example()
        row["facts_v2"] = True
        row["sources"]["s0"]["text"] *= 8
        judge = Pair()
        judge.refs = ["s0.1", second]
        check_batch([(row, {"fact": "Alpha正式推出Orion。"})], judge)
        assert bool(row["kept"]) == ok
        if ok:
            assert row["kept"]["fact"]["evidence_refs"][0]["passage"] == "s0.1+s0.2"


def test_budget_and_dispute_cannot_promote_missing_evidence():
    judge = Judge(fact="Alpha正式推出Orion。")
    judge.limit = 1
    row = run(judge)
    assert not row["blocks"] and row["repair"] == "budget_exhausted"
    assert not judge.requests
    row = example()
    row["disputed"] = True
    edit([row], Judge(fact="Alpha正式推出Orion。"), facts_v2=True)
    grade(row)
    assert row["grade"] == "X"
