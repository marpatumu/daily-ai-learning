"""Deterministic structural diff validator between source doc.json and translated doc."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

MD_LINK_RE = re.compile(r"\[[^\]]+\]\((https?://[^)\s]+)\)")
EN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u2f00-\u2fdf]")
PURE_URL_RE = re.compile(r"^https?://\S+$", re.I)


def _needs_caption_translation(caption: str) -> bool:
    cap = (caption or "").strip()
    if len(cap) <= 5:
        return False
    if PURE_URL_RE.match(cap):
        return False
    if CJK_CHAR_RE.search(cap):
        return False
    return bool(EN_WORD_RE.search(cap))


def _extract_md_urls(text: str) -> list[str]:
    return MD_LINK_RE.findall(text or "")


def validate_translated_doc(
    source_doc: dict[str, Any],
    translated_doc: dict[str, Any],
    article_dir: Path | None = None,
) -> list[str]:
    """Return a list of structural / integrity errors (empty list == PASS)."""
    errors: list[str] = []
    src_blocks = source_doc.get("blocks") or []
    dst_blocks = translated_doc.get("blocks") or []

    if len(src_blocks) != len(dst_blocks):
        errors.append(f"block_count_mismatch: source={len(src_blocks)} translated={len(dst_blocks)}")
        return errors

    if not (translated_doc.get("meta", {}).get("title_zh") or "").strip():
        errors.append("missing_title_zh")

    for sb, db in zip(src_blocks, dst_blocks):
        bid = sb["id"]
        if db.get("id") != bid:
            errors.append(f"{bid}: id_mismatch(got={db.get('id')})")
        if db.get("type") != sb.get("type"):
            errors.append(f"{bid}: type_mismatch(src={sb.get('type')}, dst={db.get('type')})")

        btype = sb["type"]
        if btype == "code":
            src_hash = sb.get("sha256") or hashlib.sha256((sb.get("text") or "").encode("utf-8")).hexdigest()
            dst_text = db.get("text") or ""
            dst_hash = hashlib.sha256(dst_text.encode("utf-8")).hexdigest()
            if dst_hash != src_hash:
                errors.append(f"{bid}: code_block_modified(sha256 mismatch)")
        elif btype == "image":
            if db.get("image_path") != sb.get("image_path") or db.get("image_url") != sb.get("image_url"):
                errors.append(f"{bid}: image_reference_modified")
            if article_dir and sb.get("image_path"):
                img_file = article_dir / sb["image_path"]
                if not img_file.is_file() or img_file.stat().st_size == 0:
                    errors.append(f"{bid}: missing_local_image({sb['image_path']})")
            src_cap = (sb.get("caption") or "").strip()
            if _needs_caption_translation(src_cap):
                cap_zh = (db.get("caption_zh") or "").strip()
                if not cap_zh:
                    errors.append(f"{bid}: missing_caption_zh")
                elif "\ufffd" in cap_zh or ("???" in cap_zh and "???" not in src_cap):
                    errors.append(f"{bid}: garbled_caption_placeholder_detected")
        elif btype in {"divider", "embed"}:
            continue
        else:
            zh_text = (db.get("text_zh") or "").strip()
            if not zh_text:
                errors.append(f"{bid}: empty_translation")
            # Ensure every link URL present in source block survives in translated block
            src_urls = sb.get("links") or _extract_md_urls(sb.get("text") or "")
            if src_urls:
                dst_urls = _extract_md_urls(zh_text)
                for u in src_urls:
                    if u not in dst_urls and u not in zh_text:
                        errors.append(f"{bid}: missing_link({u})")
            if "\ufffd" in zh_text or ("???" in zh_text and "???" not in (sb.get("text") or "")):
                errors.append(f"{bid}: garbled_placeholder_detected")

    return errors
