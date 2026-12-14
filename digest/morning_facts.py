"""Source-bound AM claims. Model text never supplies links."""

import hashlib
import re
from collections import Counter
from datetime import datetime
from urllib.parse import urlsplit

from .backfill import _body_matches
from .config import TZ
from .numeric_evidence import _CHINESE_BOUNDARY, numerical_claims
from .quality import is_http_url


def clean(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def safe(value):
    return bool(
        value
        and not re.search(r"(?i)https?:|<!--|article_id|a1_[a-f0-9]{8}|[\r\n]|!\[|\]\(|来源[：:]|\x60", value)
    )


def source(article, index):
    url, title = article.get("link", ""), clean(article.get("title"))
    if not is_http_url(url) or not safe(title) or urlsplit(url).username or "）" in url:
        return None
    text = re.split(
        r"(?i)related articles|you may also like|推荐阅读|相关阅读", clean(article.get("fulltext"))
    )[0]
    if (
        len(text) < 100
        or re.search(
            r"(?i)sign in to (read|continue)|subscribe to (read|continue)|登录后|enable javascript", text
        )
        or not _body_matches(title, text)
    ):
        text = ""
    summary = clean(article.get("summary"))
    if summary == title or re.search(r"(?i)sign in|subscribe to read|登录后", summary):
        summary = ""
    level = "fulltext" if text else "summary" if summary else "headline"
    material = text or summary or title
    publisher = clean(article.get("source"))
    group = clean(article.get("origin_group")) or "unknown"
    wire = re.search(r"(?i)\b(Reuters|Associated Press|AFP|新华社)\b", material[:160])
    if wire:
        group = wire[1].lower()
    return dict(
        source_id=f"s{index}",
        url=url,
        publisher=publisher if safe(publisher) else urlsplit(url).hostname,
        origin_group=group,
        content_level=level,
        captured_at=datetime.now(TZ).isoformat(),
        content_hash=hashlib.sha256(material.encode()).hexdigest(),
        text=material[:4500],
        title=title,
    )


_CLAUSE = re.compile(
    r"[。！？；;，]|\.(?=\s|$)|,(?!\d{3}\b)|\s+(?:while|whereas|but|and)\s+|而(?=[A-Z一-鿿])",
    re.I,
)
_NAME = re.compile(
    r"(?<![a-zA-Z0-9])(?:[A-Z][A-Za-z0-9-]+|[a-z]+[A-Z][A-Za-z0-9]*)(?![a-zA-Z0-9])"
    r"|[一-鿿]{1,12}?(?:公司|集团|银行|股份)"
)
_GENERIC = set(("the a an at as of for by after with according in on from while whereas "
                "its it they this that we he she there their his her new total price pricing "
                "sales revenue earnings profit profits operating net shares users growth "
                "usd cny rmb percent million billion trillion q1 q2 q3 q4 january february "
                "march april may june july august september october november december").split())
_UP = re.compile(r"增长|上涨|上升|攀升|\b(?:rose|grew|gained|increased|climbed|up|rising)\b", re.I)
_DOWN = re.compile(r"下降|下跌|减少|下滑|\b(?:fell|declined|decreased|dropped|lost|down|falling)\b", re.I)
_COUNT = re.compile(r"(?<![A-Za-z0-9.])\d+(?:,\d{3})*(?:\.\d+)?(?=\s*(?:台|辆|家|个|名|件|份|股|套|户|次|units?\b|users?\b|vehicles?\b|shares?\b|copies\b|subscribers?\b|(?:different\s+)?(?:3D\s+)?models?\b))", re.I)


def _measurements(clause):
    items = [x for x in numerical_claims(clause, include_spans=True) if "span" in x]
    # Include plain counts without interpreting dates or embedded model IDs as amounts.
    for match in _COUNT.finditer(clause):
        if any(a <= match.start() < b for a, b in (x["span"] for x in items)):
            continue
        items.append(dict(unit="bare", value=match.group().replace(",", ""), span=match.span()))
    return sorted(items, key=lambda item: item["span"])


def _local_quantities(text, default_subject=""):
    """Associate each amount with the nearest explicit names and local direction."""
    owner = {default_subject.casefold()} if default_subject else set()
    for clause in _CLAUSE.split(text):
        clause = _CHINESE_BOUNDARY.sub(" ", clause)
        start = 0
        for item in _measurements(clause):
            left, end = item["span"]
            prefix = clause[start:left]
            names = {m.group().casefold() for m in _NAME.finditer(prefix)} - _GENERIC
            if names:
                owner = names
            upward, downward = bool(_UP.search(prefix)), bool(_DOWN.search(prefix))
            yield (item["unit"], item["value"]), owner, int(upward) - int(downward)
            start = end
        if not start:
            # Chinese clauses frequently name the company once, then list results.
            names = {m.group().casefold() for m in _NAME.finditer(clause)} - _GENERIC
            direction = int(bool(_UP.search(clause))) - int(bool(_DOWN.search(clause)))
            if names and (direction or re.search("[一-鿿]", clause)):
                owner = names
            if direction:
                yield None, owner, direction


def _quantity_error(c, quote):
    amounts = list(_local_quantities(c["text"], c.get("subject", "")))
    if not amounts:
        return None
    evidence = list(_local_quantities(quote))
    named = set().union(*(names for _, names, _ in evidence))
    for quantity, owners, direction in amounts:
        # A translated name may have no literal match. Never reassign a known
        # name's amount to a different named entity elsewhere in the passage.
        known = owners & named
        if quantity is None:
            moves = {move for _, names, move in evidence if move and (not known or names & known)}
            if moves and direction not in moves:
                return "direction_mismatch"
            continue
        if not known and owners and named and all(x.isascii() for x in owners | named):
            return "subject_mismatch"
        moves = [move for value, names, move in evidence
                 if value == quantity and (not known or known & names)]
        if not moves:
            return "subject_mismatch" if any(v == quantity for v, _, _ in evidence) else "number_mismatch"
        if direction and 0 not in moves and direction not in moves:
            return "direction_mismatch"
    return None


def consistent(c, quote):
    return mismatch(c, quote) is None


def vote_counts(text):
    return [{"value": int(value), "unit": "vote", "side": "for" if side == "赞成" else "against"}
            for value, side in re.findall(r"(\d+)\s*票\s*(赞成|反对)", text)]


def mismatch(c, quote):
    text = c["text"]
    if not safe(text) or not re.search("[一-鿿]", text):
        return "invalid_text"
    for k in ("subject", "action", "time_scope", "baseline", "conditions"):
        if c.get(k, "").casefold() not in quote.casefold():
            return k + "_mismatch"
    # Compare monetary amounts and percentages after unit conversion, then
    # check uncovered numbers (years, durations and model identifiers) separately.
    evidence = {(n["unit"], n["value"]) for n in numerical_claims(quote)}
    residual = _CHINESE_BOUNDARY.sub(" ", text)
    for n in reversed(numerical_claims(text, include_spans=True)):
        if (n["unit"], n["value"]) not in evidence:
            return "unit_or_value_mismatch"
        if "span" in n:
            start, end = n["span"]
            residual = residual[:start] + " " + residual[end:]
    for n in re.findall(r"\d+(?:\.\d+)?", residual):
        if not re.search(r"(?<![\d.])" + re.escape(n) + r"(?!\d|\.\d)", quote):
            return "number_mismatch"
    for label, pattern in [
        ("小时", r"hours?|小时"),
        ("个月", r"months?|个月"),
        ("倍", r"times|[×x]|倍"),
        ("同比", r"同比|year.over.year"),
        ("环比", r"环比|month.over.month|quarter.over.quarter"),
    ]:
        if label in text and not re.search(pattern, quote, re.I):
            return "basis_mismatch"
    if reason := _quantity_error(c, quote):
        return reason
    votes = vote_counts(text)
    if votes:
        pairs = re.findall(r"\b(\d+)\s*[-–]\s*(\d+)\s+vote\b", quote, re.I)
        if pairs and not any(all(int(pair[0 if v["side"] == "for" else 1]) == v["value"] for v in votes)
                             for pair in pairs):
            return "vote_mismatch"
        explicit = vote_counts(quote)
        if explicit and any(v not in explicit for v in votes):
            return "vote_mismatch"
    if c["kind"] == "inference" and not re.search(r"如果|若|可能|前提|取决于|尚需|有望|或将", text):
        return "unqualified_inference"
    # A backdrop, chronological sequence or association cannot establish causation.
    if re.search(r"导致|致使|造成|由于|因为|(?<![原基动诱成归])因(?!素|此|应|子|而|果)", text) and not re.search(
        r"导致|致使|造成|因为|由于|因[^。，；]{1,40}而|\b(?:causes?|caused|because|due to|"
        r"led to|resulted (?:in|from)|triggered|prompted|driven by|owing to)\b", quote, re.I
    ):
        return "causation_mismatch"
    if c["kind"] == "statement" and not re.search("称|表示|据|报告|宣布|披露|指出|介绍|发布|报道|显示|说|预计|通报", text):
        return "missing_attribution"
    return None


def passages(text):
    """Number contiguous passages. IDs are local to one source in one story."""
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + 650, len(text))
        if end < len(text):
            breaks = list(re.finditer(r"[。！？]|[.!?](?=\s)", text[start:end]))
            if breaks and breaks[-1].end() > 200:
                end = start + breaks[-1].end()
            else:
                space = text.rfind(" ", start + 400, end)
                if space > start:
                    end = space
        chunks.append(text[start:end].strip())
        start = end
    return {str(i): value for i, value in enumerate(chunks, 1) if len(value) >= 8}


