"""Blinded writing comparison. Only invoked by the explicitly budgeted shadow run."""

import json
import math
import secrets
from pathlib import Path

from .ai import _build_system_prompt, _call_deepseek_once
from .morning_budget import save
from .morning_events import token
from .morning_facts import material
from .quality import (
    parse_main_items,
    strip_internal_article_ids,
    validate_digest_layout,
)


def pair(day, rows, new_text, output):
    # Freeze primary and supplementary material in memory, archive only fingerprints.
    frozen = {
        r["article_id"]: dict(
            title=r["article"]["title"],
            category=r["category"],
            publisher=r["sources"]["s0"]["publisher"],
            url=r["sources"]["s0"]["url"],
            tier="headline" if r["section"] == "🔥 今日头牌" else "brief",
            sources=material(r),
        )
        for r in rows
    }
    payload = json.dumps(frozen, ensure_ascii=False)
    response = _call_deepseek_once(
        _build_system_prompt(is_batch=True),
        day
        + " 上海晨报，只使用以下冻结素材。每条标题前输出 <!-- article_id:完整键 -->，保留原始来源行。\n"
        + payload,
        thinking_enabled=False,
    )
    old = response["choices"][0]["message"]["content"]
    validate_digest_layout(old, list(frozen))
    for item in parse_main_items(old):
        if frozen[item["article_id"]]["url"] not in item["content"]:
            raise ValueError("control source mismatch")
    return blind(day, strip_internal_article_ids(old), new_text, token(payload), output)


def blind(day, old, new, fingerprint, output):
    folder = output / "blind" / day
    folder.mkdir(parents=True, exist_ok=False)
    version = secrets.choice(["A", "B"])
    for name in ("A", "B"):
        (folder / (name + ".md")).write_text(new if name == version else old, encoding="utf8")
    save(output / "keys" / (day + ".json"), dict(new=version, input_hash=fingerprint))
    save(
        folder / "review.json",
        dict(
            winner="",
            reason="",
            errors=[],
            major_misses=[],
            criteria=["准确性", "信息增量", "个人用途", "分析依据", "阅读负担"],
        ),
    )


def summarize(folder=Path("reports/shadow")):
    wins = ties = valid = errors = misses = 0
    for path in folder.glob("blind/*/review.json"):
        row = json.loads(path.read_text(encoding="utf8"))
        if row["winner"] not in ("A", "B", "tie") or not row["reason"].strip():
            continue
        version = json.loads((folder / "keys" / (path.parent.name + ".json")).read_text(encoding="utf8"))[
            "new"
        ]
        valid += 1
        wins += row["winner"] == version
        ties += row["winner"] == "tie"
        errors += len(row["errors"])
        misses += len(row.get("major_misses", []))
    runs = [json.loads(path.read_text(encoding="utf8")) for path in folder.glob("????-??-??-AM.json")]
    elapsed = sorted(r["run"]["timings"]["ready"] for r in runs)
    failed = len(list(folder.glob("????-??-??-AM-failure.json")))
    return dict(
        observed=len(runs),
        failures=failed,
        ready_p95=elapsed[math.ceil(len(elapsed) * 0.95) - 1] if elapsed else None,
        valid=valid,
        wins=wins,
        ties=ties,
        errors=errors,
        win_rate=wins / valid if valid else None,
        major_misses=misses,
        preference_passed=valid >= 14 and wins / valid >= 0.6 and not errors and not misses,
    )


if __name__ == "__main__":
    print(json.dumps(summarize(), ensure_ascii=False))
