from pathlib import Path

import pytest

from digest.quality_replay import compare_models, load_archive, replay


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("day", [20, 21, 23, 24, 25, 26, 27, 28, 29])
def test_replay_all_available_recent_archives(day):
    report = replay(ROOT, f"2026-11-{day}-AM")["replayed"]
    assert report["validation_complete"]
    assert report["total_items"] in (12, 13)


def test_november_29_replay_removes_known_false_positives_without_modifying_archives():
    paths = [ROOT / "digests" / "quality" / "2026-11-29-AM.json",
             ROOT / "digests" / "2026-11-29-AM.md"]
    before = [path.read_bytes() for path in paths]
    result = replay(ROOT, "2026-11-29-AM")
    _, cards, _ = load_archive(ROOT, "2026-11-29-AM")
    by_id = {item["article_id"]: item for item in result["replayed"]["items"]}
    for card in cards:
        if card["headline"].startswith(("Myanmar air strike", "Trump-backed World Liberty")):
            assert by_id[card["article_id"]]["has_unsupported_numbers"] is False
    assert result["replayed"]["total_items"] == 13
    assert [path.read_bytes() for path in paths] == before


def test_same_input_model_comparison_isolates_writer_and_judge():
    body, cards, _ = load_archive(ROOT, "2026-11-29-AM")
    inputs = []

    def call(system, prompt, **kwargs):
        inputs.append((system, prompt, kwargs["model"]))
        if "只输出纯 JSON" in system:
            return {"choices": [{"message": {"content": '{"overall": 6, "issues": []}'}}]}
        return {"choices": [{"message": {"content": body}}]}

    results = compare_models(body, cards, ["flash", "pro"], call=call)
    assert inputs[0][:2] == inputs[2][:2]  # identical writer material
    assert inputs[1][:2] == inputs[3][:2]  # identical judge draft
    assert [row["writer"]["status"] for row in results] == ["complete", "complete"]
    assert [row["judge_on_frozen_draft"]["overall"] for row in results] == [6, 6]


def test_model_comparison_does_not_report_outage_as_success():
    body, cards, _ = load_archive(ROOT, "2026-11-29-AM")

    def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    row = compare_models(body, cards, ["unavailable"], call=fail)[0]
    assert row["writer"]["status"] == "failed"
    assert row["judge_on_frozen_draft"]["overall"] is None


def test_replay_rejects_path_like_keys():
    with pytest.raises(ValueError):
        load_archive(ROOT, "../../sent_articles")
