"""Bounded same-event fulltext recovery for every selected source.

Search results must match the selected event before fetching. Alternative copy
retains its own provenance; a failed recovery leaves the item as a short bulletin.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from urllib.parse import urlparse

from .config import (BACKFILL_ENABLED, BACKFILL_MAX, BACKFILL_MIN_SCORE,
                     BACKFILL_FETCHES_PER_ITEM, BACKFILL_MIN_CHARS, FULLTEXT_MAX_CHARS,
                     PREFERRED_FULLTEXT_DOMAINS, TZ)
from .fetch import fetch_one_fulltext
from .scoring import extract_proper_nouns, same_story, title_keywords
from .search_provider import web_search

log = logging.getLogger(__name__)


def _same_event(title: str, candidate: str) -> bool:
    if not title or not candidate:
        return False
    if title.casefold().strip() == candidate.casefold().strip():
        return True
    original, other = title_keywords(title), title_keywords(candidate)
    shared = original & other
    return (len(shared) >= 3 and len(shared) / max(1, min(len(original), len(other))) >= 0.4
            and same_story(original, other, extract_proper_nouns(title), extract_proper_nouns(candidate)))


def _body_matches(title: str, text: str) -> bool:
    words = title_keywords(title)
    if not words:
        return title in text
    shared = words & title_keywords(text)
    return len(shared) >= min(3, len(words)) and len(shared) / len(words) >= 0.3


def backfill_reference_depth(articles: list[dict]) -> None:
    """Recover high-priority items without fulltext, irrespective of reference flag."""
    if not BACKFILL_ENABLED:
        return
    score = lambda article: article.get("ai_score", article.get("score", 0))
    targets = sorted((a for a in articles if not a.get("fulltext") and score(a) >= BACKFILL_MIN_SCORE),
                     key=score, reverse=True)[:BACKFILL_MAX]
    for article in targets:
        article["backfill_status"] = "no_match"
        try:
            results = web_search(article["title"], num=5)
            fetched = 0
            seen_urls = {article.get("link", "")}
            for rank, result in enumerate(results, 1):
                url = result.get("url", "")
                host = (urlparse(url).hostname or "").lower()
                if (url in seen_urls or urlparse(url).scheme != "https"
                    or not any(host == domain or host.endswith("." + domain) for domain in PREFERRED_FULLTEXT_DOMAINS)
                    or not _same_event(article["title"], result.get("title", ""))):
                    continue
                if fetched >= BACKFILL_FETCHES_PER_ITEM:
                    break
                seen_urls.add(url)
                fetched += 1
                article["backfill_status"] = "fetch_failed"
                try:
                    text = fetch_one_fulltext({"link": url, "title": result["title"], "source": "backfill"})
                except Exception as exc:
                    log.warning("回填抓取失败，尝试下一同题来源：%s", type(exc).__name__)
                    continue
                if not text or len(text.strip()) < BACKFILL_MIN_CHARS or not _body_matches(result["title"], text):
                    continue
                text = text[:FULLTEXT_MAX_CHARS]
                article["fulltext"] = text
                article["backfill_source"] = url
                article["backfill_status"] = "recovered"
                article["backfill"] = {
                    "url": url, "canonical_url": url, "hostname": host,
                    "publisher": result.get("author") or host,
                    "candidate_title": result["title"], "search_rank": rank,
                    "match_reason": "same_event_title+body_overlap",
                    "captured_at": datetime.now(TZ).isoformat(),
                    "content_sha256": hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest(),
                    "purpose": "context", "fetched": True,
                }
                log.info("回填正文成功：%s ← %s", article["title"], url)
                break
        except Exception as exc:
            article["backfill_status"] = "error"
            log.warning("回填失败（跳过）：%s — %s", article.get("title"), type(exc).__name__)