def writing_input(row):
    return {sid: passages(text) for sid, text in material(row).items()}


WRITE = """每个编号是一条独立新闻。用中文写给关注国际、投资、PC游戏和AI编程的读者。只用该编号的材料。
返回 {"1":{"title":"简洁事实标题","fact":"核心事实","detail":"具体补充","analysis":"条件性判断"}}，所有值为纯文本，不返回编号引文。
每段必须可由一处连续原文支持。先给主语和新变化。fact 独立可读，写一项最重要的事实及其归因，约40至75字。
不要把原文各处的数字拼在一起。优先让每个事实来自一两句相邻原文。把测试条件、样本或对照放进 detail。
title 15至30字。detail 从另一处正文补充机制、实测、前因或对照，约60至100字，不能重复核心事实。
analysis 约40至80字，解释原文中一个会改变读者理解的条件或限制，必须包含“如果、若、可能、取决于”之一。
只解释原文明示的对照和适用范围。比如合计吞吐与单次性能的区别、提案生效前还缺的步骤。不可推演外部后果。证据不够就省略。
厂商自测、企业声明和匿名消息必须注明是谁声称什么。仅摘要只写一句事实。禁止虚构时间、价格、因果、效果、市场预测。
国际区分意向和正式行动。技术写新能力与使用限制，开源写实际用途，硬件区分平均值和瞬时值及测试配置。
金融保留统计口径，不从涨跌推导操作建议。科研区分相关性和因果。禁止链接、Markdown和内部编号。
仅有摘要时，直接写已知事件和归因，不写“该摘要仅给出”等材料说明。detail 必须点明事件，单独阅读也能理解。
若有原文明示的未来复核条件，可额外写 condition（分析句中的条件）及 review_date（YYYY-MM-DD）。"""
VERIFY = """独立逐句核对每个编号中的中文稿与该编号的 sources。不要相信草稿，不能引用其他编号。
返回示例 {"1":{"fact":{"status":"supported","refs":["s0.1"],"kind":"fact"},"title":{"status":"partial","refs":[]}}}。
逐一给出 fact、title、detail、analysis 中存在的字段。status 只允许 supported、partial、conflict、missing。
refs 是能支持该段全部内容的原文段落键列表，逐字复制键，例如 ["s0.1"]；跨相邻两段时可列相邻键如 ["s0.1","s0.2"]。多个来源各自支持时可列多个键。
检查主体、动作、数字单位、时间、基准、适用条件、归因。数字口径一致允许中英单位换算。标题可省略次要细节。
有数字且只有一个主体时，额外返回 subject 字段，填原文中该主体的原名。逐个数字核实所属主体和涨跌方向。
相邻两段谈论不同主体时，不能把甲的用户量和乙的价格拼成甲的事实。若不能确认归属请返回 partial。
声明只证明某方说过，写成事实不通过；须归因的陈述标 kind 为 statement。推断须注明条件且确有依据，预测缺证不得通过。
事实被不同报道明确否认时标 disputed 为 true。仅限确认来源为独立采访或独立实测时，在该段增加
independent 字典，键为段落号、值为具体原始机构名；转载、共同引用、来源不明不填。"""
CHALLENGE = """独立反方审稿，每个编号是一条独立新闻，找最强反例、替代解释、缺失比较条件，指出应删改内容。
返回示例 {"1":{"remove":["analysis"],"reason":"缺少对照条件","type":"inference","disputed":false}}。
四个字段都必填。remove 只能列出 sentences 中存在的键名，不得重复。type 限 fact、conflict、inference、style。
reason 必须是非空理由，disputed 必须是 JSON 布尔值。文风问题不删事实，不得补写事实。
无问题时返回 {"1":{"remove":[],"reason":"原文支持","type":"style","disputed":false}}。"""


