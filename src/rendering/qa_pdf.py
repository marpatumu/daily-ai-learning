"""Hard PDF quality gate: pdfplumber/pypdf anti-garbled text check + pypdfium2 PNG sampling."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import pdfplumber
import pypdf
import pypdfium2 as pdfium

logging.getLogger("pdfminer").setLevel(logging.ERROR)

CJK_RE = re.compile(r"[\u4e00-\u9fff\u2f00-\u2fdf]")
GARBLED_PATTERNS = [
    "\ufffd",
    "□",
    "???",
    "锟斤拷",
    "烫烫烫",
]


def check_text_integrity(
    text: str,
    *,
    allowed_markers: set[str] | list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    allowed = set(allowed_markers or ())
    issues: list[str] = []
    for pat in GARBLED_PATTERNS:
        if pat in allowed:
            continue
        if pat in text:
            issues.append(f"garbled_marker:{pat!r}")
    return issues


def _select_default_sample_pages(page_stats: list[dict[str, Any]], num_pages: int) -> list[int]:
    """Auto-select representative preview pages: cover (1), body start (2), mid-section illustrated page, and last page."""
    if num_pages <= 0:
        return []
    selected: set[int] = {1, num_pages}
    if num_pages >= 2:
        selected.add(2)

    interior = [p for p in page_stats if 3 <= p["page"] < num_pages]
    if interior:
        mid_target = (2 + num_pages) / 2.0
        # Prefer a mid-section page that contains both illustrations and body copy
        illustrated_with_text = [p for p in interior if p.get("images", 0) > 0 and p.get("chars", 0) >= 40]
        illustrated_any = [p for p in interior if p.get("images", 0) > 0]
        pool = illustrated_with_text or illustrated_any or interior
        best_mid = min(pool, key=lambda p: (abs(p["page"] - mid_target), p["page"]))
        selected.add(int(best_mid["page"]))

    return sorted(p for p in selected if 1 <= p <= num_pages)


def run_pdf_qa(
    pdf_path: Path,
    *,
    render_preview_dir: Path | None = None,
    sample_pages: list[int] | None = None,
    min_cjk_chars: int = 100,
    min_body_cjk_chars: int | None = None,
    allowed_markers: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Verify Chinese text integrity, page count, non-empty pages, and export PNG previews via pypdfium2."""
    pdf_path = Path(pdf_path)
    if not pdf_path.is_file() or pdf_path.stat().st_size < 1024:
        return {"passed": False, "errors": [f"invalid_pdf_file:{pdf_path}"]}

    errors: list[str] = []
    warnings: list[str] = []
    allowed_set = set(allowed_markers or ())

    reader = pypdf.PdfReader(str(pdf_path))
    num_pages = len(reader.pages)
    if num_pages < 2:
        errors.append(f"too_few_pages:{num_pages}")

    page_stats: list[dict[str, Any]] = []
    total_cjk = 0
    body_cjk = 0
    total_chars = 0

    with pdfplumber.open(str(pdf_path)) as doc:
        for idx, page in enumerate(doc.pages, 1):
            txt = page.extract_text() or ""
            cjk = len(CJK_RE.findall(txt))
            total_cjk += cjk
            if idx >= 2:
                body_cjk += cjk
            total_chars += len(txt)
            garb = check_text_integrity(txt, allowed_markers=allowed_set)
            if garb:
                errors.append(f"page_{idx}:{','.join(garb)}")
            if len(txt.strip()) < 40 and not page.images:
                warnings.append(f"page_{idx}:nearly_blank")
            page_stats.append(
                {
                    "page": idx,
                    "chars": len(txt),
                    "cjk": cjk,
                    "images": len(page.images),
                    "preview": txt.strip().replace("\n", " ")[:90],
                }
            )

    if total_cjk < min_cjk_chars:
        errors.append(f"low_cjk_count:{total_cjk}<{min_cjk_chars}")

    if num_pages >= 2:
        if min_body_cjk_chars is not None:
            body_threshold = min_body_cjk_chars
        elif min_cjk_chars > 0:
            per_page_floor = 25 if min_cjk_chars >= 100 else 0
            body_threshold = max(min_cjk_chars, (num_pages - 1) * per_page_floor)
        else:
            body_threshold = 0
        if body_cjk < body_threshold:
            errors.append(f"low_body_cjk_count:{body_cjk}<{body_threshold}")

    # Render representative pages to PNG via pure-D-drive pypdfium2
    rendered_pngs: list[str] = []
    chosen_pages: list[int] = []
    if render_preview_dir is not None:
        render_preview_dir.mkdir(parents=True, exist_ok=True)
        for stale in render_preview_dir.glob("page_*.png"):
            try:
                stale.unlink()
            except OSError:
                pass
        if sample_pages is None:
            chosen_pages = _select_default_sample_pages(page_stats, num_pages)
        else:
            chosen_pages = sorted({p for p in sample_pages if 1 <= p <= num_pages})
        pdf_doc = pdfium.PdfDocument(str(pdf_path))
        try:
            for pno in chosen_pages:
                page = pdf_doc[pno - 1]
                bitmap = page.render(scale=1.6)
                pil_img = bitmap.to_pil()
                out_png = render_preview_dir / f"page_{pno:02d}.png"
                pil_img.save(str(out_png))
                rendered_pngs.append(str(out_png))
        finally:
            pdf_doc.close()

    report = {
        "passed": len(errors) == 0,
        "pdf": str(pdf_path),
        "bytes": pdf_path.stat().st_size,
        "num_pages": num_pages,
        "total_chars": total_chars,
        "total_cjk": total_cjk,
        "body_cjk": body_cjk,
        "errors": errors,
        "warnings": warnings,
        "sample_pages": chosen_pages,
        "rendered_pngs": rendered_pngs,
        "pages": page_stats,
    }
    return report
