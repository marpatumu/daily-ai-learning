"""Rule pre-filter + OpenAI evidence-based 100-point article scorer with 14-day category balance."""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any

VALID_CATEGORIES = ("theory", "frontier", "engineering")
DEFAULT_CATEGORY_TARGETS: dict[str, float] = {
    "theory": 0.30,
    "frontier": 0.30,
    "engineering": 0.40,
}
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}

ENGAGEMENT_BAIT_PATTERNS = [
    r"\bcomment\s+[\"']?\w+[\"']?\s+to\s+get\b",
    r"\breply\s+[\"']?\w+[\"']?\s+and\s+i'?ll\s+dm\b",
    r"\bfollow\s+me\s+and\s+retweet\b",
    r"\bgiveaway\b",
    r"\bfree\s+prompt\s+pack\b",
]


def _parse_bool(val: Any) -> bool:
    """Strictly parse boolean flags from LLM JSON (string 'false'/'0'/'no' -> False)."""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        s = val.strip().lower()
        if s in {"false", "0", "no", "n", "off", "none", "null", ""}:
            return False
        if s in {"true", "1", "yes", "y", "on"}:
            return True
        return False
    return bool(val)


def _parse_json_object(content: Any) -> dict[str, Any]:
    """Parse LLM JSON object robustly (handles None, ```json fences, and non-dict guards)."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError("OpenAI scorer returned empty or null content")
    raw = content.strip()
    m = re.match(r"^```(?:json)?\s*\r?\n?(.*?)\r?\n?```$", raw, re.S | re.I)
    if m:
        raw = m.group(1).strip()
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"OpenAI scorer returned non-dict JSON: {type(parsed).__name__}")
    return parsed


def rule_prefilter(doc: dict[str, Any]) -> tuple[bool, str]:
    """Fast deterministic rejection of clickbait, thin posts, and empty extracts."""
    meta = doc.get("meta") or {}
    blocks = doc.get("blocks") or []
    source_type = meta.get("source_type") or "tweet"
    word_count = int(meta.get("word_count") or 0)
    sampled_blocks = blocks if len(blocks) <= 35 else (blocks[:25] + blocks[-10:])
    full_text = "\n".join(b.get("plain_text") or b.get("text") or "" for b in sampled_blocks)

    for pat in ENGAGEMENT_BAIT_PATTERNS:
        if re.search(pat, full_text, re.I):
            return False, f"engagement_bait:{pat}"

    if source_type == "x_article":
        if word_count < 250 or len(blocks) < 5:
            return False, f"thin_article(words={word_count},blocks={len(blocks)})"
        return True, "pass:x_article"

    if source_type == "external_article":
        if word_count < 300:
            return False, f"thin_external(words={word_count})"
        return True, "pass:external_article"

    if word_count < 160:
        return False, f"short_post(words={word_count})"
    return True, f"pass:{source_type}"


def compute_category_balance(
    recent_delivered: list[dict[str, Any]],
    targets: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute 14-day delivered category ratios and deficits to guide weekly rotation."""
    raw_targets = dict(DEFAULT_CATEGORY_TARGETS)
    if isinstance(targets, dict):
        for cat in VALID_CATEGORIES:
            if cat in targets:
                try:
                    raw_targets[cat] = max(0.0, float(targets[cat]))
                except (TypeError, ValueError):
                    pass
    total_weight = sum(raw_targets.values()) or 1.0
    norm_targets = {cat: round(raw_targets[cat] / total_weight, 4) for cat in VALID_CATEGORIES}

    counts = {cat: 0 for cat in VALID_CATEGORIES}
    ordered_valid: list[str] = []
    for row in recent_delivered or []:
        cat = str(row.get("category") or "").strip().lower()
        if cat in counts:
            counts[cat] += 1
            ordered_valid.append(cat)

    total_recent = sum(counts.values())
    if total_recent > 0:
        actual_ratios = {cat: round(counts[cat] / total_recent, 4) for cat in VALID_CATEGORIES}
        deficits = {cat: round(norm_targets[cat] - actual_ratios[cat], 4) for cat in VALID_CATEGORIES}
    else:
        actual_ratios = {cat: 0.0 for cat in VALID_CATEGORIES}
        deficits = {cat: 0.0 for cat in VALID_CATEGORIES}

    streak_cat = ordered_valid[0] if ordered_valid else ""
    streak_len = 0
    for c in ordered_valid:
        if c == streak_cat:
            streak_len += 1
        else:
            break

    priority_order = sorted(
        VALID_CATEGORIES,
        key=lambda c: (deficits[c], norm_targets[c]),
        reverse=True,
    )
    return {
        "total_recent": total_recent,
        "counts": counts,
        "target_ratios": norm_targets,
        "actual_ratios": actual_ratios,
        "deficits": deficits,
        "priority_order": priority_order,
        "most_recent_category": streak_cat,
        "recent_streak_length": streak_len,
    }


