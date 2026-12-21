"""Build refined editorial magazine-grade print HTML5 from translated Canonical IR docs."""
from __future__ import annotations

import datetime as dt
import email.utils
import html
import re
from pathlib import Path
from typing import Any

CATEGORY_LABELS = {
    "theory": ("原理与理论", "#1E3A8A", "#EFF6FF"),
    "frontier": ("前沿与洞察", "#9A3412", "#FFF7ED"),
    "engineering": ("工程与实战", "#065F46", "#ECFDF5"),
}

CATEGORY_EN = {
    "theory": "THEORY & PRINCIPLES",
    "frontier": "FRONTIER & INSIGHTS",
    "engineering": "ENGINEERING & PRACTICE",
}

FONT_SANS = '"Noto Sans SC", "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", "PingFang SC", sans-serif'
FONT_SERIF = '"Noto Serif SC", "Noto Serif CJK SC", "Source Han Serif SC", "STSong", "Songti SC", Georgia, serif'
FONT_MONO = '"Cascadia Code", "Consolas", "Noto Sans Mono CJK SC", "DejaVu Sans Mono", "Liberation Mono", monospace'


def _css_str(text: str) -> str:
    """Safely escape text for CSS content: "..." string literals."""
    return (text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _format_published_date(raw: str) -> str:
    """Normalize Twitter RFC2822 or ISO timestamps into crisp YYYY-MM-DD editorial format."""
    s = (raw or "").strip()
    if not s:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed is not None:
            return parsed.strftime("%Y-%m-%d")
    except Exception:
        pass
    try:
        parsed_iso = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return parsed_iso.strftime("%Y-%m-%d")
    except Exception:
        pass
    m = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    return s


def _monograph_title_metrics(title_zh: str) -> tuple[int, float]:
    """Choose monumental 28-32pt serif display size balanced for title length."""
    n = len((title_zh or "").strip())
    if n <= 18:
        return 32, 1.24
    if n <= 28:
        return 30, 1.26
    return 28, 1.28


def _extract_section_headings(blocks: list[dict[str, Any]], limit: int = 6) -> list[str]:
    """Extract real article section headings (zero AI synthesis) for text-only cover fallback."""
    headings: list[str] = []
    for b in blocks:
        btype = b.get("type")
        txt = (b.get("text_zh") or b.get("text") or "").strip()
        if not txt:
            continue
        if btype in {"h1", "h2"}:
            clean = re.sub(r"\*+|[`#]", "", txt).strip()
            if clean:
                headings.append(clean)
        elif btype == "p":
            for sp in re.split(r"\n{2,}", txt):
                sp = sp.strip()
                bm = re.match(r"^\*\*([^*]+)\*\*$", sp)
                if bm and len(bm.group(1)) <= 65 and not bm.group(1).endswith(("。", "！", "？", ".")):
                    headings.append(bm.group(1).strip())
        if len(headings) >= limit:
            break
    return headings[:limit]


ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*|\s)(.+?)(?<!\s)\*(?!\*)")


def _render_inline_styles_only(text: str) -> str:
    tokens: list[str] = []

    def stash(html_frag: str) -> str:
        idx = len(tokens)
        tokens.append(html_frag)
        return f"\x00STOK{idx}\x00"

    s = re.sub(r"`([^`]+)`", lambda m: stash(f"<code>{html.escape(m.group(1))}</code>"), text)
    s = html.escape(s)
    s = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = ITALIC_RE.sub(r"<em>\1</em>", s)
    for idx in range(len(tokens) - 1, -1, -1):
        s = s.replace(f"\x00STOK{idx}\x00", tokens[idx])
    return s


def _render_inline_markdown(text: str) -> str:
    """Safely convert inline markdown (***bi***, **bold**, *italic*, `code`, [label](url)) to HTML."""
    raw = text or ""
    tokens: list[str] = []

    def stash(html_frag: str) -> str:
        idx = len(tokens)
        tokens.append(html_frag)
        return f"\x00TOK{idx}\x00"

    def repl_link(m: re.Match[str]) -> str:
        label = m.group(1)
        url = html.escape(m.group(2), quote=True)
        inner = _render_inline_styles_only(label)
        return stash(f'<a href="{url}">{inner}</a>')

    # Stash inline code first so links/asterisks inside `...` are never parsed as Markdown
    s = re.sub(r"`([^`]+)`", lambda m: stash(f"<code>{html.escape(m.group(1))}</code>"), raw)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", repl_link, s)
    s = html.escape(s)
    s = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = ITALIC_RE.sub(r"<em>\1</em>", s)

    # Restore tokens in reverse order so nested tokens (e.g. inline code inside link labels) expand cleanly
    for idx in range(len(tokens) - 1, -1, -1):
        s = s.replace(f"\x00TOK{idx}\x00", tokens[idx])
    return s


def _file_uri(path: Path) -> str:
    return path.resolve().as_uri()


def _format_num(n: Any) -> str:
    try:
        v = int(n or 0)
    except Exception:
        return "0"
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}K"
    return str(v)


