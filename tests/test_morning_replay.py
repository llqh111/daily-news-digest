from pathlib import Path

import pytest

from digest.quality_replay import align, baseline


def test_fixed_window(tmp_path, monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *_: pytest.fail("network"))
    data = baseline(Path(__file__).parents[1], tmp_path)
    assert data["fixed"] == dict(
        items=88, fulltext=72, titles=35, lost=19, multi=46, lead_titles=8, inferred_over_budget=13
    )
    assert data["measurable"] == 29
    assert list(data["missing"]) == ["2026-11-22-AM"]
    for path in tmp_path.glob("*.md"):
        text = path.read_text(encoding="utf8")
        assert "6–12 个月" not in text and "计费从" not in text
        from digest.push import _split_for_telegram
        for chunk in _split_for_telegram(text):
            assert not chunk.startswith(">") and not chunk.rstrip().endswith("**")
        assert "📡" not in text.split("## 🌍")[0]
        assert len(data["days"][-1]["changes"]) == 13


def test_ambiguous_source_never_uses_position():
    rows = [{"article_id": aid, "sources": [{"url": "https://a.org"}]} for aid in "ab"]
    with pytest.raises(ValueError, match="ambiguous"):
        align("## 🌍 国际速览\n- 📡 test https://a.org", rows, {"items": rows})
