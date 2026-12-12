"""Source-bound AM claims. Model text never supplies links."""

import hashlib
import re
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


def _local_support(c, quote):
    amounts = list(_local_quantities(c["text"], c.get("subject", "")))
    if not amounts:
        return True
    evidence = list(_local_quantities(quote))
    named = set().union(*(names for _, names, _ in evidence))
    for quantity, owners, direction in amounts:
        # A translated name may have no literal match. Never reassign a known
        # name's amount to a different named entity elsewhere in the passage.
        known = owners & named
        if quantity is None:
            moves = {move for _, names, move in evidence if move and (not known or names & known)}
            if moves and direction not in moves:
                return False
            continue
        if not known and owners and named and all(x.isascii() for x in owners | named):
            return False
        if not any(
            value == quantity and (not known or bool(known & names))
            and not (direction and move and direction != move)
            for value, names, move in evidence
        ):
            return False
    return True


def consistent(c, quote):
    text = c["text"]
    if not safe(text) or not re.search("[一-鿿]", text):
        return False
    if any(c.get(k, "").casefold() not in quote.casefold() for k in ("subject", "time_scope", "baseline", "conditions")):
        return False
    # Compare monetary amounts and percentages after unit conversion, then
    # check uncovered numbers (years, durations and model identifiers) separately.
    evidence = {(n["unit"], n["value"]) for n in numerical_claims(quote)}
    residual = _CHINESE_BOUNDARY.sub(" ", text)
    for n in reversed(numerical_claims(text, include_spans=True)):
        if (n["unit"], n["value"]) not in evidence:
            return False
        if "span" in n:
            start, end = n["span"]
            residual = residual[:start] + " " + residual[end:]
    for n in re.findall(r"\d+(?:\.\d+)?", residual):
        if not re.search(r"(?<![\d.])" + re.escape(n) + r"(?!\d|\.\d)", quote):
            return False
    for label, pattern in [
        ("小时", r"hours?|小时"),
        ("个月", r"months?|个月"),
        ("倍", r"times|[×x]|倍"),
        ("同比", r"同比|year.over.year"),
        ("环比", r"环比|month.over.month|quarter.over.quarter"),
    ]:
        if label in text and not re.search(pattern, quote, re.I):
            return False
    if not _local_support(c, quote):
        return False
    if c["kind"] == "inference" and not re.search(r"如果|若|可能|前提|取决于|尚需|有望|或将", text):
        return False
    if re.search(r"导致|致使|造成", text) and not re.search(
        "导致|致使|造成|cause|led to|resulted in", quote, re.I
    ):
        return False
    return c["kind"] != "statement" or bool(re.search("称|表示|据|报告|宣布|披露|指出|介绍|发布|报道|显示|说|预计|通报", text))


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


def review_input(row, draft):
    sources = {f"{sid}.{pid}": text for sid, parts in writing_input(row).items()
               for pid, text in parts.items()}
    return dict(sources=sources, draft={k: clean(draft.get(k)) for k in SLOTS if clean(draft.get(k))},
                publishers={k: s["publisher"] for k, s in row["sources"].items()})