def _render_blocks_html(blocks: list[dict[str, Any]], article_dir: Path) -> str:
    out: list[str] = []
    i = 0
    n = len(blocks)
    while i < n:
        b = blocks[i]
        btype = b["type"]

        if btype in {"ul", "ol"}:
            tag = btype
            items = []
            while i < n and blocks[i]["type"] == btype:
                txt = blocks[i].get("text_zh") or blocks[i].get("text") or ""
                if btype == "ul":
                    txt = re.sub(r"^\s*[-*•]\s+", "", txt)
                elif btype == "ol":
                    txt = re.sub(r"^\s*\d+[.)、]\s+", "", txt)
                items.append(f"<li>{_render_inline_markdown(txt)}</li>")
                i += 1
            out.append(f'<{tag} class="art-list">{"".join(items)}</{tag}>')
            continue

        txt = b.get("text_zh") or b.get("text") or ""
        if btype == "h1":
            out.append(f"<h2>{_render_inline_markdown(txt)}</h2>")
        elif btype == "h2":
            out.append(f"<h3>{_render_inline_markdown(txt)}</h3>")
        elif btype == "h3":
            out.append(f"<h4>{_render_inline_markdown(txt)}</h4>")
        elif btype == "quote":
            out.append(f"<blockquote><p>{_render_inline_markdown(txt)}</p></blockquote>")
        elif btype == "divider":
            out.append('<hr class="section-divider" />')
        elif btype == "code":
            lang = html.escape((b.get("code_lang") or "CODE").upper())
            raw_code = b.get("text") or ""
            card_cls = "code-card code-card-long" if len(raw_code.splitlines()) > 25 else "code-card"
            code_esc = html.escape(raw_code)
            out.append(
                f'<div class="{card_cls}"><div class="code-header"><span>{lang}</span></div>'
                f"<pre><code>{code_esc}</code></pre></div>"
            )
        elif btype == "image":
            rel = b.get("image_path") or ""
            src = ""
            if rel and (article_dir / rel).is_file():
                src = _file_uri(article_dir / rel)
            elif b.get("image_url"):
                src = html.escape(b["image_url"], quote=True)
            cap = b.get("caption_zh") or b.get("caption") or ""
            if src:
                w = int(b.get("width") or 0)
                h = int(b.get("height") or 0)
                fig_cls = "art-figure art-figure-compact" if (0 < w <= 960 and 0 < h <= 400) else "art-figure"
                cap_html = f"<figcaption>{_render_inline_markdown(cap)}</figcaption>" if cap else ""
                out.append(f'<figure class="{fig_cls}"><img src="{src}" alt="" />{cap_html}</figure>')
        elif btype == "embed":
            url = html.escape(b.get("text") or "", quote=True)
            out.append(f'<div class="embed-box">引用推文：<a href="{url}">{url}</a></div>')
        else:
            # Handle authors who use Shift+Enter (\n\n) inside a single Draft.js paragraph block
            sub_paras = [sp.strip() for sp in re.split(r"\n{2,}", txt.strip()) if sp.strip()]
            for sp_idx, sp in enumerate(sub_paras):
                # Standalone bold heading line (e.g. "**What an agent needs from a check**")
                bm = re.match(r"^\*\*([^*]+)\*\*$", sp)
                if bm and len(bm.group(1)) <= 65 and not bm.group(1).endswith(("。", "！", "？", ".")):
                    out.append(f"<h3>{_render_inline_markdown(bm.group(1))}</h3>")
                    continue
                # Inline bullet or numbered list separated by single \n
                lines = [ln.strip() for ln in sp.splitlines() if ln.strip()]
                if len(lines) >= 2 and all(re.match(r"^[-*•]\s+", ln) for ln in lines):
                    lis = "".join(
                        f"<li>{_render_inline_markdown(re.sub(r'^[-*•]\s+', '', ln))}</li>" for ln in lines
                    )
                    out.append(f'<ul class="art-list">{lis}</ul>')
                    continue
                if len(lines) >= 2 and all(re.match(r"^\d+[.)、]\s+", ln) for ln in lines):
                    lis = "".join(
                        f"<li>{_render_inline_markdown(re.sub(r'^\d+[.)、]\s+', '', ln))}</li>" for ln in lines
                    )
                    out.append(f'<ol class="art-list">{lis}</ol>')
                    continue
                cls = ""
                is_last_sp = sp_idx == len(sub_paras) - 1
                next_is_struct = (i + 1 < n and blocks[i + 1]["type"] in {"ul", "ol", "code", "image"})
                if len(sp) <= 95 and sp.endswith(("：", ":")) and (not is_last_sp or next_is_struct):
                    cls = ' class="lead-in"'
                rendered_sp = "<br/>".join(_render_inline_markdown(ln) for ln in lines)
                out.append(f"<p{cls}>{rendered_sp}</p>")
        i += 1
    return "\n".join(out)


