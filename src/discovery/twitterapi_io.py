"""TwitterAPI.io discovery adapter (advanced_search + get_article fallback)."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API_BASE = "https://api.twitterapi.io"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


def _retry_delay(attempt: int, base_backoff: float, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            val = float(retry_after.strip())
            if val > 0:
                return min(val, 30.0)
        except ValueError:
            pass
    return min(base_backoff * (2**attempt), 30.0)


def _http_get_json(
    url: str,
    api_key: str,
    timeout: int = 25,
    *,
    max_retries: int = 3,
    base_backoff: float = 1.5,
) -> dict[str, Any]:
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "X-API-Key": api_key,
                "User-Agent": "daily-ai-learning/1.0",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:240]
            except Exception:
                body = ""
            if exc.code in RETRYABLE_HTTP_CODES and attempt < max_retries:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                time.sleep(_retry_delay(attempt, base_backoff, ra))
                last_exc = RuntimeError(f"TwitterAPI.io HTTP {exc.code}: {body}")
                continue
            raise RuntimeError(f"TwitterAPI.io HTTP {exc.code}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(_retry_delay(attempt, base_backoff))
                continue
            raise RuntimeError(f"TwitterAPI.io request failed: {exc}") from exc
    raise RuntimeError(f"TwitterAPI.io request exhausted retries: {last_exc}")


def _batch_author_queries(authors: list[str], since_date: str, min_faves: int) -> list[str]:
    """Pack `from:a OR from:b` batches within TwitterAPI.io's 512-char query cap."""
    suffix = f" since:{since_date} min_faves:{min_faves} -is:retweet"
    max_body = 480 - len(suffix)
    queries: list[str] = []
    cur: list[str] = []
    cur_len = 2  # surrounding parentheses
    for handle in authors:
        token = f"from:{handle.lstrip('@')}"
        add_len = len(token) + (4 if cur else 0)  # " OR "
        if cur and cur_len + add_len > max_body:
            queries.append(f"({' OR '.join(cur)}){suffix}")
            cur = [token]
            cur_len = 2 + len(token)
        else:
            cur.append(token)
            cur_len += add_len
    if cur:
        queries.append(f"({' OR '.join(cur)}){suffix}")
    return queries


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


def _normalize_candidate(tw: dict[str, Any], origin: str) -> dict[str, Any]:
    author = tw.get("author") if isinstance(tw.get("author"), dict) else {}
    tid = str(tw.get("id") or "").strip()
    handle = str(author.get("userName") or author.get("screen_name") or "").strip()
    url = str(tw.get("url") or (f"https://x.com/{handle or 'i'}/status/{tid}" if tid else "")).strip()
    text = str(tw.get("text") or "")
    has_article = bool(
        (isinstance(tw.get("article"), dict) and tw["article"].get("title"))
        or "x.com/i/article/" in text.lower()
        or "twitter.com/i/article/" in text.lower()
    )
    return {
        "tweet_id": tid,
        "url": url,
        "author_name": str(author.get("name") or ""),
        "author_handle": handle,
        "text": text,
        "created_at": str(tw.get("createdAt") or tw.get("created_at") or ""),
        "likes": _safe_int(tw.get("likeCount") if tw.get("likeCount") is not None else tw.get("likes")),
        "bookmarks": _safe_int(tw.get("bookmarkCount") if tw.get("bookmarkCount") is not None else tw.get("bookmarks")),
        "retweets": _safe_int(tw.get("retweetCount") if tw.get("retweetCount") is not None else tw.get("retweets")),
        "views": _safe_int(tw.get("viewCount") if tw.get("viewCount") is not None else tw.get("views")),
        "has_article": has_article,
        "discovery_origin": origin,
    }