def valid_review(result, kept):
    if not isinstance(result, dict):
        return False
    remove = result.get("remove")
    return (
        result.get("type") in ("fact", "conflict", "inference", "style")
        and isinstance(result.get("disputed"), bool)
        and bool(clean(result.get("reason")))
        and isinstance(remove, list)
        and all(isinstance(slot, str) and slot in kept for slot in remove)
        and len(remove) == len(set(remove))
        and (result["type"] != "conflict" or result["disputed"])
    )


def independent_count(refs, sources, kind):
    groups, hashes, hosts, quotes = set(), set(), set(), set()
    bodies = 0
    for ref in refs:
        src = sources[ref["source_id"]]
        if src["content_level"] != "fulltext":
            continue
        bodies += 1
        host = urlsplit(src["url"]).hostname.removeprefix("www.")
        group = src["origin_group"] if src["origin_group"] != "unknown" else ref.get("origin")
        quote = clean(ref.get("quote")).casefold()
        if (
            not group
            or group.casefold() in ("unknown", "未知")
            or not ref.get("independent")
            or (quote and quote in quotes)
            or src["content_hash"] in hashes
            or host in hosts
        ):
            continue
        quotes.add(quote)
        groups.add(group.casefold())
        hashes.add(src["content_hash"])
        hosts.add(host)
    return min(1, bodies) if kind == "statement" else max(int(bool(bodies)), len(groups))


SLOTS = ("fact", "title", "detail", "analysis")
ROLES = {"fact": "core", "backup": "core", "title": "title", "detail": "context",
         "limit": "limit", "next": "next", "analysis": "inference"}
