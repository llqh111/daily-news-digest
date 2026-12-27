"""Conservative bilingual number matching; values are evidence, not fact verdicts."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import math
import re

_LEGACY_AM_GUARDRAILS: ContextVar[bool] = ContextVar("legacy_am_guardrails", default=False)


def legacy_am_guardrails_enabled(override: bool | None = None) -> bool:
    """Whether legacy AM smallfix guardrails are active for the current run."""
    return _LEGACY_AM_GUARDRAILS.get() if override is None else bool(override)


@contextmanager
def legacy_am_guardrails_scope(enabled: bool):
    """Lock legacy AM guardrails for the duration of a single entry run."""
    token = _LEGACY_AM_GUARDRAILS.set(bool(enabled))
    try:
        yield
    finally:
        _LEGACY_AM_GUARDRAILS.reset(token)


_SMALL = dict(zip(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(),
    range(20),
))
_SMALL.update(dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10))))
_WORDS = "|".join(_SMALL)
_NUMBER = rf"(?:\d+(?:,\d{{3}})*(?:\.\d+)?|(?:{_WORDS})\b(?:[- ](?:{_WORDS})\b)?)"
_SCALE = r"trillion\b|billion\b|million\b|thousand\b|hundred\b|万亿|亿|万|千|[bmk]\b"
_UNIT = (
    r"US dollars?\b|dollars?\b|USD\b|yuan\b|CNY\b|RMB\b|人民币|美元|元|"
    r"percentage points?\b|percent\b|百分点|%|people\b|persons?\b|civilians?\b|dead\b|killed\b|"
    r"injured\b|wounded\b|casualties\b|victims?\b|troops\b|soldiers\b|jobs\b|人|"
    r"passengers?\b|customers?\b|名?(?:乘客|客户|旅客)|"
    r"drones?\b|aircraft\b|架|barrels?\b|桶|tons?\b|tonnes?\b|吨|hectares?\b|公顷"
)
_UNIT_AM = rf"{_UNIT}|units?\b|copies\b|devices?\b|台|部"
_CLAIM = re.compile(
    rf"(?<![\w.])(?P<prefix>US\$|USD\s*|CNY\s*|RMB\s*|\$|¥|￥)?"
    rf"(?P<number>[+-]?{_NUMBER})\s*(?P<scale>{_SCALE})?\s*(?P<unit>{_UNIT})?",
    re.IGNORECASE,
)
_CLAIM_AM = re.compile(
    rf"(?<![\w.])(?P<prefix>US\$|USD\s*|CNY\s*|RMB\s*|\$|¥|￥)?"
    rf"(?P<number>[+-]?{_NUMBER})\s*(?P<scale>{_SCALE})?\s*(?P<unit>{_UNIT_AM})?",
    re.IGNORECASE,
)
_RANGE_LEFT = re.compile(
    r"(?<![\w.\-$¥￥])(?P<left>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<conn>-|–|—|~|至|到|\bto\b|\band\b)\s*$",
    re.IGNORECASE,
)
# Chinese text does not have word boundaries before Arabic numbers.
_CHINESE_BOUNDARY = re.compile(r"(?<=[\u4e00-\u9fff])(?=[+\-\d$¥￥])")
_MULTIPLIERS = {"hundred": 100, "thousand": 1e3, "k": 1e3, "千": 1e3,
                "million": 1e6, "m": 1e6, "billion": 1e9, "b": 1e9,
                "trillion": 1e12, "万亿": 1e12, "亿": 1e8, "万": 1e4}


def numerical_claims(
    text: str, *, include_spans: bool = False, am_guardrails: bool | None = None
) -> list[dict]:
    """Extract only quantities with a currency, magnitude or recognized unit.

    Bare years, model/version numbers and URL digits are deliberately ignored.
    Currency/count dimensions prevent a matching amount from validating casualties.
    """
    use_am = legacy_am_guardrails_enabled(am_guardrails)
    text = re.sub(r"https?://\S+", "", text or "")
    text = _CHINESE_BOUNDARY.sub(" ", text)
    claims = []
    covered_end = 0
    claim_re = _CLAIM_AM if use_am else _CLAIM
    for match in claim_re.finditer(text):
        prefix, raw, scale, unit = (match.group(k) or "" for k in ("prefix", "number", "scale", "unit"))
        if not (prefix or scale or unit):
            continue
        raw, scale, unit = raw.lower(), scale.lower(), unit.lower()
        if scale in ("b", "m", "k") and not (prefix or unit):
            continue  # '4K' display modes are not monetary/quantity claims.
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            value = sum(_SMALL[w] for w in re.split("[- ]", raw))
        value *= _MULTIPLIERS.get(scale, 1)
        if not math.isfinite(value):
            continue
        if prefix.upper().strip() in ("$", "US$", "USD") or unit in ("美元", "usd", "dollar", "dollars", "us dollar", "us dollars"):
            dimension = "USD"
        elif prefix or unit in ("人民币", "元", "yuan", "cny", "rmb"):
            dimension = "CNY"
        elif unit.startswith("percentage point") or unit == "百分点":
            dimension = "percentage_points"
        elif unit == "%" or unit == "percent":
            dimension = "percent"
        elif re.fullmatch(r"people|persons?|civilians?|dead|killed|injured|wounded|casualties|victims?|troops|soldiers|jobs|人|passengers?|customers?|名?(?:乘客|客户|旅客)", unit):
            dimension = "people"
        elif re.fullmatch(r"drones?|aircraft|架", unit):
            dimension = "aircraft"
        elif use_am and re.fullmatch(r"units?|copies|devices?|台|部", unit):
            dimension = "units"
        elif unit:
            dimension = {"桶": "barrels", "barrel": "barrels", "吨": "tons", "ton": "tons",
                         "tonne": "tons", "tonnes": "tons", "公顷": "hectares", "hectare": "hectares"}.get(unit, unit)
        else:
            dimension = "number"  # Legacy cards may retain only '3 million'.
        if use_am:
            left_match = _RANGE_LEFT.search(text[:match.start()])
            if left_match and left_match.start("left") >= covered_end:
                left_raw = left_match.group("left")
                conn = left_match.group("conn").lower()
                is_bare_year = "," not in left_raw and "." not in left_raw and 1900 <= int(left_raw) <= 2099
                and_ok = conn != "and" or bool(re.search(r"\bbetween\s+$", text[:left_match.start("left")], re.IGNORECASE))
                if not is_bare_year and and_ok:
                    left_val = float(left_raw.replace(",", ""))
                    if "," not in left_raw and scale and left_val < 1000:
                        left_val *= _MULTIPLIERS.get(scale, 1)
                    order_ok = (conn != "to") or ("," in left_raw) or bool(scale) or (value <= left_val * 100)
                    if order_ok and math.isfinite(left_val) and 0 < left_val <= value:
                        left_claim = {"text": left_raw, "value": left_val, "unit": dimension}
                        if include_spans:
                            left_claim["span"] = left_match.span("left")
                        claims.append(left_claim)
        claim = {"text": match.group().strip(), "value": value, "unit": dimension}
        if include_spans:
            claim["span"] = match.span()
        claims.append(claim)
        covered_end = match.end()
    # A quoted exchange rate has an implicit denominator of one dollar.
    if re.search(r"\bper (?:US )?dollar\b", text, re.IGNORECASE):
        claims.append({"text": "per dollar", "value": 1.0, "unit": "USD"})
    return claims


def same_number(claim: dict, evidence: dict) -> bool:
    units = {claim["unit"], evidence["unit"]}
    if len(units) > 1 and ("number" not in units or "percent" in units):
        return False
    # Tiny nonzero token prices must not match zero via an absolute tolerance.
    return math.isclose(claim["value"], evidence["value"], rel_tol=0.01, abs_tol=0.0)


def card_number_evidence(card: dict, *, am_guardrails: bool | None = None) -> list[dict]:
    """Read new cards and replay old cards without treating cluster titles as facts."""
    if "number_evidence" in card:
        return card["number_evidence"]
    level = "fulltext" if card.get("coverage", {}).get("has_fulltext") else (
        "summary" if card.get("summary") or any(s.get("content_level") == "summary" for s in card.get("sources", [])) else "headline"
    )
    number_source = "source:backfill" if any(source.get("id") == "source:backfill" for source in card.get("sources", [])) else "source:primary"
    evidence = []
    texts = [(text, "numbers", level, number_source) for text in card.get("numbers", [])]
    texts += [(fact.get("text", ""), "text", level, fact.get("source_id", number_source))
              for fact in card.get("confirmed_facts", [])]
    texts += [(card.get("summary", ""), "text", "summary", "source:primary"),
              (card.get("headline", ""), "text", "headline", "source:primary")]
    for text, origin, content_level, source_id in texts:
        evidence.extend({**claim, "origin": origin, "content_level": content_level,
                         "source_id": source_id} for claim in numerical_claims(text, am_guardrails=am_guardrails))
    return evidence
