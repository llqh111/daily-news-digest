"""Failure and regression cases from the November 29 quality audit (offline)."""
import pytest

from digest import ai, critique
from digest.evidence import build_evidence_card
from digest.numeric_evidence import numerical_claims
from digest.quality import parse_main_items, validate_main_digest_evidence, validate_digest_layout


def article(aid="a1", *, fulltext="Publisher reports revenue of $20 million."):
    return {"article_id": aid, "title": "Publisher reports revenue of $20 million",
            "category": "财经", "source": "Publisher", "link": f"https://example.com/{aid}",
            "summary": "Publisher reports revenue of $20 million.", "fulltext": fulltext}


def block(aid="a1", text="收入为 2000 万美元。"):
    return (f"<!-- article_id:{aid} -->\n**新闻**\n- **【核心事实】**：{text}\n"
            "- **【深层逻辑】**：尚待更多信息。\n- **【后市/影响】**：影响尚待确认。\n"
            f"> 📰 来源：Publisher（https://example.com/{aid}）")


def card(aid="a1", **kwargs):
    value = build_evidence_card(article(aid, **kwargs))
    value["article_id"] = aid
    return value


def scaffold(*blocks):
    return "## 🌍 国际要闻\n\n## 💻 科技与 AI\n\n## 💰 财经市场\n" + "\n\n".join(blocks)


@pytest.mark.parametrize("source,draft", [
    ("20 people", "20 人"), ("nine civilians", "9 人"),
    ("$0.016", "0.016 美元"), ("$0.037", "0.037 美元"),
    ("$0.30", "0.30 美元"), ("$24.3 billion", "243 亿美元"),
    ("3 million per dollar", "300 万兑 1 美元"),
    ("1200 drones", "1200 架"), ("twenty-one people", "21 人"),
])
def test_bilingual_evidence_numbers_match(source, draft):
    report = validate_main_digest_evidence(block(text=draft), [{"article_id": "a1", "numbers": [source],
        "coverage": {"has_fulltext": True}}])
    assert report["items_with_unsupported_numbers"] == 0


@pytest.mark.parametrize("source,draft", [("$20", "20人"), ("20%", "20美元"), ("$0", "0.0001美元"),
                                        ("20 percentage points", "20%")])
def test_different_dimensions_and_small_prices_cannot_validate_each_other(source, draft):
    report = validate_main_digest_evidence(block(text=draft), [{"article_id": "a1", "numbers": [source]}])
    assert report["items_with_unsupported_numbers"] == 1


def test_plain_versions_urls_and_display_modes_are_not_claims():
    assert numerical_claims("RTX 5080, 4K, Qwen3.8, 2026 https://example.com/99million") == []


def test_extraction_gap_and_headline_only_are_separate_from_absent_evidence():
    value = {"article_id": "a1", "numbers": [], "headline": "20 people killed",
             "summary": "Nine civilians were killed.", "coverage": {"has_fulltext": False}}
    report = validate_main_digest_evidence(block(text="9 人，20 人，99 人。"), [value])
    statuses = {check["value"]: check["status"] for check in report["items"][0]["claim_checks"]}
    assert statuses == {9: "extraction_miss", 20: "headline_only", 99: "unsupported"}
    assert report["items_without_fulltext"] == 1
    assert report["items_with_headline_only_numbers"] == 1
    assert report["items"][0]["unsupported_list"] == [99]


def test_new_card_preserves_number_provenance_beyond_legacy_extractor():
    value = build_evidence_card({**article(), "summary": "Nine civilians were killed.",
                                "fulltext": "Nine civilians were killed. Price was $0.016."})
    evidence = value["number_evidence"]
    assert any(c["value"] == 9 and c["content_level"] == "fulltext" for c in evidence)
    assert any(c["value"] == .016 and c["source_id"] == "source:primary" for c in evidence)


def test_thin_article_is_shortened_without_changing_fulltext_article():
    thin, deep = article("a1", fulltext=""), article("a2")
    thin["evidence_card"], deep["evidence_card"] = card("a1", fulltext=""), card("a2")
    original = scaffold(block("a1", "虚构的 999 人、供应链影响与动机。"), block("a2"))
    result = ai.apply_evidence_briefs(original, [thin, deep])
    assert block("a2") in result
    assert "999" not in result and "动机" not in result
    assert "仅标题或摘要" in result and thin["summary_mode"] == "evidence_brief"
    validate_digest_layout(result, ["a1", "a2"])


def test_selection_table_stays_before_first_section_when_no_lead(monkeypatch):
    import main
    from main import _prepend_selection_table
    original = scaffold(block())
    value = {**article(), "ai_score": 9, "ai_reason": "重要"}
    assert "今日选稿决策" not in _prepend_selection_table(original, [value])
    monkeypatch.setattr(main, "SELECTION_TABLE_IN_BODY", True)
    result = _prepend_selection_table(original, [value])
    assert result.index("今日选稿决策") < result.index("🌍 国际要闻")
    validate_digest_layout(result, ["a1"])


