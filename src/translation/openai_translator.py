"""OpenAI API 3-step layout-preserving translator (glossary -> chunked blocks -> validation + semantic review)."""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from src.translation.validator import validate_translated_doc

VALID_CATEGORIES = {"theory", "frontier", "engineering"}
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
NON_TRANSLATABLE_BLOCK_TYPES = {"code", "image", "divider", "embed"}

HIGH_RISK_NUMBER_RE = re.compile(
    r"(?:\b\d+(?:[.,]\d+)?%|\$\d+(?:[.,]\d+)?|\b\d+(?:\.\d+)?[xX×]\b|\b\d{2,}\b|>=|<=|!=|==|"
    r"\b(?:more than|less than|at least|at most|over|under|up to|double|triple|half)\b)",
    re.I,
)
HIGH_RISK_NEGATION_ASSERT_RE = re.compile(
    r"\b(?:not|never|no longer|cannot|can't|won't|don't|doesn't|isn't|aren't|without|unless|"
    r"except|only if|must|always|rarely|nevertheless|however|false|myth|doesn't mean|not enough)\b",
    re.I,
)
HIGH_RISK_TERM_LITERAL_SRC_RE = re.compile(
    r"\b(?:disposable|durable|pull requests?|linear issues?|github issues?|dangling|"
    r"covered a lot of ground|get you pretty far|woohoo)\b",
    re.I,
)
HIGH_RISK_ZH_SMELL_RE = re.compile(
    r"(?:一次性|相当持久|拉取请求|Linear\s*议题|GitHub\s*议题|让你走得很远|涵盖了很多内容|现实地说|哇哦)"
)
NUMERIC_TOKEN_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
BLOCK_ID_ERR_RE = re.compile(r"^(b\d+):")
ANNOTATED_TERM_RE = re.compile(
    r"(?<=[\u4e00-\u9fff])\s*[（(]([A-Za-z][A-Za-z0-9\s\-_/+.,，]{1,60})[）)]"
)
INLINE_CODE_RE = re.compile(r"`[^`]+`")
MD_LINK_TARGET_RE = re.compile(r"\]\(https?://[^)\s]+\)")
COLON_SPACE_RE = re.compile(r"(?<=：)[ \t]+(?!https?://)")
COLON_EMPH_SPACE_RE = re.compile(r"(?<=：)(\*{1,3})[ \t]+(?!https?://)")
CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _strip_json_fence(text: str) -> str:
    s = (text or "").strip()
    m = re.match(r"^```(?:json)?\s*\n?(.*?)\n?```$", s, re.S | re.I)
    if m:
        return m.group(1).strip()
    return s


def _extract_annotated_terms(text: str) -> list[str]:
    """Extract English terms already annotated in '中文（English Term）' form."""
    found: list[str] = []
    for m in ANNOTATED_TERM_RE.finditer(text or ""):
        raw = m.group(1).strip().strip(".,;，。；")
        if not raw or "://" in raw or raw.lower().startswith("http"):
            continue
        found.append(raw)
        if "，" in raw or "," in raw:
            for part in re.split(r"[，,]+", raw):
                p = part.strip()
                if len(p) >= 2 and re.match(r"^[A-Za-z]", p):
                    found.append(p)
    return found


def _update_annotated_terms(annotated: list[str], seen_lower: set[str], text: str) -> None:
    for term in _extract_annotated_terms(text):
        key = term.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            annotated.append(term)


def _polish_zh_punctuation(text: str) -> str:
    """Safely remove stray ASCII spaces/tabs after Chinese fullwidth colons outside code/URLs."""
    if not text or "：" not in text:
        return text
    stashed: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        idx = len(stashed)
        stashed.append(m.group(0))
        return f"\x00PTOK{idx}\x00"

    s = INLINE_CODE_RE.sub(_stash, text)
    s = MD_LINK_TARGET_RE.sub(_stash, s)
    s = COLON_SPACE_RE.sub("", s)
    s = COLON_EMPH_SPACE_RE.sub(r"\1", s)
    for idx in range(len(stashed) - 1, -1, -1):
        s = s.replace(f"\x00PTOK{idx}\x00", stashed[idx])
    return s


