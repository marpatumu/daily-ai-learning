"""Main CLI orchestrator for Daily AI Learning Workflow (local + GitHub Actions cloud)."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.config import (
    DATA_DIR,
    OUTPUT_DIR,
    PROJECT_ROOT,
    RUNTIME_DIR,
    STATE_DIR,
    child_env,
    ensure_runtime_dirs,
    load_all_configs,
)
from src.delivery.feishu import _resolve_mode as resolve_feishu_mode
from src.delivery.feishu import push_edition_to_feishu, send_feishu_notice
from src.discovery.bestblogs import discover_via_bestblogs
from src.discovery.twitterapi_io import discover_via_twitterapi_io, fetch_article_fallback
from src.extraction.fxtwitter import (
    BLOCK_TYPE_MAP,
    _download_image,
    fetch_fxtwitter,
    fxtwitter_to_ir,
    parse_tweet_id,
)
from src.extraction.web_article import extract_external_article
from src.ranking.scorer import rule_prefilter, score_candidates_with_openai
from src.rendering.build_html import build_edition_html
from src.rendering.qa_pdf import run_pdf_qa
from src.storage.db import WorkflowDB, compute_content_hash, normalize_url, utc_now_iso
from src.translation.openai_translator import resolve_review_config, translate_article_with_openai
from src.translation.validator import validate_translated_doc

ARTICLE_STUB_RE = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/i/article/", re.I)
INLINE_URL_RE = re.compile(r"https?://[^\s)\]>\"']+")


def beijing_today() -> str:
    bjt = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(bjt).strftime("%Y-%m-%d")


def _beijing_hhmm() -> str:
    bjt = dt.timezone(dt.timedelta(hours=8))
    return dt.datetime.now(bjt).strftime("%H%M")


def _clean_edition_tag(tag: str) -> str:
    raw = (tag or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._")
    return cleaned


def _bucket_name_for_origin(origin: str) -> str:
    org = (origin or "").strip().lower()
    if org.startswith("bestblogs"):
        return "bestblogs"
    if org == "x_article_search":
        return "x_article_search"
    if org == "curated_authors":
        return "curated_authors"
    return "other"


def _interleave_candidates_by_origin(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Round-robin interleave candidates across source buckets so curated authors & BestBlogs aren't starved."""
    buckets: dict[str, list[dict[str, Any]]] = {
        "x_article_search": [],
        "curated_authors": [],
        "bestblogs": [],
        "other": [],
    }
    for c in candidates:
        buckets[_bucket_name_for_origin(str(c.get("discovery_origin") or ""))].append(c)

    def _sort_key(c: dict[str, Any]) -> tuple[bool, int, int]:
        def _to_int(v: Any) -> int:
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0

        return (bool(c.get("has_article")), _to_int(c.get("bookmarks")), _to_int(c.get("views")))

    for b in buckets.values():
        b.sort(key=_sort_key, reverse=True)

    order = ["x_article_search", "curated_authors", "bestblogs", "other"]
    merged: list[dict[str, Any]] = []
    idx = 0
    while True:
        added_any = False
        for name in order:
            items = buckets[name]
            if idx < len(items):
                merged.append(items[idx])
                added_any = True
        if not added_any:
            break
        idx += 1
    return merged


def _hydrate_doc_images(doc: dict[str, Any], art_dir: Path) -> dict[str, Any]:
    """Download cover and body images directly from already-extracted doc.json without re-fetching FxTwitter."""
    assets_dir = art_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    meta = doc.get("meta") or {}
    changed = False

    cover_url = (meta.get("cover_image_url") or "").strip()
    cover_rel = (meta.get("cover_image_path") or "").strip()
    if cover_url and (not cover_rel or not (art_dir / cover_rel).is_file()):
        try:
            meta["cover_image_path"] = _download_image(cover_url, assets_dir / "cover")
            changed = True
        except Exception as exc:
            print(f"[WARN] Cover image download failed for {meta.get('tweet_id')}: {exc}", file=sys.stderr)

    img_counter = 0
    for b in doc.get("blocks") or []:
        if b.get("type") != "image":
            continue
        img_counter += 1
        img_url = (b.get("image_url") or "").strip()
        img_rel = (b.get("image_path") or "").strip()
        if img_url and (not img_rel or not (art_dir / img_rel).is_file()):
            try:
                b["image_path"] = _download_image(img_url, assets_dir / f"img_{img_counter:02d}")
                changed = True
            except Exception as exc:
                print(
                    f"[WARN] Body image #{img_counter} download failed for {meta.get('tweet_id')}: {exc}",
                    file=sys.stderr,
                )

    if changed:
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "doc.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return doc


def _assert_no_blocked_delivery(push_res: dict[str, Any], edition_id: str) -> None:
    """Raise if Feishu delivery returned blocked_unknown_state or blocked_in_flight."""
    blocked: list[str] = []
    for part in ("card", "pdf"):
        info = push_res.get(part) or {}
        reason = str(info.get("reason") or "")
        if "blocked_unknown_state" in reason or "blocked_in_flight" in reason:
            blocked.append(f"{part}:{reason}")
    if blocked:
        raise RuntimeError(f"Delivery blocked for edition {edition_id}: {', '.join(blocked)}")


def _edition_fully_sent(db: WorkflowDB, edition_id: str) -> bool:
    card_rec = db.get_delivery(edition_id, "card")
    pdf_rec = db.get_delivery(edition_id, "pdf")
    return bool(
        card_rec
        and pdf_rec
        and card_rec.get("status") == "sent"
        and pdf_rec.get("status") == "sent"
    )


def _alert_idempotency_key(edition_id: str, exc: BaseException) -> str:
    err_hash = hashlib.sha1(f"{type(exc).__name__}:{exc}".encode("utf-8")).hexdigest()[:6]
    bucket = int(time.time()) // 60
    suffix = f"err-{bucket}-{err_hash}"
    raw = f"dai-{edition_id}-{suffix}"
    if len(raw) <= 50:
        return raw
    ed_hash = hashlib.sha1(edition_id.encode("utf-8")).hexdigest()[:6]
    keep = max(0, 50 - len("dai-") - len(f"-{ed_hash}-{suffix}"))
    body = edition_id[:keep].rstrip("-")
    if body:
        return f"dai-{body}-{ed_hash}-{suffix}"[:50]
    return f"dai-{ed_hash}-{suffix}"[:50]


def _ensure_isolated_temp() -> Path:
    """Keep all process & subprocess temp files inside project runtime/temp (zero C: bloat)."""
    dirs = ensure_runtime_dirs()
    temp_dir = dirs["temp"].resolve()
    temp_str = str(temp_dir)
    os.environ["TEMP"] = temp_str
    os.environ["TMP"] = temp_str
    tempfile.tempdir = temp_str
    return temp_dir


def _find_node() -> str:
    found = shutil.which("node")
    if found:
        return found
    d_node = Path(r"D:\Codex\nodejs\current\node.exe")
    if d_node.is_file():
        return str(d_node)
    raise RuntimeError("node executable not found.")


