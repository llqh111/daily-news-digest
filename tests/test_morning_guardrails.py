from digest.morning_budget import Budget
from digest.morning_events import prepare
from digest.morning_facts import consistent, check_batch, edit
from digest.morning_layout import grade


def sample(body):
    return prepare(dict(title="Alpha launches core package", link="https://a.test/a",
                        source="News", category="科技", fulltext=body, event_id="a",
                        thread="t", disputed=False), "2026-12-12")


def test_adjacent_evidence_cannot_borrow_another_company_price():
    class Judge(Budget):
        def ask(self, name, prompt, payload):
            return {"1": dict(fact=dict(status="supported", refs=["s0.1", "s0.2"]))}

    start = "Alpha launches core package with 12 million users. " + "Detailed notes on the runtime. " * 18
    for subject, accepted in [("Beta", False), ("Alpha", True)]:
        row = sample(start + subject + " now charges 49 dollars per month. " + "Migration notes. " * 15)
        check_batch([(row, {"fact": "Alpha发布核心包，用户达1200万，企业版月费49美元。"})], Judge(2))
        assert ("fact" in row["kept"]) == accepted


def test_local_direction_and_numeric_owner():
    def ok(text, evidence):
        return consistent(dict(text=text, kind="fact"), evidence)

    for sep in [". ", ", while ", " and "]:
        quote = "Alpha earnings rose 20%" + sep + "Beta earnings fell 10%."
        assert ok("Alpha盈利增长20%。", quote)
        assert ok("Beta盈利下降10%。", quote)
        assert ok("Alpha盈利增长20%，Beta盈利下降10%。", quote)
        assert not ok("Alpha盈利下降10%。", quote)
        assert not ok("Alpha盈利下降20%。", quote)
        assert not ok("Beta盈利增长10%。", quote)
    assert ok("甲公司利润增长20%。", "甲公司利润增长20%，乙公司利润下降10%。")
    assert not ok("甲公司利润下降10%。", "甲公司利润增长20%，乙公司利润下降10%。")
    assert not ok("Alpha用户达1200万，月费49美元。", "Alpha has 12 million users. Beta charges $49.")
    assert ok("Alpha用户达1200万，月费49美元。", "Alpha has 12 million users. Pricing starts at $49.")
    assert not ok("Alpha营收下降20%。", "Alpha revenue rose 20%. Beta revenue fell 20%.")


def test_bad_challenge_is_not_approval():
    class Reviewer(Budget):
        def ask(self, name, prompt, payload):
            if name == "draft":
                return {"1": dict(title="Alpha发布软件", fact="Alpha推出了核心包。",
                                  analysis="如果使用Alpha，可能需要升级。")}
            if name == "verify":
                return {"1": {k: dict(status="supported", refs=["s0.1"]) for k in payload["1"]["draft"]}}
            if name == "challenge":
                return {"1": self.result}
            return {}

    reviewer = Reviewer(10)
    good = dict(remove=[], reason="有原文依据", type="style", disputed=False)
    for bad in [dict(type="invalid"), dict(remove=["fake"]), dict(disputed="false"),
                dict(reason=None), dict(remove=["fact", "fact"]), dict(remove="analysis")]:
        reviewer.result = {**good, **bad}
        row = sample("Alpha launches core package today. " * 6)
        edit([row], reviewer)
        grade(row)
        assert not row["reviewed"] and row["grade"] == "B" and "analysis" not in row["kept"]