def test_evidence_repair_runs_at_six_and_preserves_every_unaffected_block():
    original = scaffold(block("a1", "收入为 9000 万美元。"), block("a2"))
    cards = [card("a1"), card("a2")]
    report = validate_main_digest_evidence(original, cards)
    calls, telemetry = [], {}

    def repair(item, evidence, issues):
        calls.append((item, evidence, issues))
        assert "article_id:a2" not in item
        return block("a1")

    result = critique.refine_digest(original, enabled=True, quality_report=report, evidence_cards=cards,
        evaluate=lambda _: {"overall": 6, "issues": []}, revise_item=repair, telemetry=telemetry)
    assert len(calls) == 1 and block("a2") in result
    assert validate_main_digest_evidence(result, cards)["items_with_unsupported_numbers"] == 0
    assert telemetry["items"] == [{"article_id": "a1", "status": "accepted"}]


@pytest.mark.parametrize("damage", ["source", "number", "id", "exception", "section"])
def test_failed_local_repair_keeps_fulltext_analysis_and_degrades_only_no_fulltext(damage):
    original = scaffold(block("a1", "收入为 9000 万美元。"), block("a2"))
    fulltext_cards = [card("a1"), card("a2")]

    def repair(*_):
        if damage == "exception":
            raise RuntimeError("upstream unavailable")
        return {"source": block().replace("example.com", "wrong.example"),
                "number": block(text="收入为 8000 万美元。"),
                "id": block("wrong"), "section": "## 额外板块\n" + block()}[damage]

    telemetry = {}
    result = critique.refine_digest(original, enabled=True,
        quality_report=validate_main_digest_evidence(original, fulltext_cards), evidence_cards=fulltext_cards,
        evaluate=lambda _: {"overall": 10, "issues": []}, revise_item=repair, telemetry=telemetry)
    assert block("a1", "收入为 9000 万美元。") in result and block("a2") in result
    assert "原始来源快讯" not in result and telemetry["items"][0]["status"] == "kept_original"
    validate_digest_layout(result, ["a1", "a2"])

    thin_cards = [card("a1", fulltext=""), card("a2")]
    thin_telemetry = {}
    thin_result = critique.refine_digest(original, enabled=True,
        quality_report=validate_main_digest_evidence(original, thin_cards), evidence_cards=thin_cards,
        evaluate=lambda _: {"overall": 10, "issues": []}, revise_item=repair, telemetry=thin_telemetry)
    assert block("a2") in thin_result and "9000" not in thin_result
    assert "原始来源快讯" in thin_result and thin_telemetry["items"][0]["status"] == "source_fallback"
    validate_digest_layout(thin_result, ["a1", "a2"])


def test_judge_outage_does_not_skip_numeric_repairs_and_budget_keeps_fulltext(monkeypatch):
    monkeypatch.setattr(critique, "EVIDENCE_REWRITE_MAX_ITEMS", 1)
    cards = [card("a1"), card("a2")]
    original = scaffold(block("a1", "9000 万美元。"), block("a2", "8000 万美元。"))
    calls, telemetry = [], {}

    def fail(_):
        raise RuntimeError("judge unavailable")

    def repair(item, evidence, issues):
        calls.append(item)
        return block(evidence["article_id"])

    result = critique.refine_digest(original, enabled=True,
        quality_report=validate_main_digest_evidence(original, cards), evidence_cards=cards,
        evaluate=fail, revise_item=repair, telemetry=telemetry)
    assert len(calls) == 1
    assert telemetry["judge_score"] is None and telemetry["judge_status"] == "call_failed"
    assert [item["status"] for item in telemetry["items"]] == ["accepted", "budget_exhausted"]
    assert block("a2", "8000 万美元。") in result
    assert "原始来源快讯" not in result


def test_locatable_judge_issue_at_threshold_triggers_local_repair():
    original, value = scaffold(block()), card()
    telemetry, calls = {}, []
    result = critique.refine_digest(original, enabled=True, evidence_cards=[value],
        quality_report=validate_main_digest_evidence(original, [value]), telemetry=telemetry,
        evaluate=lambda _: {"overall": 6, "issues": ["a1 的影响段过于空泛"]},
        revise_item=lambda item, card, issues: calls.append(issues) or block())
    assert len(calls) == 1 and "空泛" in calls[0][0]
    assert telemetry["triggered"] and result


def test_quality_windows_cannot_silently_mix_old_and_new_definitions():
    from digest.quality import summarize_quality_window
    old = {"total_items": 13, "items_with_unsupported_numbers": 5}
    new = {"schema_version": 2, "total_items": 13, "items_with_unsupported_numbers": 1}
    mixed = summarize_quality_window([old, new])
    assert not mixed["comparable"] and mixed["overall_unsupported_ratio"] is None
    assert summarize_quality_window([new])["overall_unsupported_ratio"] == 1 / 13


@pytest.mark.parametrize("payload", [None, '{"overall": 99, "issues": []}',
                                     '{"issues": []}', '{"overall": "NaN", "issues": []}'])
def test_judge_bad_payload_is_not_a_passing_score(payload):
    report = critique.evaluate_digest(scaffold(block()), call=lambda *a, **k: {
        "choices": [{"message": {"content": payload}}]})
    assert report["overall"] is None and report["status"] == "parse_failed"