ANALYSIS_DOMAINS = {
    "AI、编程、开源": dict(
        focus="能完成什么工作，迁移需要什么，在哪些条件下有收益",
        avoid="厂商自测当成独立实测、总吞吐当成单次性能",
    ),
    "游戏和硬件": dict(
        focus="测试配置、分辨率、帧率口径、真实使用限制",
        avoid="用理论峰值代表普通玩家体验",
    ),
    "国际": dict(
        focus="当前处于哪个程序阶段，下一个已知节点是什么",
        avoid="提案写成生效、临时措施写成长期安排",
    ),
    "财经": dict(
        focus="数据与哪一时期或预期相比，有哪些可验证的条件",
        avoid="无来源的预测、将相关性当因果",
    ),
    "科研": dict(
        focus="样本、方法、结论和适用范围",
        avoid="动物实验推及人群、观察研究写成因果",
    ),
}
_GAME_HW_RE = re.compile(
    r"game|gaming|mod\b|steam|gpu|geforce|radeon|xbox|fps|rtx|playstation|nintendo|switch|游戏|显卡|主机|帧率|分辨率",
    re.I,
)
_SCIENCE_RE = re.compile(
    r"\b(?:study|research|clinical|trial|paper|journal|nature|science|arxiv|patients|mice|cell)\b|研究|论文|临床|样本|实验",
    re.I,
)
ANALYZE = """每项是一条已核实核心事实的新闻，只使用给定 verified_facts 和 sources，不得引入未经核实的新事实。
返回按编号索引的 JSON 对象：
{"1":{"analysis":"有条件的解释。","fact_ids":["id1"],"falsify":"可能推翻该解释的条件。"}}
analysis 约40至80字，围绕 domain 和 focus 解释原文中具体变化、对照、限制或后续节点，必须含“如果、若、可能、取决于、前提、尚需、有望、或将”之一。
严格避开 avoid 中的误区。fact_ids 必须是给定 verified_facts 中存在的 fact_id 非空列表。
falsify 必填，说明什么新证据或条件变化会推翻该解释。
若原文明示未来核对条件和日期，可另给 condition（analysis 中的原样短语）及 review_date（YYYY-MM-DD）。
若材料不足以支撑有意义解释，返回空对象 {}。禁止链接、Markdown 和外部推测。"""


def analysis_domain(row):
    cat = row.get("category", "")
    if cat == "国际":
        return "国际"
    if cat == "财经":
        return "财经"
    text = row["article"]["title"] + " " + row["kept"].get("fact", {}).get("text", "")
    if _GAME_HW_RE.search(text):
        return "游戏和硬件"
    if _SCIENCE_RE.search(text):
        return "科研"
    return "AI、编程、开源"


def select_analysis_candidates(rows, limit=4):
    eligible = []
    for r in rows:
        if r.get("extra") or r.get("decision") == "reserve" or r.get("delta") in ("仅重复", "待核实"):
            continue
        fact, title = r["kept"].get("fact"), r["kept"].get("title")
        if not (fact and fact["independent_bodies"] and title and title["independent_bodies"]
                and title["text"] != fact["text"]):
            continue
        if r["disputed"] and min(fact["independent_bodies"], title["independent_bodies"]) < 2:
            continue
        extras = [s for s in ("detail", "limit", "next")
                  if (c := r["kept"].get(s)) and c["independent_bodies"]]
        key = (
            -len(extras),
            -int(bool({"limit", "next"} & set(extras))),
            -int(fact["independent_bodies"] >= 2),
            -r.get("score", 0),
            r["event_id"],
        )
        eligible.append((key, r))
    eligible.sort(key=lambda item: item[0])
    chosen, counts = [], Counter()
    for _, r in eligible:
        cat = r.get("category", "")
        if counts[cat] >= 2:
            continue
        chosen.append(r)
        counts[cat] += 1
        if len(chosen) >= limit:
            break
    return chosen


