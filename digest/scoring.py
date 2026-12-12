"""打分 + 聚类去重 + 分类均衡。

业务逻辑核心：
· score_importance       为单条新闻打"重要性分数"
· extract_proper_nouns   从标题里抽专有名词
· title_keywords         标题分词去虚词
· same_story             两条新闻是否在讲同一件事
· cluster_and_boost      聚类 + 多源印证加分 + 选代表作
· enforce_category_balance  分类分桶选候选（各排各的，跨类零竞争）
"""

from __future__ import annotations

import logging
from collections import Counter
import re
from datetime import datetime, timezone

from .config import (
    _HIGH_SIGNAL_RE,
    _MEDIUM_SIGNAL_RE,
    _LOW_VALUE_RE,
    _PERSONAL_RE,
    _HARD_NUMBER_RE,
    HARD_NUMBER_BONUS,
    ENTITY_DENSITY_MIN,
    ENTITY_DENSITY_BONUS,
    SOURCE_TRUST,
    CLICKBAIT_PATTERNS,
    TITLE_STOPWORDS,
    CATEGORY_QUOTA,
    CANDIDATE_PER_CATEGORY_MULT,
)

log = logging.getLogger(__name__)


def score_importance(title: str, summary: str, published: datetime | None,
                     source: str = "") -> float:
    """
    给一条新闻打"重要性分数"——分数越高，越优先进晨报。

    这是整个项目里最体现【你的判断】的地方：什么算重要，没有标准答案。
    下面是一套能直接跑的默认规则，你可以随时调：
      · 改三个关键词表（HIGH_SIGNAL / MEDIUM_SIGNAL / LOW_VALUE）
      · 改 SOURCE_TRUST 里各家媒体的信任分
      · 改下面各项的权重数字

    返回一个浮点分数，fetch 阶段会按它从高到低排序。
    """
    text = f"{title} {summary}".lower()
    score = 0.0

    # ① 关键词信号：命中高/中/负权重词就加减分（整词匹配，避免子串误命中）
    # 语义：每个不同的关键词命中一次只算一次（与旧实现一致），所以用 set 去重。
    score += 3 * len(set(_HIGH_SIGNAL_RE.findall(text)))
    score += 1 * len(set(_MEDIUM_SIGNAL_RE.findall(text)))
    score -= 2 * len(set(_LOW_VALUE_RE.findall(text)))
    score += 4 * len(set(_PERSONAL_RE.findall(text)))

    # ② 新鲜度加成：越新的越加分（晨报要"及时"）
    if published is not None:
        hours_old = (datetime.now(timezone.utc) - published).total_seconds() / 3600
        if hours_old <= 6:
            score += 3      # 6 小时内：热乎的
        elif hours_old <= 12:
            score += 2
        elif hours_old <= 24:
            score += 1
        # 超过 24h 不额外加分（但只要在时间窗口内仍保留）

    # ③ 来源可信度：信得过的硬新闻源天然加分，聚合/快讯不加
    score += SOURCE_TRUST.get(source, 0)

    # ④ 标题党 / 软文惩罚：命中钓鱼式句式就降权（只看标题，别误伤正文）
    title_lower = title.lower()
    for pat in CLICKBAIT_PATTERNS:
        if re.search(pat, title_lower):
            score -= 2
            break   # 命中一个就够了，不重复扣

    # ⑤ 实锤数字：标题含具体金额/百分比/量级（$2B、40%、3 billion）→ 硬新闻特征。
    #    关键词词典认不出「有没有数字」，这一维专门补盲；只看标题，最多加一次。
    if _HARD_NUMBER_RE.search(title):
        score += HARD_NUMBER_BONUS

    # ⑥ 实体密度：标题含 ≥ENTITY_DENSITY_MIN 个专有名词 → 是「具体事件」而非「泛泛议题」。
    #    复用 extract_proper_nouns（与聚类同一套抽取逻辑），达到阈值加一次。
    if len(extract_proper_nouns(title)) >= ENTITY_DENSITY_MIN:
        score += ENTITY_DENSITY_BONUS

    return score


