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


def consistent(c, quote, *, translated=False):
    text = c["text"]
    if not safe(text) or not re.search("[一-鿿]", text) or not c["subject"]:
        return False
    if any(c[k].casefold() not in quote.casefold() for k in ("time_scope", "baseline", "conditions")):
        return False
    if c["subject"].casefold() not in quote.casefold() and not translated:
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
    if re.search("增长|上涨|上升", text) and re.search(r"下降|下跌|fell|declined|decreased", quote, re.I):
        return False
    if re.search("下降|下跌", text) and re.search(r"上涨|上升|rose|increased", quote, re.I):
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
        end = min(start + 320, len(text))
        if end < len(text):
            breaks = list(re.finditer(r"[。！？]|[.!?](?=\s)", text[start:end]))
            if breaks and breaks[-1].end() > 80:
                end = start + breaks[-1].end()
            else:
                space = text.rfind(" ", start + 180, end)
                if space > start:
                    end = space
        chunks.append(text[start:end].strip())
        start = end
    return {str(i): value for i, value in enumerate(chunks, 1) if len(value) >= 8}


def writing_input(row):
    return {sid: passages(text) for sid, text in material(row).items()}


WRITE = """每个编号是一条独立新闻，输入为来源编号→段落编号→原文。逐条生成中文报道。
只返回 JSON。以下仅为字段示例，替换为实际编号和内容：
{"1":{"fact":{"text":"据甲公司公告，甲公司发布了新版软件。","kind":"statement","subject":"Alpha","refs":{"s0":"1"}},
"title":{"text":"甲公司宣布软件升级","kind":"statement","subject":"Alpha","refs":{"s0":"1"}}}}
每条先写 fact（独立可读的核心事实，保留归因、时间和条件）、title（精炼的事实标题）。
有材料则增加 detail（有增量的事实细节）、analysis（有条件的编辑判断），四个字段都用相同的句对象。
kind 必须为 fact、statement 或 inference。只有 analysis 用 inference，必须含若、可能或取决于。
subject 直接摘录本段中出现的原文主体，大小写外原样复制，不能翻译。refs 只填写能独立支持整句的段落编号，
例如 {"s0":"2","s1":"3"}。每个来源最多选一段，不复制引文，不拼接不同段的信息。
声明、测试和摘要必须在句中写明谁表示、宣布、称或报告。缺证据时缩窄表述，不能编造。
每个来源按段落编号。fact 50到90汉字，交代一项变化、背景和条件；title 15到30字；
有正文时尽量用另一段具体材料写 detail 60到100字，补上时间线、机制、对照或实测条件。
analysis 50到90字，指出具体人群、影响和判断边界。材料薄则写短。不要机械凑长度或重复。
只有一段摘要时优先写一条信息密集的 fact，不必写分析。
时间、基准和适用条件写入中文句，附加字段仅在可逐字摘录时给出。预测不得引入新数字。
AI写任务条件、成本和迁移，游戏硬件区分平均和瞬时及配置，开源写用途、许可和维护，国际区分意向和行动，
财经比较实际与预期，科研健康说明样本与相关性局限。禁止链接、Markdown、内部编号。
国际报道区分提案、签署和生效，保留消息归属。技术产品区分发布、自测和独立实测，
成本缺少价格和任务口径就不估算。硬件区分配置与瓶颈；投资报道不能从涨跌推断交易建议。
只有原文明示了可复核条件与未来日期时，analysis 可附 condition（句中原文）与 review_date（YYYY-MM-DD）。
分析只解释对读者有用的变化、边界或下一项值得核对的具体条件，避免套话。"""
VERIFY = """独立逐句核对原句。每个编号独立返回 {"status":"supported","reason":"依据","origin":"","independent":false,"disputed":false} 结构。
quote 是首选证据。若有 alternatives，必须在候选中定位一段能直接支持陈述的原文，
返回 passage 字段（段落编号字符串）。若 subject 是译名，返回 anchor 字段（原文中对应主体的连续原词）；
主体不符时必须拒绝。每条只返回一个独立段落编号，不拼接不同报道。
status 只允许 supported/partial/conflict/missing。判断中英文主体是否同一，金额数量按单位换算后核对。
允许保守的中文意译及省略不影响结论的细节，不允许添写信息。disputed 仅指核心事实存在争议，不能因单一来源就判定争议。
字段说明：reason 为核查原因，
origin:可确认的原始机构名或空字符串, independent:布尔值, disputed:布尔值。
标题仅用于检查同一事件，不作正文证明。逐一检查对象、主体、时间、动作、数字单位、方向、基准、适用条件、归因。声明只证明某方说过；
推断必须有条件与依据。只有自采或独立实测可标 independent，转载、引用、声明及不明出处一律否。
相关写成因果、精确预测缺依据、厂商宣称写成事实均不得通过。"""
CHALLENGE = """独立反方审稿，找最强反例、替代解释、缺失比较条件，指出应删改内容。
每条返回 {remove:[需要删除的句键],reason:具体理由,type:fact/conflict/inference/style,disputed:布尔值}。
无问题返回 remove 空数组，文风问题不删事实。不得补写事实。"""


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