def check_batch(entries, budget, revision=""):
    # Each review only has access to its own row's captured passages.
    payload = {str(i): review_input(row, draft) for i, (row, draft) in enumerate(entries, 1)}
    results = budget.ask("verify", VERIFY, {k: v for k, v in payload.items() if v["draft"]})
    for i, (row, draft) in enumerate(entries, 1):
        key = str(i)
        for slot, text in payload[key]["draft"].items():
            review = results.get(key, {}).get(slot)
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
            anchor = clean(review.get("subject"))
            if c["numbers"] and anchor and anchor.lower() not in ("unknown", "none", "null", "未知"):
                c["subject"] = anchor
            refs = review.get("refs")
            if status != "supported" or not isinstance(refs, list) or len(text) > 240:
                budget.counts["not_supported"] += 1
                continue
            origins = review.get("independent")
            matched_sids, unmatched = set(), {}
            for ref in refs:
                if not isinstance(ref, str) or ref not in payload[key]["sources"]:
                    budget.counts["bad_reference"] += 1
                    continue
                quote = payload[key]["sources"][ref]
                sid, pid = ref.split(".", 1)
                if not consistent(c, quote):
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
                        if consistent(c, span):
                            origin = ""
                            if isinstance(origins, dict):
                                origin = clean(origins.get(r1) or origins.get(r2))[:120]
                            c["evidence_refs"].append(dict(source_id=sid, passage=f"{r1}+{r2}", quote=span,
                                                           origin=origin, independent=bool(origin)))
                            merged = True
                            break
                if not merged:
                    budget.counts["claim_mismatch"] += len(items)
            if c["evidence_refs"]:
                c["status"] = "supported"
                c["independent_bodies"] = independent_count(c["evidence_refs"], row["sources"], kind)
                row["kept"].setdefault(slot, c)
                budget.counts["supported"] += 1


def material(row):
    return {sid: s["text"] for sid, s in row["sources"].items() if s["content_level"] != "headline"}


def edit(rows, budget, challenge=True):
    for i in range(0, len(rows), 5):
        group = {str(j): r for j, r in enumerate(rows[i : i + 5], 1) if material(r)}
        drafts = budget.ask("draft", WRITE, {
            k: [dict(source=s["publisher"], level=s["content_level"], text=s["text"])
                for s in r["sources"].values() if s["content_level"] != "headline"]
            for k, r in group.items()
        })
        check_batch([(r, drafts.get(k, {})) for k, r in group.items()], budget)
        if budget.left() < 3 or budget.rejected:
            break
    budget.phase("review", 28)
    targets = {
        str(i): r for i, r in enumerate(rows, 1) if ("analysis" in r["kept"] or r["disputed"]) and r["kept"]
    }
    for i in range(0, len(targets), 3):
        batch = dict(list(targets.items())[i : i + 3])
        reviews = budget.ask(
            "challenge",
            CHALLENGE if challenge else CHALLENGE.replace("反方", "事实"),
            {
                k: dict(sources=material(r), sentences={slot: c["text"] for slot, c in r["kept"].items()})
                for k, r in batch.items()
            },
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
            r["review"] = dict(
                valid=valid, reason=clean(result.get("reason"))[:140], removed=remove if valid else []
            )
    repair(rows, budget)


def repair(rows, budget):
    queue = []
    for r in rows:
        for c in r["claims"]:
            if c["status"] != "supported":
                r["issues"].append(
                    dict(
                        target_id=r["article_id"],
                        claim_id=c["claim_id"],
                        type=c["status"],
                        severity="high" if c["slot"] in ("fact", "title") else "medium",
                        reason=c.get("reason") or c["status"],
                        action="delete",
                    )
                )
        if material(r) and (r["issues"] or not r["kept"].get("fact")):
            queue.append(r)
    queue.sort(key=lambda r: (bool(r.get("extra")), r["decision"] == "reserve",
                              "fact" in r["kept"], not r["disputed"], not r["lead"], -r["score"]))
    # Three repair batches. Prioritize missing core facts. Each correction
    # must have room for independent verification before it can be used.
    pending = []
    for r in queue:
        slots = {"fact"} - r["kept"].keys()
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
        drafts = budget.ask(
            "repair",
            WRITE + " 仅修订 slots 指定句。优先从第一段摘取明确主体及动作，保守翻译，避免推论。",
            {key: dict(slots=sorted(slots), sources=material(r),
                       issues=[x["reason"] for x in r["issues"]]) for key, (r, slots) in batch.items()},
        )
        check_batch([(r, {k: v for k, v in drafts.get(key, {}).items() if k in slots})
                     for key, (r, slots) in batch.items()], budget, ".r1")
        for key, (r, slots) in batch.items():
            r["repair"] = ("accepted" if slots <= r["kept"].keys()
                           else "evidence_conflict" if drafts.get(key) else "invalid_output")
