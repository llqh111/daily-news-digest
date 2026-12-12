import json
from pathlib import Path

import pytest

from digest.quality_replay import align, baseline


def test_fixed_window(tmp_path, monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *_: pytest.fail("network"))
    # Production prunes quality files at 90 days and evidence at 180 days.
    # Use the permanent digest Markdown with a frozen minimum set of metadata.
    here = Path(__file__).parent
    samples = json.loads((here / "fixtures/morning-window.json").read_text(encoding="utf8"))
    root = tmp_path / "snapshot"
    docs = root / "digests"
    (docs / "meta").mkdir(parents=True)
    (docs / "quality").mkdir()
    for key, sample in samples.items():
        filename = key + ".md"
        (docs / filename).write_bytes((here.parent / "digests" / filename).read_bytes())
        cards = [
            dict(article_id=aid, headline=aid, category=category,
                 coverage=dict(has_fulltext=body, has_multiple_sources=multi),
                 sources=[dict(url=url) for url in urls])
            for aid, (category, body, multi, urls) in sample["cards"].items()
        ]
        old = dict(items=[dict(article_id=k) for k in sample["items"]],
                   rewrite=dict(items=[dict(article_id=k) for k in sample["repair"]]))
        (docs / "quality" / (key + ".json")).write_text(json.dumps(old), encoding="utf8")
        (docs / "meta" / (key + "-evidence.json")).write_text(json.dumps(dict(items=cards)), encoding="utf8")
    data = baseline(root, tmp_path)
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
