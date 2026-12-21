"""Free BestBlogs.dev RSS supplement with quote-chain unwrapping to original X Articles."""
from __future__ import annotations

import datetime as dt
import email.utils
import gzip
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from src.extraction.fxtwitter import fetch_fxtwitter

RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
STATUS_URL_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/\s\"'<>]+/status/(\d+)")
ARTICLE_STUB_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/i/article/", re.I)


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        if isinstance(val, str):
            cleaned = val.strip().replace(",", "")
            if not cleaned:
                return default
            return int(float(cleaned))
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_created_at(raw: str) -> dt.datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
    except Exception:
        pass
    try:
        parsed_iso = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if parsed_iso.tzinfo is None:
            parsed_iso = parsed_iso.replace(tzinfo=dt.timezone.utc)
        return parsed_iso.astimezone(dt.timezone.utc)
    except Exception:
        pass
    return None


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
        q_text = str(q.get("text") or "")
        q_text_words = len(q_text.split())
        if q.get("article") or q.get("is_note_tweet") or q_text_words >= 120 or ARTICLE_STUB_RE.search(q_text):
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
    max_age_days: int | None = None,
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
    age_days = int(max_age_days if max_age_days is not None else cfg.get("max_age_days") or 14)
    now_utc = dt.datetime.now(dt.timezone.utc)

    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []

    raw_items: list[tuple[str, str, str]] = []
    seen_seed_ids: set[str] = set()
    rss_urls = [str(u).strip() for u in (cfg.get("rss_urls") or []) if str(u).strip()]
    rss_success_count = 0
    rss_errors: list[str] = []

    for rss_url in rss_urls:
        try:
            xml_text = _fetch_rss_xml(rss_url, timeout=20)
            root = ET.fromstring(xml_text)
            rss_success_count += 1
        except Exception as exc:
            rss_errors.append(f"{rss_url}: {exc}")
            print(f"[WARN] BestBlogs RSS skipped ({rss_url}): {exc}", file=sys.stderr)
            continue

        for item in root.findall(".//item")[:item_limit]:
            tid = _extract_status_id_from_item(item)
            if not tid or tid in seen_seed_ids:
                continue
            seen_seed_ids.add(tid)
            title = (item.findtext("title") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            raw_items.append((tid, title, pub))

    if rss_urls and rss_success_count == 0:
        detail = f": {rss_errors[0]}" if rss_errors else ""
        raise RuntimeError(f"All BestBlogs RSS feeds failed{detail}")

    stale_skipped = 0

    def _resolve_item(entry: tuple[str, str, str]) -> dict[str, Any] | None:
        tid, title, pub = entry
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
                tw_created_dt = _parse_created_at(str(tw.get("created_at") or ""))
                if (
                    tw_created_dt is not None
                    and age_days > 0
                    and (now_utc - tw_created_dt) > dt.timedelta(days=age_days)
                ):
                    return None
                author = tw.get("author") if isinstance(tw.get("author"), dict) else {}
                art_obj = tw.get("article") if isinstance(tw.get("article"), dict) else {}
                tw_text = str(tw.get("text") or "")
                has_article = bool(art_obj.get("title") or ARTICLE_STUB_RE.search(tw_text))
                return {
                    "tweet_id": target_id,
                    "url": tw.get("url") or f"https://x.com/i/status/{target_id}",
                    "author_name": author.get("name") or "",
                    "author_handle": author.get("screen_name") or "",
                    "text": art_obj.get("title") or tw_text or title,
                    "created_at": tw.get("created_at") or pub,
                    "likes": _safe_int(tw.get("likes")),
                    "bookmarks": _safe_int(tw.get("bookmarks")),
                    "retweets": _safe_int(tw.get("retweets")),
                    "views": _safe_int(tw.get("views")),
                    "has_article": has_article,
                    "discovery_origin": origin,
                }
            except Exception:
                pass
        return {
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
            "has_article": False,
            "discovery_origin": origin,
        }

    if len(raw_items) > 1 and unwrap_quotes:
        with ThreadPoolExecutor(max_workers=4) as pool:
            resolved = list(pool.map(_resolve_item, raw_items))
    else:
        resolved = [_resolve_item(it) for it in raw_items]

    for cand in resolved:
        if cand is None:
            stale_skipped += 1
            continue
        tid = cand["tweet_id"]
        if tid not in seen_ids:
            seen_ids.add(tid)
            candidates.append(cand)

    if stale_skipped:
        print(
            f"[INFO] BestBlogs filtered {stale_skipped} stale item(s) older than {age_days} days.",
            file=sys.stderr,
        )

    # Prioritize native X Articles first, then highest bookmarks & views
    candidates.sort(
        key=lambda c: (bool(c.get("has_article")), _safe_int(c.get("bookmarks")), _safe_int(c.get("views"))),
        reverse=True,
    )
    return candidates