def _retry_delay(attempt: int, base_backoff: float, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            val = float(retry_after.strip())
            if val > 0:
                return min(val, 30.0)
        except ValueError:
            pass
    return min(base_backoff * (2**attempt), 30.0)


def resolve_review_config(
    *,
    translator_model: str,
    translator_api_key: str,
    translator_base_url: str,
) -> dict[str, str]:
    """Resolve reviewer provider: GEMINI_API_KEY (native Interactions API) -> REVIEW_API_KEY -> translator fallback."""
    gemini_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        model = (
            os.environ.get("GEMINI_REVIEW_MODEL")
            or os.environ.get("REVIEW_MODEL")
            or "gemini-4-hydrogen"
        ).strip()
        base_url = (
            os.environ.get("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com/v1"
        ).strip()
        thinking = (os.environ.get("GEMINI_REVIEW_THINKING_LEVEL") or "medium").strip().lower()
        if thinking not in {"low", "medium", "high", "xhigh"}:
            thinking = "medium"
        return {
            "provider": "gemini_native",
            "scope": "full_article",
            "model": model,
            "api_key": gemini_key,
            "base_url": base_url,
            "thinking_level": thinking,
        }

    review_key = (os.environ.get("REVIEW_API_KEY") or "").strip()
    if review_key:
        model = (os.environ.get("REVIEW_MODEL") or "gpt-4.1").strip()
        base_url = (os.environ.get("REVIEW_BASE_URL") or "https://api.openai.com/v1").strip()
        return {
            "provider": "openai_compat",
            "scope": "full_article",
            "model": model,
            "api_key": review_key,
            "base_url": base_url,
            "thinking_level": "",
        }

    return {
        "provider": "same_as_translator",
        "scope": "high_risk_only",
        "model": translator_model,
        "api_key": translator_api_key,
        "base_url": translator_base_url,
        "thinking_level": "",
    }


def _extract_gemini_interaction_text(data: dict[str, Any]) -> str:
    """Extract trailing model_output text from a Gemini Interactions API REST response."""
    steps = data.get("steps")
    if isinstance(steps, list) and steps:
        trailing_parts: list[str] = []
        for step in reversed(steps):
            if not isinstance(step, dict):
                continue
            if step.get("type") != "model_output":
                if trailing_parts:
                    break
                continue
            step_texts: list[str] = []
            for item in step.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    step_texts.append(item["text"])
            if step_texts:
                trailing_parts.append("".join(step_texts))
        if trailing_parts:
            return "".join(reversed(trailing_parts)).strip()

    # Fallback compatibility if an endpoint returns top-level outputs
    outputs = data.get("outputs")
    if isinstance(outputs, list):
        parts = [
            item["text"]
            for item in outputs
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        ]
        if parts:
            return "".join(parts).strip()

    return ""


def _gemini_interactions_json(
    *,
    system_instruction: str,
    user_input: str,
    response_schema: dict[str, Any],
    model: str,
    api_key: str,
    base_url: str = "https://generativelanguage.googleapis.com/v1",
    thinking_level: str = "medium",
    timeout: int = 240,
    max_retries: int = 3,
    base_backoff: float = 2.0,
) -> dict[str, Any]:
    """Call native Gemini Interactions REST API (POST /v1/interactions) with strict JSON schema output."""
    url = base_url.rstrip("/") + "/interactions"
    payload: dict[str, Any] = {
        "model": model,
        "input": user_input,
        "system_instruction": system_instruction,
        "store": False,
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": response_schema,
        },
    }
    if thinking_level:
        payload["generation_config"] = {"thinking_level": thinking_level}
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_exc: Exception | None = None

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
                "User-Agent": "daily-ai-learning/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Gemini API response envelope is not a JSON object: {type(data).__name__}")
            content = _extract_gemini_interaction_text(data)
            if not content:
                raise ValueError("Gemini Interactions API returned empty text content")
            parsed = json.loads(_strip_json_fence(content))
            if not isinstance(parsed, dict):
                raise ValueError(f"Gemini API content is not a JSON object: {type(parsed).__name__}")
            return parsed
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", "replace")[:280]
            except Exception:
                err_body = ""
            if exc.code in RETRYABLE_HTTP_CODES and attempt < max_retries:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                time.sleep(_retry_delay(attempt, base_backoff, ra))
                last_exc = RuntimeError(f"Gemini API HTTP {exc.code}: {err_body}")
                continue
            raise RuntimeError(f"Gemini API HTTP {exc.code}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError, ValueError, TypeError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(_retry_delay(attempt, base_backoff))
                continue
            raise RuntimeError(f"Gemini API request failed: {exc}") from exc

    raise RuntimeError(f"Gemini API request exhausted retries: {last_exc}")


def _openai_json(
    messages: list[dict[str, str]],
    *,
    model: str,
    api_key: str,
    base_url: str,
    temperature: float = 0.2,
    timeout: int = 180,
    max_retries: int = 3,
    base_backoff: float = 1.5,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": 8192,
        "response_format": {"type": "json_object"},
    }
    # Gemini 3.6+ / Gemini 4 models deprecate sampling parameters (temperature/top_p/top_k)
    if not (model.lower().startswith("gemini-") or "generativelanguage.googleapis.com" in base_url.lower()):
        payload["temperature"] = temperature
    body_bytes = json.dumps(payload).encode("utf-8")
    last_exc: Exception | None = None

    for attempt in range(max_retries + 1):
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "User-Agent": "daily-ai-learning/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"OpenAI API response envelope is not a JSON object: {type(data).__name__}")
            content = data["choices"][0]["message"].get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("OpenAI API returned empty or null message content")
            parsed = json.loads(_strip_json_fence(content))
            if not isinstance(parsed, dict):
                raise ValueError(f"OpenAI API content is not a JSON object: {type(parsed).__name__}")
            return parsed
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", "replace")[:280]
            except Exception:
                err_body = ""
            if exc.code in RETRYABLE_HTTP_CODES and attempt < max_retries:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                time.sleep(_retry_delay(attempt, base_backoff, ra))
                last_exc = RuntimeError(f"OpenAI API HTTP {exc.code}: {err_body}")
                continue
            raise RuntimeError(f"OpenAI API HTTP {exc.code}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError, ValueError, TypeError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(_retry_delay(attempt, base_backoff))
                continue
            raise RuntimeError(f"OpenAI API request failed: {exc}") from exc

    raise RuntimeError(f"OpenAI API request exhausted retries: {last_exc}")


def _chunk_translatable_blocks(blocks: list[dict[str, Any]], max_chars: int = 4500) -> list[list[dict[str, Any]]]:
    """Group non-locked blocks into chapter-respecting chunks to prevent truncation."""
    chunks: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_len = 0
    for b in blocks:
        if b.get("locked") or b["type"] in {"code", "image", "divider", "embed"}:
            continue
        tlen = len(b.get("text") or "")
        # Start a new chunk cleanly at H2 boundaries when chunk is already sizable
        if cur and ((b["type"] in {"h1", "h2"} and cur_len >= max_chars // 2) or (cur_len + tlen > max_chars)):
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append(b)
        cur_len += tlen
    if cur:
        chunks.append(cur)
    return chunks


def _build_prep_system_prompt(
    *,
    include_brief: bool,
    include_review: bool,
    review_count: int = 3,
) -> str:
    """Build Step 1 metadata/glossary prompt without wasting tokens on disabled fields."""
    fields = [
        "- title_zh: 精准、自然、符合中文科技媒体习惯的中文标题",
        "- category: theory | frontier | engineering（theory=原理与理论，frontier=前沿与洞察，engineering=工程与实战）",
        "- article_glossary: dict，仅补充本文新增的关键英文专业术语 -> 中文译法（首次出现保留英文）；已在 base_glossary 中的无需重复",
    ]
    allowed_keys = ["title_zh", "category", "article_glossary"]
    if include_brief:
        fields.append(
            "- executive_brief: {core_question, tldr_3_sentences (list of 3 strings), "
            "key_takeaways (list of 3 strings), difficulty (入门|进阶|深度), recommended_reason}"
        )
        allowed_keys.append("executive_brief")
    if include_review:
        fields.append(
            f"- review_questions: list of {max(1, review_count)} concise Chinese reflection questions based on this article"
        )
        allowed_keys.append("review_questions")

    extra_rule = (
        '严格只返回以上字段的 JSON 对象，不要生成导读（executive_brief）或复盘题（review_questions）。'
        '注意：title_zh 必须翻译为简体中文，不得原样保留英文标题。'
        '示例：{"title_zh": "构建持久化、事件驱动的智能体", "category": "engineering", "article_glossary": {"Durable Execution": "持久化执行（Durable Execution）"}}'
        if (not include_brief and not include_review)
        else f"严格只返回以下字段的 JSON 对象：{', '.join(allowed_keys)}。注意：title_zh 必须翻译为简体中文。"
    )
    return "你是资深 AI 技术编译专家。请通读文章并输出 JSON：\n" + "\n".join(fields) + "\n" + extra_rule


def _translate_image_captions(
    image_blocks: list[dict[str, Any]],
    *,
    article_title: str,
    merged_glossary: dict[str, str],
    already_annotated_terms: list[str],
    chunk_max: int,
    model: str,
    api_key: str,
    base_url: str,
) -> dict[str, str]:
    """Translate non-empty captions of image blocks into natural Chinese caption_zh."""
    caption_items = [
        {"id": b["id"], "caption": (b.get("caption") or "").strip()}
        for b in image_blocks
        if b.get("type") == "image" and (b.get("caption") or "").strip()
    ]
    if not caption_items:
        return {}

    cap_sys = (
        "你是资深中文科技媒体技术编译。请将以下文章配图的英文图注（caption）精准、简洁、自然地翻译为简体中文。\n"
        "硬性规则：\n"
        "1. 必须原样保留每条图注的 id，严禁合并或遗漏。\n"
        "2. 严格遵守给定术语表；代码函数名/库名/框架名/模型名（如 sendEmail()、Hono、BullMQ）保持英文原样。\n"
        "3. 若术语已在 already_annotated_terms 中完成首次英文括注，本图注严禁再次加英文括注；中文全角冒号 `：` 后禁止加半角空格。\n"
        '返回严格 JSON：{"captions": [{"id": "b0026", "caption_zh": "..."}]}'
    )

    cap_chunks: list[list[dict[str, str]]] = []
    cur: list[dict[str, str]] = []
    cur_len = 0
    for item in caption_items:
        ilen = len(item["caption"])
        if cur and cur_len + ilen > chunk_max:
            cap_chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append(item)
        cur_len += ilen
    if cur:
        cap_chunks.append(cur)

    caption_map: dict[str, str] = {}
    for c_chunk in cap_chunks:
        res = _openai_json(
            [
                {"role": "system", "content": cap_sys},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "article_title": article_title,
                            "glossary": merged_glossary,
                            "already_annotated_terms": list(already_annotated_terms),
                            "captions": c_chunk,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            model=model,
            api_key=api_key,
            base_url=base_url,
            temperature=0.2,
        )
        raw_list = res.get("captions")
        if not isinstance(raw_list, list):
            raw_list = res.get("translations")
        for entry in raw_list or []:
            if not isinstance(entry, dict):
                continue
            bid = str(entry.get("id") or "").strip()
            cap_zh = entry.get("caption_zh")
            if cap_zh is None:
                cap_zh = entry.get("text_zh")
            if bid and cap_zh is not None and str(cap_zh).strip():
                caption_map[bid] = _polish_zh_punctuation(str(cap_zh).strip())
    return caption_map


def _select_high_risk_blocks(
    source_doc: dict[str, Any],
    translated_doc: dict[str, Any],
    *,
    max_blocks: int = 16,
    max_chars: int = 8000,
) -> list[dict[str, Any]]:
    """Select translatable blocks with high risk of numeric, negation, assertion, term, or literal-translation drift."""
    scored: list[tuple[int, dict[str, Any]]] = []
    seen_annotated: set[str] = set()
    for sb, db in zip(source_doc.get("blocks") or [], translated_doc.get("blocks") or []):
        if sb.get("locked") or sb.get("type") in NON_TRANSLATABLE_BLOCK_TYPES:
            continue
        src_text = (sb.get("text") or "").strip()
        zh_text = (db.get("text_zh") or "").strip()
        if not src_text or not zh_text:
            continue

        num_hits = len(HIGH_RISK_NUMBER_RE.findall(src_text))
        neg_hits = len(HIGH_RISK_NEGATION_ASSERT_RE.findall(src_text))
        term_trap_hits = len(HIGH_RISK_TERM_LITERAL_SRC_RE.findall(src_text))
        zh_smell_hits = len(HIGH_RISK_ZH_SMELL_RE.findall(zh_text))

        block_terms = _extract_annotated_terms(zh_text)
        repeated_terms: list[str] = []
        seen_in_block: set[str] = set()
        for t in block_terms:
            tl = t.lower()
            if tl in seen_annotated or tl in seen_in_block:
                if t not in repeated_terms:
                    repeated_terms.append(t)
            seen_in_block.add(tl)
        seen_annotated.update(seen_in_block)

        if (
            num_hits == 0
            and neg_hits == 0
            and term_trap_hits == 0
            and zh_smell_hits == 0
            and not repeated_terms
        ):
            continue

        # Prioritize blocks where source numbers disappeared, literal smells appear, or length ratio looks suspicious
        src_nums = set(NUMERIC_TOKEN_RE.findall(src_text))
        missing_nums = [n for n in src_nums if n not in zh_text]
        risk_score = (
            num_hits * 3
            + neg_hits * 2
            + len(missing_nums) * 5
            + term_trap_hits * 3
            + zh_smell_hits * 6
            + len(repeated_terms) * 4
        )
        if len(src_text) >= 120 and len(zh_text) < len(src_text) * 0.18:
            risk_score += 8

        item: dict[str, Any] = {
            "id": sb["id"],
            "type": sb["type"],
            "source_text": src_text,
            "draft_zh": zh_text,
            "required_links": sb.get("links") or [],
            "missing_numbers_hint": missing_nums,
        }
        if repeated_terms:
            item["repeated_annotations_hint"] = repeated_terms
        scored.append((risk_score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    selected: list[dict[str, Any]] = []
    total_chars = 0
    for _score, item in scored:
        item_chars = len(item["source_text"]) + len(item["draft_zh"])
        if selected and (len(selected) >= max_blocks or total_chars + item_chars > max_chars):
            break
        selected.append(item)
        total_chars += item_chars
    return selected


FULL_REVIEW_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "revised_title_zh": {"type": ["string", "null"]},
        "title_note": {"type": "string"},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "issue": {"type": "string"},
                    "revised_text_zh": {"type": "string"},
                },
                "required": ["id", "issue", "revised_text_zh"],
            },
        },
        "caption_fixes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "issue": {"type": "string"},
                    "revised_caption_zh": {"type": "string"},
                },
                "required": ["id", "issue", "revised_caption_zh"],
            },
        },
    },
    "required": ["issues", "caption_fixes"],
}