def analyze_candidates(rows, budget, limit=4):
    candidates = select_analysis_candidates(rows, limit=limit)
    if not candidates:
        return []
    for r in candidates:
        r["analysis_candidate"] = True
        r["analysis_domain"] = analysis_domain(r)
    if budget.rejected or budget.left() < 10 or budget.counts["calls"] + 3 > budget.limit:
        for r in candidates:
            r["analysis_status"] = "rejected" if budget.rejected else "budget_exhausted"
        return candidates
    payload, valid_ids = {}, {}
    for i, r in enumerate(candidates, 1):
        key = str(i)
        domain = r["analysis_domain"]
        verified_facts = [
            dict(fact_id=c["fact_id"], role=c["role"], text=c["text"],
                 refs=[ref["passage"] for ref in c["evidence_refs"]])
            for slot in ("fact", "detail", "limit", "next")
            if (c := r["kept"].get(slot)) and c["independent_bodies"]
        ]
        valid_ids[key] = {f["fact_id"] for f in verified_facts}
        payload[key] = dict(
            domain=domain,
            focus=ANALYSIS_DOMAINS[domain]["focus"],
            avoid=ANALYSIS_DOMAINS[domain]["avoid"],
            verified_facts=verified_facts,
            sources={f"{sid}.{pid}": text for sid, parts in writing_input(r).items()
                     for pid, text in parts.items()},
        )
    drafts = budget.ask("analysis", ANALYZE, payload)
    to_verify, meta = [], {}
    for i, r in enumerate(candidates, 1):
        key = str(i)
        item = drafts.get(key)
        if not isinstance(item, dict) or not clean(item.get("analysis")):
            r["analysis_status"] = "skipped_no_material"
            continue
        text = clean(item.get("analysis"))
        falsify = clean(item.get("falsify"))[:140]
        raw_ids = item.get("fact_ids")
        valid_list = isinstance(raw_ids, list) and all(isinstance(fid, str) for fid in raw_ids)
        fact_ids = list(dict.fromkeys(fid for fid in raw_ids if fid in valid_ids[key])) if valid_list else []
        if not valid_list or not fact_ids or len(fact_ids) != len(list(dict.fromkeys(raw_ids))):
            bad = dict(text=text[:241], kind="inference", slot="analysis",
                       claim_id=r["article_id"] + ":analysis.a1", status="missing",
                       role="inference", fact_id=r["article_id"] + ":analysis.a1",
                       fact_ids=[], event_id=r["event_id"], quantities=[],
                       evidence_refs=[], reason="invalid_fact_ids", reason_code="invalid_fact_ids")
            r["claims"].append(bad)
            r["issues"].append(issue(r, bad))
            r["analysis_status"] = "invalid_fact_ids"
            continue
        if not falsify:
            bad = dict(text=text[:241], kind="inference", slot="analysis",
                       claim_id=r["article_id"] + ":analysis.a1", status="missing",
                       role="inference", fact_id=r["article_id"] + ":analysis.a1",
                       fact_ids=fact_ids, event_id=r["event_id"], quantities=[],
                       evidence_refs=[], reason="missing_falsify", reason_code="missing_falsify")
            r["claims"].append(bad)
            r["issues"].append(issue(r, bad))
            r["analysis_status"] = "missing_falsify"
            continue
        to_verify.append((r, dict(analysis=text, condition=clean(item.get("condition")),
                                  review_date=clean(item.get("review_date")),
                                  _fact_ids=fact_ids)))
        meta[r["event_id"]] = (fact_ids, falsify)
    if to_verify:
        check_batch(to_verify, budget, ".a1")
        for r, _ in to_verify:
            claim = r["kept"].get("analysis")
            if claim:
                fact_ids, falsify = meta[r["event_id"]]
                claim.update(fact_ids=fact_ids, falsify=falsify, domain=r["analysis_domain"])
                r["analysis_status"] = "verified"
            else:
                r["analysis_status"] = "verify_rejected"
    return candidates

EXTRACT = """每项是一条独立新闻，仅使用该项原文，返回按编号索引的 JSON 对象。值为短中文句，不含链接或标记。
{"1":{"title":"事实标题","fact":"主体＋发生的新动作和对象。","backup":"更短的独立核心句。","detail":"背景或对照。",
"limit":"适用限制。","next":"已明确的下一步。","analysis":"有条件的解释。"}}
先提取 fact，用25至60字独立说清谁做了什么，注明必要归因、阶段和条件。优先第一段，不能用背景、评论或材料说明代替。
backup 是可单独刊用的最简核心事实，保留主语、动作、必要限定和归因，去掉非必要数字。title 只概括核心事件。
每项补充最多三句，detail、limit、next 各一句，只写核心句以外的已知增量。每句仅含一个事实，必须可由同一来源的一处原文完整证明。
票数、截止日期、对照数据应分句。保留统计口径，区分企业自述和独立实测，区分相关与因果、提案与生效。
背景或先后关系不能写成因果，标题同样适用。不要用不同措辞重复核心句。
仅当原文有明确对照或限制时，可写一句以若、如果、取决于、可能等限定的 analysis，不作外部预测。
原文明示未来核对条件和日期时，可另给 condition（分析句中的原样短语）及 review_date（YYYY-MM-DD）。
摘要只写有明确归因的 fact 和 backup。证据不足的字段省略。不得将其它编号的信息移入本条。"""

CHECK_FACTS = """逐项独立核验 draft 每一个键，不能引用其他编号。返回按编号和原键名索引的 JSON 对象。
{"1":{"fact":{"status":"supported","core":true,"refs":["s0.1"],"kind":"fact"},
"backup":{"status":"supported","core":true,"refs":["s0.1"]},
"title":{"status":"supported","refs":["s0.1"]},
"detail":{"status":"partial","refs":[]},
"analysis":{"status":"supported","refs":["s0.1"]}}}
即使 draft 只有一个键（如仅含 analysis 或 title），外层编号下也必须保留原键名嵌套，不得扁平返回。
fact、backup 必须分别给布尔值 core，只有脱离标题能明确说明本事件主体、新动作、对象和必要归因时才为 true。
背景、他人评论、材料说明、只有后续影响都不是核心。title 必须准确概括同一事件，不能夸大。
status 只能是 supported、partial、conflict、missing。refs 逐字复制 sources 的段落键。
事实句只引用能独立支持全句的段落，必要时可用同源两个相邻段共同证明。不同来源均独立支持才列多个来源。
analysis 为带条件词的限定解读，只要其引用的事实、数字、对照和限制均来自 sources 对应段落（可引用同源多个支撑段）且无外部编造，即判 supported；无依据的外部预测才判 partial 或 missing。
逐句核对主体、动作、时点、数字归属、涨跌、单位、基准及限定。数字只有一个主体时加 subject 填英文或原文主体。
核心句可加 action 填原文动作，时间、基准、条件分别用 time_scope、baseline、conditions，均只填原文连续片段，缺省时省略。
宣称和预测必须保留归因并标 kind 为 statement；无明确依据的推断不通过。事实矛盾时加 disputed 为 true。
仅独立采访或独立实测时增加 independent 字典，键为段落号、值为原始机构名。转载、共同引用和不确定不填。
不通过时用 reason 简述原因。"""