def _retry_delay(attempt: int, base_backoff: float, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            val = float(retry_after.strip())
            if val > 0:
                return min(val, 30.0)
        except ValueError:
            pass
    return min(base_backoff * (2**attempt), 30.0)


def _openai_chat_json(
    messages: list[dict[str, str]],
    *,
    model: str,
    api_key: str,
    base_url: str,
    temperature: float = 0.1,
    timeout: int = 90,
    max_retries: int = 3,
    base_backoff: float = 1.5,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": 8192,
        "response_format": {"type": "json_object"},
    }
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
            content = data["choices"][0]["message"].get("content")
            return _parse_json_object(content)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", "replace")[:280]
            except Exception:
                err_body = ""
            if exc.code in RETRYABLE_HTTP_CODES and attempt < max_retries:
                ra = exc.headers.get("Retry-After") if exc.headers else None
                time.sleep(_retry_delay(attempt, base_backoff, ra))
                last_exc = RuntimeError(f"OpenAI scorer HTTP {exc.code}: {err_body}")
                continue
            raise RuntimeError(f"OpenAI scorer HTTP {exc.code}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError, ValueError, TypeError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(_retry_delay(attempt, base_backoff))
                continue
            raise RuntimeError(f"OpenAI scorer request failed: {exc}") from exc

    raise RuntimeError(f"OpenAI scorer exhausted retries: {last_exc}")


def score_candidates_with_openai(
    docs: list[dict[str, Any]],
    recent_delivered: list[dict[str, Any]],
    preferences: dict[str, Any],
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
) -> list[dict[str, Any]]:
    """Score extracted candidate articles with explicit textual evidence and weekly rotation balance."""
    if not docs:
        return []
    key = (api_key or os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("OPENAI_API_KEY is required for OpenAI scoring.")
    endpoint = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").strip()
    mdl = (model or os.environ.get("OPENAI_SCREEN_MODEL") or os.environ.get("OPENAI_MODEL") or "gpt-4.1-mini").strip()

    balance = compute_category_balance(recent_delivered, preferences.get("weekly_category_targets"))
    recent_titles = [f"- [{r.get('category')}] {r.get('title')}" for r in recent_delivered[:30]]
    summaries = []
    for idx, d in enumerate(docs):
        m = d["meta"]
        excerpt_blocks = [
            (b.get("plain_text") or b.get("text") or "")[:300]
            for b in d["blocks"]
            if b["type"] in {"h1", "h2", "p", "quote"}
        ][:12]
        code_cnt = sum(1 for b in d["blocks"] if b["type"] == "code")
        img_cnt = sum(1 for b in d["blocks"] if b["type"] == "image")
        summaries.append(
            {
                "idx": idx,
                "tweet_id": m["tweet_id"],
                "source_type": m["source_type"],
                "author": f"{m['author_name']} (@{m['author_handle']})",
                "title": m["title"],
                "word_count": m["word_count"],
                "code_blocks": code_cnt,
                "images": img_cnt,
                "metrics": m.get("metrics") or {},
                "excerpt": "\n".join(excerpt_blocks)[:2400],
            }
        )

    max_pick = max(1, int(preferences.get("daily_article_max", 1)))
    system_prompt = (
        f"你是资深 AI 技术主编，负责为每日专刊精选最高质量的 {max_pick} 篇非重复深度长文。"
        "请对候选英文/中文 AI 文章进行严格证据式百分制打分，禁止仅凭作者名气或高点赞给高分。\n"
        "评分维度总分 100：技术深度与信息密度(25)、一手证据与可信度(20)、可学习性与清晰度(15)、"
        "实战或理论启发(15)、与AI深度学习匹配度(15)、相对近期已读内容的新颖增量(10)。\n"
        "请仅依据文章主题内容准确判定所属栏目 category（theory=原理与理论 | frontier=前沿与洞察 | engineering=工程与实战）；"
        "total_score 必须完全基于文章本身客观质量与相对 recent_delivered_14d 的内容新颖度独立打分，"
        "禁止因栏目比例或配额人为加减分（14 天栏目轮换由下游代码统一加权控制）。\n"
        "必须为每篇提供：category (theory | frontier | engineering)、total_score (0-100)、"
        "is_semantic_duplicate (bool)、evidence_quote (引用原文关键片段证明价值)、reason_zh (中文推荐/淘汰理由)。\n"
        '严格返回 JSON 对象：{"evaluations": [{"idx": 0, "category": "engineering", "total_score": 88, '
        '"is_semantic_duplicate": false, "evidence_quote": "...", "reason_zh": "..."}]}'
    )
    user_prompt = json.dumps(
        {
            "daily_article_max": max_pick,
            "recent_delivered_14d": recent_titles,
            "weekly_category_targets": balance["target_ratios"],
            "category_balance_14d": balance,
            "candidates": summaries,
        },
        ensure_ascii=False,
    )
    result = _openai_chat_json(
        [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        model=mdl,
        api_key=key,
        base_url=endpoint,
    )
    raw_evals = result.get("evaluations")
    if not isinstance(raw_evals, list):
        raw_evals = []
    evals: dict[int, dict[str, Any]] = {}
    for e in raw_evals:
        if not isinstance(e, dict) or "idx" not in e:
            continue
        try:
            idx_val = int(e["idx"])
        except (TypeError, ValueError):
            continue
        if 0 <= idx_val < len(docs):
            evals[idx_val] = e

    if docs and not evals:
        raise RuntimeError(
            f"Scorer returned 0 valid evaluations for {len(docs)} candidates (raw keys={list(result.keys())})"
        )

    def _safe_score(ev: dict[str, Any]) -> float:
        try:
            return float(ev.get("total_score", 0))
        except (TypeError, ValueError):
            return 0.0

    summary_log = sorted(
        [
            (
                docs[i]["meta"].get("tweet_id", ""),
                _safe_score(ev),
                ev.get("category", "?"),
                _parse_bool(ev.get("is_semantic_duplicate")),
                (docs[i]["meta"].get("title") or "")[:45],
            )
            for i, ev in evals.items()
        ],
        key=lambda x: x[1],
        reverse=True,
    )
    print(f"[INFO] Scorer evaluated {len(evals)}/{len(docs)}; top={summary_log[:5]}", file=sys.stderr)

    min_score = float(preferences.get("min_quality_score", 80))
    total_recent = int(balance["total_recent"])
    confidence = min(1.0, total_recent / 5.0) if total_recent > 0 else 0.0

    ranked: list[dict[str, Any]] = []
    seen_tids: set[str] = set()
    seen_hashes: set[str] = set()

    for idx, d in enumerate(docs):
        ev = evals.get(idx)
        if not ev:
            continue
        if _parse_bool(ev.get("is_semantic_duplicate")):
            continue
        score = _safe_score(ev)
        if score < min_score:
            continue

        meta = d.get("meta") or {}
        tid = str(meta.get("tweet_id") or "")
        chash = str(meta.get("content_hash") or "")
        if (tid and tid in seen_tids) or (chash and chash in seen_hashes):
            continue
        if tid:
            seen_tids.add(tid)
        if chash:
            seen_hashes.add(chash)

        raw_cat = str(ev.get("category") or "frontier").strip().lower()
        cat = raw_cat if raw_cat in VALID_CATEGORIES else "frontier"

        # Bounded weekly rotation nudge among already-qualifying (>= min_score) articles.
        deficit = float(balance["deficits"].get(cat, 0.0))
        bal_adj = deficit * 10.0 * confidence
        if (
            total_recent >= 2
            and balance["most_recent_category"] == cat
            and balance["recent_streak_length"] >= 2
            and deficit < 0
        ):
            bal_adj -= 0.5
        bal_adj = round(max(-3.5, min(4.0, bal_adj)), 2)
        eff_score = round(score + bal_adj, 2)

        d["editorial"] = {
            "category": cat,
            "score": score,
            "balance_adjustment": bal_adj,
            "effective_score": eff_score,
            "evidence_quote": ev.get("evidence_quote", ""),
            "reason_zh": ev.get("reason_zh", ""),
        }
        ranked.append(d)

    ranked.sort(
        key=lambda x: (
            x["editorial"]["effective_score"],
            x["editorial"]["score"],
            int((x.get("meta") or {}).get("word_count") or 0),
        ),
        reverse=True,
    )
    return ranked[:max_pick]