def check_batch(entries, budget, revision=""):
    probes, checks = {}, []
    for row, draft in entries:
        indexed = writing_input(row)
        for slot in ("fact", "title", "detail", "analysis"):
            item = draft.get(slot)
            if not isinstance(item, dict):
                continue
            c = {
                k: clean(item.get(k))[:320]
                for k in (
                    "kind",
                    "subject",
                    "predicate",
                    "object",
                    "time_scope",
                    "baseline",
                    "conditions",
                    "condition",
                    "review_date",
                )
            }
            c.update(
                text=clean(item.get("text"))[:241],
                claim_id=row["article_id"] + ":" + slot + revision,
                slot=slot,
                status="missing",
                evidence_refs=[],
            )
            row["claims"].append(c)
            c["numbers"] = numerical_claims(c["text"])
            if (
                len(c["text"]) > 240
                or c["kind"] not in ("statement", "fact", "inference")
                or (slot == "analysis") != (c["kind"] == "inference")
                or not isinstance(item.get("refs"), dict)
            ):
                continue
            for sid, value in item["refs"].items():
                src = row["sources"].get(sid)
                if sid not in indexed:
                    budget.counts["unknown_source"] += 1
                    continue
                # Never trust generated quotations. Bind a valid ID to captured text.
                # If a reference drifts, let the independent reviewer choose among
                # numerically compatible passages of this SAME source only.
                quote = indexed[sid].get(str(value), clean(value))
                direct = 8 <= len(quote) <= 320 and quote in src["text"] and consistent(c, quote)
                options = {}
                if not direct:
                    options = {pid: excerpt for pid, excerpt in indexed[sid].items()
                               if consistent(c, excerpt, translated=True)}
                    if not options:
                        budget.counts["claim_mismatch"] += 1
                        continue
                    # Prefer passages containing the original subject or requested ID.
                    ordered = sorted(options, key=lambda pid: (
                        c["subject"].casefold() not in options[pid].casefold(), pid != str(value)))
                    options = {pid: options[pid] for pid in ordered[:4]}
                    quote = ""
                key = str(len(probes) + 1)
                probes[key] = dict(
                    text=c["text"], kind=c["kind"], quote=quote, original_title=row["sources"]["s0"]["title"],
                    subject=c["subject"], publisher=src["publisher"], source_title=src["title"],
                    level=src["content_level"]
                )
                if options:
                    probes[key]["alternatives"] = options
                checks.append((key, row, c, sid, quote))
    results = budget.ask("verify", VERIFY, probes)
    for key, row, c, sid, quote in checks:
        review = results.get(key, {})
        status = review.get("status")
        if not quote and status == "supported":
            quote = probes[key]["alternatives"].get(str(review.get("passage")), "")
            anchor = clean(review.get("anchor"))
            paired = len(anchor) >= 2 and anchor.casefold() in quote.casefold()
            if not quote or not consistent(c, quote, translated=paired):
                status = "missing"
                budget.counts["unbound_reference"] += 1
            else:
                budget.counts["rebound_reference"] += 1
        budget.counts["supported" if status == "supported" else "not_supported"] += 1
        row["disputed"] |= review.get("disputed") is True or status == "conflict"
        if status == "conflict":
            c["status"] = "conflict"
        elif status == "partial" and c["status"] == "missing":
            c["status"] = "partial"
        elif status == "supported":
            if c["status"] != "conflict":
                c["status"] = "supported"
            c["evidence_refs"].append(
                dict(
                    source_id=sid,
                    quote=quote,
                    anchor=clean(review.get("anchor")) if clean(review.get("anchor")) in quote else "",
                    origin=clean(review.get("origin"))[:120],
                    independent=review.get("independent") is True,
                )
            )
        if status != "supported":
            c["reason"] = clean(review.get("reason"))[:140]
    for row, _ in entries:
        for c in row["claims"]:
            if c["status"] == "supported":
                c["independent_bodies"] = independent_count(c["evidence_refs"], row["sources"], c["kind"])
                row["kept"].setdefault(c["slot"], c)


def material(row):
    return {sid: s["text"] for sid, s in row["sources"].items() if s["content_level"] != "headline"}


def edit(rows, budget, challenge=True):
    for i in range(0, len(rows), 4):
        group = {str(j): r for j, r in enumerate(rows[i : i + 4], 1) if material(r)}
        drafts = budget.ask("draft", WRITE, {k: writing_input(r) for k, r in group.items()})
        check_batch([(r, drafts.get(k, {})) for k, r in group.items()], budget)
        if budget.left() < 3 or budget.rejected:
            break
    budget.phase("review", 28)
    targets = {
        str(i): r for i, r in enumerate(rows, 1) if ("analysis" in r["kept"] or r["disputed"]) and r["kept"]
    }
    for i in range(0, len(targets), 4):
        batch = dict(list(targets.items())[i : i + 4])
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
            valid = isinstance(remove, list) and all(isinstance(x, str) and x in r["kept"] for x in remove)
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
                        reason=c.get("reason", "invalid_output"),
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
            {key: dict(slots=sorted(slots), sources=writing_input(r),
                       issues=[x["reason"] for x in r["issues"]]) for key, (r, slots) in batch.items()},
        )
        check_batch([(r, {k: v for k, v in drafts.get(key, {}).items() if k in slots})
                     for key, (r, slots) in batch.items()], budget, ".r1")
        for key, (r, slots) in batch.items():
            r["repair"] = ("accepted" if slots <= r["kept"].keys()
                           else "evidence_conflict" if drafts.get(key) else "invalid_output")
