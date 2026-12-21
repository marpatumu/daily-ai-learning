"""Lightweight stdlib extractor for first-party linked blogs, GitHub READMEs, and ArXiv HTML."""
from __future__ import annotations

import hashlib
import html
import re
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.storage.db import compute_content_hash, normalize_url

USER_AGENT = "daily-ai-learning/1.0 (+https://github.com)"


class _SemanticHTMLParser(HTMLParser):
    """Minimal semantic HTML-to-block parser using only Python stdlib."""

    SKIP_TAGS = {"script", "style", "nav", "footer", "header", "aside", "noscript", "svg"}

    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.in_pre = False
        self.cur_tag = ""
        self.buf: list[str] = []
        self.title = ""
        self.in_title = False
        self.blocks: list[dict[str, Any]] = []

    def _flush(self) -> None:
        text = "".join(self.buf)
        self.buf = []
        if not self.in_pre:
            text = re.sub(r"\s+", " ", text).strip()
        else:
            text = text.strip("\n")
        if not text:
            return
        btype = {
            "h1": "h1",
            "h2": "h2",
            "h3": "h3",
            "blockquote": "quote",
            "li": "ul",
            "pre": "code",
        }.get(self.cur_tag, "p")
        block: dict[str, Any] = {
            "id": f"b{len(self.blocks) + 1:04d}",
            "type": btype,
            "text": text,
            "plain_text": text,
            "links": [],
            "locked": btype == "code",
        }
        if btype == "code":
            block["code_lang"] = ""
            block["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.blocks.append(block)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if t == "title":
            self.in_title = True
            return
        if t in {"h1", "h2", "h3", "p", "blockquote", "li", "pre"}:
            self._flush()
            self.cur_tag = t
            if t == "pre":
                self.in_pre = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if t == "title":
            self.in_title = False
            return
        if t in {"h1", "h2", "h3", "p", "blockquote", "li", "pre"}:
            self._flush()
            if t == "pre":
                self.in_pre = False
            self.cur_tag = ""

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.in_title:
            self.title += data
        elif self.cur_tag:
            self.buf.append(html.unescape(data))


def _github_to_raw_readme(url: str) -> str | None:
    m = re.match(r"^https?://github\.com/([^/]+)/([^/?#]+?)(?:\.git)?/?$", url.strip())
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    return f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/README.md"


def extract_external_article(
    url: str,
    allowed_domains: list[str],
    *,
    source_tweet_meta: dict[str, Any] | None = None,
    timeout: int = 20,
) -> dict[str, Any] | None:
    """Fetch first-party blog/GitHub/ArXiv HTML if domain is allowlisted."""
    host = urlparse(url).netloc.lower()
    if allowed_domains and not any(host == d or host.endswith("." + d) for d in allowed_domains):
        return None

    # Convert arXiv abstract links to structured HTML endpoint
    target_url = re.sub(r"^https?://arxiv\.org/abs/", "https://arxiv.org/html/", url.strip())
    raw_readme = _github_to_raw_readme(target_url)

    req = urllib.request.Request(raw_readme or target_url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")

    blocks: list[dict[str, Any]] = []
    title = ""
    if raw_readme:
        # Lightweight Markdown splitter preserving fenced code blocks
        code_fence = False
        code_lang = ""
        code_lines: list[str] = []
        for raw_line in body.splitlines():
            if raw_line.strip().startswith("```"):
                if not code_fence:
                    code_fence = True
                    code_lang = raw_line.strip().lstrip("`").strip()
                    code_lines = []
                else:
                    code_text = "\n".join(code_lines)
                    blocks.append(
                        {
                            "id": f"b{len(blocks) + 1:04d}",
                            "type": "code",
                            "code_lang": code_lang,
                            "text": code_text,
                            "sha256": hashlib.sha256(code_text.encode("utf-8")).hexdigest(),
                            "locked": True,
                        }
                    )
                    code_fence = False
                continue
            if code_fence:
                code_lines.append(raw_line)
                continue
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("# "):
                if not title:
                    title = line[2:].strip()
                blocks.append({"id": f"b{len(blocks) + 1:04d}", "type": "h1", "text": line[2:].strip(), "plain_text": line[2:].strip(), "links": [], "locked": False})
            elif line.startswith("## "):
                blocks.append({"id": f"b{len(blocks) + 1:04d}", "type": "h2", "text": line[3:].strip(), "plain_text": line[3:].strip(), "links": [], "locked": False})
            elif line.startswith("### "):
                blocks.append({"id": f"b{len(blocks) + 1:04d}", "type": "h3", "text": line[4:].strip(), "plain_text": line[4:].strip(), "links": [], "locked": False})
            elif line.startswith(("- ", "* ")):
                blocks.append({"id": f"b{len(blocks) + 1:04d}", "type": "ul", "text": line[2:].strip(), "plain_text": line[2:].strip(), "links": [], "locked": False})
            else:
                blocks.append({"id": f"b{len(blocks) + 1:04d}", "type": "p", "text": line, "plain_text": line, "links": [], "locked": False})
    else:
        parser = _SemanticHTMLParser()
        parser.feed(body)
        title = parser.title.strip() or host
        blocks = parser.blocks

    if len(blocks) < 4:
        return None

    plain_concat = "\n".join(b.get("plain_text") or b.get("text") or "" for b in blocks)
    word_count = len(plain_concat.split())
    if word_count < 250:
        return None

    tweet_meta = source_tweet_meta or {}
    return {
        "schema_version": 1,
        "meta": {
            "tweet_id": tweet_meta.get("tweet_id", ""),
            "article_id": "",
            "source_type": "external_article",
            "url": url,
            "source_tweet_url": tweet_meta.get("url", ""),
            "canonical_url": normalize_url(url),
            "title": title,
            "author_name": tweet_meta.get("author_name") or host,
            "author_handle": tweet_meta.get("author_handle") or host,
            "published_at": tweet_meta.get("published_at") or "",
            "lang": "en",
            "metrics": tweet_meta.get("metrics") or {},
            "cover_image_url": "",
            "cover_image_path": "",
            "word_count": word_count,
            "reading_minutes": max(3, round(word_count / 220)),
            "content_hash": compute_content_hash(plain_concat),
            "external_urls": [url],
        },
        "blocks": blocks,
    }
