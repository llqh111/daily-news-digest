"""Recovery must be bounded, same-event and honest about alternative sources."""
from digest import backfill
from digest.evidence import build_evidence_card


TITLE = "Myanmar air strike hits wedding venue killing twenty people"


def setup(monkeypatch, results):
    monkeypatch.setattr(backfill, "BACKFILL_ENABLED", True)
    monkeypatch.setattr(backfill, "BACKFILL_MAX", 2)
    monkeypatch.setattr(backfill, "BACKFILL_FETCHES_PER_ITEM", 2)
    monkeypatch.setattr(backfill, "PREFERRED_FULLTEXT_DOMAINS", ("bbc.com",))
    searches, fetches = [], []
    monkeypatch.setattr(backfill, "web_search", lambda title, num: searches.append(title) or results)

    def fetch(article):
        fetches.append(article["link"])
        return TITLE + ". Background details on the attack and rescue operations." * 6

    monkeypatch.setattr(backfill, "fetch_one_fulltext", fetch)
    return searches, fetches


def test_non_reference_source_recovered_and_provenance_retained(monkeypatch):
    searches, fetches = setup(monkeypatch, [
        {"url": "https://bbc.com/unrelated", "title": "Myanmar government unveils new trade policy"},
        {"url": "https://bbc.com/wedding", "title": TITLE},
    ])
    article = {"title": TITLE, "source": "SCMP", "link": "https://scmp.com/original",
               "summary": "Witnesses report twenty deaths.", "score": 10, "reference": False}
    backfill.backfill_reference_depth([article])
    assert searches == [TITLE] and fetches == ["https://bbc.com/wedding"]
    assert article["source"] == "SCMP" and article["backfill"]["search_rank"] == 2
    assert article["backfill_status"] == "recovered"
    card = build_evidence_card(article)
    assert card["sources"][0]["content_level"] == "summary"
    assert card["sources"][1]["url"] == "https://bbc.com/wedding"
    assert any(entry["source_id"] == "source:backfill" for entry in card["number_evidence"])


def test_failed_first_source_can_use_second_but_never_third(monkeypatch):
    searches, _ = setup(monkeypatch, [{"url": f"https://bbc.com/{i}", "title": TITLE} for i in range(4)])
    fetches = []
    monkeypatch.setattr(backfill, "fetch_one_fulltext", lambda article: fetches.append(article["link"]) or "")
    article = {"title": TITLE, "score": 10}
    backfill.backfill_reference_depth([article])
    assert len(searches) == 1 and len(fetches) == 2
    assert article["backfill_status"] == "fetch_failed" and not article.get("fulltext")


def test_priority_order_search_budget_and_unrelated_body(monkeypatch):
    searches, _ = setup(monkeypatch, [{"url": "https://bbc.com/story", "title": TITLE}])
    monkeypatch.setattr(backfill, "fetch_one_fulltext", lambda article: "Cookie consent and subscription form. " * 20)
    articles = [{"title": TITLE, "score": value} for value in (8, 10, 9)]
    backfill.backfill_reference_depth(articles)
    assert len(searches) == 2 and not any(a.get("fulltext") for a in articles)
    assert "backfill_status" not in articles[0]  # Lowest priority wasn't searched.


def test_lookalike_domain_and_missing_title_are_not_fetched(monkeypatch):
    _, fetches = setup(monkeypatch, [
        {"url": "https://bbc.com.evil.example/x", "title": TITLE},
        {"url": "https://bbc.com/no-title"},
    ])
    backfill.backfill_reference_depth([{"title": TITLE, "score": 10}])
    assert not fetches