def discover_via_twitterapi_io(
    sources_cfg: dict[str, Any],
    *,
    api_key: str | None = None,
    lookback_hours: int | None = None,
) -> list[dict[str, Any]]:
    """Run budgeted advanced_search queries against TwitterAPI.io."""
    key = (api_key or os.environ.get("TWITTERAPI_IO_KEY") or "").strip()
    if not key:
        raise RuntimeError("TWITTERAPI_IO_KEY is not set.")

    opts = sources_cfg.get("author_search_options") or {}
    hours = int(lookback_hours or opts.get("lookback_hours") or 36)
    min_faves = int(opts.get("min_faves") or 80)
    budget_cap = int(opts.get("max_candidates_per_run") or 300)
    since_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%d_%H:%M:%S_UTC")

    all_queries: list[tuple[str, str]] = []
    for q in sources_cfg.get("article_search_queries") or []:
        all_queries.append(("x_article_search", f"{q} since:{since_ts}"))
    for q in _batch_author_queries(sources_cfg.get("curated_authors") or [], since_ts, min_faves):
        all_queries.append(("curated_authors", q))

    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []
    query_errors: list[str] = []
    succeeded_queries = 0
    requests_made = 0

    for origin, query in all_queries:
        if len(candidates) >= budget_cap:
            break
        cursor = ""
        try:
            for _page in range(2):  # cap pagination per query to keep costs tight
                if len(candidates) >= budget_cap:
                    break
                params = {"query": query, "queryType": "Top" if origin == "x_article_search" else "Latest"}
                if cursor:
                    params["cursor"] = cursor
                url = f"{API_BASE}/twitter/tweet/advanced_search?{urllib.parse.urlencode(params)}"
                if requests_made > 0:
                    time.sleep(0.3)
                requests_made += 1
                data = _http_get_json(url, key)
                tweets = data.get("tweets") or []
                for tw in tweets:
                    if not isinstance(tw, dict):
                        continue
                    try:
                        cand = _normalize_candidate(tw, origin)
                    except Exception as norm_err:
                        print(f"[WARN] TwitterAPI.io candidate skipped ({origin}): {norm_err}", file=sys.stderr)
                        continue
                    tid = cand["tweet_id"]
                    if tid and tid not in seen_ids:
                        seen_ids.add(tid)
                        candidates.append(cand)
                        if len(candidates) >= budget_cap:
                            break
                if not data.get("has_next_page") or not data.get("next_cursor"):
                    break
                cursor = str(data["next_cursor"])
            succeeded_queries += 1
        except Exception as exc:
            query_errors.append(f"{origin}: {exc}")
            print(f"[WARN] TwitterAPI.io query skipped ({origin}): {exc}", file=sys.stderr)

    if succeeded_queries == 0 and query_errors:
        raise RuntimeError(f"All TwitterAPI.io discovery queries failed: {query_errors[0]}")

    return candidates


def fetch_article_fallback(tweet_id: str, api_key: str | None = None) -> dict[str, Any]:
    """Fallback to TwitterAPI.io article endpoint if FxTwitter fails on cloud IP."""
    key = (api_key or os.environ.get("TWITTERAPI_IO_KEY") or "").strip()
    if not key:
        raise RuntimeError("TWITTERAPI_IO_KEY is not set for fallback.")

    endpoints = [
        f"{API_BASE}/twitter/article?{urllib.parse.urlencode({'tweet_id': tweet_id})}",
        f"{API_BASE}/twitter/tweet/get_article?{urllib.parse.urlencode({'tweetId': tweet_id})}",
    ]
    last_err: Exception | None = None
    for url in endpoints:
        try:
            data = _http_get_json(url, key)
            if isinstance(data, dict) and (
                data.get("article")
                or data.get("articles")
                or data.get("data")
                or data.get("contents")
                or data.get("content")
                or data.get("text")
                or data.get("body")
            ):
                return data
            last_err = RuntimeError(f"TwitterAPI.io article endpoint returned empty/error payload: {str(data)[:200]}")
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"TwitterAPI.io get_article fallback failed for {tweet_id}: {last_err}")