def _chunk_review_pairs(pairs: list[dict[str, str]], max_chars: int = 50000) -> list[list[dict[str, str]]]:
    """Keep full article in a single editorial pass unless extraordinarily long."""
    chunks: list[list[dict[str, str]]] = []
    cur: list[dict[str, str]] = []
    cur_len = 0
    for item in pairs:
        sz = len(item.get("en") or "") + len(item.get("zh") or "") + 80
        if cur and cur_len + sz > max_chars:
            chunks.append(cur)
            cur = []
            cur_len = 0
        cur.append(item)
        cur_len += sz
    if cur:
        chunks.append(cur)
    return chunks


def _run_full_article_fluency_review(
    source_doc: dict[str, Any],
    dst: dict[str, Any],
    merged_glossary: dict[str, str],
    *,
    article_dir: Path | None,
    reviewer: dict[str, str],
) -> dict[str, Any]:
    """Full-article editorial & fluency review (DeepSeek draft -> Gemini / strong reviewer polish)."""
    src_blocks = source_doc.get("blocks") or []
    dst_blocks = dst.get("blocks") or []
    dst_by_id = {b["id"]: b for b in dst_blocks}

    text_pairs: list[dict[str, str]] = []
    caption_pairs: list[dict[str, str]] = []
    for sb, db in zip(src_blocks, dst_blocks):
        if sb.get("type") == "image":
            cap_en = str(sb.get("caption") or "").strip()
            cap_zh = str(db.get("caption_zh") or "").strip()
            if cap_en and cap_zh:
                caption_pairs.append({"id": sb["id"], "caption_en": cap_en, "caption_zh": cap_zh})
            continue
        if sb.get("locked") or sb.get("type") in NON_TRANSLATABLE_BLOCK_TYPES:
            continue
        en_t = str(sb.get("text") or "").strip()
        zh_t = str(db.get("text_zh") or "").strip()
        if en_t and zh_t:
            text_pairs.append({"id": sb["id"], "type": str(sb.get("type") or "p"), "en": en_t, "zh": zh_t})

    if not text_pairs and not caption_pairs:
        return {
            "enabled": True,
            "provider": reviewer["provider"],
            "model": reviewer["model"],
            "scope": "full_article",
            "checked_blocks": 0,
            "revisions_applied": 0,
            "title_revised": False,
            "captions_revised": 0,
            "rejected_revisions": 0,
            "notes": [],
        }

    editor_sys = (
        "你是资深 AI 技术出版物中文主编。前方初译由 DeepSeek 完成，现在请你通读全篇英中对照稿，执行「终审润色与通顺度把关」：\n"
        "1. 【通顺度与去翻译腔】重点抓出读起来拗口、词序欧化、长定语堆砌、英文习语直译、指代不清或语气割裂的句子，改写成地道、利落、有节奏的一线中文工程专栏表达。\n"
        "2. 【标题与图注锤炼】检查主标题 `title_zh`、小标题 `h2`/`h3` 和配图图注 `caption_zh` 是否准确传神、简练上口。\n"
        "3. 【全篇术语与风格统一】对照 `glossary` 与全篇上下文，确保同一术语前后译法一致；严禁在非首次出现处重复追加「（English Term）」英文括注；工程界习惯词保持地道（如 GitHub PR、Linear Issue、Webhook、Store、Worker）。\n"
        "4. 【事实零偏差】顺带核验数值、百分比、否定逻辑与断言强弱，发现误翻立即纠正。\n"
        "5. 【最小改写 & 格式红线】：\n"
        "   - 已经自然准确的段落**不要改动**（不要放入 `issues`），只输出确实存在不通顺、翻译腔、术语漂移或语义偏差的块。\n"
        "   - 严禁删减原文信息，严禁增添原文没有的观点。\n"
        "   - 必须 100% 完整保留原块中的 `\\n\\n` 换行、独立加粗小标题 `**...**`、列表结构、粗斜体、行内代码 `` `...` `` 及全部 Markdown 超链接 `[译文](原URL)`（URL 一字不改）。\n"
        "   - 中文全角冒号 `：` 后不加半角空格。\n"
        "返回严格符合 Schema 的 JSON：`revised_title_zh`（无需改动时填 `null`）、`title_note`、`issues`、`caption_fixes`。"
    )

    chunks = _chunk_review_pairs(text_pairs, max_chars=50000) or [[]]
    applied_notes: list[dict[str, str]] = []
    title_revised = False
    captions_revised = 0
    rejected_revisions = 0

    for idx, chunk in enumerate(chunks):
        user_payload: dict[str, Any] = {
            "article_title_en": str((source_doc.get("meta") or {}).get("title") or ""),
            "article_title_zh": str((dst.get("meta") or {}).get("title_zh") or ""),
            "chunk_index": f"{idx + 1}/{len(chunks)}",
            "glossary": merged_glossary,
            "blocks": chunk,
        }
        if idx == 0 and caption_pairs:
            user_payload["captions"] = caption_pairs

        user_str = json.dumps(user_payload, ensure_ascii=False)
        if reviewer["provider"] == "gemini_native":
            res = _gemini_interactions_json(
                system_instruction=editor_sys,
                user_input=user_str,
                response_schema=FULL_REVIEW_JSON_SCHEMA,
                model=reviewer["model"],
                api_key=reviewer["api_key"],
                base_url=reviewer["base_url"],
                thinking_level=reviewer.get("thinking_level") or "medium",
            )
        else:
            res = _openai_json(
                [
                    {"role": "system", "content": editor_sys},
                    {"role": "user", "content": user_str},
                ],
                model=reviewer["model"],
                api_key=reviewer["api_key"],
                base_url=reviewer["base_url"],
                temperature=0.15,
            )

        # 1) Optional title polish (only on first chunk)
        if idx == 0:
            rev_title = res.get("revised_title_zh")
            if isinstance(rev_title, str):
                rev_title_clean = _polish_zh_punctuation(rev_title.strip())
                old_title = str((dst.get("meta") or {}).get("title_zh") or "")
                if rev_title_clean and rev_title_clean != old_title and CJK_CHAR_RE.search(rev_title_clean):
                    dst["meta"]["title_zh"] = rev_title_clean
                    if validate_translated_doc(source_doc, dst, article_dir=article_dir):
                        dst["meta"]["title_zh"] = old_title
                        rejected_revisions += 1
                    else:
                        title_revised = True
                        applied_notes.append(
                            {
                                "id": "title_zh",
                                "issue": str(res.get("title_note") or "标题润色")[:160],
                            }
                        )

        # 2) Body block fluency & accuracy revisions with per-block rollback guard
        chunk_ids = {item["id"] for item in chunk}
        raw_issues = res.get("issues")
        for item in raw_issues if isinstance(raw_issues, list) else []:
            if not isinstance(item, dict):
                continue
            bid = str(item.get("id") or "").strip()
            revised = _polish_zh_punctuation(str(item.get("revised_text_zh") or "").strip())
            if not bid or not revised or bid not in chunk_ids or bid not in dst_by_id:
                continue
            target_block = dst_by_id[bid]
            if target_block.get("locked") or target_block.get("type") in NON_TRANSLATABLE_BLOCK_TYPES:
                continue
            old_text = str(target_block.get("text_zh") or "")
            if revised == old_text:
                continue
            target_block["text_zh"] = revised
            if validate_translated_doc(source_doc, dst, article_dir=article_dir):
                target_block["text_zh"] = old_text
                rejected_revisions += 1
            else:
                applied_notes.append({"id": bid, "issue": str(item.get("issue") or "通顺度润色")[:160]})

        # 3) Image caption revisions (first chunk)
        if idx == 0:
            cap_ids = {item["id"] for item in caption_pairs}
            raw_caps = res.get("caption_fixes")
            for item in raw_caps if isinstance(raw_caps, list) else []:
                if not isinstance(item, dict):
                    continue
                bid = str(item.get("id") or "").strip()
                revised_cap = _polish_zh_punctuation(str(item.get("revised_caption_zh") or "").strip())
                if not bid or not revised_cap or bid not in cap_ids or bid not in dst_by_id:
                    continue
                target_block = dst_by_id[bid]
                if target_block.get("type") != "image":
                    continue
                old_cap = str(target_block.get("caption_zh") or "")
                if revised_cap == old_cap:
                    continue
                target_block["caption_zh"] = revised_cap
                if validate_translated_doc(source_doc, dst, article_dir=article_dir):
                    target_block["caption_zh"] = old_cap
                    rejected_revisions += 1
                else:
                    captions_revised += 1
                    applied_notes.append(
                        {"id": f"{bid}:caption", "issue": str(item.get("issue") or "图注润色")[:160]}
                    )

    block_revisions = sum(1 for n in applied_notes if n["id"] != "title_zh" and not n["id"].endswith(":caption"))
    print(
        f"[INFO] Editorial review ({reviewer['provider']} / {reviewer['model']}, scope=full_article): "
        f"checked={len(text_pairs)} blocks + {len(caption_pairs)} captions, "
        f"revised_blocks={block_revisions}, title_revised={title_revised}, "
        f"captions_revised={captions_revised}, rejected={rejected_revisions}"
    )
    return {
        "enabled": True,
        "provider": reviewer["provider"],
        "model": reviewer["model"],
        "scope": "full_article",
        "checked_blocks": len(text_pairs),
        "checked_captions": len(caption_pairs),
        "revisions_applied": len(applied_notes),
        "title_revised": title_revised,
        "captions_revised": captions_revised,
        "rejected_revisions": rejected_revisions,
        "notes": applied_notes,
    }