def review_input(row, draft):
    sources = {f"{sid}.{pid}": text for sid, parts in writing_input(row).items()
               for pid, text in parts.items()}
    slots = ROLES if row.get("facts_v2") else SLOTS
    return dict(sources=sources, draft={k: clean(draft.get(k)) for k in slots if clean(draft.get(k))},
                publishers={k: s["publisher"] for k, s in row["sources"].items()})


def check_batch(entries, budget, revision=""):
    # Each review only has access to its own row's captured passages.
    payload = {str(i): review_input(row, draft) for i, (row, draft) in enumerate(entries, 1)}
    v2 = any(row.get("facts_v2") for row, _ in entries)
    results = budget.ask("verify", CHECK_FACTS if v2 else VERIFY, {k: v for k, v in payload.items() if v["draft"]})
    for i, (row, draft) in enumerate(entries, 1):
        key = str(i)
        for slot, text in payload[key]["draft"].items():
            row_res = results.get(key)
            review = row_res.get(slot) if isinstance(row_res, dict) else None
            if not isinstance(review, dict) and isinstance(row_res, dict):
                if slot == "analysis" and isinstance(row_res.get("inference"), dict):
                    review = row_res["inference"]
                elif len(payload[key]["draft"]) == 1 and "status" in row_res:
                    review = row_res
            if not isinstance(review, dict):
                review = {}
            kind = "inference" if slot == "analysis" else (
                "statement" if review.get("kind") == "statement" else "fact")
            status = review.get("status")
            row["disputed"] |= review.get("disputed") is True or status == "conflict"
            c = dict(text=text[:241], kind=kind, slot=slot, claim_id=row["article_id"] + ":" + slot + revision,
                     status=status if status in ("partial", "conflict") else "missing",
                     condition=clean(draft.get("condition"))[:120], review_date=clean(draft.get("review_date"))[:10],
                     numbers=numerical_claims(text), evidence_refs=[], reason=clean(review.get("reason"))[:140])
            row["claims"].append(c)
            if v2:
                c.update(role=ROLES[slot], fact_id=c["claim_id"], fact_ids=[c["claim_id"]],
                         event_id=row["event_id"], quantities=c["numbers"] + vote_counts(text))
                for field in ("action", "time_scope", "baseline", "conditions"):
                    if value := clean(review.get(field)):
                        c[field] = value
                if status != "supported":
                    c["reason_code"] = status if status in ("partial", "missing", "conflict") else "invalid_review"
                elif c["role"] == "core" and review.get("core") is not True:
                    c.update(reason="incomplete_core", reason_code="incomplete_core")
                    budget.counts["not_supported"] += 1
                    continue
            anchor = clean(review.get("subject"))
            if (v2 or c["numbers"]) and anchor and anchor.lower() not in ("unknown", "none", "null", "未知"):
                c["subject"] = anchor
            refs = review.get("refs")
            if v2 and status == "supported":
                c["requested_refs"] = [ref for ref in refs if isinstance(ref, str)
                                       and ref in payload[key]["sources"]] if isinstance(refs, list) else []
                if len(text) > 240:
                    c["reason_code"] = "too_long"
                elif not isinstance(refs, list) or not refs or any(
                    not isinstance(ref, str) or ref not in payload[key]["sources"] for ref in refs
                ):
                    c["reason_code"] = "bad_reference"
                if "reason_code" in c:
                    budget.counts["not_supported"] += 1
                    continue
            if status != "supported" or not isinstance(refs, list) or len(text) > 240:
                budget.counts["not_supported"] += 1
                continue
            origins = review.get("independent")
            matched_sids, unmatched = set(), {}
            failure = "evidence_mismatch"
            if v2:
                refs = list(dict.fromkeys(refs))
                counts = Counter(ref.split(".")[0] for ref in refs)
            if v2 and slot == "analysis" and row.get("analysis_v2"):
                cited = []
                for ref in refs:
                    quote = payload[key]["sources"][ref]
                    sid = ref.split(".", 1)[0]
                    origin = clean(origins.get(ref))[:120] if isinstance(origins, dict) else ""
                    cited.append(dict(source_id=sid, passage=ref, quote=quote,
                                      origin=origin, independent=bool(origin)))
                error = mismatch(c, "\n".join(item["quote"] for item in cited))
                if error and draft.get("_fact_ids"):
                    seen_pairs = {(item["source_id"], item["passage"]) for item in cited}
                    linked = []
                    wanted = set(draft["_fact_ids"])
                    for kept_claim in row["kept"].values():
                        if kept_claim.get("fact_id") in wanted:
                            for er in kept_claim.get("evidence_refs", []):
                                pair = (er["source_id"], er["passage"])
                                if pair not in seen_pairs and er["quote"] in row["sources"].get(er["source_id"], {}).get("text", ""):
                                    seen_pairs.add(pair)
                                    linked.append(dict(er))
                    if linked and not mismatch(c, "\n".join(item["quote"] for item in cited + linked)):
                        cited.extend(linked)
                        error = None
                if error:
                    failure = error
                    budget.counts["claim_mismatch"] += 1
                else:
                    c["evidence_refs"].extend(cited)
            else:
                for ref in refs:
                    if not isinstance(ref, str) or ref not in payload[key]["sources"]:
                        budget.counts["bad_reference"] += 1
                        continue
                    quote = payload[key]["sources"][ref]
                    sid, pid = ref.split(".", 1)
                    if v2 and counts[sid] > 1:
                        # Preserve both adjacent paragraphs even if all numbers occur in one.
                        failure = "non_adjacent_reference"
                        if counts[sid] == 2:
                            unmatched.setdefault(sid, []).append((int(pid), ref, quote))
                        continue
                    if error := mismatch(c, quote):
                        failure = error
                        unmatched.setdefault(sid, []).append((int(pid), ref, quote))
                        continue
                    origin = clean(origins.get(ref))[:120] if isinstance(origins, dict) else ""
                    c["evidence_refs"].append(dict(source_id=sid, passage=ref, quote=quote,
                                                   origin=origin, independent=bool(origin)))
                    matched_sids.add(sid)
                for sid, items in unmatched.items():
                    if sid in matched_sids:
                        continue
                    items.sort()
                    merged = False
                    full = row["sources"][sid]["text"]
                    for (p1, r1, q1), (p2, r2, q2) in zip(items, items[1:]):
                        if p2 != p1 + 1:
                            continue
                        s_pos = full.find(q1)
                        e_pos = full.find(q2, s_pos + len(q1)) if s_pos >= 0 else -1
                        if s_pos >= 0 and e_pos >= 0 and (e_pos + len(q2) - s_pos) <= 1400:
                            span = full[s_pos : e_pos + len(q2)]
                            failure = mismatch(c, span)
                            if not failure:
                                origin = ""
                                if isinstance(origins, dict):
                                    origin = clean(origins.get(r1) or origins.get(r2))[:120]
                                c["evidence_refs"].append(dict(source_id=sid, passage=f"{r1}+{r2}", quote=span,
                                                               origin=origin, independent=bool(origin)))
                                merged = True
                                break
                    if not merged:
                        budget.counts["claim_mismatch"] += len(items)
                if v2 and len({ref["source_id"] for ref in c["evidence_refs"]}) != len(counts):
                    c["evidence_refs"] = []
            if c["evidence_refs"]:
                c["status"] = "supported"
                c["independent_bodies"] = independent_count(c["evidence_refs"], row["sources"], kind)
                row["kept"].setdefault(slot, c)
                budget.counts["supported"] += 1
            elif v2:
                c["reason_code"] = failure or "incomplete_evidence"
        if v2:
            kept = row["kept"]
            if not revision:
                row["extraction"] = "received" if payload[key]["draft"] else "empty_draft"
            select_core(row, revision)


