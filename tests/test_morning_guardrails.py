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
    assert not ok("Alpha利润下跌。", "Alpha profits rose. Beta profits fell.")
    assert not ok("Alpha销量为20台。", "Alpha sold 10 units. Beta sold 20 units.")
    assert ok("Alpha销量为10台。", "Alpha sold 10 units. Beta sold 20 units.")
    assert ok("支持492个3D模型。", "The engine supports 492 different 3D models.")
    quote = "Alpha reported 500,000 passengers affected. Beta reported 100 customers affected."
    assert ok("Alpha称50万名乘客受影响。", quote)
    assert not ok("Beta称50万名乘客受影响。", quote)


def test_cross_category_duplicate_keeps_best_and_does_not_merge_next_action():
    from digest.morning_events import choose

    class Ranker(Budget):
        def ask(self, name, prompt, payload):
            return {k: dict(public=int(k), new="更新", why="影响", same_event="2" if k == "1" else "")
                    for k in payload}

    rows = [prepare(dict(title=title, category=category, event_id=str(i), thread="t",
                         source="News", link=f"https://a.test/{i}", disputed=False,
                         fulltext="Parliament discusses factory emissions rules. " * 10), "2026-12-12")
            for i, (title, category) in enumerate([
                ("Parliament proposes factory emissions rules", "财经"),
                ("New factory emissions rules proposed by Parliament", "国际"),
                ("Parliament passes factory emissions rules", "国际")], 1)]
    choose(rows, Ranker(1), True)
    assert rows[0]["decision"] == "duplicate" and rows[0]["duplicate_of"] == "2"
    assert rows[1]["sources"]["s1"]["url"] == "https://a.test/1"
    assert rows[1]["decision"] == rows[2]["decision"] == "selected"


def test_missing_rank_labels_still_link_incident_reports_across_batches():
    from digest.morning_events import _consolidate

    rows = []
    for i, (thread, title) in enumerate([
        ("a", "Huge blast at explosives factory leaves dozens injured"),
        ("b", "Moment huge blast rips through explosives factory"),
        ("b", "Explosion at explosives factory injures dozens"),
        ("c", "Introducing Example‑6.3 Astra"),
        ("d", "Example-6.3 Astra"),
        ("d", "Example-6.4 Astra"),
    ]):
        rows.append(prepare(dict(title=title, category="国际", event_id=str(i), thread=thread,
                                 source="News", link=f"https://a.test/{i}", disputed=False), "2026-12-12"))
    assert _consolidate(rows, {}, {}) == [rows[0], rows[3], rows[5]]


def test_verified_title_alone_is_still_excluded_from_coverage():
    from digest.morning_layout import block, used

    row = sample("Alpha launches core package. " * 8)
    title = dict(text="Alpha发布核心包", independent_bodies=1, evidence_refs=[dict(source_id="s0")])
    row["kept"]["title"] = title
    grade(row)
    assert row["grade"] == "D" and used(row) == [title]
    assert "Alpha发布核心包（仅标题通过核验）" in block(row)


def test_incident_requires_both_venue_and_event(monkeypatch):
    from digest import morning_layout

    monkeypatch.setattr(morning_layout, "ensure_main_news_coverage", lambda rows: None)
    rows = []
    for i, text in enumerate(["北方国际会展中心发生火灾", "警方称北方国际会展中心火灾已扑灭",
                              "北方国际会展中心发生停电", "南方国际会展中心发生火灾"]):
        row = sample("Alpha launches core package. " * 8)
        row.update(event_id=str(i), decision="selected")
        row["kept"]["fact"] = dict(text=text, independent_bodies=1)
        rows.append(row)
    main, _ = morning_layout.arrange(rows, [], False, True)
    assert [r["event_id"] for r in main] == ["0", "2", "3"]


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


def test_reference_feed_preserves_real_headline_suffix(monkeypatch):
    from digest import fetch

    feeds = {r["name"]: r for r in fetch.RSS_FEEDS}
    assert feeds["MarketWatch"]["reference"]
    assert feeds["Yahoo Finance"]["url"].startswith("https://feeds.finance.yahoo.com/")
    monkeypatch.setattr(fetch, "RSS_FEEDS", [feeds["MarketWatch"], feeds["Reuters Business"]])
    monkeypatch.setattr(fetch, "SEMANTIC_DEDUP_ENABLED", False)
    titles = {"MarketWatch": "Factory output - first decline since May",
              "Reuters Business": "Bank announces buyback - Reuters"}

    def feed(r):
        return (f"<rss><channel><item><title>{titles[r['name']]}</title>"
                f"<link>https://news.test/{r['name'].split()[0]}</link></item></channel></rss>").encode()

    monkeypatch.setattr(fetch, "_fetch_feed_content", feed)
    found = {r["source"]: r["title"] for r in fetch.fetch_all_feeds(retain_candidates=True)}
    assert found["MarketWatch"] == titles["MarketWatch"]
    assert found["Reuters Business"] == "Bank announces buyback"