def morning_score(title, summary, published, source):
    """Bound keyword influence in AM only. Preserve freshness, trust and headline evidence."""
    raw = score_importance(title, summary, published, source)
    combined = f"{title} {summary}".lower()
    headline = title.lower()
    adjusted = raw
    for pattern, weight in ((_HIGH_SIGNAL_RE, 3), (_MEDIUM_SIGNAL_RE, 1), (_PERSONAL_RE, 4)):
        all_hits = set(pattern.findall(combined))
        title_hits = set(pattern.findall(headline))
        adjusted -= weight * len(all_hits)
        # First title hit carries the full weight, one more adds half.
        # All summary-only hits together can add at most half a hit.
        adjusted += weight * (int(bool(title_hits)) + 0.5 * int(len(title_hits) > 1)
                              + 0.5 * int(bool(all_hits - title_hits)))
    if re.search(r"\b(?:promo codes?|coupon codes?|discount codes?)\b", headline):
        adjusted -= 8
    return adjusted


def morning_candidates(ranked, room):
    """Keep direct reporting and first-party sources in contention before evidence review."""
    if len(ranked) <= room:
        return ranked
    picks, seen = [], set()
    counts = Counter()
    references = 0

    def take(article):
        nonlocal references
        if id(article) not in seen and len(picks) < room:
            picks.append(article)
            seen.add(id(article))
            counts[article["source"]] += 1
            references += int(bool(article.get("reference")))

    # Reserve one competitive first-party item. A trust score alone cannot
    # turn an old or irrelevant announcement into a mandatory story.
    cutoff = ranked[room - 1]["score"]
    for article in ranked:
        if (not article.get("reference") and SOURCE_TRUST.get(article["source"], 0) >= 3
                and article["score"] >= max(4, cutoff - 2)):
            take(article)
            break
    for a in ranked:
        cap = 2 if a["source"] == "GitHub Trending" else max(2, room // 3)
        if counts[a["source"]] >= cap or (a.get("reference") and references >= room // 3):
            continue
        if a["score"] >= max(0, cutoff - 3):
            take(a)
    # Thin days: fill remaining places in score order, never force unrelated stories.
    for a in ranked:
        take(a)
    return sorted(picks, key=lambda a: a["score"], reverse=True)


def extract_proper_nouns(title: str) -> set[str]:
    """从标题中提取专有名词（首字母大写的词、全大写缩写、中文）。
    用于聚类判断——两个标题共享专有名词，比共享普通词更可能是同一事件。"""
    # 英文专有名词：连续大写字母开头、非句首的单词
    words = re.findall(r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*", title)
    # 全大写缩写（2-6 个字母，如 AI, NASA, WTO）
    acronyms = re.findall(r"\b[A-Z]{2,6}\b", title)
    # 中文词（2-6 个汉字连续）
    chinese = re.findall(r"[一-鿿]{2,6}", title)
    result = {w.lower() for w in words if len(w) >= 3}
    result.update(a.lower() for a in acronyms)
    result.update(chinese)
    # 去掉太通用的词
    generic = {"the", "this", "that", "what", "how", "why", "who", "when", "where",
               "new", "world", "news", "report", "says", "will", "can", "may"}
    return {p for p in result if p.lower() not in generic}


def title_keywords(title: str) -> set[str]:
    """把标题拆成「有信息量的关键词集合」，用来判断两条是不是同一件事。
    做法：转小写 → 只留字母数字 → 去掉太短的词和虚词。"""
    words = re.findall(r"[a-z0-9]+", title.lower())
    return {w for w in words if len(w) >= 3 and w not in TITLE_STOPWORDS}


def same_story(words_a: set[str], words_b: set[str],
               pn_a: set[str] | None = None, pn_b: set[str] | None = None) -> bool:
    """两条标题是否在讲同一件事。

    判断逻辑（按优先级）：
    1. 如果双方都有专有名词且共享 ≥1 个 → 极大概率同事件（如都提到 "Ukraine"）
    2. 如果只有一方有专有名词 → 用共享普通关键词判断（阈值=3）
    3. 都没有专有名词 → 共享关键词 ≥4 才算同事件（更严格，避免误聚类）

    此外，共享数 ≥2 且占了较短标题的一半以上也算——给短标题留空间。"""
    shared = words_a & words_b

    # 专有名词加持
    if pn_a and pn_b:
        # 双方都提取到了专有名词
        shared_pn = pn_a & pn_b
        if shared_pn:
            # Shared organizations alone are not a story. Require one shared
            # event term in addition to the names (for example, "rate" or
            # "counteroffensive"), so two unrelated Microsoft stories stay apart.
            name_words = set().union(*(set(name.split()) for name in pn_a | pn_b))
            event_words_a = {word.rstrip("s") for word in words_a - name_words}
            event_words_b = {word.rstrip("s") for word in words_b - name_words}
            if event_words_a & event_words_b:
                return True
            return False
        else:
            # 双方都有专有名词但不共享 → 几乎肯定是不同事件
            # 提高阈值到 4，且要求占比较小标题 ≥60%
            if len(shared) >= 4:
                return True
            smaller = min(len(words_a), len(words_b)) or 1
            return len(shared) >= 3 and len(shared) / smaller >= 0.6
    elif not pn_a and not pn_b:
        # 双方都没专有名词 → 严格模式，阈值=4
        if len(shared) >= 4:
            return True
        smaller = min(len(words_a), len(words_b)) or 1
        return len(shared) >= 3 and len(shared) / smaller >= 0.5

    # 回退：一方有专有名词、一方没有（用原始逻辑）
    if len(shared) >= 3:
        return True
    smaller = min(len(words_a), len(words_b)) or 1
    return len(shared) >= 2 and len(shared) / smaller >= 0.5


def cluster_and_boost(articles: list[dict]) -> list[dict]:
    """把讲同一件事的新闻聚成一簇，每簇选一条「代表作」写进晨报，
    并按「这件事被几家媒体报道」给它加分——被广泛报道本身就是重要性信号。

    代表作的挑选体现「参考源只作参考」：
      · 优先选「非参考源」（能抓全文、有深度）当代表，哪怕它分数略低；
      · 重要性分取全簇最高分（保留路透/AP 等权威头条投的「重要票」）；
      · 只有整簇都是参考源时，才用参考源本身（浅，但重要的事不漏）。

    返回去重后的代表作列表（已重新按调整后分数排序）。
    """
    # 先按原始分数从高到低，方便后面在候选里挑最高分
    articles = sorted(articles, key=lambda a: a["score"], reverse=True)

    clusters: list[dict] = []
    for art in articles:
        words = title_keywords(art["title"])
        pn = extract_proper_nouns(art["title"])
        placed = False
        for c in clusters:
            # Each member must independently match. Comparing against a union of
            # earlier keywords lets unrelated stories join through a word chain.
            if all(same_story(words, member["words"], pn, member["proper_nouns"])
                   for member in c["members"]):
                c["members"].append({"article": art, "words": words, "proper_nouns": pn})
                placed = True
                break
        if not placed:
            clusters.append({"members": [{"article": art, "words": words, "proper_nouns": pn}]})

    reps: list[dict] = []
    for c in clusters:
        members = [member["article"] for member in c["members"]]
        size = len(members)

        # 代表作：优先在「非参考源」里挑分最高的；没有非参考源才退回全部
        non_ref = [m for m in members if not m.get("reference")]
        rep = max(non_ref or members, key=lambda m: m["score"])

        # 记录各家标题 (cluster_titles)
        if "alternates" in rep:
            rep["alternates"] = [m for m in members if m is not rep]
        rep["cluster_titles"] = [f"{m['source']}: {m['title']}" for m in members if m != rep][:4]

        # 重要性 = 全簇最高分（哪怕来自参考源的权威报道）+ 多源印证加成
        best_score = max(m["score"] for m in members)
        extra_sources = size - 1
        rep["cluster_size"] = size
        rep["score"] = best_score + min(extra_sources * 1.5, 3)
        reps.append(rep)

    reps.sort(key=lambda a: a["score"], reverse=True)
    return reps


def enforce_category_balance(articles: list[dict], *, morning=False) -> list[dict]:
    """粗筛候选选稿（真正解耦版）：纯分类分桶，桶与桶之间零竞争。

    为什么这样改（旧版仍残留的耦合）：
      旧版虽然给每类发了「保底名额」，但剩余席位仍是【全局】按分数填补。PERSONAL +4
      让个人雷达/金融条目（多在科技/财经类）分数虚高，把那些剩余席位几乎全抢走，
      国际硬新闻只剩「保底」那几条——「往上推」的 +4 又从后门挤回来了。

    新版思路（事前分桶 · 各排各的）：
      ① 按 category 分桶，桶内各自按分数降序；
      ② 每个分类只从【自己桶里】拿满 CATEGORY_QUOTA[cat] × CANDIDATE_PER_CATEGORY_MULT 条；
      ③ 没有任何「全局填补」轮——某类不够就少拿，绝不让别类来抢它的名额。
      于是个人雷达/金融的 +4 只在【本类内部】决定谁排前面，跨类完全不参与竞争（彻底解耦）。

    返回各分类候选的拼接（已统一按分数降序，仅用于呈现顺序；真正的配额在最终 triage 落地）。
    """
    # 分桶 + 桶内降序（articles 上游已大致有序，这里再保证一次）
    buckets: dict[str, list[dict]] = {}
    for art in articles:
        buckets.setdefault(art.get("category", "国际"), []).append(art)
    for bucket in buckets.values():
        bucket.sort(key=lambda a: a["score"], reverse=True)

    picked: list[dict] = []
    for cat, quota in CATEGORY_QUOTA.items():
        room = quota * CANDIDATE_PER_CATEGORY_MULT
        ranked = buckets.get(cat, [])
        take = morning_candidates(ranked, room) if morning else ranked[:room]
        picked.extend(take)
        if take:
            log.info(f"  分桶候选 → {cat} 取 {len(take)}/{room} 条（本类内竞争）")

    # 统一按分数排序（板块内呈现顺序仍是分数优先；不影响每类已锁定的成员集合）
    picked.sort(key=lambda a: a["score"], reverse=True)
    return picked


# ═══════════════════════════════════════════════════
#  语义去重：词面聚类之上的向量精筛层
# ═══════════════════════════════════════════════════

def _l2_dot(a: list[float], b: list[float]) -> float:
    """两向量先各自 L2 归一化再点积 = 余弦相似度（对入参是否已归一化都鲁棒）。"""
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    if na == 0 or nb == 0:
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def _merge_group(group: list[dict]) -> dict:
    """把一组「判定为同事件」的簇代表作合并成一条，复用 cluster_and_boost 的规则：
    · 代表作优先非参考源、原始分最高者；
    · cluster_size 累加、cluster_titles 合并（上限 4）；
    · 重要性 = 全组最高分 + 多源印证加成（与 cluster_and_boost 一致）。
    单元素组原样返回。就地改写代表作 dict（与 cluster_and_boost 同一惯例）。"""
    if len(group) == 1:
        return group[0]

    non_ref = [m for m in group if not m.get("reference")]
    winner = max(non_ref or group, key=lambda m: m["score"])
    others = [m for m in group if m is not winner]

    best_score = max(m["score"] for m in group)
    added_sources = sum(m.get("cluster_size", 1) for m in others)

    titles = list(winner.get("cluster_titles", []))
    for m in others:
        titles.append(f"{m['source']}: {m['title']}")
        titles.extend(m.get("cluster_titles", []))

    if "alternates" in winner:
        for other in others:
            winner["alternates"].extend([other, *other.get("alternates", [])])
    winner["cluster_size"] = winner.get("cluster_size", 1) + added_sources
    winner["cluster_titles"] = titles[:4]
    winner["score"] = best_score + min(added_sources * 1.5, 3)
    return winner


def merge_similar_clusters(articles: list[dict], threshold: float | None = None,
                           embed_fn=None) -> list[dict]:
    """对词面聚类后的簇代表作做向量二次合并（语义级去重）。

    放在 cluster_and_boost 之后：词面层已合并显而易见的同题，这里只处理剩下
    几十个代表作两两比，计算量小。任一降级条件触发即原样返回，绝不中断流水线：
      · 不足 2 条；
      · embed_fn 返回 None（库缺失/模型失败）或长度对不上。

    embed_fn 可注入（测试用），默认惰性 import digest.embedding.embed_titles。
    """
    from .config import (
        SEMANTIC_SIM_THRESHOLD,
        SEMANTIC_USE_SUMMARY,
        SEMANTIC_SUMMARY_CHARS,
    )

    if threshold is None:
        threshold = SEMANTIC_SIM_THRESHOLD
    if len(articles) < 2:
        return articles

    if embed_fn is None:
        from .embedding import embed_titles as embed_fn

    texts = []
    for a in articles:
        t = a.get("title", "")
        if SEMANTIC_USE_SUMMARY and a.get("summary"):
            t = f"{t} {a['summary'][:SEMANTIC_SUMMARY_CHARS]}"
        texts.append(t)

    vecs = embed_fn(texts)
    if not vecs or len(vecs) != len(articles):
        return articles

    # Complete-link groups: every story in a group must clear the threshold
    # with every other story. This rejects A~B~C similarity chains where A and C
    # are actually separate events.
    groups: list[list[int]] = []
    for index in range(len(articles)):
        for group in groups:
            if all(_l2_dot(vecs[index], vecs[other]) >= threshold for other in group):
                group.append(index)
                break
        else:
            groups.append([index])

    merged = [_merge_group([articles[index] for index in group]) for group in groups]
    merged.sort(key=lambda a: a["score"], reverse=True)
    return merged