def _run_fast_semantic_review(
    source_doc: dict[str, Any],
    dst: dict[str, Any],
    merged_glossary: dict[str, str],
    *,
    article_dir: Path | None,
    model: str,
    api_key: str,
    base_url: str,
) -> dict[str, Any]:
    """Run review pass: full-article fluency polish when GEMINI_API_KEY/REVIEW_API_KEY is set, else fast high-risk audit."""
    reviewer = resolve_review_config(
        translator_model=model,
        translator_api_key=api_key,
        translator_base_url=base_url,
    )
    if reviewer["scope"] == "full_article":
        return _run_full_article_fluency_review(
            source_doc,
            dst,
            merged_glossary,
            article_dir=article_dir,
            reviewer=reviewer,
        )

    risk_blocks = _select_high_risk_blocks(source_doc, dst)
    if not risk_blocks:
        return {
            "enabled": True,
            "provider": reviewer["provider"],
            "model": model,
            "scope": "high_risk_only",
            "checked_blocks": 0,
            "revisions_applied": 0,
            "notes": [],
        }

    review_sys = (
        "你是极其严谨的 AI 技术译审专家。请对给定的高风险译文块执行快速精确性复核，重点核查：\n"
        "1. 数值、百分比、金额、倍数、版本及比较边界（如 over $100 与 >= 100 的区别）是否 100% 准确；\n"
        "2. 否定关系、双重否定、例外条件（not / never / without / unless / doesn't mean）是否误翻或逻辑反转；\n"
        "3. 断言强弱与限定词（might / may / must / only / always / rarely）是否被擅自夸大或弱化；\n"
        "4. 术语跨块漂移、重复英文括注与高危直译词：检查同一术语前后译法是否打架、是否重复出现已在前文括注过的「（English Term）」、"
        "以及是否误将 `disposable` 译作“一次性”（应为无状态、可随时销毁重建）、将 `durable` 译作“相当持久”（应为持久化/持久化容错）、"
        "或将 `Pull Request`/`Issue` 生硬汉化成“拉取请求/议题”。\n"
        "规则：\n"
        "- 若译文已经准确忠实原文且无上述术语/重复括注/高危直译硬伤，绝对不要吹毛求疵，直接跳过不要放入 issues。\n"
        "- 若确有实质性数值/否定/断言偏差或上述术语/重复括注/高危直译问题，仅修正问题处，且必须完整保留原有段落内 \\n\\n 换行、"
        "独立加粗小标题 **...**、列表标记、粗斜体/行内代码以及全部超链接 [译文](原URL)，中文全角冒号 `：` 后不加半角空格。\n"
        '返回严格 JSON：{"issues": [{"id": "b0003", "issue": "简述偏差", "revised_text_zh": "修正后完整该块译文"}]}'
    )
    res = _openai_json(
        [
            {"role": "system", "content": review_sys},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "glossary": merged_glossary,
                        "blocks_to_audit": risk_blocks,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        model=model,
        api_key=api_key,
        base_url=base_url,
        temperature=0.1,
    )

    block_by_id = {b["id"]: b for b in dst.get("blocks") or []}
    applied_notes: list[dict[str, str]] = []
    raw_issues = res.get("issues")
    for item in raw_issues if isinstance(raw_issues, list) else []:
        if not isinstance(item, dict):
            continue
        bid = str(item.get("id") or "").strip()
        revised = _polish_zh_punctuation(str(item.get("revised_text_zh") or "").strip())
        if not bid or not revised or bid not in block_by_id:
            continue
        target_block = block_by_id[bid]
        if target_block.get("locked") or target_block.get("type") in NON_TRANSLATABLE_BLOCK_TYPES:
            continue
        old_text = target_block.get("text_zh") or ""
        if revised == old_text:
            continue
        # Test-apply and verify structural integrity does not regress
        target_block["text_zh"] = revised
        if validate_translated_doc(source_doc, dst, article_dir=article_dir):
            target_block["text_zh"] = old_text
        else:
            applied_notes.append({"id": bid, "issue": str(item.get("issue") or "")[:160]})

    return {
        "enabled": True,
        "provider": reviewer["provider"],
        "model": model,
        "scope": "high_risk_only",
        "checked_blocks": len(risk_blocks),
        "revisions_applied": len(applied_notes),
        "notes": applied_notes,
    }


def translate_article_with_openai(
    source_doc: dict[str, Any],
    base_glossary: dict[str, str],
    preferences: dict[str, Any],
    *,
    article_dir: Path | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Run full 3-step OpenAI translation + structural diff repair + optional semantic review."""
    key = (api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not set.")
    endpoint = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip()
    mdl = (model or os.environ.get("OPENAI_MODEL") or "gpt-4.1").strip()
    trans_cfg = preferences.get("translation") or {}
    layout_cfg = preferences.get("layout") or {}
    chunk_max = int(trans_cfg.get("chunk_max_chars") or 4500)
    semantic_review_enabled = bool(trans_cfg.get("semantic_review", True))
    include_brief = bool(layout_cfg.get("include_executive_brief", False))
    include_review = bool(layout_cfg.get("include_daily_review_questions", False))
    review_count = int(layout_cfg.get("review_question_count") or 3)

    meta = source_doc["meta"]
    blocks = source_doc["blocks"]
    preview_text = "\n".join(
        (b.get("plain_text") or b.get("text") or "") for b in blocks if not b.get("locked")
    )[:9000]

    # Step 1: Extract article-level title, category, glossary (and brief/questions ONLY when enabled)
    prep_sys = _build_prep_system_prompt(
        include_brief=include_brief,
        include_review=include_review,
        review_count=review_count,
    )
    prep = _openai_json(
        [
            {"role": "system", "content": prep_sys},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "title": meta["title"],
                        "author": f"{meta['author_name']} (@{meta['author_handle']})",
                        "base_glossary": base_glossary,
                        "article_excerpt": preview_text,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        model=mdl,
        api_key=key,
        base_url=endpoint,
    )

    raw_article_glossary = prep.get("article_glossary")
    article_glossary = (
        {
            str(k).strip(): str(v).strip()
            for k, v in raw_article_glossary.items()
            if str(k).strip() and v is not None and str(v).strip()
        }
        if isinstance(raw_article_glossary, dict)
        else {}
    )
    merged_glossary = dict(base_glossary)
    merged_glossary.update(article_glossary)

    # Step 2: Chunked block-level translation preserving layout, subheadings, lists, styles & links
    chunks = _chunk_translatable_blocks(blocks, max_chars=chunk_max)
    translated_map: dict[str, str] = {}
    trans_sys = (
        "你是顶级中文科技媒体技术编译。请逐块将给定的结构化文本块精准翻译为自然、专业、流畅的中文。\n"
        "硬性规则：\n"
        "1. 必须原样保留每个块的 id，严禁合并、拆分或遗漏任何块。\n"
        "2. 完整保留段落内部的 `\\n\\n` 双换行分段结构与单换行 `\\n` 列表结构，严禁把多段合并成一段。\n"
        "3. 完整保留原文中的独立加粗小标题行 `**...**`（如独立成行的 `**小标题**`），不要改成 `#` 标题，不要去掉 `**`，也不要在纯小标题末尾擅自加句号。\n"
        "4. 完整保留无序列表（`- ` / `* ` / `• `）与有序列表（`1. ` / `2. `）的行首标记，以及全部行内 Markdown 样式：`***粗斜体***`、`**加粗**`、`*斜体*`、`` `行内代码` `` 和全部超链接 `[译文](原URL)`，绝不能丢失、改写或截断任何 URL。\n"
        "5. 严格遵守给定术语表：带英文括注的术语仅在全篇首次出现时采用「中文（English Term）」格式，此后及后续块一律只用对应中文译名、严禁重复括注（即使遇到重复段落也仅首次括注一次）；代码标识符/函数名/变量名/模型名保持英文原样。若输入中 `already_annotated_terms` 非空，以下术语已在前文完成首次英文括注，本块严禁再次加英文括注，且全篇译法必须与前文保持严格一致。\n"
        "6. 严禁漏译、偷懒总结或擅自夸大/弱化作者原意；数字、百分比、金额、比较边界、否定关系、假设与断言必须 100% 忠实原文。\n"
        "7. 去翻译腔与中文排版硬规则：\n"
        "   - 意译英语习语，严禁“让你走得很远 / 涵盖了很多内容 / 现实地说 / 哇哦”式译制片直译；\n"
        "   - 拆解“就……而言 / 并没有什么能阻止……”等英文长定语与从句，采用自然流畅的中文技术写作语序；\n"
        "   - 遵守国内工程界习惯词：`GitHub PR`、`Linear Issue`、`Webhook`、`Store` 禁止生硬汉化成“拉取请求/议题”；`disposable` 译作“无状态、可随时销毁重建”（禁译“一次性”）；`durable` 译作“持久化 / 持久化容错”（禁译“相当持久”）；\n"
        "   - 标点与高频词规范：中文全角冒号 `：` 后禁止加半角空格（如 `**排队：**等待……`），同一常用词全篇前后一致（如 `email` 统一译“邮件”，勿与“电子邮件”混用）。\n"
        '返回严格 JSON：{"translations": [{"id": "b0001", "text_zh": "..."}]}'
    )

    prev_tail = ""
    already_annotated_terms: list[str] = []
    already_annotated_seen: set[str] = set()
    for chunk in chunks:
        chunk_input = [
            {"id": b["id"], "type": b["type"], "text": b["text"], "required_links": b.get("links") or []}
            for b in chunk
        ]
        user_payload: dict[str, Any] = {
            "article_title": meta["title"],
            "glossary": merged_glossary,
            "previous_context_tail": prev_tail[-400:],
            "already_annotated_terms": list(already_annotated_terms),
            "blocks": chunk_input,
        }
        if already_annotated_terms:
            user_payload["already_annotated_rule"] = (
                "以下术语已在前文完成首次英文括注，本块严禁再次加英文括注，且全篇译法必须与前文保持严格一致。"
            )
        res = _openai_json(
            [
                {"role": "system", "content": trans_sys},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False),
                },
            ],
            model=mdl,
            api_key=key,
            base_url=endpoint,
        )
        raw_translations = res.get("translations")
        for item in raw_translations if isinstance(raw_translations, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("id") and item.get("text_zh") is not None:
                translated_map[str(item["id"])] = _polish_zh_punctuation(str(item["text_zh"]).strip())
        for b in chunk:
            b_zh = translated_map.get(b["id"], "")
            if b_zh:
                _update_annotated_terms(already_annotated_terms, already_annotated_seen, b_zh)
        if chunk:
            prev_tail = translated_map.get(chunk[-1]["id"], "")

    # Translate non-empty image captions (caption -> caption_zh) when present
    caption_map = _translate_image_captions(
        blocks,
        article_title=meta["title"],
        merged_glossary=merged_glossary,
        already_annotated_terms=already_annotated_terms,
        chunk_max=chunk_max,
        model=mdl,
        api_key=key,
        base_url=endpoint,
    )

    # Assemble translated doc
    dst = copy.deepcopy(source_doc)
    editorial_cat = str((source_doc.get("editorial") or {}).get("category") or "").strip().lower()
    prep_cat = str(prep.get("category") or "").strip().lower()
    if editorial_cat in VALID_CATEGORIES:
        final_cat = editorial_cat
    elif prep_cat in VALID_CATEGORIES:
        final_cat = prep_cat
    else:
        final_cat = "frontier"

    raw_title_zh = _polish_zh_punctuation(str(prep.get("title_zh") or "").strip())
    if (
        not raw_title_zh
        or raw_title_zh.lower() == (meta["title"] or "").strip().lower()
        or not re.search(r"[\u4e00-\u9fff]", raw_title_zh)
    ) and re.search(r"[A-Za-z]{3,}", meta["title"] or ""):
        try:
            t_res = _openai_json(
                [
                    {
                        "role": "system",
                        "content": '请将给定英文技术文章标题精准翻译为简体中文标题，返回严格 JSON：{"title_zh": "..."}',
                    },
                    {"role": "user", "content": json.dumps({"title": meta["title"], "glossary": merged_glossary}, ensure_ascii=False)},
                ],
                model=mdl,
                api_key=key,
                base_url=endpoint,
                temperature=0.1,
            )
            cand_t = _polish_zh_punctuation(str(t_res.get("title_zh") or "").strip())
            if cand_t and re.search(r"[\u4e00-\u9fff]", cand_t):
                raw_title_zh = cand_t
        except Exception as exc:
            print(f"[WARN] Fallback title_zh translation failed: {exc}", file=sys.stderr)
    dst["meta"]["title_zh"] = raw_title_zh or meta["title"]
    dst["meta"]["category"] = final_cat
    raw_brief = prep.get("executive_brief")
    raw_review = prep.get("review_questions")
    dst["executive_brief"] = raw_brief if (include_brief and isinstance(raw_brief, dict)) else {}
    dst["review_questions"] = raw_review if (include_review and isinstance(raw_review, list)) else []
    dst["glossary_used"] = article_glossary

    for b in dst["blocks"]:
        if b["type"] == "image":
            if b["id"] in caption_map:
                b["caption_zh"] = caption_map[b["id"]]
        elif not b.get("locked") and b["type"] not in NON_TRANSLATABLE_BLOCK_TYPES:
            b["text_zh"] = translated_map.get(b["id"], "")

    # Step 3a: Automated structural diff validation + targeted chunked per-block repair
    errors = validate_translated_doc(source_doc, dst, article_dir=article_dir)
    if errors:
        src_by_id = {b["id"]: b for b in blocks}
        dst_by_id = {b["id"]: b for b in dst["blocks"]}
        bad_text_ids: set[str] = set()
        bad_caption_ids: set[str] = set()
        for err in errors:
            m = BLOCK_ID_ERR_RE.match(err)
            if not m:
                continue
            bid = m.group(1)
            sb = src_by_id.get(bid)
            if not sb:
                continue
            if sb.get("type") == "image":
                if "caption" in err and (sb.get("caption") or "").strip():
                    bad_caption_ids.add(bid)
            elif not sb.get("locked") and sb.get("type") not in NON_TRANSLATABLE_BLOCK_TYPES:
                bad_text_ids.add(bid)

        if bad_text_ids:
            repair_blocks = [b for b in blocks if b["id"] in bad_text_ids]
            repair_chunks = _chunk_translatable_blocks(repair_blocks, max_chars=chunk_max)
            for r_chunk in repair_chunks:
                r_ids = {b["id"] for b in r_chunk}
                chunk_errors = [e for e in errors if any(e.startswith(f"{rid}:") for rid in r_ids)]
                repair_res = _openai_json(
                    [
                        {
                            "role": "system",
                            "content": (
                                trans_sys
                                + "\n注意：以下是结构校验失败的块，请务必修复报错并完整保留 \\n\\n 换行、独立加粗小标题 **...**、列表、粗斜体与全部超链接 URL。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": json.dumps(
                                {
                                    "errors": chunk_errors,
                                    "glossary": merged_glossary,
                                    "already_annotated_terms": list(already_annotated_terms),
                                    "blocks": [
                                        {
                                            "id": b["id"],
                                            "type": b["type"],
                                            "text": b["text"],
                                            "required_links": b.get("links") or [],
                                        }
                                        for b in r_chunk
                                    ],
                                },
                                ensure_ascii=False,
                            ),
                        },
                    ],
                    model=mdl,
                    api_key=key,
                    base_url=endpoint,
                )
                raw_repairs = repair_res.get("translations")
                for item in raw_repairs if isinstance(raw_repairs, list) else []:
                    if not isinstance(item, dict):
                        continue
                    bid = str(item.get("id") or "").strip()
                    if bid not in r_ids or bid not in dst_by_id:
                        continue
                    target = dst_by_id[bid]
                    if target.get("locked") or target.get("type") in NON_TRANSLATABLE_BLOCK_TYPES:
                        continue
                    if item.get("text_zh") is not None:
                        target["text_zh"] = _polish_zh_punctuation(str(item.get("text_zh") or "").strip())

        if bad_caption_ids:
            repair_cap_blocks = [b for b in blocks if b["id"] in bad_caption_ids]
            repaired_caps = _translate_image_captions(
                repair_cap_blocks,
                article_title=meta["title"],
                merged_glossary=merged_glossary,
                already_annotated_terms=already_annotated_terms,
                chunk_max=chunk_max,
                model=mdl,
                api_key=key,
                base_url=endpoint,
            )
            for bid, cap_zh in repaired_caps.items():
                if bid in dst_by_id and dst_by_id[bid].get("type") == "image":
                    dst_by_id[bid]["caption_zh"] = cap_zh

    pre_review_errors = validate_translated_doc(source_doc, dst, article_dir=article_dir)
    if pre_review_errors:
        raise RuntimeError(f"Translation failed structural validation after repair: {pre_review_errors[:10]}")

    # Step 3b: Fast high-risk semantic review for numbers, negations, assertions, terms, and literal traps
    if semantic_review_enabled:
        try:
            dst["semantic_review"] = _run_fast_semantic_review(
                source_doc,
                dst,
                merged_glossary,
                article_dir=article_dir,
                model=mdl,
                api_key=key,
                base_url=endpoint,
            )
        except Exception as exc:
            print(f"[WARN] Optional semantic review failed and was skipped: {exc}", file=sys.stderr)
            dst["semantic_review"] = {
                "enabled": True,
                "checked_blocks": 0,
                "revisions_applied": 0,
                "notes": [],
                "skipped_error": str(exc)[:240],
            }
    else:
        dst["semantic_review"] = {"enabled": False, "checked_blocks": 0, "revisions_applied": 0, "notes": []}

    final_errors = validate_translated_doc(source_doc, dst, article_dir=article_dir)
    if final_errors:
        raise RuntimeError(f"Translation failed final structural validation: {final_errors[:10]}")

    if article_dir:
        (article_dir / "translated_doc.json").write_text(
            json.dumps(dst, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return dst