def _sanitize_url_for_display(url: str) -> str:
    """Strip any accidental userinfo credentials from a URL before logging."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        return parsed._replace(netloc=f"***@{host}{port}").geturl()
    return raw


def _parse_markdown_text_to_blocks(
    body: str,
    start_seq: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Parse plain/markdown fallback body into Canonical IR blocks preserving code/headings/lists."""
    blocks: list[dict[str, Any]] = []
    seq = start_seq

    def next_id() -> str:
        nonlocal seq
        seq += 1
        return f"b{seq:04d}"

    text = (body or "").replace("\r\n", "\n").strip()
    if not text:
        return blocks, seq

    # Split out fenced code blocks first so inner blank lines stay intact.
    fence_re = re.compile(r"```([A-Za-z0-9_+-]*)\n(.*?)\n```", re.S)
    pos = 0
    segments: list[tuple[str, str, str]] = []  # (kind, lang, content)
    for m in fence_re.finditer(text):
        if m.start() > pos:
            segments.append(("text", "", text[pos : m.start()]))
        segments.append(("code", m.group(1).strip().lower(), m.group(2)))
        pos = m.end()
    if pos < len(text):
        segments.append(("text", "", text[pos:]))

    for kind, lang, seg in segments:
        if kind == "code":
            blocks.append(
                {
                    "id": next_id(),
                    "type": "code",
                    "code_lang": lang,
                    "text": seg,
                    "sha256": hashlib.sha256(seg.encode("utf-8")).hexdigest(),
                    "locked": True,
                }
            )
            continue

        for para in re.split(r"\n{2,}", seg.strip()):
            p = para.strip()
            if not p:
                continue
            if p in {"---", "***", "___"}:
                blocks.append({"id": next_id(), "type": "divider", "text": "", "locked": True})
                continue
            if p.startswith("### "):
                txt = p[4:].strip()
                blocks.append(
                    {"id": next_id(), "type": "h3", "text": txt, "plain_text": txt, "links": INLINE_URL_RE.findall(txt), "locked": False}
                )
            elif p.startswith("## "):
                txt = p[3:].strip()
                blocks.append(
                    {"id": next_id(), "type": "h2", "text": txt, "plain_text": txt, "links": INLINE_URL_RE.findall(txt), "locked": False}
                )
            elif p.startswith("# "):
                txt = p[2:].strip()
                blocks.append(
                    {"id": next_id(), "type": "h1", "text": txt, "plain_text": txt, "links": INLINE_URL_RE.findall(txt), "locked": False}
                )
            elif p.startswith("> "):
                txt = "\n".join(re.sub(r"^>\s?", "", ln) for ln in p.splitlines()).strip()
                blocks.append(
                    {"id": next_id(), "type": "quote", "text": txt, "plain_text": txt, "links": INLINE_URL_RE.findall(txt), "locked": False}
                )
            else:
                lines = [ln.strip() for ln in p.splitlines() if ln.strip()]
                if len(lines) >= 2 and all(re.match(r"^[-*•]\s+", ln) for ln in lines):
                    for ln in lines:
                        txt = re.sub(r"^[-*•]\s+", "", ln).strip()
                        blocks.append(
                            {"id": next_id(), "type": "ul", "text": txt, "plain_text": txt, "links": INLINE_URL_RE.findall(txt), "locked": False}
                        )
                elif len(lines) >= 2 and all(re.match(r"^\d+[.)]\s+", ln) for ln in lines):
                    for ln in lines:
                        txt = re.sub(r"^\d+[.)]\s+", "", ln).strip()
                        blocks.append(
                            {"id": next_id(), "type": "ol", "text": txt, "plain_text": txt, "links": INLINE_URL_RE.findall(txt), "locked": False}
                        )
                else:
                    blocks.append(
                        {"id": next_id(), "type": "p", "text": p, "plain_text": p, "links": INLINE_URL_RE.findall(p), "locked": False}
                    )
    return blocks, seq