def build_edition_html(
    edition_date: str,
    articles_with_dirs: list[tuple[dict[str, Any], Path]],
    preferences: dict[str, Any],
    output_html_path: Path,
) -> Path:
    """Render a Swiss-editorial Chinese AI print HTML5 edition (Monograph for 1 article, Anthology for multi)."""
    pub_name = preferences.get("publication_name") or "每日 AI 研读"
    layout_cfg = preferences.get("layout") or {}
    show_brief = bool(layout_cfg.get("include_executive_brief", False))
    show_review = bool(layout_cfg.get("include_daily_review_questions", False))

    is_single = len(articles_with_dirs) == 1
    total_mins = sum(int(a["meta"].get("reading_minutes") or 5) for a, _ in articles_with_dirs)
    date_dot = edition_date.replace("-", ".")

    toc_rows = []
    article_sections = []
    source_rows = []
    all_reviews = []
    monograph_cover_html = ""
    top_right_header = edition_date

    for idx, (doc, art_dir) in enumerate(articles_with_dirs, 1):
        m = doc["meta"]
        cat_key = m.get("category") or "frontier"
        cat_label, cat_fg, cat_bg = CATEGORY_LABELS.get(cat_key, CATEGORY_LABELS["frontier"])
        cat_en = CATEGORY_EN.get(cat_key, "FEATURED ESSAY")
        title_zh = m.get("title_zh") or m.get("title") or f"文章 {idx}"
        title_en = (m.get("title") or "").strip()
        show_en_sub = bool(title_en) and title_en.lower() != title_zh.strip().lower()
        anchor = f"article-{idx}"
        mins = int(m.get("reading_minutes") or 5)
        word_count = int(m.get("word_count") or 0)
        author_name = (m.get("author_name") or "").strip()
        author_handle = (m.get("author_handle") or "").strip().lstrip("@")
        pub_date_fmt = _format_published_date(m.get("published_at") or "")
        art_url = (m.get("url") or "").strip()

        metrics = m.get("metrics") or {}
        metric_parts: list[str] = []
        if metrics.get("views"):
            metric_parts.append(f"浏览 {_format_num(metrics.get('views'))}")
        if metrics.get("bookmarks"):
            metric_parts.append(f"收藏 {_format_num(metrics.get('bookmarks'))}")
        if metrics.get("likes"):
            metric_parts.append(f"点赞 {_format_num(metrics.get('likes'))}")
        metric_str = " · ".join(metric_parts)

        c_rel = m.get("cover_image_path") or ""
        cover_file = (art_dir / c_rel) if c_rel and (art_dir / c_rel).is_file() else None

        brief_html = ""
        brief = doc.get("executive_brief") or {}
        if show_brief and brief:
            tldr_list = "".join(
                f"<li>{_render_inline_markdown(x)}</li>" for x in (brief.get("tldr_3_sentences") or [])
            )
            brief_html = f"""
            <aside class="brief-card">
              <div class="brief-kicker">导读</div>
              <ul>{tldr_list}</ul>
            </aside>
            """

        body_html = _render_blocks_html(doc.get("blocks") or [], art_dir)

        if is_single:
            top_right_header = f"{edition_date} · {cat_label}"
            title_pt, title_lh = _monograph_title_metrics(title_zh)

            subtitle_html = (
                f'<div class="monograph-subtitle">{html.escape(title_en)}</div>' if show_en_sub else ""
            )

            author_disp = html.escape(author_name or (f"@{author_handle}" if author_handle else "Unknown"))
            handle_html = (
                f' <span class="meta-handle">@{html.escape(author_handle)}</span>'
                if author_handle and author_name
                else ""
            )
            word_suffix = f' <span class="meta-sub-note">({word_count:,} 词)</span>' if word_count > 0 else ""

            if metric_parts:
                metric_items_html = '<span class="metric-sep">·</span>'.join(
                    f'<span class="metric-item">{html.escape(mp)}</span>' for mp in metric_parts
                )
                metrics_row_html = f"""
                <div class="monograph-metrics-row">
                  <span class="metrics-kicker">原文热度 · METRICS</span>
                  <div class="metrics-values">{metric_items_html}</div>
                </div>
                """
            else:
                metrics_row_html = ""

            if cover_file is not None:
                cover_visual_html = f"""
                <div class="monograph-visual">
                  <figure class="monograph-cover-figure">
                    <div class="monograph-cover-frame">
                      <img src="{_file_uri(cover_file)}" alt="" />
                    </div>
                    <figcaption class="monograph-cover-caption">
                      <span>COVER PLATE · 原文题图</span>
                      <span>刊期 {html.escape(edition_date)}</span>
                    </figcaption>
                  </figure>
                </div>
                """
            else:
                headings = _extract_section_headings(doc.get("blocks") or [], limit=6)
                if headings:
                    sec_lis = "".join(
                        f'<li><span class="sec-idx">{i:02d}</span><span>{html.escape(h)}</span></li>'
                        for i, h in enumerate(headings, 1)
                    )
                    outline_html = f"""
                    <div class="monograph-outline">
                      <div class="monograph-outline-label">SECTIONS · 篇内脉络</div>
                      <ol class="monograph-outline-list">{sec_lis}</ol>
                    </div>
                    """
                else:
                    outline_html = ""
                cover_visual_html = f"""
                <div class="monograph-visual monograph-visual-textonly">
                  <div class="monograph-statement">
                    精选前沿研究者与一线工程师的一手长文，完整保留原文逻辑结构、代码块与原图，高保真中文精译成册。
                  </div>
                  {outline_html}
                </div>
                """

            source_bar_html = (
                f"""
                <div class="monograph-source-bar">
                  <span class="source-bar-label">原文出处</span>
                  <a href="{html.escape(art_url, quote=True)}">{html.escape(art_url)}</a>
                </div>
                """
                if art_url
                else ""
            )

            monograph_cover_html = f"""
            <section class="cover-page cover-monograph">
              <div class="cover-spine"></div>
              <div class="monograph-top">
                <div class="cover-masthead">
                  <span>DAILY AI DEEP-READ · {html.escape(pub_name)}</span>
                  <span>NO. {html.escape(date_dot)}</span>
                </div>
                <div class="cover-masthead-sub">
                  <span>每日深度专刊 · MONOGRAPH EDITION</span>
                  <span>FULL-TEXT ARCHIVE</span>
                </div>

                <div class="monograph-hero{' monograph-hero-compact' if cover_file is not None else ''}">
                  <div class="monograph-kicker">
                    <span class="monograph-kicker-bar"></span>
                    <span class="monograph-kicker-zh">{html.escape(cat_label)}</span>
                    <span class="monograph-kicker-dot">·</span>
                    <span class="monograph-kicker-en">{html.escape(cat_en)}</span>
                  </div>
                  <h1 class="monograph-title" style="font-size:{title_pt}pt;line-height:{title_lh};">{html.escape(title_zh)}</h1>
                  {subtitle_html}
                </div>

                <div class="monograph-meta-panel">
                  <div class="monograph-meta-row">
                    <div class="meta-cell meta-cell-author">
                      <div class="meta-label">作者 · AUTHOR</div>
                      <div class="meta-value">{author_disp}{handle_html}</div>
                    </div>
                    <div class="meta-cell">
                      <div class="meta-label">原文发布 · PUBLISHED</div>
                      <div class="meta-value">{html.escape(pub_date_fmt or edition_date)}</div>
                    </div>
                    <div class="meta-cell">
                      <div class="meta-label">预计阅读 · READ TIME</div>
                      <div class="meta-value">约 {mins} 分钟{word_suffix}</div>
                    </div>
                  </div>
                  {metrics_row_html}
                </div>
              </div>

              {cover_visual_html}

              <div class="monograph-footer">
                {source_bar_html}
                <div class="cover-colophon">
                  <span>个人学习归档 · 原文版权归原作者所有</span>
                  <span>A4 精排版 · 全文无删节 · 自动化防乱码验收</span>
                </div>
              </div>
            </section>
            """

            opener_right = f"{title_zh} · {author_name}" if author_name else title_zh
            en_inline = (
                f' <span class="endnote-en">/ {html.escape(title_en)}</span>'
                if show_en_sub
                else ""
            )
            pub_part = f"（原文发布于 {pub_date_fmt}）" if pub_date_fmt else ""
            word_part = f"（{word_count:,} 词）" if word_count > 0 else ""
            metric_spans = (
                "".join(f' · <span class="nowrap">{html.escape(mp)}</span>' for mp in metric_parts)
                if metric_parts
                else ""
            )
            author_full = (
                f"{author_name} (@{author_handle})"
                if author_name and author_handle
                else (author_name or (f"@{author_handle}" if author_handle else ""))
            )
            url_row = (
                f'<div class="endnote-row"><span class="endnote-key">原文链接</span>'
                f'<span class="endnote-val"><a href="{html.escape(art_url, quote=True)}">{html.escape(art_url)}</a></span></div>'
                if art_url
                else ""
            )
            monograph_endnote_html = f"""
            <aside class="monograph-endnote">
              <div class="endnote-header">
                <span class="endnote-kicker">ARCHIVE &amp; SOURCE · 原文出处与归档信息</span>
                <span class="endnote-issue">NO. {html.escape(date_dot)}</span>
              </div>
              <div class="endnote-grid">
                <div class="endnote-row">
                  <span class="endnote-key">文章标题</span>
                  <span class="endnote-val"><strong>{html.escape(title_zh)}</strong>{en_inline}</span>
                </div>
                <div class="endnote-row">
                  <span class="endnote-key">作者栏目</span>
                  <span class="endnote-val">{html.escape(author_full)} · {html.escape(cat_label)} · 专刊 {html.escape(edition_date)}{html.escape(pub_part)}</span>
                </div>
                <div class="endnote-row">
                  <span class="endnote-key">篇幅热度</span>
                  <span class="endnote-val"><span class="nowrap">预计阅读 {mins} 分钟{html.escape(word_part)}</span>{metric_spans}</span>
                </div>
                {url_row}
              </div>
              <div class="endnote-note">由「{html.escape(pub_name)}」高保真精译归档，保留原文结构与配图；版权归原作者所有，仅供个人学习。</div>
            </aside>
            """

            article_sections.append(
                f"""
                <article class="article-section article-monograph" id="{anchor}">
                  <div class="monograph-opener">
                    <span class="monograph-opener-tag"><span class="opener-bar"></span>{html.escape(cat_label)} · 正文精译</span>
                    <span class="monograph-opener-title">{html.escape(opener_right)}</span>
                  </div>
                  {brief_html}
                  <div class="article-body">
                    {body_html}
                  </div>
                  {monograph_endnote_html}
                </article>
                """
            )
        else:
            toc_rows.append(
                f"""
                <div class="toc-item">
                  <div class="toc-num">{idx:02d}</div>
                  <div class="toc-body">
                    <div class="toc-meta">
                      <span class="toc-cat" style="color:{cat_fg};">{html.escape(cat_label)}</span>
                      <span class="toc-sep">/</span>
                      <span class="toc-author">{html.escape(author_name)} (@{html.escape(author_handle)})</span>
                      <span class="toc-sep">·</span>
                      <span class="toc-mins">约 {mins} 分钟</span>
                    </div>
                    <a class="toc-title" href="#{anchor}">{html.escape(title_zh)}</a>
                    <div class="toc-orig">{html.escape(title_en)}</div>
                  </div>
                </div>
                """
            )

            cover_html = ""
            if cover_file is not None:
                cover_html = f'<figure class="cover-hero"><img src="{_file_uri(cover_file)}" alt="" /></figure>'

            article_sections.append(
                f"""
                <article class="article-section" id="{anchor}">
                  <header class="article-header">
                    <div class="article-meta-top">
                      <span class="badge" style="color:{cat_fg};background:{cat_bg};">{idx:02d} · {html.escape(cat_label)}</span>
                      <span class="meta-muted">{html.escape(pub_date_fmt or m.get('published_at') or '')}</span>
                      {f'<span class="meta-muted">{html.escape(metric_str)}</span>' if metric_str else ''}
                    </div>
                    <h1 class="article-title">{html.escape(title_zh)}</h1>
                    <div class="article-subtitle">{html.escape(title_en)}</div>
                    <div class="article-byline">
                      作者：<strong>{html.escape(author_name)}</strong> (@{html.escape(author_handle)})
                      &nbsp;&nbsp;|&nbsp;&nbsp;
                      原文：<a href="{html.escape(art_url, quote=True)}">{html.escape(art_url)}</a>
                    </div>
                  </header>
                  {cover_html}
                  {brief_html}
                  <div class="article-body">
                    {body_html}
                  </div>
                </article>
                """
            )

            source_rows.append(
                f"""
                <tr>
                  <td class="td-num">{idx:02d}</td>
                  <td>{html.escape(cat_label)}</td>
                  <td><strong>{html.escape(title_zh)}</strong><br/><span class="muted-small">{html.escape(title_en)}</span></td>
                  <td>@{html.escape(author_handle)}</td>
                  <td style="white-space:nowrap;"><a href="{html.escape(art_url, quote=True)}">查看原帖</a></td>
                </tr>
                """
            )

        if show_review:
            short_label = f"{idx:02d} · {title_zh.split('：')[0]}"
            for q in (doc.get("review_questions") or [])[:2]:
                all_reviews.append((short_label, q))

    review_html = ""
    if show_review and all_reviews:
        q_items = "".join(
            f'<li><span class="q-src">[{html.escape(t)}]</span> {html.escape(q)}</li>'
            for t, q in all_reviews[:4]
        )
        review_html = f"""
        <section class="backmatter-section">
          <h2 class="section-heading">复盘问题</h2>
          <ol class="review-list">{q_items}</ol>
        </section>
        """

    if is_single:
        cover_block_html = monograph_cover_html
        backmatter_html = review_html
    else:
        cover_block_html = f"""
        <section class="cover-page">
          <div class="cover-spine"></div>
          <div>
            <div class="cover-masthead">
              <span>DAILY AI DEEP-READ</span>
              <span>NO. {html.escape(date_dot)}</span>
            </div>
            <div class="cover-masthead-sub">
              <span>X 平台高质量 AI 深度长文精选</span>
              <span>FULL-TEXT ARCHIVE EDITION</span>
            </div>

            <div class="cover-hero-block">
              <div class="cover-accent-tag">CURATED TECHNICAL ESSAYS</div>
              <h1 class="cover-title">{html.escape(pub_name)}</h1>
              <p class="cover-subtitle">精选前沿研究者与一线工程师的一手长文，完整保留原文逻辑结构、代码块与原图，高保真精译成册。</p>
            </div>

            <div class="cover-rule-band">
              <span><strong>刊期</strong> {html.escape(edition_date)}</span>
              <span><strong>收录</strong> {len(articles_with_dirs)} 篇深度长文</span>
              <span><strong>预计阅读</strong> 约 {total_mins} 分钟</span>
            </div>

            <div class="cover-toc-section">
              <div class="cover-toc-label">CONTENTS · 本期目录</div>
              {''.join(toc_rows)}
            </div>
          </div>

          <div class="cover-colophon">
            <span>个人学习归档 · 原文版权归原作者所有</span>
            <span>A4 精排版 · 全文无删节 · 自动化防乱码验收</span>
          </div>
        </section>
        """
        backmatter_html = f"""
        {review_html}
        <section class="backmatter-section">
          <h2 class="section-heading">本期原文索引</h2>
          <table class="source-table">
            <thead>
              <tr>
                <th style="width:8%;">序号</th>
                <th style="width:15%;">栏目</th>
                <th>文章标题</th>
                <th style="width:19%;">作者</th>
                <th style="width:15%;white-space:nowrap;">出处</th>
              </tr>
            </thead>
            <tbody>
              {''.join(source_rows)}
            </tbody>
          </table>
        </section>
        """

    css = f"""
    @page {{
      size: A4 portrait;
      margin: 20mm 18mm 20mm 18mm;
      @top-left {{
        content: "{_css_str(pub_name)}";
        font-family: {FONT_SANS};
        font-size: 9pt;
        color: #78716C;
      }}
      @top-right {{
        content: "{_css_str(top_right_header)}";
        font-family: {FONT_SANS};
        font-size: 9pt;
        color: #78716C;
      }}
      @bottom-center {{
        content: "第 " counter(page) " 页 / 共 " counter(pages) " 页";
        font-family: {FONT_SANS};
        font-size: 9pt;
        color: #78716C;
      }}
    }}
    @page :first {{
      margin: 0;
      @top-left {{ content: none; }}
      @top-right {{ content: none; }}
      @bottom-center {{ content: none; }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 0;
      color: #1A1918;
      background: #FFFFFF;
      font-family: {FONT_SANS};
      font-size: 12pt;
      line-height: 1.85;
      -webkit-print-color-adjust: exact;
      print-color-adjust: exact;
    }}
    a {{ color: #9A3412; text-decoration: none; border-bottom: 0.75px solid rgba(154, 52, 18, 0.35); word-break: break-word; }}

    /* ===== Swiss Editorial Magazine Cover (Shared Base) ===== */
    .cover-page {{
      position: relative;
      height: 297mm;
      width: 210mm;
      padding: 18mm 20mm 16mm 24mm;
      background: #FAF7F2;
      color: #141413;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      page-break-after: always;
      break-after: page;
      overflow: hidden;
    }}
    .cover-spine {{
      position: absolute;
      top: 0;
      left: 0;
      width: 6.5mm;
      height: 100%;
      background: #B91C1C;
    }}
    .cover-masthead {{
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      padding-bottom: 3.5mm;
      border-bottom: 2px solid #141413;
      font-size: 9.5pt;
      letter-spacing: 0.14em;
      font-weight: 700;
      text-transform: uppercase;
      color: #292524;
    }}
    .cover-masthead-sub {{
      display: flex;
      justify-content: space-between;
      padding-top: 2mm;
      border-top: 0.6px solid #141413;
      margin-top: 1mm;
      font-size: 8.8pt;
      color: #57534E;
      letter-spacing: 0.06em;
    }}

    /* ===== Single-Article Monograph Cover ===== */
    .monograph-top {{
      flex: 0 0 auto;
    }}
    .monograph-hero {{
      margin-top: 16mm;
      margin-bottom: 8mm;
    }}
    .monograph-hero-compact {{
      margin-top: 12mm;
      margin-bottom: 7mm;
    }}
    .monograph-kicker {{
      display: inline-flex;
      align-items: center;
      gap: 2.4mm;
      margin-bottom: 4.5mm;
      color: #B91C1C;
      font-size: 9.8pt;
      font-weight: 700;
      letter-spacing: 0.12em;
    }}
    .monograph-kicker-bar {{
      display: inline-block;
      width: 5.5mm;
      height: 2.5px;
      background: #B91C1C;
      vertical-align: middle;
    }}
    .monograph-kicker-dot {{
      color: #D6A5A5;
    }}
    .monograph-kicker-en {{
      font-size: 8.5pt;
      letter-spacing: 0.16em;
      text-transform: uppercase;
      color: #991B1B;
    }}
    .monograph-title {{
      font-family: {FONT_SERIF};
      font-size: 32pt;
      line-height: 1.24;
      font-weight: 700;
      color: #111110;
      margin: 0 0 3.5mm 0;
      letter-spacing: 0.02em;
      text-wrap: balance;
    }}
    .monograph-subtitle {{
      font-family: Georgia, {FONT_SERIF};
      font-size: 13pt;
      line-height: 1.48;
      color: #57534E;
      margin: 0;
      text-wrap: balance;
    }}
    .monograph-meta-panel {{
      border-top: 1.2px solid #141413;
      border-bottom: 1px solid #D6D0C4;
      padding: 4.2mm 0;
    }}
    .monograph-meta-row {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 6mm;
    }}
    .meta-cell {{
      flex: 0 1 auto;
    }}
    .meta-cell-author {{
      flex: 1 1 44%;
    }}
    .meta-label {{
      font-size: 7.8pt;
      font-weight: 700;
      letter-spacing: 0.12em;
      color: #78716C;
      margin-bottom: 1.2mm;
    }}
    .meta-value {{
      font-size: 10.2pt;
      font-weight: 700;
      color: #1C1917;
      line-height: 1.4;
    }}
    .meta-handle {{
      font-weight: 400;
      color: #57534E;
      font-size: 9.5pt;
    }}
    .meta-sub-note {{
      font-weight: 400;
      color: #78716C;
      font-size: 9.2pt;
    }}
    .monograph-metrics-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-top: 3.5mm;
      padding-top: 3mm;
      border-top: 0.6px solid #E5DFD3;
      font-size: 9.2pt;
    }}
    .metrics-kicker {{
      font-size: 7.8pt;
      font-weight: 700;
      letter-spacing: 0.12em;
      color: #78716C;
    }}
    .metrics-values {{
      display: flex;
      align-items: center;
      gap: 2.2mm;
      color: #292524;
      font-weight: 700;
    }}
    .metric-item {{
      white-space: nowrap;
    }}
    .metric-sep {{
      color: #B91C1C;
      font-weight: 700;
    }}
    .monograph-visual {{
      flex: 1;
      display: flex;
      flex-direction: column;
      justify-content: center;
      padding: 6mm 0 8mm 0;
    }}
    .monograph-cover-figure {{
      margin: 0;
      width: 100%;
      text-align: center;
    }}
    .monograph-cover-frame {{
      display: inline-block;
      max-width: 100%;
      padding: 2.8mm;
      background: #FFFFFF;
      border: 0.8px solid #D6D0C4;
      border-radius: 3px;
    }}
    .monograph-cover-frame img {{
      display: block;
      max-width: 100%;
      max-height: 94mm;
      width: auto;
      height: auto;
      object-fit: contain;
      border-radius: 2px;
      border: 0.5px solid #EAE5DC;
    }}
    .monograph-cover-caption {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-top: 2.5mm;
      font-size: 8.2pt;
      letter-spacing: 0.08em;
      color: #78716C;
    }}
    .monograph-visual-textonly {{
      justify-content: flex-start;
      padding-top: 10mm;
    }}
    .monograph-statement {{
      border-left: 3px solid #B91C1C;
      padding: 3.5mm 5mm;
      background: #F4EFE6;
      font-size: 11pt;
      line-height: 1.75;
      color: #44403C;
      margin-bottom: 8mm;
    }}
    .monograph-outline-label {{
      font-size: 8.2pt;
      font-weight: 700;
      letter-spacing: 0.16em;
      color: #78716C;
      margin-bottom: 3.5mm;
    }}
    .monograph-outline-list {{
      list-style: none;
      margin: 0;
      padding: 0;
      border-top: 0.75px solid #DFD9CE;
    }}
    .monograph-outline-list li {{
      display: flex;
      align-items: baseline;
      gap: 4mm;
      padding: 2.6mm 0;
      border-bottom: 0.75px solid #DFD9CE;
      font-family: {FONT_SERIF};
      font-size: 11.2pt;
      color: #1C1917;
      line-height: 1.45;
    }}
    .sec-idx {{
      font-size: 9.5pt;
      font-weight: 700;
      color: #B91C1C;
      min-width: 6mm;
    }}
    .monograph-footer {{
      flex: 0 0 auto;
    }}
    .monograph-source-bar {{
      display: flex;
      align-items: baseline;
      gap: 3mm;
      padding-bottom: 3mm;
      font-size: 8.8pt;
      color: #57534E;
    }}
    .source-bar-label {{
      font-weight: 700;
      color: #292524;
      white-space: nowrap;
    }}
    .monograph-source-bar a {{
      color: #9A3412;
      border-bottom: 0.6px solid rgba(154, 52, 18, 0.35);
      word-break: break-all;
    }}

    /* ===== Multi-Article Anthology Cover (Backward Compatible) ===== */
    .cover-hero-block {{
      margin-top: 13mm;
      margin-bottom: 10mm;
    }}
    .cover-accent-tag {{
      display: inline-block;
      font-size: 9pt;
      font-weight: 700;
      letter-spacing: 0.18em;
      color: #B91C1C;
      text-transform: uppercase;
      margin-bottom: 4mm;
    }}
    .cover-title {{
      font-family: {FONT_SERIF};
      font-size: 42pt;
      line-height: 1.15;
      font-weight: 700;
      color: #111110;
      margin: 0 0 5mm 0;
      letter-spacing: 0.04em;
    }}
    .cover-subtitle {{
      font-size: 12.5pt;
      line-height: 1.7;
      color: #44403C;
      max-width: 152mm;
      margin: 0;
    }}
    .cover-rule-band {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 4mm 0;
      border-top: 1px solid #D6D0C4;
      border-bottom: 1px solid #D6D0C4;
      margin-bottom: 8mm;
      font-size: 10pt;
      color: #292524;
    }}
    .cover-rule-band span strong {{
      color: #78716C;
      font-weight: 400;
      margin-right: 4px;
    }}
    .cover-toc-section {{
      flex: 1;
      display: flex;
      flex-direction: column;
      justify-content: flex-start;
    }}
    .cover-toc-label {{
      font-size: 9pt;
      font-weight: 700;
      letter-spacing: 0.18em;
      text-transform: uppercase;
      color: #78716C;
      margin-bottom: 4.5mm;
    }}
    .toc-item {{
      display: flex;
      gap: 6mm;
      padding: 5mm 0;
      border-top: 0.75px solid #DFD9CE;
    }}
    .toc-item:last-child {{
      border-bottom: 0.75px solid #DFD9CE;
    }}
    .toc-num {{
      font-family: {FONT_SERIF};
      font-size: 24pt;
      font-weight: 700;
      color: #B91C1C;
      line-height: 1.05;
      min-width: 13mm;
    }}
    .toc-body {{ flex: 1; }}
    .toc-meta {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 2.5mm;
      font-size: 9.2pt;
      color: #57534E;
      margin-bottom: 1.8mm;
    }}
    .toc-cat {{ font-weight: 700; }}
    .toc-sep {{ color: #A8A29E; }}
    .toc-title {{
      display: block;
      font-family: {FONT_SERIF};
      font-size: 15pt;
      font-weight: 700;
      color: #111110;
      line-height: 1.38;
      border-bottom: none;
    }}
    .toc-orig {{
      font-size: 9.5pt;
      color: #78716C;
      margin-top: 1.5mm;
      line-height: 1.45;
    }}
    .cover-colophon {{
      padding-top: 3.5mm;
      border-top: 1.5px solid #141413;
      display: flex;
      justify-content: space-between;
      font-size: 8.6pt;
      color: #57534E;
    }}

    /* ===== Article Pages ===== */
    .badge {{
      display: inline-block;
      padding: 2px 10px;
      border-radius: 3px;
      font-size: 9pt;
      font-weight: 700;
      letter-spacing: 0.04em;
    }}
    .article-section + .article-section {{
      page-break-before: always;
      break-before: page;
    }}
    .monograph-opener {{
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 6mm;
      padding-bottom: 2.8mm;
      margin-bottom: 6mm;
      border-bottom: 0.8px solid #D6D0C4;
    }}
    .monograph-opener-tag {{
      display: inline-flex;
      align-items: center;
      gap: 2mm;
      font-size: 8.8pt;
      font-weight: 700;
      letter-spacing: 0.08em;
      color: #B91C1C;
      white-space: nowrap;
    }}
    .opener-bar {{
      display: inline-block;
      width: 3mm;
      height: 2px;
      background: #B91C1C;
    }}
    .monograph-opener-title {{
      font-size: 8.8pt;
      color: #78716C;
      text-align: right;
    }}
    .article-header {{
      border-bottom: 2px solid #141413;
      padding-bottom: 5mm;
      margin-bottom: 6.5mm;
    }}
    .article-meta-top {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 4mm;
      margin-bottom: 3.5mm;
    }}
    .meta-muted {{
      font-size: 9.2pt;
      color: #57534E;
    }}
    .article-title {{
      font-family: {FONT_SERIF};
      font-size: 22pt;
      line-height: 1.32;
      color: #111110;
      margin: 0 0 2.5mm 0;
      font-weight: 700;
    }}
    .article-subtitle {{
      font-size: 10.8pt;
      color: #57534E;
      margin-bottom: 3.5mm;
      line-height: 1.5;
    }}
    .article-byline {{
      font-size: 9.5pt;
      color: #44403C;
      line-height: 1.6;
    }}
    .cover-hero {{
      margin: 0 0 6.5mm 0;
      text-align: center;
      break-inside: avoid;
    }}
    .cover-hero img {{
      max-width: 100%;
      max-height: 84mm;
      object-fit: contain;
      border-radius: 4px;
      border: 1px solid #E7E5E4;
    }}

    /* Article Body Typography — 12pt Airy Swiss Editorial */
    .article-body h2 {{
      font-family: {FONT_SERIF};
      font-size: 16.5pt;
      color: #111110;
      margin: 9mm 0 4mm 0;
      padding-bottom: 2mm;
      border-bottom: 1px solid #E7E5E4;
      break-after: avoid;
      page-break-after: avoid;
    }}
    .article-body h3 {{
      font-family: {FONT_SERIF};
      font-size: 14.8pt;
      color: #111110;
      margin: 8.5mm 0 3.8mm 0;
      padding-left: 3.5mm;
      border-left: 3.5px solid #B91C1C;
      line-height: 1.4;
      break-after: avoid;
      page-break-after: avoid;
    }}
    .article-body h4 {{
      font-size: 12.8pt;
      font-weight: 700;
      color: #1C1917;
      margin: 6mm 0 2.5mm 0;
      break-after: avoid;
      page-break-after: avoid;
    }}
    .article-body p {{
      margin: 0 0 4.5mm 0;
      text-align: justify;
      orphans: 3;
      widows: 3;
    }}
    .article-body p.lead-in {{
      break-after: avoid;
      page-break-after: avoid;
      margin-bottom: 2.5mm;
    }}
    .article-body strong {{ color: #0C0A09; font-weight: 700; }}
    .article-body code {{
      font-family: {FONT_MONO};
      font-size: 10pt;
      background: #F5F3EE;
      color: #1C1917;
      padding: 1.5px 5px;
      border-radius: 3px;
      border: 0.5px solid #E7E5E4;
    }}
    .art-list {{
      margin: 2.5mm 0 5.5mm 0;
      padding-left: 6.5mm;
    }}
    .art-list li {{
      margin-bottom: 2.4mm;
      line-height: 1.82;
    }}
    blockquote {{
      margin: 5mm 0 6mm 0;
      padding: 3.8mm 5.5mm;
      background: #FAF7F2;
      border-left: 3.5px solid #B91C1C;
      color: #292524;
      font-size: 11.5pt;
      line-height: 1.8;
      break-inside: avoid;
    }}
    blockquote p {{ margin: 0; }}
    .section-divider {{
      border: none;
      border-top: 1px solid #D6D3D1;
      margin: 7.5mm 0;
    }}

    /* Code Blocks */
    .code-card {{
      margin: 5mm 0 6.5mm 0;
      border: 1px solid #292524;
      border-radius: 5px;
      overflow: hidden;
      background: #18181B;
      break-inside: avoid;
    }}
    .code-card-long {{
      break-inside: auto;
      page-break-inside: auto;
      overflow: visible;
    }}
    .code-header {{
      background: #27272A;
      color: #A1A1AA;
      font-family: {FONT_MONO};
      font-size: 8.4pt;
      padding: 2mm 4.5mm;
      letter-spacing: 0.1em;
      border-radius: 4px 4px 0 0;
      break-after: avoid;
      page-break-after: avoid;
    }}
    .code-card pre {{
      margin: 0;
      padding: 4mm 4.5mm;
      overflow-x: hidden;
      white-space: pre-wrap;
      word-break: break-word;
      font-family: {FONT_MONO};
      font-size: 9.5pt;
      line-height: 1.6;
      color: #F4F4F5;
    }}
    .code-card pre code {{
      background: transparent;
      border: none;
      color: inherit;
      padding: 0;
      font-size: inherit;
    }}

    /* Images & Figures */
    .art-figure {{
      margin: 5.5mm 0 6.5mm 0;
      text-align: center;
      break-inside: avoid;
    }}
    .art-figure img {{
      max-width: 100%;
      max-height: 124mm;
      object-fit: contain;
      border-radius: 4px;
      border: 1px solid #E7E5E4;
    }}
    .art-figure-compact {{
      margin: 4.5mm 0 5mm 0;
    }}
    .art-figure-compact img {{
      max-width: 112mm;
      max-height: 36mm;
    }}
    .art-figure figcaption {{
      font-size: 9.2pt;
      color: #57534E;
      margin-top: 2mm;
    }}
    .embed-box {{
      margin: 4.5mm 0;
      padding: 3.5mm 4.5mm;
      background: #FAF7F2;
      border: 1px solid #E7E5E4;
      border-radius: 4px;
      font-size: 10pt;
      break-inside: avoid;
    }}

    /* Monograph Closing Archive & Source Block */
    .nowrap {{ white-space: nowrap; }}
    .monograph-endnote {{
      margin-top: 6.5mm;
      padding: 3.8mm 5mm 3.5mm 5mm;
      background: #FAF7F2;
      border: 0.75px solid #E2DCD0;
      border-top: 2px solid #141413;
      border-left: 3.5px solid #B91C1C;
      break-inside: avoid;
      page-break-inside: avoid;
    }}
    .endnote-header {{
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      padding-bottom: 2mm;
      margin-bottom: 2.4mm;
      border-bottom: 0.75px solid #DFD9CE;
    }}
    .endnote-kicker {{
      font-size: 8.4pt;
      font-weight: 700;
      letter-spacing: 0.12em;
      color: #B91C1C;
    }}
    .endnote-issue {{
      font-size: 8.3pt;
      font-weight: 700;
      letter-spacing: 0.1em;
      color: #57534E;
    }}
    .endnote-grid {{
      display: flex;
      flex-direction: column;
      gap: 1.3mm;
      font-size: 9.2pt;
      line-height: 1.5;
    }}
    .endnote-row {{
      display: flex;
      align-items: baseline;
      gap: 3.5mm;
    }}
    .endnote-key {{
      min-width: 17mm;
      color: #78716C;
      font-weight: 700;
      font-size: 8.6pt;
      white-space: nowrap;
    }}
    .endnote-val {{
      flex: 1;
      color: #1C1917;
      word-break: break-word;
    }}
    .endnote-en {{
      color: #57534E;
      font-weight: 400;
    }}
    .endnote-note {{
      margin-top: 2.5mm;
      padding-top: 2mm;
      border-top: 0.6px solid #E5DFD3;
      font-size: 8.2pt;
      line-height: 1.5;
      color: #78716C;
    }}

    /* Backmatter Source Index (Multi-Article Mode) */
    .backmatter-section {{
      page-break-before: always;
      break-before: page;
    }}
    .section-heading {{
      font-family: {FONT_SERIF};
      font-size: 16pt;
      color: #111110;
      border-bottom: 2px solid #141413;
      padding-bottom: 2.5mm;
      margin: 0 0 5mm 0;
    }}
    .muted-small {{ font-size: 9.2pt; color: #57534E; }}
    .source-table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 10pt;
      margin-top: 4mm;
    }}
    .source-table th, .source-table td {{
      border: 1px solid #D6D3D1;
      padding: 3mm 3.5mm;
      text-align: left;
      vertical-align: top;
      line-height: 1.6;
    }}
    .source-table th {{
      background: #FAF7F2;
      color: #141413;
      font-weight: 700;
      white-space: nowrap;
    }}
    .td-num {{
      font-family: {FONT_SERIF};
      font-weight: 700;
      color: #B91C1C;
    }}
    """

    full_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <title>{html.escape(pub_name)} · {html.escape(edition_date)}</title>
  <style>{css}</style>
</head>
<body>
  {cover_block_html}

  {''.join(article_sections)}

  {backmatter_html}
</body>
</html>
"""
    output_html_path.parent.mkdir(parents=True, exist_ok=True)
    output_html_path.write_text(full_html, encoding="utf-8")
    return output_html_path
