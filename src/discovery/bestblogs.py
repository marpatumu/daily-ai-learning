"""Free BestBlogs.dev RSS supplement with quote-chain unwrapping to original X Articles."""
from __future__ import annotations

import gzip
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

from src.extraction.fxtwitter import fetch_fxtwitter

RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
STATUS_URL_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/\s\"'<>]+/status/(\d+)")


def _fetch_rss_xml(rss_url: str, *, timeout: int = 20, max_retries: int = 2) -> str:
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            rss_url,
            headers={"User-Agent": "daily-ai-learning/1.0", "Accept-Encoding": "gzip"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in RETRYABLE_HTTP_CODES and attempt < max_retries:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
    raise RuntimeError(f"RSS fetch failed for {rss_url}: {last_exc}")


def _extract_status_id_from_item(item: ET.Element) -> str:
    for tag in ("link", "guid", "description"):
        val = (item.findtext(tag) or "").strip()
        if not val:
            continue
        m = STATUS_URL_RE.search(val) or re.search(r"/status/(\d+)", val)
        if m:
            return m.group(1)
    return ""


def _unwrap_quote_target(tw: dict[str, Any], max_hops: int = 2) -> tuple[dict[str, Any], list[str]]:
    """Follow quote chains to uncover the original English X Article / Note Tweet."""
    chain: list[str] = []
    cur = tw
    for _ in range(max_hops):
        q = cur.get("quote")
        if not isinstance(q, dict) or not q.get("id"):
            break
        q_text_words = len((q.get("text") or "").split())
        if q.get("article") or q.get("is_note_tweet") or q_text_words >= 120:
            if cur.get("id"):
                chain.append(str(cur["id"]))
            cur = q
        else:
            break
    return cur, chain


def discover_via_bestblogs(
    sources_cfg: dict[str, Any],
    *,
    max_items: int | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    cfg = sources_cfg.get("bestblogs_supplement") or {}
    if not force and not cfg.get("enabled", True):
        return []
    unwrap_quotes = bool(cfg.get("unwrap_quotes", True))
    item_limit = int(
        max_items
        if max_items is not None
        else (cfg.get("fallback_max_items") if force else cfg.get("max_items")) or 25
    )
    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []

    for rss_url in cfg.get("rss_urls") or []:
        try:
            xml_text = _fetch_rss_xml(rss_url, timeout=20)
            root = ET.fromstring(xml_text)
        except Exception as exc:
            print(f"[WARN] BestBlogs RSS skipped ({rss_url}): {exc}", file=sys.stderr)
            continue

        for item in root.findall(".//item")[:item_limit]:
            tid = _extract_status_id_from_item(item)
            if not tid:
                continue
            title = (item.findtext("title") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()

            # Unwrap quote chain: if a commentator quotes an original X Article, capture the original!
            target_id = tid
            origin = "bestblogs_rss"
            if unwrap_quotes:
                try:
                    fx = fetch_fxtwitter(tid, timeout=15)
                    tw = fx.get("tweet") or {}
                    unwrapped, hops = _unwrap_quote_target(tw, max_hops=2)
                    if hops and unwrapped.get("id"):
                        target_id = str(unwrapped["id"])
                        origin = f"bestblogs_quote_unwrap(from:{'->'.join(hops)})"
                        tw = unwrapped
                    if target_id not in seen_ids:
                        seen_ids.add(target_id)
                        author = tw.get("author") or {}
                        candidates.append(
                            {
                                "tweet_id": target_id,
                                "url": tw.get("url") or f"https://x.com/i/status/{target_id}",
                                "author_name": author.get("name") or "",
                                "author_handle": author.get("screen_name") or "",
                                "text": (tw.get("article") or {}).get("title") or tw.get("text") or title,
                                "created_at": tw.get("created_at") or pub,
                                "likes": int(tw.get("likes") or 0),
                                "bookmarks": int(tw.get("bookmarks") or 0),
                                "retweets": int(tw.get("retweets") or 0),
                                "views": int(tw.get("views") or 0),
                                "discovery_origin": origin,
                            }
                        )
                    continue
                except Exception:
                    pass

            if target_id not in seen_ids:
                seen_ids.add(target_id)
                candidates.append(
                    {
                        "tweet_id": target_id,
                        "url": f"https://x.com/i/status/{target_id}",
                        "author_name": "",
                        "author_handle": "",
                        "text": title,
                        "created_at": pub,
                        "likes": 0,
                        "bookmarks": 0,
                        "retweets": 0,
                        "views": 0,
                        "discovery_origin": origin,
                    }
                )
    return candidates
