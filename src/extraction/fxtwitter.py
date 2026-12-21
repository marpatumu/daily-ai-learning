"""Lossless X Article & Note Tweet extractor via public FxTwitter JSON API."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from src.storage.db import compute_content_hash, normalize_url

USER_AGENT = "daily-ai-learning/1.0 (+https://github.com)"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
NON_CJK_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’_-][A-Za-z0-9]+)*")


def estimate_word_count(text: str) -> int:
    """Count English words plus CJK characters normalized by 1.6 for Chinese long-form compatibility."""
    if not text:
        return 0
    cjk_count = len(CJK_CHAR_RE.findall(text))
    if cjk_count == 0:
        return len(text.split())
    stripped = CJK_CHAR_RE.sub(" ", text)
    en_words = len(NON_CJK_WORD_RE.findall(stripped))
    return en_words + round(cjk_count / 1.6)

BLOCK_TYPE_MAP = {
    "header-one": "h1",
    "header-two": "h2",
    "header-three": "h3",
    "blockquote": "quote",
    "unordered-list-item": "ul",
    "ordered-list-item": "ol",
    "code-block": "code",
    "unstyled": "p",
}


def parse_tweet_id(url_or_id: str) -> str:
    raw = (url_or_id or "").strip()
    if raw.isdigit():
        return raw
    m = re.search(r"/status/(\d+)", raw)
    if m:
        return m.group(1)
    raise ValueError(f"Cannot extract tweet ID from: {url_or_id!r}")


def fetch_fxtwitter(url_or_id: str, timeout: int = 25, *, max_retries: int = 2) -> dict[str, Any]:
    tweet_id = parse_tweet_id(url_or_id)
    api_url = f"https://api.fxtwitter.com/i/status/{tweet_id}"
    last_exc: Exception | None = None
    data: dict[str, Any] | None = None
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(api_url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in RETRYABLE_HTTP_CODES and attempt < max_retries:
                time.sleep(1.2 * (2**attempt))
                continue
            raise RuntimeError(f"FxTwitter HTTP {exc.code} for {tweet_id}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(1.2 * (2**attempt))
                continue
            raise RuntimeError(f"FxTwitter network error for {tweet_id}: {exc}") from exc
    if data is None:
        raise RuntimeError(f"FxTwitter failed for {tweet_id}: {last_exc}")
    if data.get("code") != 200 or "tweet" not in data:
        raise RuntimeError(f"FxTwitter failed for {tweet_id}: {data.get('code')} {data.get('message')}")
    return data


def _utf16_offset_to_py_index(text: str) -> list[int]:
    """Build lookup mapping UTF-16 code-unit offset -> Python str index."""
    mapping: list[int] = []
    for idx, ch in enumerate(text):
        units = len(ch.encode("utf-16-le")) // 2
        for _ in range(units):
            mapping.append(idx)
    mapping.append(len(text))
    return mapping


def _resolve_entity_map(raw_em: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw_em, dict):
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw_em.items():
            out[str(k)] = v.get("value", v) if isinstance(v, dict) else {}
        return out
    if isinstance(raw_em, list):
        out = {}
        for item in raw_em:
            if isinstance(item, dict) and "key" in item:
                out[str(item["key"])] = item.get("value", {})
        return out
    return {}


def _apply_draftjs_inline_formatting(
    text: str,
    inline_style_ranges: list[dict[str, Any]],
    entity_ranges: list[dict[str, Any]],
    entity_map: dict[str, dict[str, Any]],
) -> tuple[str, list[str]]:
    """Convert Draft.js inline styles (Bold/Italic/Code) & LINK entities into Markdown text."""
    if not text:
        return "", []
    u16 = _utf16_offset_to_py_index(text)
    max_u16 = len(u16) - 1

    def to_py(off: int) -> int:
        clamped = max(0, min(off, max_u16))
        return u16[clamped]

    # Collect clean non-overlapping intervals; prioritize LINK over Bold/Italic nesting neatly.
    links_found: list[str] = []
    spans: list[tuple[int, int, str, str]] = []  # (start, end, kind, payload)

    for er in entity_ranges or []:
        ent = entity_map.get(str(er.get("key")), {})
        if ent.get("type") == "LINK":
            url = (ent.get("data") or {}).get("url", "").strip()
            s = to_py(int(er.get("offset", 0)))
            e = to_py(int(er.get("offset", 0)) + int(er.get("length", 0)))
            if url and e > s:
                links_found.append(url)
                spans.append((s, e, "LINK", url))

    for sr in inline_style_ranges or []:
        style = str(sr.get("style", "")).lower()
        if style not in {"bold", "italic", "code"}:
            continue
        s = to_py(int(sr.get("offset", 0)))
        e = to_py(int(sr.get("offset", 0)) + int(sr.get("length", 0)))
        if e > s:
            spans.append((s, e, style.upper(), ""))

    if not spans:
        return text, links_found

    # Partition text at every boundary point so overlapping Bold+Link never corrupts markdown.
    cuts = sorted({0, len(text), *[s for s, _, _, _ in spans], *[e for _, e, _, _ in spans]})
    raw_runs: list[tuple[str, bool, bool, bool, str]] = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        seg = text[a:b]
        if not seg:
            continue
        active_bold = any(k == "BOLD" and s <= a and e >= b for s, e, k, _ in spans)
        active_italic = any(k == "ITALIC" and s <= a and e >= b for s, e, k, _ in spans)
        active_code = any(k == "CODE" and s <= a and e >= b for s, e, k, _ in spans)
        active_links = [p for s, e, k, p in spans if k == "LINK" and s <= a and e >= b]
        link_url = active_links[0] if active_links else ""
        style_key = (active_bold, active_italic, active_code, link_url)
        if raw_runs and raw_runs[-1][1:] == style_key:
            prev_seg = raw_runs[-1][0]
            raw_runs[-1] = (prev_seg + seg, *style_key)
        else:
            raw_runs.append((seg, *style_key))

    out_parts: list[str] = []
    prev_plain_bold_end = False
    for seg, active_bold, active_italic, active_code, link_url in raw_runs:
        # Preserve leading/trailing whitespace outside markdown markers to avoid broken ** text **.
        lead = seg[: len(seg) - len(seg.lstrip())]
        trail = seg[len(seg.rstrip()) :]
        core = seg.strip()
        if core:
            is_plain_bold_only = active_bold and not active_italic and not active_code and not link_url
            if active_code:
                core = f"`{core}`"
            else:
                if active_bold:
                    core = f"**{core}**"
                if active_italic:
                    core = f"*{core}*"
            if link_url:
                core = f"[{core}]({link_url})"
            # Safely merge immediately adjacent synthetic bold-only spans (**a** + **b** -> **ab**)
            # without touching *** or literal **** inside body text.
            if (
                is_plain_bold_only
                and prev_plain_bold_end
                and not lead
                and out_parts
                and out_parts[-1].endswith("**")
            ):
                out_parts[-1] = out_parts[-1][:-2] + core[2:] + trail
            else:
                out_parts.append(f"{lead}{core}{trail}")
            prev_plain_bold_end = is_plain_bold_only and not trail
        else:
            out_parts.append(seg)
            prev_plain_bold_end = False

    rendered = "".join(out_parts)
    return rendered, links_found


def _download_image(url: str, target_stem: Path, timeout: int = 25) -> str:
    """Download image locally and return relative POSIX path under article dir."""
    if not url:
        return ""
    ext = Path(url.split("?")[0]).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        ext = ".jpg"
    dest = target_stem.with_suffix(ext)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_file() or dest.stat().st_size == 0:
        for attempt in range(2):
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if not ctype.startswith("image/"):
                        raise ValueError(f"Unexpected non-image Content-Type {ctype!r} for {url}")
                    guessed = mimetypes.guess_extension(ctype) if ctype else None
                    if guessed in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".jpe"} and ext == ".jpg":
                        dest = target_stem.with_suffix(".jpg" if guessed == ".jpe" else guessed)
                    dest.write_bytes(resp.read())
                break
            except (urllib.error.URLError, TimeoutError):
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                raise
    return f"assets/{dest.name}"


def _parse_fenced_markdown(md_text: str) -> tuple[str, str]:
    """Extract (lang, code_body) from Draft.js MARKDOWN atomic block."""
    raw = (md_text or "").strip()
    m = re.match(r"^```([A-Za-z0-9_+-]*)\r?\n(.*?)\r?\n```$", raw, re.S)
    if m:
        return m.group(1).strip().lower(), m.group(2)
    return "", raw


def fxtwitter_to_ir(
    payload: dict[str, Any],
    article_dir: Path,
    *,
    download_images: bool = True,
) -> dict[str, Any]:
    """Convert raw FxTwitter JSON into Canonical IR (doc.json) + local assets/."""
    tw = payload["tweet"]
    tweet_id = str(tw.get("id") or "")
    author = tw.get("author") or {}
    author_name = author.get("name") or ""
    author_handle = author.get("screen_name") or ""
    tweet_url = tw.get("url") or f"https://x.com/{author_handle or 'i'}/status/{tweet_id}"
    assets_dir = article_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    art = tw.get("article")
    blocks: list[dict[str, Any]] = []
    block_seq = 0

    def next_id() -> str:
        nonlocal block_seq
        block_seq += 1
        return f"b{block_seq:04d}"

    cover_local = ""
    cover_url = ""
    article_id = ""
    source_type = "note_tweet" if tw.get("is_note_tweet") else "tweet"
    title = ""

    if art and isinstance(art, dict) and isinstance(art.get("content"), dict):
        source_type = "x_article"
        article_id = str(art.get("id") or "")
        title = (art.get("title") or "").strip()
        cover_info = (art.get("cover_media") or {}).get("media_info") or {}
        cover_url = cover_info.get("original_img_url") or ""
        if cover_url and download_images:
            try:
                cover_local = _download_image(cover_url, assets_dir / "cover")
            except Exception:
                cover_local = ""

        # Build media_id -> media_info map
        media_by_id: dict[str, dict[str, Any]] = {}
        for me in art.get("media_entities") or []:
            mid = str(me.get("media_id") or "")
            if mid:
                media_by_id[mid] = me.get("media_info") or {}

        content = art["content"]
        entity_map = _resolve_entity_map(content.get("entityMap"))
        img_counter = 0

        for raw_b in content.get("blocks") or []:
            btype_raw = raw_b.get("type") or "unstyled"
            raw_text = raw_b.get("text") or ""

            if btype_raw == "atomic":
                for er in raw_b.get("entityRanges") or []:
                    ent = entity_map.get(str(er.get("key")), {})
                    etype = ent.get("type") or ""
                    edata = ent.get("data") or {}
                    if etype == "MEDIA":
                        for mi in edata.get("mediaItems") or []:
                            mid = str(mi.get("mediaId") or "")
                            minfo = media_by_id.get(mid, {})
                            img_url = minfo.get("original_img_url") or ""
                            img_counter += 1
                            local_rel = ""
                            if img_url and download_images:
                                try:
                                    local_rel = _download_image(img_url, assets_dir / f"img_{img_counter:02d}")
                                except Exception:
                                    local_rel = ""
                            blocks.append(
                                {
                                    "id": next_id(),
                                    "type": "image",
                                    "text": "",
                                    "caption": (edata.get("caption") or "").strip(),
                                    "image_url": img_url,
                                    "image_path": local_rel,
                                    "media_id": mid,
                                    "width": minfo.get("original_img_width"),
                                    "height": minfo.get("original_img_height"),
                                    "locked": True,
                                }
                            )
                    elif etype == "MARKDOWN":
                        lang, code_body = _parse_fenced_markdown(edata.get("markdown") or "")
                        blocks.append(
                            {
                                "id": next_id(),
                                "type": "code",
                                "code_lang": lang,
                                "text": code_body,
                                "sha256": hashlib.sha256(code_body.encode("utf-8")).hexdigest(),
                                "locked": True,
                            }
                        )
                    elif etype == "DIVIDER":
                        blocks.append({"id": next_id(), "type": "divider", "text": "", "locked": True})
                    elif etype in {"TWEET", "TWITTER"}:
                        tid = str(edata.get("tweetId") or edata.get("id") or "")
                        blocks.append(
                            {
                                "id": next_id(),
                                "type": "embed",
                                "text": f"https://x.com/i/status/{tid}" if tid else json.dumps(edata, ensure_ascii=False),
                                "locked": True,
                            }
                        )
                continue

            mapped = BLOCK_TYPE_MAP.get(btype_raw, "p")
            if mapped == "code":
                blocks.append(
                    {
                        "id": next_id(),
                        "type": "code",
                        "code_lang": "",
                        "text": raw_text,
                        "sha256": hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
                        "locked": True,
                    }
                )
                continue

            if not raw_text.strip():
                continue

            md_text, links = _apply_draftjs_inline_formatting(
                raw_text,
                raw_b.get("inlineStyleRanges") or [],
                raw_b.get("entityRanges") or [],
                entity_map,
            )
            blocks.append(
                {
                    "id": next_id(),
                    "type": mapped,
                    "text": md_text,
                    "plain_text": raw_text,
                    "links": links,
                    "locked": False,
                }
            )
    else:
        # Standard or long-form note_tweet
        body = (tw.get("text") or "").strip()
        lines = [p.strip() for p in re.split(r"\n{2,}", body) if p.strip()]
        title = (lines[0][:90] + ("…" if len(lines[0]) > 90 else "")) if lines else f"@{author_handle} 推文"
        for para in lines:
            links = re.findall(r"https?://[^\s)]+", para)
            blocks.append(
                {
                    "id": next_id(),
                    "type": "p",
                    "text": para,
                    "plain_text": para,
                    "links": links,
                    "locked": False,
                }
            )
        photos = ((tw.get("media") or {}).get("photos") or [])
        for idx, ph in enumerate(photos, 1):
            img_url = ph.get("url") or ""
            local_rel = ""
            if img_url and download_images:
                try:
                    local_rel = _download_image(img_url, assets_dir / f"img_{idx:02d}")
                except Exception:
                    local_rel = ""
            blocks.append(
                {
                    "id": next_id(),
                    "type": "image",
                    "text": "",
                    "caption": "",
                    "image_url": img_url,
                    "image_path": local_rel,
                    "width": ph.get("width"),
                    "height": ph.get("height"),
                    "locked": True,
                }
            )

    plain_concat = "\n".join(b.get("plain_text") or b.get("text") or "" for b in blocks)
    word_count = estimate_word_count(plain_concat)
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
            "tweet_id": tweet_id,
            "article_id": article_id,
            "source_type": source_type,
            "url": tweet_url,
            "canonical_url": normalize_url(tweet_url),
            "title": title,
            "author_name": author_name,
            "author_handle": author_handle,
            "author_avatar": author.get("avatar_url") or "",
            "published_at": tw.get("created_at") or "",
            "lang": tw.get("lang") or "en",
            "metrics": {
                "views": tw.get("views") or 0,
                "likes": tw.get("likes") or 0,
                "bookmarks": tw.get("bookmarks") or 0,
                "retweets": tw.get("retweets") or 0,
                "replies": tw.get("replies") or 0,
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
    article_dir.mkdir(parents=True, exist_ok=True)
    (article_dir / "source_raw.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (article_dir / "doc.json").write_text(
        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return doc