def _extract_article_objects(fb: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize TwitterAPI.io get_article response into a list of 1+ article dicts."""
    if not isinstance(fb, dict):
        return []
    candidates: list[dict[str, Any]] = []
    for key in ("articles", "article", "data"):
        val = fb.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    candidates.append(item)
        elif isinstance(val, dict):
            if isinstance(val.get("articles"), list):
                candidates.extend(x for x in val["articles"] if isinstance(x, dict))
            elif isinstance(val.get("article"), dict):
                candidates.append(val["article"])
            else:
                candidates.append(val)
        if candidates:
            break
    if not candidates:
        candidates.append(fb)
    return candidates


def _twitterapi_fallback_to_ir(
    fb: dict[str, Any],
    tid: str,
    art_dir: Path,
    *,
    download_images: bool = True,
) -> dict[str, Any]:
    """Robustly parse TwitterAPI.io get_article payload (Draft.js / contents list / markdown / multi-part) into Canonical IR."""
    if not isinstance(fb, dict):
        raise RuntimeError(f"TwitterAPI.io get_article returned non-dict payload for {tid}")

    art_objs = _extract_article_objects(fb)
    primary = art_objs[0]

    # If TwitterAPI.io returned a full Draft.js content object, delegate cleanly to lossless fxtwitter_to_ir!
    if len(art_objs) == 1 and isinstance(primary.get("content"), dict) and isinstance(primary["content"].get("blocks"), list):
        author = primary.get("author") or fb.get("author") or {}
        handle = author.get("userName") or author.get("screen_name") or author.get("username") or ""
        cover_url = (
            primary.get("cover_media_img_url")
            or (primary.get("coverMedia") or {}).get("url")
            or ((primary.get("cover_media") or {}).get("media_info") or {}).get("original_img_url")
            or ""
        )
        synthetic_payload = {
            "code": 200,
            "message": "OK_TWITTERAPI_FALLBACK",
            "tweet": {
                "id": tid,
                "url": primary.get("url") or f"https://x.com/{handle or 'i'}/status/{tid}",
                "text": primary.get("preview_text") or primary.get("previewText") or "",
                "author": {
                    "name": author.get("name") or "",
                    "screen_name": handle,
                    "avatar_url": author.get("profilePicture") or author.get("avatar_url") or "",
                },
                "created_at": primary.get("createdAt") or primary.get("created_at") or "",
                "lang": primary.get("lang") or "en",
                "views": int(primary.get("viewCount") or primary.get("views") or 0),
                "likes": int(primary.get("likeCount") or primary.get("likes") or 0),
                "bookmarks": int(primary.get("bookmarkCount") or primary.get("bookmarks") or 0),
                "retweets": int(primary.get("retweetCount") or primary.get("retweets") or 0),
                "replies": int(primary.get("replyCount") or primary.get("replies") or 0),
                "article": {
                    "id": str(primary.get("id") or primary.get("article_id") or ""),
                    "title": primary.get("title") or f"X Article {tid}",
                    "cover_media": {"media_info": {"original_img_url": cover_url}} if cover_url else {},
                    "media_entities": primary.get("media_entities") or [],
                    "content": primary["content"],
                },
            },
        }
        doc = fxtwitter_to_ir(synthetic_payload, art_dir, download_images=download_images)
        (art_dir / "source_raw.json").write_text(json.dumps(fb, ensure_ascii=False, indent=2), encoding="utf-8")
        return doc

    assets_dir = art_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    author = primary.get("author") or fb.get("author") or {}
    author_name = (author.get("name") or "").strip()
    author_handle = (author.get("userName") or author.get("screen_name") or author.get("username") or "").strip().lstrip("@")
    tweet_url = (primary.get("url") or fb.get("url") or f"https://x.com/{author_handle or 'i'}/status/{tid}").strip()
    title = (primary.get("title") or f"X Article {tid}").strip()

    cover_url = (
        primary.get("cover_media_img_url")
        or (primary.get("coverMedia") or {}).get("url")
        or ((primary.get("cover_media") or {}).get("media_info") or {}).get("original_img_url")
        or ""
    ).strip()
    cover_local = ""
    if cover_url and download_images:
        try:
            cover_local = _download_image(cover_url, assets_dir / "cover")
        except Exception:
            cover_local = ""

    blocks: list[dict[str, Any]] = []
    seq = 0
    img_counter = 0

    def next_id() -> str:
        nonlocal seq
        seq += 1
        return f"b{seq:04d}"

    for part_idx, art_obj in enumerate(art_objs):
        if part_idx > 0:
            part_title = (art_obj.get("title") or "").strip()
            blocks.append({"id": next_id(), "type": "divider", "text": "", "locked": True})
            if part_title:
                blocks.append(
                    {"id": next_id(), "type": "h2", "text": part_title, "plain_text": part_title, "links": [], "locked": False}
                )

        # 1) Structured contents array (e.g. TwitterAPI.io `article.contents`)
        raw_contents = art_obj.get("contents")
        if isinstance(raw_contents, list) and raw_contents:
            for item in raw_contents:
                if isinstance(item, str):
                    parsed_blocks, seq = _parse_markdown_text_to_blocks(item, seq)
                    blocks.extend(parsed_blocks)
                    continue
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get("type") or "p").strip().lower()
                item_img = (
                    item.get("image_url")
                    or item.get("img_url")
                    or (item.get("media") or {}).get("url")
                    or ""
                ).strip()
                if item_type in {"image", "media", "photo"} or item_img:
                    img_counter += 1
                    local_rel = ""
                    if item_img and download_images:
                        try:
                            local_rel = _download_image(item_img, assets_dir / f"img_{img_counter:02d}")
                        except Exception:
                            local_rel = ""
                    blocks.append(
                        {
                            "id": next_id(),
                            "type": "image",
                            "text": "",
                            "caption": (item.get("caption") or "").strip(),
                            "image_url": item_img,
                            "image_path": local_rel,
                            "locked": True,
                        }
                    )
                    continue
                item_text = str(item.get("text") or item.get("content") or item.get("markdown") or "").strip()
                if not item_text:
                    continue
                mapped = BLOCK_TYPE_MAP.get(item_type, item_type if item_type in {"h1", "h2", "h3", "quote", "ul", "ol", "code", "p"} else "p")
                if mapped == "code":
                    blocks.append(
                        {
                            "id": next_id(),
                            "type": "code",
                            "code_lang": str(item.get("lang") or item.get("code_lang") or ""),
                            "text": item_text,
                            "sha256": hashlib.sha256(item_text.encode("utf-8")).hexdigest(),
                            "locked": True,
                        }
                    )
                elif mapped == "p" and ("\n\n" in item_text or "```" in item_text):
                    parsed_blocks, seq = _parse_markdown_text_to_blocks(item_text, seq)
                    blocks.extend(parsed_blocks)
                else:
                    blocks.append(
                        {
                            "id": next_id(),
                            "type": mapped,
                            "text": item_text,
                            "plain_text": item_text,
                            "links": INLINE_URL_RE.findall(item_text),
                            "locked": False,
                        }
                    )
            continue

        # 2) String body fields (`content`, `markdown`, `body`, `text`, `preview_text`, `previewText`)
        body_str = ""
        for field in ("content", "markdown", "body", "text", "preview_text", "previewText"):
            val = art_obj.get(field)
            if isinstance(val, str) and val.strip():
                body_str = val.strip()
                break
        if body_str:
            parsed_blocks, seq = _parse_markdown_text_to_blocks(body_str, seq)
            blocks.extend(parsed_blocks)

    if not blocks:
        err_msg = fb.get("message") or fb.get("msg") or fb.get("error") or "empty article body"
        raise RuntimeError(f"TwitterAPI.io get_article fallback produced no blocks for {tid}: {err_msg}")

    plain_concat = "\n".join(b.get("plain_text") or b.get("text") or "" for b in blocks)
    word_count = len(plain_concat.split())
    external_urls = sorted(
        {
            u
            for b in blocks
            for u in (b.get("links") or [])
            if not re.match(r"^https?://(?:x\.com|twitter\.com|t\.co)/", u, re.I)
        }
    )

    doc = {
        "schema_version": 1,
        "meta": {
            "tweet_id": tid,
            "article_id": str(primary.get("id") or primary.get("article_id") or ""),
            "source_type": "x_article",
            "url": tweet_url,
            "canonical_url": normalize_url(tweet_url),
            "title": title,
            "author_name": author_name,
            "author_handle": author_handle,
            "author_avatar": author.get("profilePicture") or author.get("avatar_url") or "",
            "published_at": primary.get("createdAt") or primary.get("created_at") or "",
            "lang": primary.get("lang") or "en",
            "metrics": {
                "views": int(primary.get("viewCount") or primary.get("views") or 0),
                "likes": int(primary.get("likeCount") or primary.get("likes") or 0),
                "bookmarks": int(primary.get("bookmarkCount") or primary.get("bookmarks") or 0),
                "retweets": int(primary.get("retweetCount") or primary.get("retweets") or 0),
                "replies": int(primary.get("replyCount") or primary.get("replies") or 0),
            },
            "cover_image_url": cover_url,
            "cover_image_path": cover_local,
            "word_count": word_count,
            "reading_minutes": max(3, round(word_count / 220)),
            "content_hash": compute_content_hash(plain_concat),
            "external_urls": external_urls,
        },
        "blocks": blocks,
    }
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "source_raw.json").write_text(json.dumps(fb, ensure_ascii=False, indent=2), encoding="utf-8")
    (art_dir / "doc.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return doc


def _is_empty_x_article_stub(doc: dict[str, Any]) -> bool:
    """Detect when FxTwitter returned HTTP 200 for a tweet pointing to x.com/i/article without body."""
    meta = doc.get("meta") or {}
    if meta.get("source_type") == "x_article" or int(meta.get("word_count") or 0) >= 50:
        return False
    combined = " ".join((b.get("plain_text") or b.get("text") or "") for b in doc.get("blocks") or [])
    return bool(ARTICLE_STUB_RE.search(combined))


def _extract_single_candidate(
    url_or_id: str,
    articles_root: Path,
    sources_cfg: dict[str, Any],
    *,
    download_images: bool = True,
) -> tuple[dict[str, Any], Path]:
    tid = parse_tweet_id(url_or_id)
    art_dir = articles_root / tid
    has_twitterapi_key = bool((os.environ.get("TWITTERAPI_IO_KEY") or "").strip())

    doc: dict[str, Any] | None = None
    try:
        raw = fetch_fxtwitter(tid)
        doc = fxtwitter_to_ir(raw, art_dir, download_images=download_images)
        # If FxTwitter returned only an x.com/i/article stub without body, try TwitterAPI.io fallback.
        if _is_empty_x_article_stub(doc) and has_twitterapi_key:
            try:
                fb = fetch_article_fallback(tid)
                doc = _twitterapi_fallback_to_ir(fb, tid, art_dir, download_images=download_images)
            except Exception as fb_err:
                print(f"[WARN] TwitterAPI.io stub fallback failed for {tid}: {fb_err}", file=sys.stderr)
    except Exception as fx_err:
        if has_twitterapi_key:
            fb = fetch_article_fallback(tid)
            doc = _twitterapi_fallback_to_ir(fb, tid, art_dir, download_images=download_images)
        else:
            raise fx_err

    assert doc is not None

    # Follow first-party external link if tweet itself is a short link-out pointer
    ext_cfg = sources_cfg.get("follow_external_links") or {}
    if (
        ext_cfg.get("enabled", True)
        and doc["meta"]["source_type"] != "x_article"
        and doc["meta"]["word_count"] < 250
        and doc["meta"].get("external_urls")
    ):
        for ext_url in doc["meta"]["external_urls"]:
            try:
                ext_doc = extract_external_article(
                    ext_url,
                    ext_cfg.get("allowed_domains") or [],
                    source_tweet_meta=doc["meta"],
                )
                if ext_doc:
                    doc = ext_doc
                    (art_dir / "doc.json").write_text(
                        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                    break
            except Exception:
                continue
    return doc, art_dir


def render_and_qa_edition(
    *,
    edition_date: str,
    articles_with_dirs: list[tuple[dict[str, Any], Path]],
    preferences: dict[str, Any],
    edition_out_dir: Path,
    sample_pages: list[int] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Build HTML, render PDF with Playwright/Chrome, and run hard QA gate."""
    _ensure_isolated_temp()
    pub_name = preferences.get("publication_name") or "每日AI研读"
    safe_pub = pub_name.replace(" ", "")
    edition_out_dir.mkdir(parents=True, exist_ok=True)
    html_path = edition_out_dir / f"{safe_pub}_{edition_date}.html"
    pdf_path = edition_out_dir / f"{safe_pub}_{edition_date}.pdf"
    qa_preview_dir = edition_out_dir / "qa_previews"

    build_edition_html(edition_date, articles_with_dirs, preferences, html_path)

    render_script = PROJECT_ROOT / "src" / "rendering" / "render_pdf.mjs"
    proc = subprocess.run(
        [_find_node(), str(render_script), str(html_path), str(pdf_path), str(RUNTIME_DIR)],
        env=child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"PDF render failed ({proc.returncode}): {proc.stderr or proc.stdout}")

    render_info: dict[str, Any] = {}
    raw_out = (proc.stdout or "").strip()
    if raw_out:
        for line in reversed(raw_out.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        render_info = parsed
                        break
                except Exception:
                    continue
    broken_images = render_info.get("broken_images") or []
    total_images = int(render_info.get("images") or 0)
    if isinstance(broken_images, list) and broken_images:
        print(
            f"[WARN] PDF render reported {len(broken_images)}/{total_images or '?'} broken image(s): {broken_images[:5]}",
            file=sys.stderr,
        )
        if total_images > 0 and len(broken_images) >= total_images:
            raise RuntimeError(
                f"All {total_images} image(s) failed to load during PDF render: {broken_images[:5]}"
            )

    qa_report = run_pdf_qa(pdf_path, render_preview_dir=qa_preview_dir, sample_pages=sample_pages)
    (edition_out_dir / "qa_report.json").write_text(
        json.dumps(qa_report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    manifest = {
        "edition_date": edition_date,
        "generated_at": utc_now_iso(),
        "pdf": pdf_path.name,
        "qa_passed": qa_report["passed"],
        "num_pages": qa_report.get("num_pages", 0),
        "articles": [
            {
                "tweet_id": d["meta"].get("tweet_id"),
                "article_id": d["meta"].get("article_id"),
                "title_zh": d["meta"].get("title_zh"),
                "title": d["meta"].get("title"),
                "author_name": d["meta"].get("author_name"),
                "author_handle": d["meta"].get("author_handle"),
                "category": d["meta"].get("category"),
                "reading_minutes": d["meta"].get("reading_minutes"),
                "url": d["meta"].get("url"),
                "article_dir": str(adir),
            }
            for d, adir in articles_with_dirs
        ],
    }
    (edition_out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not qa_report["passed"]:
        raise RuntimeError(f"PDF QA gate FAILED: {qa_report.get('errors')}")
    return pdf_path, qa_report


def _check_python_package(import_name: str, dist_name: str) -> dict[str, Any]:
    spec = importlib.util.find_spec(import_name)
    if spec is None:
        return {"available": False, "version": ""}
    try:
        ver = importlib.metadata.version(dist_name)
    except Exception:
        ver = "installed"
    return {"available": True, "version": ver}


def _check_node_and_playwright() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    node_info: dict[str, Any] = {"available": False, "path": "", "version": ""}
    pw_info: dict[str, Any] = {"available": False, "resolved_from": ""}
    chrome_info: dict[str, Any] = {"available": False, "source": "", "path": ""}

    node_bin = ""
    try:
        node_bin = _find_node()
        proc = subprocess.run(
            [node_bin, "--version"],
            env=child_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
        node_info = {
            "available": proc.returncode == 0,
            "path": node_bin,
            "version": (proc.stdout or "").strip(),
        }
    except Exception as exc:
        node_info = {"available": False, "path": "", "version": "", "error": str(exc)}

    if node_info["available"] and node_bin:
        probe = (
            "const candidates=['playwright','D:/Codex/npm-global/node_modules/playwright'];"
            "for (const c of candidates) { try { require.resolve(c); console.log(c); process.exit(0); } catch {} }"
            "process.exit(1);"
        )
        try:
            proc = subprocess.run(
                [node_bin, "-e", probe],
                cwd=str(PROJECT_ROOT),
                env=child_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
            if proc.returncode == 0:
                pw_info = {"available": True, "resolved_from": (proc.stdout or "").strip()}
        except Exception:
            pass

    env_chrome = (os.environ.get("CHROME_EXECUTABLE_PATH") or "").strip()
    win_chrome = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if env_chrome and Path(env_chrome).is_file():
        chrome_info = {"available": True, "source": "env:CHROME_EXECUTABLE_PATH", "path": env_chrome}
    elif sys.platform == "win32" and win_chrome.is_file():
        chrome_info = {"available": True, "source": "windows_system_chrome", "path": str(win_chrome)}
    else:
        linux_bin = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
        if linux_bin:
            chrome_info = {"available": True, "source": "system_path", "path": linux_bin}
        elif pw_info["available"]:
            chrome_info = {"available": True, "source": "playwright_managed_chromium", "path": ""}

    return node_info, pw_info, chrome_info


def cmd_check_env(args: argparse.Namespace) -> int:
    """Inspect env vars (never printing secrets), runtime temp isolation, local deps, and active modes."""
    temp_dir = _ensure_isolated_temp()
    cfgs = load_all_configs()
    prefs = cfgs["preferences"]
    layout_cfg = prefs.get("layout") or {}
    trans_cfg = prefs.get("translation") or {}

    has_openai = bool((os.environ.get("OPENAI_API_KEY") or "").strip())
    has_gemini = bool((os.environ.get("GEMINI_API_KEY") or "").strip())
    has_review_key = bool((os.environ.get("REVIEW_API_KEY") or "").strip())
    has_twitterapi = bool((os.environ.get("TWITTERAPI_IO_KEY") or "").strip())
    has_feishu_app_id = bool((os.environ.get("FEISHU_APP_ID") or "").strip())
    has_feishu_app_secret = bool((os.environ.get("FEISHU_APP_SECRET") or "").strip())
    has_feishu_open_id = bool((os.environ.get("FEISHU_OPEN_ID") or "").strip())

    feishu_mode = resolve_feishu_mode()
    discovery_mode = "twitterapi_io+bestblogs" if has_twitterapi else "bestblogs_fallback"
    daily_max = int(prefs.get("daily_article_max", 1))
    edition_mode = "single_article_monograph" if daily_max == 1 else "multi_article_digest"
    effective_openai_model = (os.environ.get("OPENAI_MODEL") or "gpt-4.1").strip()
    effective_openai_base = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip()
    reviewer_cfg = resolve_review_config(
        translator_model=effective_openai_model,
        translator_api_key="configured" if has_openai else "",
        translator_base_url=effective_openai_base,
    )
    reviewer_mode = f"{reviewer_cfg['provider']} ({reviewer_cfg['model']}, {reviewer_cfg['scope']})"

    py_pkgs = {
        "pdfplumber": _check_python_package("pdfplumber", "pdfplumber"),
        "pypdf": _check_python_package("pypdf", "pypdf"),
        "pypdfium2": _check_python_package("pypdfium2", "pypdfium2"),
        "pillow": _check_python_package("PIL", "pillow"),
    }
    node_info, pw_info, chrome_info = _check_node_and_playwright()
    lark_bin = shutil.which("lark-cli") or ""
    lark_info = {"available": bool(lark_bin), "path": lark_bin}

    active_temp = Path(tempfile.gettempdir()).resolve()
    try:
        temp_isolated = active_temp == temp_dir or RUNTIME_DIR.resolve() in active_temp.parents
    except Exception:
        temp_isolated = False

    local_render_qa_ready = (
        all(p["available"] for p in py_pkgs.values())
        and node_info["available"]
        and pw_info["available"]
        and chrome_info["available"]
    )
    dry_run_ready = local_render_qa_ready and has_openai
    feishu_ready = (
        (has_feishu_app_id and has_feishu_app_secret and has_feishu_open_id)
        if feishu_mode == "cloud_api"
        else (lark_info["available"] and has_feishu_open_id)
    )
    full_run_ready = dry_run_ready and feishu_ready

    warnings: list[str] = []
    if not has_twitterapi:
        warnings.append("TWITTERAPI_IO_KEY is not set; `run` will gracefully fall back to free BestBlogs RSS + quote unwrapping.")
    if not has_openai:
        warnings.append("OPENAI_API_KEY is not set; OpenAI scoring and translation require this secret.")
    if not has_feishu_open_id:
        warnings.append("FEISHU_OPEN_ID is not set; Feishu delivery requires target open_id.")
    if feishu_mode == "cloud_api" and not (has_feishu_app_id and has_feishu_app_secret):
        warnings.append("FEISHU_DELIVERY_MODE=cloud_api requires both FEISHU_APP_ID and FEISHU_APP_SECRET.")
    if feishu_mode == "lark_cli" and not lark_info["available"]:
        warnings.append("FEISHU_DELIVERY_MODE resolved to lark_cli, but `lark-cli` is not installed in PATH.")
    if not local_render_qa_ready:
        warnings.append("PDF render/QA dependencies are incomplete (check python_packages, node, playwright, chrome_or_chromium).")

    report = {
        "ok": True,
        "platform": {
            "os": sys.platform,
            "python_executable": sys.executable,
            "python_version": sys.version.split()[0],
            "project_root": str(PROJECT_ROOT),
        },
        "runtime": {
            "temp_dir": str(temp_dir),
            "temp_dir_exists": temp_dir.is_dir(),
            "active_tempdir": str(active_temp),
            "temp_isolated": temp_isolated,
            "sqlite_db": str(DATA_DIR / "daily-ai.sqlite"),
            "ledger_path": str(STATE_DIR / "ledger.json"),
            "ledger_exists": (STATE_DIR / "ledger.json").is_file(),
        },
        "config": {
            "daily_article_min": int(prefs.get("daily_article_min", 1)),
            "daily_article_max": daily_max,
            "min_quality_score": prefs.get("min_quality_score", 80),
            "include_executive_brief": bool(layout_cfg.get("include_executive_brief", False)),
            "include_daily_review_questions": bool(layout_cfg.get("include_daily_review_questions", False)),
            "semantic_review": bool(trans_cfg.get("semantic_review", True)),
            "weekly_category_targets": prefs.get("weekly_category_targets") or {},
        },
        "env": {
            "OPENAI_API_KEY": {"configured": has_openai, "required": True},
            "OPENAI_BASE_URL": {
                "configured": bool((os.environ.get("OPENAI_BASE_URL") or "").strip()),
                "effective": _sanitize_url_for_display(os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"),
            },
            "OPENAI_MODEL": {
                "configured": bool((os.environ.get("OPENAI_MODEL") or "").strip()),
                "effective": (os.environ.get("OPENAI_MODEL") or "gpt-4.1").strip(),
            },
            "OPENAI_SCREEN_MODEL": {
                "configured": bool((os.environ.get("OPENAI_SCREEN_MODEL") or "").strip()),
                "effective": (os.environ.get("OPENAI_SCREEN_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4.1-mini").strip(),
            },
            "GEMINI_API_KEY": {
                "configured": has_gemini,
                "required": False,
                "role": "full_article_fluency_reviewer",
            },
            "GEMINI_REVIEW_MODEL": {
                "configured": bool((os.environ.get("GEMINI_REVIEW_MODEL") or "").strip()),
                "effective": (os.environ.get("GEMINI_REVIEW_MODEL") or os.environ.get("REVIEW_MODEL") or "gemini-4-hydrogen").strip(),
            },
            "REVIEW_API_KEY": {
                "configured": has_review_key,
                "required": False,
                "role": "optional_openai_compat_reviewer",
            },
            "TWITTERAPI_IO_KEY": {
                "configured": has_twitterapi,
                "required": False,
                "fallback": "bestblogs_rss",
            },
            "FEISHU_APP_ID": {"configured": has_feishu_app_id, "required_for": "cloud_api"},
            "FEISHU_APP_SECRET": {"configured": has_feishu_app_secret, "required_for": "cloud_api"},
            "FEISHU_OPEN_ID": {"configured": has_feishu_open_id, "required_for": "feishu_delivery"},
            "FEISHU_DELIVERY_MODE": {
                "configured": bool((os.environ.get("FEISHU_DELIVERY_MODE") or "").strip()),
                "effective": feishu_mode,
            },
        },
        "modes": {
            "edition_mode": edition_mode,
            "discovery_mode": discovery_mode,
            "translation_reviewer_mode": reviewer_mode,
            "feishu_delivery_mode": feishu_mode,
        },
        "dependencies": {
            "python_packages": py_pkgs,
            "node": node_info,
            "playwright": pw_info,
            "chrome_or_chromium": chrome_info,
            "lark_cli": lark_info,
        },
        "readiness": {
            "local_render_qa_ready": local_render_qa_ready,
            "dry_run_ready": dry_run_ready,
            "feishu_ready": feishu_ready,
            "full_run_ready": full_run_ready,
            "warnings": warnings,
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.strict and not full_run_ready:
        return 1
    return 0


def cmd_extract_only(args: argparse.Namespace) -> int:
    _ensure_isolated_temp()
    cfgs = load_all_configs()
    edition_date = args.date or beijing_today()
    articles_root = DATA_DIR / "articles" / edition_date
    out = []
    for u in args.urls:
        doc, adir = _extract_single_candidate(u, articles_root, cfgs["sources"])
        out.append(
            {
                "tweet_id": doc["meta"]["tweet_id"],
                "title": doc["meta"]["title"],
                "blocks": len(doc["blocks"]),
                "words": doc["meta"]["word_count"],
                "cover": doc["meta"]["cover_image_path"],
                "images": sum(1 for b in doc["blocks"] if b["type"] == "image"),
                "codes": sum(1 for b in doc["blocks"] if b["type"] == "code"),
                "dir": str(adir),
            }
        )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_render_edition(args: argparse.Namespace) -> int:
    _ensure_isolated_temp()
    cfgs = load_all_configs()
    edition_date = args.date or beijing_today()
    articles_with_dirs: list[tuple[dict[str, Any], Path]] = []
    for raw_dir in args.article_dirs:
        adir = Path(raw_dir).resolve()
        src_doc = json.loads((adir / "doc.json").read_text(encoding="utf-8"))
        tr_doc = json.loads((adir / "translated_doc.json").read_text(encoding="utf-8"))
        errs = validate_translated_doc(src_doc, tr_doc, article_dir=adir)
        if errs:
            raise RuntimeError(f"Structural diff validation failed for {adir.name}: {errs[:10]}")
        articles_with_dirs.append((tr_doc, adir))

    edition_out_dir = OUTPUT_DIR / edition_date[:7] / edition_date
    sample_pages = [int(x) for x in args.sample_pages.split(",") if x.strip()] if args.sample_pages else None
    pdf_path, qa_report = render_and_qa_edition(
        edition_date=edition_date,
        articles_with_dirs=articles_with_dirs,
        preferences=cfgs["preferences"],
        edition_out_dir=edition_out_dir,
        sample_pages=sample_pages,
    )
    print(
        json.dumps(
            {
                "ok": True,
                "pdf": str(pdf_path),
                "bytes": qa_report["bytes"],
                "num_pages": qa_report["num_pages"],
                "total_cjk": qa_report["total_cjk"],
                "warnings": qa_report["warnings"],
                "rendered_pngs": qa_report["rendered_pngs"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    _ensure_isolated_temp()
    load_all_configs()
    edition_dir = Path(args.edition_dir).resolve()
    manifest = json.loads((edition_dir / "manifest.json").read_text(encoding="utf-8"))
    if not manifest.get("qa_passed"):
        raise RuntimeError("Refusing to push an edition whose QA gate has not passed.")
    edition_date = manifest["edition_date"]
    edition_id = f"{edition_date}-{args.edition_tag}" if args.edition_tag else edition_date
    pdf_path = edition_dir / manifest["pdf"]

    articles: list[dict[str, Any]] = []
    for entry in manifest["articles"]:
        tr_path = Path(entry["article_dir"]) / "translated_doc.json"
        if tr_path.is_file():
            articles.append(json.loads(tr_path.read_text(encoding="utf-8")))
        else:
            articles.append({"meta": entry, "executive_brief": {}})

    db = WorkflowDB(DATA_DIR / "daily-ai.sqlite")
    ledger_path = STATE_DIR / "ledger.json"
    try:
        db.import_ledger(ledger_path)
        res = push_edition_to_feishu(
            db=db,
            edition_id=edition_id,
            edition_date=edition_date,
            articles=articles,
            pdf_path=pdf_path,
            open_id=args.open_id,
            dry_run=args.dry_run,
        )
        if not args.dry_run:
            _assert_no_blocked_delivery(res, edition_id)
            if _edition_fully_sent(db, edition_id):
                for a in articles:
                    m = a["meta"]
                    db.record_article(
                        tweet_id=m.get("tweet_id") or "",
                        article_id=m.get("article_id") or "",
                        url=m.get("url") or "",
                        content_hash=m.get("content_hash") or "",
                        title=m.get("title") or "",
                        author_handle=m.get("author_handle") or "",
                        category=m.get("category") or "frontier",
                        score=float((a.get("editorial") or {}).get("score") or 90),
                        status="delivered",
                        edition_id=edition_id,
                        published_at=m.get("published_at") or "",
                    )
            db.export_ledger(ledger_path)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    finally:
        db.close()
    return 0


def cmd_delivery_reset(args: argparse.Namespace) -> int:
    """Safely reset unknown/sending delivery state to failed so manual retry can proceed."""
    _ensure_isolated_temp()
    load_all_configs()
    db = WorkflowDB(DATA_DIR / "daily-ai.sqlite")
    ledger_path = STATE_DIR / "ledger.json"
    try:
        db.import_ledger(ledger_path)
        changed = db.reset_delivery(args.edition_id, part=args.part)
        db.export_ledger(ledger_path)
        print(
            json.dumps(
                {
                    "ok": True,
                    "edition_id": args.edition_id,
                    "part": args.part or "all",
                    "rows_reset": changed,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        db.close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Full end-to-end daily cloud run: discover -> dedup -> extract -> rank -> translate -> PDF -> QA -> Feishu."""
    _ensure_isolated_temp()
    cfgs = load_all_configs()
    sources_cfg = cfgs["sources"]
    prefs = cfgs["preferences"]
    glossary = cfgs["glossary"]

    edition_date = args.date or beijing_today()
    edition_tag = _clean_edition_tag(getattr(args, "edition_tag", "") or "")
    edition_id = f"{edition_date}-{edition_tag}" if edition_tag else edition_date
    run_id = f"run-{edition_date}-{dt.datetime.now(dt.timezone.utc).strftime('%H%M%S')}"
    started = utc_now_iso()

    db = WorkflowDB(DATA_DIR / "daily-ai.sqlite")
    ledger_path = STATE_DIR / "ledger.json"

    try:
        db.import_ledger(ledger_path)

        # Guard automatic scheduled runs before burning discovery/translation quota.
        if not args.urls and not args.dry_run:
            card_rec = db.get_delivery(edition_id, "card")
            pdf_rec = db.get_delivery(edition_id, "pdf")
            for part_name, rec in (("card", card_rec), ("pdf", pdf_rec)):
                if rec and rec.get("status") in {"unknown", "sending"}:
                    raise RuntimeError(
                        f"Refusing automatic run for {edition_id}: {part_name} delivery is in "
                        f"'{rec.get('status')}' state. Verify Feishu and run delivery-reset if needed."
                    )
            if (
                card_rec
                and pdf_rec
                and card_rec.get("status") == "sent"
                and pdf_rec.get("status") == "sent"
            ):
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "status": "already_delivered_today",
                            "edition_id": edition_id,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
        elif args.urls and not edition_tag and db.has_any_delivery(edition_id):
            base_tag = f"extra-{_beijing_hhmm()}"
            candidate_id = f"{edition_date}-{base_tag}"
            suffix_idx = 2
            while db.has_any_delivery(candidate_id):
                candidate_id = f"{edition_date}-{base_tag}-{suffix_idx}"
                suffix_idx += 1
            edition_id = candidate_id
            print(
                f"[INFO] Manual add-on detected existing deliveries for {edition_date}; using edition_id={edition_id}",
                file=sys.stderr,
            )

        # 1. Discover candidates (explicit URLs override OR TwitterAPI.io + BestBlogs OR BestBlogs graceful fallback)
        candidates: list[dict[str, Any]] = []
        discovery_warnings: list[str] = []
        discovery_mode = "manual_override"

        if args.urls:
            for u in args.urls:
                candidates.append({"tweet_id": parse_tweet_id(u), "url": u, "discovery_origin": "manual_override"})
        else:
            has_twitterapi_key = bool((os.environ.get("TWITTERAPI_IO_KEY") or "").strip())
            if has_twitterapi_key:
                discovery_mode = "twitterapi_io+bestblogs"
                try:
                    tw_cands = discover_via_twitterapi_io(sources_cfg)
                    # Expand lookback window once if initial window yields zero candidates
                    init_hours = int((sources_cfg.get("author_search_options") or {}).get("lookback_hours") or 36)
                    fb_hours = int(prefs.get("fallback_lookback_hours") or 48)
                    if not tw_cands and fb_hours > init_hours:
                        tw_cands = discover_via_twitterapi_io(sources_cfg, lookback_hours=fb_hours)
                    candidates.extend(tw_cands)
                except Exception as tw_err:
                    warn = f"TwitterAPI.io discovery failed ({tw_err}); falling back to BestBlogs RSS."
                    discovery_warnings.append(warn)
                    discovery_mode = "bestblogs_fallback_after_error"
                    print(f"[WARN] {warn}", file=sys.stderr)
                candidates.extend(discover_via_bestblogs(sources_cfg, force=(discovery_mode != "twitterapi_io+bestblogs")))
            else:
                discovery_mode = "bestblogs_fallback"
                warn = "TWITTERAPI_IO_KEY is not configured; falling back to free BestBlogs RSS + quote-chain discovery."
                discovery_warnings.append(warn)
                print(f"[WARN] {warn}", file=sys.stderr)
                candidates.extend(discover_via_bestblogs(sources_cfg, force=True))

        # Deduplicate raw candidate IDs and interleave across discovery buckets to prevent starvation
        uniq: dict[str, dict[str, Any]] = {}
        for c in candidates:
            tid = c.get("tweet_id")
            if tid and tid not in uniq:
                uniq[tid] = c
        cand_list = list(uniq.values())
        if not args.urls:
            cand_list = _interleave_candidates_by_origin(cand_list)

        # 2. Extract (text-only first for speed) + L1/L2/L3 dedup + rule prefilter
        articles_root = DATA_DIR / "articles" / edition_date
        extracted: list[tuple[dict[str, Any], Path]] = []
        dedup_skipped = 0
        extract_errors = 0
        prefilter_rejected: dict[str, int] = {}
        dl_during_extract = bool(args.urls)
        max_pool = 10

        for c in cand_list:
            if db.check_duplicate(tweet_id=c["tweet_id"], url=c.get("url") or ""):
                dedup_skipped += 1
                continue
            try:
                doc, adir = _extract_single_candidate(
                    c["tweet_id"], articles_root, sources_cfg, download_images=dl_during_extract
                )
            except Exception as ext_err:
                extract_errors += 1
                print(f"[WARN] Extract failed for {c['tweet_id']}: {ext_err}", file=sys.stderr)
                continue
            m = doc["meta"]
            if db.check_duplicate(
                tweet_id=m["tweet_id"],
                article_id=m["article_id"],
                url=m["url"],
                content_hash=m["content_hash"],
            ):
                dedup_skipped += 1
                continue
            ok, reason = rule_prefilter(doc)
            if ok:
                extracted.append((doc, adir))
            else:
                rk = reason.split("(")[0]
                prefilter_rejected[rk] = prefilter_rejected.get(rk, 0) + 1
            if not args.urls and len(extracted) >= max_pool:
                break

        print(
            f"[INFO] Funnel: discovered={len(cand_list)} dedup_skipped={dedup_skipped} "
            f"extract_errors={extract_errors} prefilter_pass={len(extracted)} rejected={prefilter_rejected}",
            file=sys.stderr,
        )

        # 3. Rank with OpenAI (skip ranking if explicit manual URLs were passed)
        if args.urls:
            selected_pairs = extracted
        else:
            dir_by_tid = {d["meta"]["tweet_id"]: adir for d, adir in extracted}
            recent = db.recent_delivered_summaries(days=14)
            selected_docs = score_candidates_with_openai(
                [d for d, _ in extracted], recent, prefs
            )
            selected_pairs = []
            for d in selected_docs:
                tid = d["meta"]["tweet_id"]
                editorial = d.get("editorial")
                adir = dir_by_tid[tid]
                # Download images ONLY for the winning selected article(s) without re-fetching FxTwitter
                full_doc = _hydrate_doc_images(d, adir)
                if editorial:
                    full_doc["editorial"] = editorial
                selected_pairs.append((full_doc, adir))

        if not selected_pairs:
            db.log_run(
                run_id=run_id,
                started_at=started,
                status="empty_no_qualifying_articles",
                discovered_count=len(cand_list),
                selected_count=0,
                edition_id=edition_id,
                notes=f"mode={discovery_mode}; No articles passed deduplication and quality threshold.",
            )
            if not args.dry_run:
                db.export_ledger(ledger_path)
            if prefs.get("delivery", {}).get("send_empty_notice", True) and not args.dry_run:
                send_feishu_notice(
                    f"每日 AI 研读｜{edition_date}（今日无达标深文）",
                    f"今日扫描了 {len(cand_list)} 条候选内容，经去重与质量评分后暂无达到 {prefs.get('min_quality_score', 80)} 分门槛的新长文，按宁缺毋滥原则今日停发。",
                    idempotency_key=f"dai-{edition_id}-empty",
                )
            print(
                json.dumps(
                    {
                        "ok": True,
                        "status": "empty",
                        "discovery_mode": discovery_mode,
                        "discovered": len(cand_list),
                        "warnings": discovery_warnings,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        # 4. Translate selected articles via OpenAI with block-locked validation
        translated_pairs: list[tuple[dict[str, Any], Path]] = []
        for doc, adir in selected_pairs:
            tr_doc = translate_article_with_openai(doc, glossary, prefs, article_dir=adir)
            translated_pairs.append((tr_doc, adir))

        # 5. Render PDF + Hard QA gate
        edition_out_dir = OUTPUT_DIR / edition_date[:7] / edition_id
        pdf_path, qa_report = render_and_qa_edition(
            edition_date=edition_date,
            articles_with_dirs=translated_pairs,
            preferences=prefs,
            edition_out_dir=edition_out_dir,
        )

        # 6. Push to Feishu
        push_res = push_edition_to_feishu(
            db=db,
            edition_id=edition_id,
            edition_date=edition_date,
            articles=[d for d, _ in translated_pairs],
            pdf_path=pdf_path,
            dry_run=args.dry_run,
        )

        if not args.dry_run:
            _assert_no_blocked_delivery(push_res, edition_id)
            if _edition_fully_sent(db, edition_id):
                for d, _ in translated_pairs:
                    m = d["meta"]
                    db.record_article(
                        tweet_id=m.get("tweet_id") or "",
                        article_id=m.get("article_id") or "",
                        url=m.get("url") or "",
                        content_hash=m.get("content_hash") or "",
                        title=m.get("title") or "",
                        author_handle=m.get("author_handle") or "",
                        category=m.get("category") or "frontier",
                        score=float((d.get("editorial") or {}).get("score") or 90),
                        status="delivered",
                        edition_id=edition_id,
                        published_at=m.get("published_at") or "",
                    )
        db.log_run(
            run_id=run_id,
            started_at=started,
            status="success" if not args.dry_run else "dry_run_success",
            discovered_count=len(cand_list),
            selected_count=len(translated_pairs),
            edition_id=edition_id,
            notes=f"mode={discovery_mode}, pages={qa_report['num_pages']}, bytes={qa_report['bytes']}",
        )
        if not args.dry_run:
            db.export_ledger(ledger_path)
        print(
            json.dumps(
                {
                    "ok": True,
                    "edition_id": edition_id,
                    "discovery_mode": discovery_mode,
                    "warnings": discovery_warnings,
                    "pdf": str(pdf_path),
                    "qa": qa_report["passed"],
                    "push": push_res,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except Exception as exc:
        db.log_run(
            run_id=run_id,
            started_at=started,
            status="error",
            edition_id=edition_id,
            notes=str(exc)[:500],
        )
        if not args.dry_run:
            db.export_ledger(ledger_path)
        if prefs.get("delivery", {}).get("send_error_alert", True) and not args.dry_run:
            try:
                send_feishu_notice(
                    f"每日 AI 研读｜{edition_date} 运行告警",
                    f"今日工作流运行异常，已阻断推送，请检查日志：\n```\n{str(exc)[:400]}\n```",
                    idempotency_key=_alert_idempotency_key(edition_id, exc),
                )
            except Exception:
                pass
        raise
    finally:
        db.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="daily-ai-learning", description="Daily AI X-Article Learning Workflow CLI")
    sub = p.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check-env", help="Check environment variables (masked), local deps, temp isolation, and modes")
    p_check.add_argument("--strict", action="store_true", help="Exit non-zero if full_run_ready is false")
    p_check.set_defaults(func=cmd_check_env)

    p_run = sub.add_parser("run", help="Full daily workflow (discover -> rank -> translate -> PDF -> QA -> Feishu)")
    p_run.add_argument("--date", default="", help="Edition date YYYY-MM-DD (default: Beijing today)")
    p_run.add_argument("--edition-tag", default="", help="Optional suffix tag for edition_id (e.g. extra-1430)")
    p_run.add_argument("--urls", nargs="*", default=[], help="Optional explicit X URLs/IDs to bypass discovery")
    p_run.add_argument("--dry-run", action="store_true", help="Build & QA PDF without sending Feishu messages")
    p_run.set_defaults(func=cmd_run)

    p_ext = sub.add_parser("extract", help="Extract X Articles into Canonical IR doc.json + local assets/")
    p_ext.add_argument("--date", default="", help="Edition date YYYY-MM-DD")
    p_ext.add_argument("--urls", nargs="+", required=True, help="X URLs or tweet IDs")
    p_ext.set_defaults(func=cmd_extract_only)

    p_ren = sub.add_parser("render-edition", help="Validate translated_doc.json files, render PDF, and run QA gate")
    p_ren.add_argument("--date", default="", help="Edition date YYYY-MM-DD")
    p_ren.add_argument("--article-dirs", nargs="+", required=True, help="Article folders containing doc.json & translated_doc.json")
    p_ren.add_argument("--sample-pages", default="", help="Comma-separated 1-based page numbers for PNG previews")
    p_ren.set_defaults(func=cmd_render_edition)

    p_push = sub.add_parser("push", help="Idempotently push a QA-passed edition to Feishu Bot")
    p_push.add_argument("--edition-dir", required=True, help="Output edition folder with manifest.json & PDF")
    p_push.add_argument("--edition-tag", default="", help="Optional suffix tag for edition_id")
    p_push.add_argument("--open-id", default="", help="Override FEISHU_OPEN_ID")
    p_push.add_argument("--dry-run", action="store_true", help="Print payload without sending")
    p_push.set_defaults(func=cmd_push)

    p_rst = sub.add_parser("delivery-reset", help="Reset non-sent (unknown/sending) delivery rows to failed for retry")
    p_rst.add_argument("--edition-id", required=True, help="Target edition_id (e.g. 2026-12-21)")
    p_rst.add_argument("--part", choices=["card", "pdf", "all"], default="all", help="Delivery part to reset")
    p_rst.set_defaults(func=cmd_delivery_reset)

    return p


def main(argv: list[str] | None = None) -> int:
    _ensure_isolated_temp()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