def select_core(row, revision=""):
    kept = row["kept"]
    backup = kept.pop("backup", None)
    if backup and not any(c["slot"] == "fact" and c["status"] == "conflict" for c in row["claims"]):
        if "fact" not in kept or backup["independent_bodies"] > kept["fact"]["independent_bodies"]:
            backup["slot"] = "fact"
            kept["fact"] = backup
            row["core_origin"] = "backup"
    if "fact" in kept:
        row.setdefault("core_origin", "repair" if revision else "primary")


def material(row):
    return {sid: s["text"] for sid, s in row["sources"].items() if s["content_level"] != "headline"}


def edit(rows, budget, challenge=True, *, facts_v2=False, analysis_v2=False, before_analysis=None):
    analysis_v2 = bool(analysis_v2 and facts_v2)
    if facts_v2:
        for row in rows:
            row["facts_v2"] = True
            if analysis_v2:
                row["analysis_v2"] = True
    for i in range(0, len(rows), 5):
        group = {str(j): r for j, r in enumerate(rows[i : i + 5], 1) if material(r)}
        if facts_v2 and (budget.limit - budget.counts["calls"] < 2 or budget.left() < 6):
            for r in rows[i:]:
                r["extraction"] = "budget_exhausted"
            break
        prompt = EXTRACT if facts_v2 else WRITE
        if analysis_v2:
            prompt += " 本阶段不要输出 analysis 字段，留待后续深读分析。"
        drafts = budget.ask("draft", prompt, {
            k: [dict(source=s["publisher"], level=s["content_level"], text=s["text"])
                for s in r["sources"].values() if s["content_level"] != "headline"]
            for k, r in group.items()
        })
        batch_entries = []
        for k, r in group.items():
            d = dict(drafts.get(k, {}))
            if analysis_v2:
                d.pop("analysis", None)
            batch_entries.append((r, d))
        check_batch(batch_entries, budget)
        if budget.left() < 3 or budget.rejected:
            break
    budget.phase("review", 28)
    if facts_v2:
        repair(rows, budget)
    if analysis_v2:
        if before_analysis:
            before_analysis()
        analyze_candidates(rows, budget)
    targets = {
        str(i): r for i, r in enumerate(rows, 1) if ("analysis" in r["kept"] or r["disputed"]) and r["kept"]
    }
    for i in range(0, len(targets), 3):
        batch = dict(list(targets.items())[i : i + 3])
        challenge_payload = {}
        for k, r in batch.items():
            # Adversarial reviewer sees only evidence and sentences, never selection scores.
            entry = dict(sources=material(r), sentences={slot: c["text"] for slot, c in r["kept"].items()})
            if analysis_v2 and "analysis" in r["kept"]:
                domain = r.get("analysis_domain") or analysis_domain(r)
                entry.update(avoid=ANALYSIS_DOMAINS[domain]["avoid"],
                             falsify=r["kept"]["analysis"].get("falsify", ""))
            challenge_payload[k] = entry
        reviews = budget.ask(
            "challenge",
            CHALLENGE if challenge else CHALLENGE.replace("反方", "事实"),
            challenge_payload,
        )
        for key, r in batch.items():
            result = reviews.get(key, {})
            remove = result.get("remove")
            valid = valid_review(result, r["kept"])
            if not valid:
                budget.counts["invalid_challenge"] += 1
            r["reviewed"] = valid
            r["disputed"] |= result.get("disputed") is True
            if valid and result.get("type") == "style":
                remove = []
            for slot in remove if valid else ["analysis"]:
                if slot in r["kept"]:
                    c = r["kept"].pop(slot)
                    c.update(
                        status="conflict" if valid else "missing", reason=clean(result.get("reason"))[:140]
                    )
                    if facts_v2:
                        c["reason_code"] = "challenge_removed" if valid else "invalid_challenge"
                        r["issues"].append(issue(r, c))
                    if analysis_v2 and slot == "analysis":
                        r["analysis_status"] = "challenge_removed" if valid else "invalid_challenge"
            r["review"] = dict(
                valid=valid, reason=clean(result.get("reason"))[:140], removed=remove if valid else []
            )
    if not facts_v2:
        repair(rows, budget)
    else:
        for row in rows:
            core = row["kept"].get("fact")
            if core:
                slots = ("title",) if analysis_v2 else ("analysis", "title")
                for slot in slots:
                    if claim := row["kept"].get(slot):
                        claim["fact_ids"] = [core["fact_id"]]


def issue(row, claim):
    return dict(target_id=row["article_id"], claim_id=claim["claim_id"], type=claim["status"],
                severity="high" if claim["slot"] in ("fact", "title") else "medium",
                reason=claim.get("reason") or claim.get("reason_code") or claim["status"], action="delete")


def repair(rows, budget):
    queue = []
    for r in rows:
        for c in r["claims"]:
            if c["status"] != "supported":
                r["issues"].append(issue(r, c))
        if material(r) and (r["issues"] or not r["kept"].get("fact")):
            queue.append(r)
    queue.sort(key=lambda r: (bool(r.get("extra")), r["decision"] == "reserve",
                              "fact" in r["kept"], not r["disputed"], not r["lead"], -r["score"]))
    # Three repair batches. Prioritize missing core facts. Each correction
    # must have room for independent verification before it can be used.
    pending = []
    for r in queue:
        slots = {"fact"} - r["kept"].keys()
        if r.get("facts_v2"):
            if any(c["status"] == "conflict" and c["slot"] == "fact" for c in r["claims"]):
                r["repair"] = "evidence_conflict"
                continue
            if "title" not in r["kept"] and not r.get("extra") and any(
                s["content_level"] == "fulltext" for s in r["sources"].values()
            ):
                slots.add("title")
            if not slots:
                r["repair"] = "not_needed"
                continue
        else:
            slots.update(c["slot"] for c in r["claims"] if c["status"] != "supported" and c["slot"] != "analysis")
        if not slots:
            r["repair"] = "removed_analysis"
            continue
        if "fact" in slots and "title" not in r["kept"] and not r.get("extra"):
            slots.add("title")
        pending.append((r, slots))
    for start in range(0, len(pending), 4):
        batch = {str(i): item for i, item in enumerate(pending[start:start + 4], 1)}
        if start >= 12 or budget.left() < 6 or budget.rejected or budget.counts["calls"] + 2 > budget.limit:
            for r, _ in batch.values():
                r["repair"] = "rejected" if budget.rejected else "budget_exhausted"
            continue
        v2 = pending[start][0].get("facts_v2")
        drafts = budget.ask(
            "repair",
            (EXTRACT if v2 else WRITE) + " 仅修订 slots 指定句。优先从第一段摘取明确主体及动作，保守翻译，避免推论。",
            {key: dict(slots=sorted(slots), sources=material(r),
                       issues=[x["reason"] for x in r["issues"]]) for key, (r, slots) in batch.items()},
        )
        check_batch([(r, {k: v for k, v in drafts.get(key, {}).items() if k in slots})
                     for key, (r, slots) in batch.items()], budget, ".r1")
        for key, (r, slots) in batch.items():
            if v2:
                r["issues"].extend(issue(r, c) for c in r["claims"]
                                   if c["claim_id"].endswith(".r1") and c["status"] != "supported")
            r["repair"] = ("accepted" if slots <= r["kept"].keys()
                           else "evidence_conflict" if drafts.get(key) else "invalid_output")
