"""Comprehensive offline cloud-mock tests for the Daily AI Learning Workflow (stdlib unittest only)."""
from __future__ import annotations

import copy
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src.config import load_json_config
from src.delivery.feishu import build_summary_markdown, push_edition_to_feishu
from src.discovery.bestblogs import discover_via_bestblogs
from src.discovery.twitterapi_io import (
    _batch_author_queries,
    discover_via_twitterapi_io,
    fetch_article_fallback,
)
from src.pipeline import (
    _extract_single_candidate,
    _twitterapi_fallback_to_ir,
    cmd_check_env,
    cmd_run,
)
from src.ranking.scorer import compute_category_balance, score_candidates_with_openai
from src.rendering.build_html import build_edition_html
from src.storage.db import WorkflowDB, compute_content_hash, normalize_url
from src.translation.openai_translator import (
    _build_prep_system_prompt,
    _openai_json,
    translate_article_with_openai,
)
from src.translation.validator import validate_translated_doc


class _FakeHTTPResponse:
    """Minimal context-manager HTTP response compatible with urllib.request.urlopen."""

    def __init__(self, body: bytes | str, *, status: int = 200, headers: dict[str, str] | None = None):
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status
        self.headers = Message()
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _http_error(code: int, body: str = "rate limit", headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    hdrs = Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return urllib.error.HTTPError(
        url="https://mock.invalid/api",
        code=code,
        msg=f"HTTP {code}",
        hdrs=hdrs,
        fp=io.BytesIO(body.encode("utf-8")),
    )


def _openai_chat_envelope(payload: dict) -> _FakeHTTPResponse:
    body = {
        "id": "chatcmpl-mock",
        "choices": [{"message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)}}],
    }
    return _FakeHTTPResponse(json.dumps(body, ensure_ascii=False))


def _make_candidate_doc(
    tweet_id: str,
    *,
    title: str,
    author_name: str = "Alice Builder",
    author_handle: str = "alicebuilder",
    category: str = "engineering",
    word_count: int = 1600,
    cover_image_path: str = "",
    include_link_and_risk: bool = False,
) -> dict:
    blocks = [
        {
            "id": "b0001",
            "type": "h2",
            "text": "Core Architecture",
            "plain_text": "Core Architecture",
            "links": [],
            "locked": False,
        },
        {
            "id": "b0002",
            "type": "p",
            "text": (
                "Orders over $100 receive a 10% discount; read [OpenAI Research](https://openai.com/research) for proof.\n\n"
                "**Key Constraint**\n\n"
                "- Keep prompts deterministic\n"
                "- Never drop source links"
                if include_link_and_risk
                else "Deep technical walkthrough of LLM evaluation loops and deterministic harnesses."
            ),
            "plain_text": (
                "Orders over $100 receive a 10% discount; read OpenAI Research for proof."
                if include_link_and_risk
                else "Deep technical walkthrough of LLM evaluation loops and deterministic harnesses."
            ),
            "links": ["https://openai.com/research"] if include_link_and_risk else [],
            "locked": False,
        },
        {
            "id": "b0003",
            "type": "p",
            "text": "The worker must never retry unless error rate stays under 5%.",
            "plain_text": "The worker must never retry unless error rate stays under 5%.",
            "links": [],
            "locked": False,
        },
        {
            "id": "b0004",
            "type": "code",
            "code_lang": "python",
            "text": "def verify(x: int) -> bool:\n    return x > 100",
            "sha256": "878b915f0d93cc33349f2f75567b7783295d6e266d6f3f60e8c67f5eb6a02652",
            "locked": True,
        },
    ]
    # Recompute exact sha256 for code block
    import hashlib

    blocks[3]["sha256"] = hashlib.sha256(blocks[3]["text"].encode("utf-8")).hexdigest()
    plain = "\n".join(b.get("plain_text") or b.get("text") or "" for b in blocks)
    url = f"https://x.com/{author_handle}/status/{tweet_id}"
    return {
        "schema_version": 1,
        "meta": {
            "tweet_id": tweet_id,
            "article_id": f"art_{tweet_id}",
            "source_type": "x_article",
            "url": url,
            "canonical_url": normalize_url(url),
            "title": title,
            "title_zh": f"中文：{title}",
            "author_name": author_name,
            "author_handle": author_handle,
            "published_at": "Fri, 18 Dec 2026 14:00:00 +0000",
            "lang": "en",
            "category": category,
            "metrics": {"views": 185000, "likes": 1400, "bookmarks": 2100},
            "cover_image_url": "",
            "cover_image_path": cover_image_path,
            "word_count": word_count,
            "reading_minutes": max(3, round(word_count / 220)),
            "content_hash": compute_content_hash(f"{tweet_id}:{plain}"),
            "external_urls": [],
        },
        "blocks": blocks,
    }


class ConfigAndRotationScoringTests(unittest.TestCase):
    """Verify single-article production config and 14-day category-rotation scoring rules."""

    def test_default_preferences_single_monograph_zero_brief(self) -> None:
        prefs = load_json_config("preferences.json")
        self.assertEqual(prefs["daily_article_min"], 1)
        self.assertEqual(prefs["daily_article_max"], 1)
        self.assertEqual(prefs["min_quality_score"], 80)
        self.assertFalse(prefs["layout"]["include_executive_brief"])
        self.assertFalse(prefs["layout"]["include_daily_review_questions"])
        self.assertEqual(prefs["layout"]["review_question_count"], 0)
        self.assertTrue(prefs["translation"]["semantic_review"])
        targets = prefs["weekly_category_targets"]
        self.assertAlmostEqual(sum(targets.values()), 1.0, places=4)
        self.assertEqual(set(targets.keys()), {"theory", "frontier", "engineering"})

    def test_scorer_returns_strictly_one_and_rotates_by_14d_deficit(self) -> None:
        prefs = load_json_config("preferences.json")
        docs = [
            _make_candidate_doc("101", title="Engineering Harness Deep Dive", category="engineering"),
            _make_candidate_doc("102", title="Scaling Laws Theory Notes", category="theory"),
            _make_candidate_doc("103", title="Frontier Reasoning Systems", category="frontier"),
        ]
        # Past 14 days heavily skewed toward engineering (5 in a row -> negative deficit -0.60)
        recent_delivered = [
            {"title": f"Eng Post {i}", "category": "engineering"} for i in range(5)
        ]

        bal = compute_category_balance(recent_delivered, prefs["weekly_category_targets"])
        self.assertEqual(bal["total_recent"], 5)
        self.assertEqual(bal["most_recent_category"], "engineering")
        self.assertEqual(bal["recent_streak_length"], 5)
        self.assertLess(bal["deficits"]["engineering"], 0.0)
        self.assertGreater(bal["deficits"]["theory"], 0.0)
        self.assertEqual(bal["priority_order"][-1], "engineering")

        captured_user_payloads: list[dict] = []

        def fake_urlopen(req, timeout=90):
            req_body = json.loads(req.data.decode("utf-8"))
            captured_user_payloads.append(json.loads(req_body["messages"][1]["content"]))
            return _openai_chat_envelope(
                {
                    "evaluations": [
                        {
                            "idx": 0,
                            "category": "engineering",
                            "total_score": 86,
                            "is_semantic_duplicate": False,
                            "evidence_quote": "deterministic harnesses",
                            "reason_zh": "工程扎实",
                        },
                        {
                            "idx": 1,
                            "category": "theory",
                            "total_score": 85,
                            "is_semantic_duplicate": False,
                            "evidence_quote": "scaling laws",
                            "reason_zh": "原理深入",
                        },
                        {
                            "idx": 2,
                            "category": "frontier",
                            "total_score": 83,
                            "is_semantic_duplicate": False,
                            "evidence_quote": "reasoning systems",
                            "reason_zh": "前沿洞察",
                        },
                    ]
                }
            )

        with mock.patch("src.ranking.scorer.urllib.request.urlopen", side_effect=fake_urlopen):
            selected = score_candidates_with_openai(
                docs, recent_delivered, prefs, api_key="mock-openai-key"
            )

        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["meta"]["tweet_id"], "102")
        self.assertEqual(selected[0]["editorial"]["category"], "theory")
        self.assertGreater(selected[0]["editorial"]["balance_adjustment"], 0.0)
        self.assertEqual(captured_user_payloads[0]["daily_article_max"], 1)
        self.assertEqual(captured_user_payloads[0]["category_balance_14d"]["total_recent"], 5)

    def test_scorer_never_lowers_min_quality_threshold_for_deficit(self) -> None:
        prefs = load_json_config("preferences.json")
        docs = [
            _make_candidate_doc("201", title="Solid Engineering Guide", category="engineering"),
            _make_candidate_doc("202", title="Weak Theory Post", category="theory"),
        ]
        recent_delivered = [{"title": f"Eng {i}", "category": "engineering"} for i in range(6)]

        # Theory has huge deficit, but scores 79 (< min_quality_score=80) -> MUST be rejected!
        def fake_urlopen_below_threshold(req, timeout=90):
            return _openai_chat_envelope(
                {
                    "evaluations": [
                        {
                            "idx": 0,
                            "category": "engineering",
                            "total_score": 82,
                            "is_semantic_duplicate": False,
                            "evidence_quote": "real benchmark",
                            "reason_zh": "达标工程文",
                        },
                        {
                            "idx": 1,
                            "category": "theory",
                            "total_score": 79,
                            "is_semantic_duplicate": False,
                            "evidence_quote": "shallow",
                            "reason_zh": "未达 80 分门槛",
                        },
                    ]
                }
            )

        with mock.patch("src.ranking.scorer.urllib.request.urlopen", side_effect=fake_urlopen_below_threshold):
            selected = score_candidates_with_openai(
                copy.deepcopy(docs), recent_delivered, prefs, api_key="mock-openai-key"
            )
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["meta"]["tweet_id"], "201")
        self.assertGreaterEqual(selected[0]["editorial"]["score"], 80.0)

        # When ALL articles are < 80 or semantic duplicates -> returns empty list
        def fake_urlopen_all_rejected(req, timeout=90):
            return _openai_chat_envelope(
                {
                    "evaluations": [
                        {
                            "idx": 0,
                            "category": "engineering",
                            "total_score": 92,
                            "is_semantic_duplicate": True,
                            "evidence_quote": "dup",
                            "reason_zh": "语义重复",
                        },
                        {
                            "idx": 1,
                            "category": "theory",
                            "total_score": 78,
                            "is_semantic_duplicate": False,
                            "evidence_quote": "low",
                            "reason_zh": "低分淘汰",
                        },
                    ]
                }
            )

        with mock.patch("src.ranking.scorer.urllib.request.urlopen", side_effect=fake_urlopen_all_rejected):
            selected_empty = score_candidates_with_openai(
                copy.deepcopy(docs), recent_delivered, prefs, api_key="mock-openai-key"
            )
        self.assertEqual(selected_empty, [])

    def test_scorer_retries_http_429_and_503_with_backoff(self) -> None:
        prefs = load_json_config("preferences.json")
        docs = [_make_candidate_doc("301", title="Resilient Eval Loops")]
        calls = 0
        sleeps: list[float] = []

        def flaky_urlopen(req, timeout=90):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _http_error(429, "too many requests", headers={"Retry-After": "1"})
            if calls == 2:
                raise _http_error(503, "service unavailable")
            return _openai_chat_envelope(
                {
                    "evaluations": [
                        {
                            "idx": 0,
                            "category": "engineering",
                            "total_score": 90,
                            "is_semantic_duplicate": False,
                            "evidence_quote": "deterministic",
                            "reason_zh": "高分通过",
                        }
                    ]
                }
            )

        with (
            mock.patch("src.ranking.scorer.urllib.request.urlopen", side_effect=flaky_urlopen),
            mock.patch("src.ranking.scorer.time.sleep", side_effect=sleeps.append),
        ):
            selected = score_candidates_with_openai(docs, [], prefs, api_key="mock-openai-key")

        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [1.0, 3.0])
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["meta"]["tweet_id"], "301")


class OpenAITranslationAndResilienceTests(unittest.TestCase):
    """Verify Step 1 token-saving, 429/503 exponential backoff, and semantic_review link rollback."""

    def test_step1_skips_brief_and_review_when_disabled(self) -> None:
        prefs = load_json_config("preferences.json")
        prefs["translation"]["semantic_review"] = False
        src_doc = _make_candidate_doc("401", title="Testing for Coding Agents", include_link_and_risk=True)
        captured_requests: list[dict] = []

        def fake_urlopen(req, timeout=180):
            body = json.loads(req.data.decode("utf-8"))
            captured_requests.append(body)
            if len(captured_requests) == 1:
                # Even if OpenAI hallucinates extra brief/questions, translator must strip them!
                return _openai_chat_envelope(
                    {
                        "title_zh": "面向编程智能体的测试实践",
                        "category": "engineering",
                        "article_glossary": {"Harness": "测试框架（Harness）"},
                        "executive_brief": {"tldr_3_sentences": ["不应保留的导读"]},
                        "review_questions": ["不应保留的复盘题"],
                    }
                )
            return _openai_chat_envelope(
                {
                    "translations": [
                        {"id": "b0001", "text_zh": "核心架构"},
                        {
                            "id": "b0002",
                            "text_zh": (
                                "订单金额超过 $100 享 10% 折扣，详见 [OpenAI 研究](https://openai.com/research)。\n\n"
                                "**关键约束**\n\n"
                                "- 保持提示词确定性\n"
                                "- 绝不丢弃来源链接"
                            ),
                        },
                        {
                            "id": "b0003",
                            "text_zh": "除非错误率低于 5%，否则工作节点绝不可重试。",
                        },
                    ]
                }
            )

        with mock.patch("src.translation.openai_translator.urllib.request.urlopen", side_effect=fake_urlopen):
            translated = translate_article_with_openai(
                src_doc, {"Agent": "智能体（Agent）"}, prefs, api_key="mock-openai-key"
            )

        self.assertEqual(len(captured_requests), 2)
        step1_sys = captured_requests[0]["messages"][0]["content"]
        self.assertIn("不要生成导读（executive_brief）或复盘题（review_questions）", step1_sys)
        self.assertNotIn("tldr_3_sentences", step1_sys)
        self.assertNotIn("key_takeaways", step1_sys)

        step2_sys = captured_requests[1]["messages"][0]["content"]
        self.assertIn("\\n\\n", step2_sys)
        self.assertIn("**...**", step2_sys)
        self.assertIn("[译文](原URL)", step2_sys)

        self.assertEqual(translated["executive_brief"], {})
        self.assertEqual(translated["review_questions"], [])
        self.assertEqual(translated["meta"]["title_zh"], "面向编程智能体的测试实践")
        self.assertEqual(validate_translated_doc(src_doc, translated), [])

        # Contrast: when explicitly enabled, Step 1 prompt DOES request brief and review questions
        prompt_enabled = _build_prep_system_prompt(include_brief=True, include_review=True, review_count=3)
        self.assertIn("executive_brief", prompt_enabled)
        self.assertIn("tldr_3_sentences", prompt_enabled)
        self.assertIn("review_questions", prompt_enabled)

    def test_translator_http_429_503_exponential_backoff_and_4xx_failfast(self) -> None:
        attempts = 0
        sleeps: list[float] = []

        def flaky_urlopen(req, timeout=180):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise _http_error(429, "rate limited", headers={"Retry-After": "2"})
            if attempts == 2:
                raise _http_error(503, "upstream overloaded")
            return _openai_chat_envelope({"ok": True})

        with (
            mock.patch("src.translation.openai_translator.urllib.request.urlopen", side_effect=flaky_urlopen),
            mock.patch("src.translation.openai_translator.time.sleep", side_effect=sleeps.append),
        ):
            res = _openai_json(
                [{"role": "user", "content": "hi"}],
                model="gpt-4.1",
                api_key="mock-secret-key-no-leak",
                base_url="https://api.openai.com/v1",
                max_retries=3,
                base_backoff=1.5,
            )

        self.assertEqual(res, {"ok": True})
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [2.0, 3.0])

        # Non-retryable 401 must fail immediately without sleeping or leaking API key
        fail_sleeps: list[float] = []
        fail_attempts = 0

        def auth_fail(req, timeout=180):
            nonlocal fail_attempts
            fail_attempts += 1
            raise _http_error(401, "invalid api key")

        with (
            mock.patch("src.translation.openai_translator.urllib.request.urlopen", side_effect=auth_fail),
            mock.patch("src.translation.openai_translator.time.sleep", side_effect=fail_sleeps.append),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                _openai_json(
                    [{"role": "user", "content": "hi"}],
                    model="gpt-4.1",
                    api_key="mock-secret-key-no-leak",
                    base_url="https://api.openai.com/v1",
                )
        self.assertEqual(fail_attempts, 1)
        self.assertEqual(fail_sleeps, [])
        self.assertNotIn("mock-secret-key-no-leak", str(ctx.exception))

    def test_semantic_review_rolls_back_dropped_link_while_applying_valid_fix(self) -> None:
        prefs = load_json_config("preferences.json")
        prefs["translation"]["semantic_review"] = True
        src_doc = _make_candidate_doc("402", title="Strict Boundary Tests", include_link_and_risk=True)

        call_idx = 0

        def fake_urlopen(req, timeout=180):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                return _openai_chat_envelope(
                    {
                        "title_zh": "严格边界测试",
                        "category": "engineering",
                        "article_glossary": {},
                    }
                )
            if call_idx == 2:
                return _openai_chat_envelope(
                    {
                        "translations": [
                            {"id": "b0001", "text_zh": "核心架构"},
                            {
                                "id": "b0002",
                                "text_zh": (
                                    "订单金额满 $100 享 10% 折扣，详见 [OpenAI 研究](https://openai.com/research)。\n\n"
                                    "**关键约束**\n\n"
                                    "- 保持提示词确定性\n"
                                    "- 绝不丢弃来源链接"
                                ),
                            },
                            {
                                "id": "b0003",
                                "text_zh": "只要错误率高于 5%，工作节点就必须重试。",
                            },
                        ]
                    }
                )
            # Step 3b: semantic_review returns ONE destructive edit (drops link in b0002)
            # and ONE valid edit (fixes inverted negation in b0003).
            return _openai_chat_envelope(
                {
                    "issues": [
                        {
                            "id": "b0002",
                            "issue": "修正超过 $100 边界但误删链接",
                            "revised_text_zh": "订单金额超过 $100 享 10% 折扣，详见 OpenAI 研究。",
                        },
                        {
                            "id": "b0003",
                            "issue": "修复否定条件反转",
                            "revised_text_zh": "除非错误率低于 5%，否则工作节点绝不可重试。",
                        },
                    ]
                }
            )

        with mock.patch("src.translation.openai_translator.urllib.request.urlopen", side_effect=fake_urlopen):
            translated = translate_article_with_openai(
                src_doc, {}, prefs, api_key="mock-openai-key"
            )

        self.assertEqual(call_idx, 3)
        by_id = {b["id"]: b for b in translated["blocks"]}
        # Destructive edit on b0002 MUST be rolled back so the link survives
        self.assertIn("https://openai.com/research", by_id["b0002"]["text_zh"])
        # Valid edit on b0003 MUST be applied
        self.assertEqual(by_id["b0003"]["text_zh"], "除非错误率低于 5%，否则工作节点绝不可重试。")
        self.assertTrue(translated["semantic_review"]["enabled"])
        self.assertGreaterEqual(translated["semantic_review"]["checked_blocks"], 2)
        self.assertEqual(translated["semantic_review"]["revisions_applied"], 1)
        self.assertEqual([n["id"] for n in translated["semantic_review"]["notes"]], ["b0003"])
        self.assertEqual(validate_translated_doc(src_doc, translated), [])


class DiscoveryAndFallbackTests(unittest.TestCase):
    """Verify TwitterAPI.io query limits/budget, multi-shape fallback parsing, and BestBlogs fallback."""

    def test_twitterapi_query_length_cap_and_budget_limit(self) -> None:
        sources_cfg = load_json_config("sources.json")
        # Stress-test batching with real curated authors + 60 synthetic long handles
        stress_authors = list(sources_cfg["curated_authors"]) + [f"ai_researcher_handle_{i:02d}" for i in range(60)]
        batched = _batch_author_queries(stress_authors, since_date="2026-12-20", min_faves=80)
        self.assertGreaterEqual(len(batched), 3)
        for q in batched:
            self.assertLessEqual(len(q), 512, f"Query exceeded 512 chars: {len(q)}")

        # Test discover_via_twitterapi_io honors budget cap and <= 512 query length on every HTTP request
        cfg_small_budget = copy.deepcopy(sources_cfg)
        cfg_small_budget["author_search_options"]["max_candidates_per_run"] = 5

        observed_queries: list[str] = []
        req_count = 0

        def fake_urlopen(req, timeout=25):
            nonlocal req_count
            req_count += 1
            self.assertEqual(req.headers.get("X-api-key") or req.headers.get("X-API-Key"), "tw-mock-key")
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)
            q_str = qs["query"][0]
            observed_queries.append(q_str)
            self.assertLessEqual(len(q_str), 512)
            # Page 1 returns 3 tweets (including 1 duplicate), Page 2 returns 4 more -> budget 5 must cap at 5!
            if "cursor" not in qs:
                tweets = [
                    {"id": f"900{req_count}1", "text": "Article A", "author": {"userName": "karpathy", "name": "Andrej"}, "likeCount": 500},
                    {"id": f"900{req_count}2", "text": "Article B", "author": {"userName": "addyosmani", "name": "Addy"}, "likeCount": 400},
                    {"id": f"900{req_count}1", "text": "Duplicate A", "author": {"userName": "karpathy", "name": "Andrej"}, "likeCount": 500},
                ]
                return _FakeHTTPResponse(json.dumps({"tweets": tweets, "has_next_page": True, "next_cursor": "cursor_p2"}))
            tweets = [
                {"id": f"900{req_count}3", "text": "Article C", "author": {"userName": "simonw", "name": "Simon"}, "likeCount": 350},
                {"id": f"900{req_count}4", "text": "Article D", "author": {"userName": "swyx", "name": "swyx"}, "likeCount": 320},
                {"id": f"900{req_count}5", "text": "Article E", "author": {"userName": "rasbt", "name": "Sebastian"}, "likeCount": 310},
                {"id": f"900{req_count}6", "text": "Article F", "author": {"userName": "lilianweng", "name": "Lilian"}, "likeCount": 300},
            ]
            return _FakeHTTPResponse(json.dumps({"tweets": tweets, "has_next_page": True, "next_cursor": "cursor_p3"}))

        with mock.patch("src.discovery.twitterapi_io.urllib.request.urlopen", side_effect=fake_urlopen):
            cands = discover_via_twitterapi_io(cfg_small_budget, api_key="tw-mock-key")

        self.assertEqual(len(cands), 5)
        self.assertEqual(len({c["tweet_id"] for c in cands}), 5)
        # Should stop immediately after hitting cap on page 2 of first query (2 HTTP requests total)
        self.assertEqual(req_count, 2)
        self.assertTrue(all(len(q) <= 512 for q in observed_queries))

    def test_fetch_article_fallback_endpoints_and_multiformat_parsing(self) -> None:
        # 1) Endpoint fallback: /twitter/article returns empty -> automatically retries /twitter/tweet/get_article
        visited_urls: list[str] = []

        def fake_fallback_http(req, timeout=25):
            visited_urls.append(req.full_url)
            if "/twitter/article?" in req.full_url:
                return _FakeHTTPResponse(json.dumps({"status": "error", "msg": "not found"}))
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "article": {
                            "id": "art_fb_1",
                            "title": "Structured Contents Article",
                            "author": {"name": "Test Author", "userName": "testauthor"},
                            "contents": [
                                {"type": "header-two", "text": "Introduction"},
                                {"type": "p", "text": "Read https://openai.com/blog for benchmarks."},
                                {"type": "code", "lang": "python", "text": "print('hello')"},
                                {"type": "image", "image_url": "https://example.com/chart.png", "caption": "Fig 1"},
                            ],
                        }
                    }
                )
            )

        with mock.patch("src.discovery.twitterapi_io.urllib.request.urlopen", side_effect=fake_fallback_http):
            fb_contents = fetch_article_fallback("777001", api_key="tw-mock-key")

        self.assertEqual(len(visited_urls), 2)
        self.assertIn("/twitter/article?tweet_id=777001", visited_urls[0])
        self.assertIn("/twitter/tweet/get_article?tweetId=777001", visited_urls[1])

        with tempfile.TemporaryDirectory() as td:
            # Shape A: `contents` list
            doc_contents = _twitterapi_fallback_to_ir(fb_contents, "777001", Path(td) / "a", download_images=False)
            self.assertEqual([b["type"] for b in doc_contents["blocks"]], ["h2", "p", "code", "image"])
            self.assertTrue(doc_contents["blocks"][2]["locked"])
            self.assertEqual(doc_contents["meta"]["source_type"], "x_article")
            self.assertIn("https://openai.com/blog", doc_contents["meta"]["external_urls"])

            # Shape B: Draft.js `content.blocks` + `entityMap`
            fb_draftjs = {
                "article": {
                    "id": "art_fb_2",
                    "title": "DraftJS Fallback Essay",
                    "author": {"name": "Draft Author", "userName": "draftauthor"},
                    "content": {
                        "blocks": [
                            {"type": "header-two", "text": "Section One", "inlineStyleRanges": [], "entityRanges": []},
                            {
                                "type": "unstyled",
                                "text": "Bold check with Anthropic link.",
                                "inlineStyleRanges": [{"offset": 0, "length": 4, "style": "Bold"}],
                                "entityRanges": [{"offset": 16, "length": 9, "key": 0}],
                            },
                        ],
                        "entityMap": {"0": {"type": "LINK", "data": {"url": "https://anthropic.com/"}}},
                    },
                }
            }
            doc_draft = _twitterapi_fallback_to_ir(fb_draftjs, "777002", Path(td) / "b", download_images=False)
            self.assertEqual([b["type"] for b in doc_draft["blocks"]], ["h2", "p"])
            self.assertIn("**Bold**", doc_draft["blocks"][1]["text"])
            self.assertIn("[Anthropic](https://anthropic.com/)", doc_draft["blocks"][1]["text"])

            # Shape C: Multi-part `articles` list with Markdown body
            fb_multi = {
                "articles": [
                    {
                        "id": "art_fb_3",
                        "title": "Part One Title",
                        "author": {"name": "Multi Author", "userName": "multiauthor"},
                        "markdown": "## Overview\n\nFirst paragraph with https://arxiv.org/abs/2501.00001\n\n```bash\necho ok\n```",
                    },
                    {
                        "title": "Part Two Addendum",
                        "body": "- First item\n- Second item\n\n> Quoted insight",
                    },
                ]
            }
            doc_multi = _twitterapi_fallback_to_ir(fb_multi, "777003", Path(td) / "c", download_images=False)
            types_multi = [b["type"] for b in doc_multi["blocks"]]
            self.assertEqual(types_multi, ["h2", "p", "code", "divider", "h2", "ul", "ul", "quote"])
            self.assertTrue(doc_multi["blocks"][2]["locked"])
            self.assertTrue(doc_multi["meta"]["content_hash"])
            self.assertEqual(doc_multi["meta"]["canonical_url"], "https://x.com/i/status/777003")

            # Also verify _extract_single_candidate triggers fallback when FxTwitter returns an x.com/i/article stub
            stub_fx = {
                "code": 200,
                "message": "OK",
                "tweet": {
                    "id": "777004",
                    "url": "https://x.com/stubauthor/status/777004",
                    "text": "https://x.com/i/article/999888",
                    "author": {"name": "Stub Author", "screen_name": "stubauthor"},
                },
            }
            with (
                mock.patch.dict(os.environ, {"TWITTERAPI_IO_KEY": "tw-mock-key"}),
                mock.patch("src.pipeline.fetch_fxtwitter", return_value=stub_fx),
                mock.patch("src.pipeline.fetch_article_fallback", return_value=fb_draftjs) as mock_fb,
            ):
                stub_doc, _ = _extract_single_candidate("777004", Path(td) / "stub", {"follow_external_links": {"enabled": False}})
            mock_fb.assert_called_once_with("777004")
            self.assertEqual(stub_doc["meta"]["source_type"], "x_article")
            self.assertEqual(stub_doc["meta"]["title"], "DraftJS Fallback Essay")

    def test_pipeline_run_gracefully_falls_back_to_bestblogs_without_twitterapi_key(self) -> None:
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>BestBlogs</title>
          <item>
            <title>Curator quote pointing to original X Article</title>
            <link>https://x.com/curator_cn/status/8880001</link>
            <pubDate>Sun, 20 Dec 2026 08:00:00 GMT</pubDate>
          </item>
        </channel></rss>"""

        long_text = " ".join(["architecture", "agent", "evaluation", "harness", "testing"] * 65)
        fx_quote_wrapper = {
            "code": 200,
            "message": "OK",
            "tweet": {
                "id": "8880001",
                "url": "https://x.com/curator_cn/status/8880001",
                "text": "这篇英文长文非常值得一读！",
                "author": {"name": "Curator", "screen_name": "curator_cn"},
                "quote": {
                    "id": "8889999",
                    "url": "https://x.com/addyosmani/status/8889999",
                    "text": "https://x.com/i/article/555",
                    "author": {"name": "Addy Osmani", "screen_name": "addyosmani"},
                    "article": {"id": "555", "title": "Testing for coding agents"},
                    "likes": 1200,
                    "bookmarks": 1900,
                    "views": 180000,
                },
            },
        }
        fx_original_article = {
            "code": 200,
            "message": "OK",
            "tweet": {
                "id": "8889999",
                "url": "https://x.com/addyosmani/status/8889999",
                "text": "https://x.com/i/article/555",
                "author": {"name": "Addy Osmani", "screen_name": "addyosmani"},
                "created_at": "Fri Dec 18 14:00:00 +0000 2026",
                "likes": 1200,
                "bookmarks": 1900,
                "views": 180000,
                "article": {
                    "id": "555",
                    "title": "Testing for coding agents",
                    "content": {
                        "blocks": [
                            {"type": "header-two", "text": "Why tests matter for agents", "inlineStyleRanges": [], "entityRanges": []},
                            {"type": "unstyled", "text": long_text, "inlineStyleRanges": [], "entityRanges": []},
                            {"type": "unstyled", "text": "Paragraph two explaining deterministic assertions.", "inlineStyleRanges": [], "entityRanges": []},
                            {"type": "unstyled", "text": "Paragraph three explaining real services.", "inlineStyleRanges": [], "entityRanges": []},
                            {"type": "unstyled", "text": "Paragraph four explaining boundary checks.", "inlineStyleRanges": [], "entityRanges": []},
                        ],
                        "entityMap": {},
                    },
                },
            },
        }

        def fake_fx_dispatch(tid, *args, **kwargs):
            return fx_quote_wrapper if str(tid) == "8880001" else fx_original_article

        # First verify BestBlogs quote unwrapping directly
        sources_cfg = load_json_config("sources.json")
        sources_cfg["bestblogs_supplement"]["rss_urls"] = ["https://www.bestblogs.dev/mock.rss"]
        with (
            mock.patch("src.discovery.bestblogs._fetch_rss_xml", return_value=rss_xml),
            mock.patch("src.discovery.bestblogs.fetch_fxtwitter", side_effect=fake_fx_dispatch),
        ):
            bb_cands = discover_via_bestblogs(sources_cfg, force=True)
        self.assertEqual(len(bb_cands), 1)
        self.assertEqual(bb_cands[0]["tweet_id"], "8889999")
        self.assertIn("bestblogs_quote_unwrap", bb_cands[0]["discovery_origin"])

        # Now run pipeline.cmd_run without TWITTERAPI_IO_KEY in completely isolated temp dirs
        orig_tempdir = tempfile.tempdir
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                fake_pdf = td_path / "output" / "2026-12" / "2026-12-21" / "每日AI研读_2026-12-21.pdf"

                def fake_render_and_qa(**kwargs):
                    fake_pdf.parent.mkdir(parents=True, exist_ok=True)
                    fake_pdf.write_bytes(b"%PDF-1.4\n%mock pdf content\n" + b"0" * 2048)
                    return fake_pdf, {"passed": True, "num_pages": 5, "bytes": fake_pdf.stat().st_size, "errors": [], "warnings": []}

                def fake_score(docs, recent, prefs):
                    docs[0]["editorial"] = {"category": "engineering", "score": 91}
                    return docs[:1]

                def fake_translate(doc, glossary, prefs, article_dir=None):
                    tr = copy.deepcopy(doc)
                    tr["meta"]["title_zh"] = "面向编程智能体的测试实践"
                    tr["meta"]["category"] = "engineering"
                    for b in tr["blocks"]:
                        if not b.get("locked"):
                            b["text_zh"] = f"中文：{b['text'][:60]}"
                    return tr

                env_clean = {k: v for k, v in os.environ.items() if k != "TWITTERAPI_IO_KEY"}
                env_clean["FEISHU_OPEN_ID"] = "ou_mock_dryrun_user"
                env_clean["FEISHU_DELIVERY_MODE"] = "cloud_api"

                stdout_buf = io.StringIO()
                stderr_buf = io.StringIO()

                with (
                    mock.patch.dict(os.environ, env_clean, clear=True),
                    mock.patch("src.config.load_dotenv"),
                    mock.patch("src.pipeline.DATA_DIR", td_path / "data"),
                    mock.patch("src.pipeline.OUTPUT_DIR", td_path / "output"),
                    mock.patch("src.pipeline.STATE_DIR", td_path / "state"),
                    mock.patch("src.pipeline.RUNTIME_DIR", td_path / "runtime"),
                    mock.patch("src.config.DATA_DIR", td_path / "data"),
                    mock.patch("src.config.OUTPUT_DIR", td_path / "output"),
                    mock.patch("src.config.STATE_DIR", td_path / "state"),
                    mock.patch("src.config.RUNTIME_DIR", td_path / "runtime"),
                    mock.patch("src.pipeline.discover_via_twitterapi_io") as mock_tw,
                    mock.patch("src.discovery.bestblogs._fetch_rss_xml", return_value=rss_xml),
                    mock.patch("src.discovery.bestblogs.fetch_fxtwitter", side_effect=fake_fx_dispatch),
                    mock.patch("src.pipeline.fetch_fxtwitter", side_effect=fake_fx_dispatch),
                    mock.patch("src.pipeline.score_candidates_with_openai", side_effect=fake_score),
                    mock.patch("src.pipeline.translate_article_with_openai", side_effect=fake_translate),
                    mock.patch("src.pipeline.render_and_qa_edition", side_effect=fake_render_and_qa),
                ):
                    args = SimpleNamespace(date="2026-12-21", urls=[], dry_run=True)
                    with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                        rc = cmd_run(args)

                self.assertEqual(rc, 0)
                mock_tw.assert_not_called()
                self.assertIn("TWITTERAPI_IO_KEY is not configured", stderr_buf.getvalue())
                out = json.loads(stdout_buf.getvalue())
                self.assertTrue(out["ok"])
                self.assertEqual(out["discovery_mode"], "bestblogs_fallback")
                self.assertTrue(out["qa"])
                self.assertTrue(out["push"]["dry_run"])
                self.assertIn("面向编程智能体的测试实践", out["push"]["card"]["preview"])
        finally:
            tempfile.tempdir = orig_tempdir


class FeishuCloudDeliveryTests(unittest.TestCase):
    """Verify Feishu Open Platform cloud REST API delivery, partial retries, and timeout unknown guard."""

    def _sample_single_article(self) -> list[dict]:
        return [
            {
                "meta": {
                    "tweet_id": "2133821323004760171",
                    "article_id": "2133335290442067968",
                    "title": "Testing for coding agents",
                    "title_zh": "面向编程智能体的测试实践",
                    "author_name": "Addy Osmani",
                    "author_handle": "addyosmani",
                    "category": "engineering",
                    "reading_minutes": 11,
                    "url": "https://x.com/addyosmani/status/2133821323004760171",
                },
                "executive_brief": {
                    "tldr_3_sentences": ["这条旧导读绝对不能出现在单篇文案中"],
                },
            }
        ]

    def test_feishu_cloud_api_full_flow_minimal_single_copy_and_skip_on_rerun(self) -> None:
        articles = self._sample_single_article()
        summary = build_summary_markdown("2026-12-21", articles)
        self.assertIn("每日 AI 研读｜2026-12-21 · 工程与实战", summary)
        self.assertIn("**面向编程智能体的测试实践**", summary)
        self.assertIn("*Testing for coding agents*", summary)
        self.assertIn("Addy Osmani（@addyosmani）", summary)
        self.assertIn("约 11 分钟", summary)
        self.assertIn("https://x.com/addyosmani/status/2133821323004760171", summary)
        self.assertIn("完整精译排版 PDF 见下一条附件。", summary)
        self.assertNotIn("导读", summary)
        self.assertNotIn("旧导读", summary)
        self.assertNotIn("01｜", summary)

        calls: list[dict] = []

        def fake_feishu_urlopen(req, timeout=25):
            url = req.full_url
            raw_data = req.data or b""
            ctype = req.headers.get("Content-type") or req.headers.get("Content-Type") or ""
            auth = req.headers.get("Authorization") or ""

            if url.endswith("/auth/v3/tenant_access_token/internal"):
                body = json.loads(raw_data.decode("utf-8"))
                calls.append({"endpoint": "token", "body": body})
                return _FakeHTTPResponse(json.dumps({"code": 0, "tenant_access_token": "t-mock-token-001"}))

            if url.endswith("/im/v1/files"):
                self.assertEqual(auth, "Bearer t-mock-token-001")
                self.assertIn("multipart/form-data; boundary=", ctype)
                self.assertIn(b'name="file_type"\r\n\r\npdf\r\n', raw_data)
                self.assertIn(b"%PDF-1.4\nMOCK-PDF-BYTES", raw_data)
                calls.append({"endpoint": "upload", "bytes": len(raw_data)})
                return _FakeHTTPResponse(json.dumps({"code": 0, "data": {"file_key": "file_v3_mock_001"}}))

            if "/im/v1/messages?" in url:
                self.assertEqual(auth, "Bearer t-mock-token-001")
                self.assertIn("receive_id_type=open_id", url)
                body = json.loads(raw_data.decode("utf-8"))
                calls.append({"endpoint": "message", "msg_type": body["msg_type"], "uuid": body["uuid"], "body": body})
                mid = "om_card_001" if body["msg_type"] == "interactive" else "om_pdf_001"
                return _FakeHTTPResponse(json.dumps({"code": 0, "data": {"message_id": mid}}))

            raise AssertionError(f"Unexpected Feishu URL: {url}")

        env = {
            "FEISHU_DELIVERY_MODE": "cloud_api",
            "FEISHU_APP_ID": "cli_mock_test_id",
            "FEISHU_APP_SECRET": "sec_mock_test_secret",
            "FEISHU_OPEN_ID": "ou_mock_recipient",
        }

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pdf_path = td_path / "每日AI研读_2026-12-21.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\nMOCK-PDF-BYTES\n")
            db = WorkflowDB(td_path / "workflow.sqlite")
            try:
                with (
                    mock.patch.dict(os.environ, env, clear=False),
                    mock.patch("src.delivery.feishu.urllib.request.urlopen", side_effect=fake_feishu_urlopen),
                ):
                    res1 = push_edition_to_feishu(
                        db=db,
                        edition_id="2026-12-21",
                        edition_date="2026-12-21",
                        articles=articles,
                        pdf_path=pdf_path,
                    )
                    self.assertEqual(res1["mode"], "cloud_api")
                    self.assertEqual(res1["card"], {"sent": True, "message_id": "om_card_001"})
                    self.assertEqual(res1["pdf"], {"sent": True, "message_id": "om_pdf_001", "file_key": "file_v3_mock_001"})

                    msg_calls_after_run1 = [c for c in calls if c["endpoint"] in {"upload", "message"}]
                    self.assertEqual(len(msg_calls_after_run1), 3)
                    # Upload PDF FIRST so upload errors never leave an orphan card
                    self.assertEqual(msg_calls_after_run1[0]["endpoint"], "upload")
                    self.assertEqual(msg_calls_after_run1[1]["msg_type"], "interactive")
                    self.assertEqual(msg_calls_after_run1[1]["uuid"], "dai-2026-12-21-card")
                    card_json = json.loads(msg_calls_after_run1[1]["body"]["content"])
                    card_md = card_json["body"]["elements"][0]["content"]
                    self.assertNotIn("导读", card_md)
                    self.assertIn("面向编程智能体的测试实践", card_md)
                    self.assertEqual(msg_calls_after_run1[2]["msg_type"], "file")
                    self.assertEqual(msg_calls_after_run1[2]["uuid"], "dai-2026-12-21-pdf")

                    # Second run for same edition_id -> MUST skip both card and pdf with 0 new sends/uploads
                    res2 = push_edition_to_feishu(
                        db=db,
                        edition_id="2026-12-21",
                        edition_date="2026-12-21",
                        articles=articles,
                        pdf_path=pdf_path,
                    )
                    self.assertTrue(res2["card"]["skipped"])
                    self.assertTrue(res2["pdf"]["skipped"])
                    msg_calls_after_run2 = [c for c in calls if c["endpoint"] in {"upload", "message"}]
                    self.assertEqual(len(msg_calls_after_run2), 3)

                    # Cross-runner ledger sync -> fresh SQLite DB must also skip both parts
                    ledger = td_path / "ledger.json"
                    db.export_ledger(ledger)
                    db_fresh = WorkflowDB(td_path / "fresh_runner.sqlite")
                    try:
                        db_fresh.import_ledger(ledger)
                        res3 = push_edition_to_feishu(
                            db=db_fresh,
                            edition_id="2026-12-21",
                            edition_date="2026-12-21",
                            articles=articles,
                            pdf_path=pdf_path,
                        )
                        self.assertTrue(res3["card"]["skipped"])
                        self.assertTrue(res3["pdf"]["skipped"])
                        msg_calls_after_run3 = [c for c in calls if c["endpoint"] in {"upload", "message"}]
                        self.assertEqual(len(msg_calls_after_run3), 3)
                    finally:
                        db_fresh.close()
            finally:
                db.close()

    def test_feishu_partial_failure_retries_only_pdf_without_resending_card(self) -> None:
        articles = self._sample_single_article()
        fail_pdf_upload = True
        sent_msg_types: list[str] = []

        def fake_feishu_urlopen(req, timeout=25):
            url = req.full_url
            if url.endswith("/auth/v3/tenant_access_token/internal"):
                return _FakeHTTPResponse(json.dumps({"code": 0, "tenant_access_token": "t-mock-token-002"}))
            if url.endswith("/im/v1/files"):
                if fail_pdf_upload:
                    # Non-retryable 400 -> immediately marks pdf as failed (not unknown)
                    raise _http_error(400, "bad file payload")
                return _FakeHTTPResponse(json.dumps({"code": 0, "data": {"file_key": "file_v3_retry_ok"}}))
            if "/im/v1/messages?" in url:
                body = json.loads(req.data.decode("utf-8"))
                sent_msg_types.append(body["msg_type"])
                mid = "om_card_002" if body["msg_type"] == "interactive" else "om_pdf_002"
                return _FakeHTTPResponse(json.dumps({"code": 0, "data": {"message_id": mid}}))
            raise AssertionError(f"Unexpected URL: {url}")

        env = {
            "FEISHU_DELIVERY_MODE": "cloud_api",
            "FEISHU_APP_ID": "cli_mock_test_id",
            "FEISHU_APP_SECRET": "sec_mock_test_secret",
            "FEISHU_OPEN_ID": "ou_mock_recipient",
        }

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pdf_path = td_path / "每日AI研读_2026-12-21.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\nDATA\n")
            db = WorkflowDB(td_path / "partial.sqlite")
            try:
                with (
                    mock.patch.dict(os.environ, env, clear=False),
                    mock.patch("src.delivery.feishu.urllib.request.urlopen", side_effect=fake_feishu_urlopen),
                ):
                    with self.assertRaises(RuntimeError):
                        push_edition_to_feishu(
                            db=db,
                            edition_id="2026-12-21-partial",
                            edition_date="2026-12-21",
                            articles=articles,
                            pdf_path=pdf_path,
                        )
                    # Upload-first: HTTP 400 on /im/v1/files marks pdf as failed and sends ZERO orphan cards
                    self.assertIsNone(db.get_delivery("2026-12-21-partial", "card"))
                    self.assertEqual(db.get_delivery("2026-12-21-partial", "pdf")["status"], "failed")
                    self.assertEqual(sent_msg_types, [])

                    # Retry after fixing PDF upload -> uploads PDF and sends card + file cleanly
                    fail_pdf_upload = False
                    res_retry = push_edition_to_feishu(
                        db=db,
                        edition_id="2026-12-21-partial",
                        edition_date="2026-12-21",
                        articles=articles,
                        pdf_path=pdf_path,
                    )
                    self.assertEqual(res_retry["card"]["sent"], True)
                    self.assertEqual(res_retry["pdf"]["sent"], True)
                    self.assertEqual(res_retry["pdf"]["file_key"], "file_v3_retry_ok")
                    self.assertEqual(sent_msg_types, ["interactive", "file"])
                    self.assertEqual(db.get_delivery("2026-12-21-partial", "card")["status"], "sent")
                    self.assertEqual(db.get_delivery("2026-12-21-partial", "pdf")["status"], "sent")
            finally:
                db.close()

    def test_feishu_timeout_urlerror_sets_unknown_and_blocks_resend(self) -> None:
        articles = self._sample_single_article()
        card_attempts = 0
        pdf_msg_attempts = 0
        timeout_on_card = True
        timeout_on_pdf_msg = True

        def fake_feishu_urlopen(req, timeout=25):
            nonlocal card_attempts, pdf_msg_attempts
            url = req.full_url
            if url.endswith("/auth/v3/tenant_access_token/internal"):
                return _FakeHTTPResponse(json.dumps({"code": 0, "tenant_access_token": "t-mock-token-003"}))
            if url.endswith("/im/v1/files"):
                return _FakeHTTPResponse(json.dumps({"code": 0, "data": {"file_key": "file_v3_timeout_case"}}))
            if "/im/v1/messages?" in url:
                body = json.loads(req.data.decode("utf-8"))
                if body["msg_type"] == "interactive":
                    card_attempts += 1
                    if timeout_on_card:
                        raise urllib.error.URLError(TimeoutError("The read operation timed out"))
                    return _FakeHTTPResponse(json.dumps({"code": 0, "data": {"message_id": "om_card_should_not_happen"}}))
                if body["msg_type"] == "file":
                    pdf_msg_attempts += 1
                    if timeout_on_pdf_msg:
                        raise urllib.error.URLError(TimeoutError("The read operation timed out"))
                    return _FakeHTTPResponse(json.dumps({"code": 0, "data": {"message_id": "om_pdf_should_not_happen"}}))
            raise AssertionError(f"Unexpected URL: {url}")

        env = {
            "FEISHU_DELIVERY_MODE": "cloud_api",
            "FEISHU_APP_ID": "cli_mock_test_id",
            "FEISHU_APP_SECRET": "sec_mock_test_secret",
            "FEISHU_OPEN_ID": "ou_mock_recipient",
        }

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pdf_path = td_path / "每日AI研读_2026-12-21.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\nDATA\n")
            db = WorkflowDB(td_path / "timeout.sqlite")
            try:
                with (
                    mock.patch.dict(os.environ, env, clear=False),
                    mock.patch("src.delivery.feishu.urllib.request.urlopen", side_effect=fake_feishu_urlopen),
                ):
                    # 1) Card send times out via URLError(TimeoutError) -> status MUST become `unknown`
                    with self.assertRaises(urllib.error.URLError):
                        push_edition_to_feishu(
                            db=db,
                            edition_id="2026-12-21-timeout",
                            edition_date="2026-12-21",
                            articles=articles,
                            pdf_path=pdf_path,
                        )
                    self.assertEqual(db.get_delivery("2026-12-21-timeout", "card")["status"], "unknown")
                    self.assertEqual(card_attempts, 1)

                    # 2) Re-run: card MUST be blocked by `unknown` (0 additional card attempts);
                    #    pdf send then times out -> pdf ALSO lands in `unknown`!
                    timeout_on_card = False
                    with self.assertRaises(urllib.error.URLError):
                        push_edition_to_feishu(
                            db=db,
                            edition_id="2026-12-21-timeout",
                            edition_date="2026-12-21",
                            articles=articles,
                            pdf_path=pdf_path,
                        )
                    self.assertEqual(card_attempts, 1)
                    self.assertEqual(pdf_msg_attempts, 1)
                    self.assertEqual(db.get_delivery("2026-12-21-timeout", "pdf")["status"], "unknown")

                    # 3) Third run: BOTH card and pdf are blocked by `unknown`, zero message requests issued
                    timeout_on_pdf_msg = False
                    res_blocked = push_edition_to_feishu(
                        db=db,
                        edition_id="2026-12-21-timeout",
                        edition_date="2026-12-21",
                        articles=articles,
                        pdf_path=pdf_path,
                    )
                    self.assertTrue(res_blocked["card"]["skipped"])
                    self.assertIn("unknown", res_blocked["card"]["reason"])
                    self.assertTrue(res_blocked["pdf"]["skipped"])
                    self.assertIn("unknown", res_blocked["pdf"]["reason"])
                    self.assertEqual(card_attempts, 1)
                    self.assertEqual(pdf_msg_attempts, 1)
            finally:
                db.close()


class MonographAndMultiArticleHtmlTests(unittest.TestCase):
    """Verify single-article monograph cover vs multi-article anthology compatibility."""

    def test_single_article_monograph_html_with_and_without_cover(self) -> None:
        prefs = load_json_config("preferences.json")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            art_dir = td_path / "art1"
            (art_dir / "assets").mkdir(parents=True, exist_ok=True)
            (art_dir / "assets" / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0MOCKJPG")

            doc = _make_candidate_doc(
                "501",
                title="Testing for coding agents",
                category="engineering",
                cover_image_path="assets/cover.jpg",
            )
            doc["meta"]["title_zh"] = "面向编程智能体的测试实践"
            doc["executive_brief"] = {"tldr_3_sentences": ["不应该显示的导读"]}
            doc["review_questions"] = ["不应该显示的复盘题"]
            for b in doc["blocks"]:
                if not b.get("locked"):
                    b["text_zh"] = f"精译段落：{b['text']}"

            out_html = td_path / "single_with_cover.html"
            build_edition_html("2026-12-21", [(doc, art_dir)], prefs, out_html)
            html_text = out_html.read_text(encoding="utf-8")

            # Monograph cover & compact archive endnote present
            self.assertIn("cover-monograph", html_text)
            self.assertIn("MONOGRAPH EDITION", html_text)
            self.assertIn('class="monograph-title"', html_text)
            self.assertIn('class="monograph-cover-figure"', html_text)
            self.assertIn('class="monograph-opener"', html_text)
            self.assertIn('class="monograph-endnote"', html_text)
            self.assertIn("ARCHIVE &amp; SOURCE", html_text)

            # No multi-article TOC, no standalone index page, no duplicate cover-hero, no AI brief/review
            self.assertNotIn("CONTENTS · 本期目录", html_text)
            self.assertNotIn('class="toc-item"', html_text)
            self.assertNotIn("本期原文索引", html_text)
            self.assertNotIn('<table class="source-table">', html_text)
            self.assertNotIn('<section class="backmatter-section">', html_text)
            self.assertNotIn('<figure class="cover-hero">', html_text)
            self.assertNotIn('class="brief-card"', html_text)
            self.assertNotIn("不应该显示的导读", html_text)
            self.assertNotIn("不应该显示的复盘题", html_text)

            # Single article WITHOUT cover image falls back to editorial statement + real section outline
            doc_nocover = copy.deepcopy(doc)
            doc_nocover["meta"]["cover_image_path"] = ""
            out_nocover = td_path / "single_no_cover.html"
            build_edition_html("2026-12-21", [(doc_nocover, art_dir)], prefs, out_nocover)
            nocover_html = out_nocover.read_text(encoding="utf-8")
            self.assertIn("monograph-visual-textonly", nocover_html)
            self.assertIn("monograph-outline-list", nocover_html)
            self.assertNotIn("本期原文索引", nocover_html)

    def test_two_articles_preserve_anthology_toc_and_source_index(self) -> None:
        prefs = load_json_config("preferences.json")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            art1_dir = td_path / "art1"
            art2_dir = td_path / "art2"
            (art1_dir / "assets").mkdir(parents=True, exist_ok=True)
            (art2_dir / "assets").mkdir(parents=True, exist_ok=True)
            (art1_dir / "assets" / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0MOCKJPG1")

            doc1 = _make_candidate_doc("601", title="Article One", category="engineering", cover_image_path="assets/cover.jpg")
            doc2 = _make_candidate_doc("602", title="Article Two", category="theory", cover_image_path="")
            for d, zh in ((doc1, "第一篇深度长文"), (doc2, "第二篇原理长文")):
                d["meta"]["title_zh"] = zh
                d["executive_brief"] = {"tldr_3_sentences": ["不展示导读"]}
                for b in d["blocks"]:
                    if not b.get("locked"):
                        b["text_zh"] = f"中文：{b['text']}"

            out_html = td_path / "multi.html"
            build_edition_html("2026-12-21", [(doc1, art1_dir), (doc2, art2_dir)], prefs, out_html)
            html_text = out_html.read_text(encoding="utf-8")

            # Multi-article anthology TOC + standalone source index preserved
            self.assertIn("CONTENTS · 本期目录", html_text)
            self.assertEqual(html_text.count('class="toc-item"'), 2)
            self.assertIn("收录</strong> 2 篇深度长文", html_text)
            self.assertIn("本期原文索引", html_text)
            self.assertIn('<section class="backmatter-section">', html_text)
            self.assertIn('<table class="source-table">', html_text)
            self.assertIn('<figure class="cover-hero">', html_text)

            # Single-article monograph markup must NOT be used for 2 articles
            self.assertNotIn("cover-monograph", html_text)
            self.assertNotIn('<aside class="monograph-endnote">', html_text)
            # Zero AI brief still respected
            self.assertNotIn('class="brief-card"', html_text)
            self.assertNotIn("不展示导读", html_text)


class CheckEnvSecretRedactionTests(unittest.TestCase):
    """Verify `check-env` outputs valid JSON and never leaks secret values."""

    def test_check_env_outputs_valid_json_and_zero_plaintext_secrets(self) -> None:
        secret_values = {
            "OPENAI_API_KEY": "mock-openai-token-999888777",
            "OPENAI_BASE_URL": "https://botuser:SUPERPASS456@gateway.example.com/v1",
            "TWITTERAPI_IO_KEY": "twio-mock-token-111222333",
            "FEISHU_APP_ID": "feishu-mock-appid-987654",
            "FEISHU_APP_SECRET": "feishu-mock-secret-555666",
            "FEISHU_OPEN_ID": "feishu-mock-openid-123456",
            "FEISHU_DELIVERY_MODE": "auto",
        }
        orig_tempdir = tempfile.tempdir
        try:
            stdout_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, secret_values, clear=False),
                mock.patch("src.config.load_dotenv"),
                redirect_stdout(stdout_buf),
            ):
                rc = cmd_check_env(SimpleNamespace(strict=False))

            self.assertEqual(rc, 0)
            raw_output = stdout_buf.getvalue()
            report = json.loads(raw_output)
            self.assertTrue(report["ok"])
            self.assertEqual(report["modes"]["edition_mode"], "single_article_monograph")
            self.assertEqual(report["modes"]["discovery_mode"], "twitterapi_io+bestblogs")
            self.assertEqual(report["modes"]["feishu_delivery_mode"], "cloud_api")
            self.assertTrue(report["runtime"]["temp_isolated"])
            self.assertTrue(report["env"]["OPENAI_API_KEY"]["configured"])
            self.assertTrue(report["env"]["TWITTERAPI_IO_KEY"]["configured"])
            self.assertTrue(report["env"]["FEISHU_APP_SECRET"]["configured"])

            # Zero plaintext secret leakage (including credentials embedded in OPENAI_BASE_URL)
            for forbidden in (
                "mock-openai-token-999888777",
                "SUPERPASS456",
                "twio-mock-token-111222333",
                "feishu-mock-appid-987654",
                "feishu-mock-secret-555666",
                "feishu-mock-openid-123456",
            ):
                self.assertNotIn(forbidden, raw_output)
            self.assertIn("***@gateway.example.com", report["env"]["OPENAI_BASE_URL"]["effective"])
        finally:
            tempfile.tempdir = orig_tempdir


if __name__ == "__main__":
    unittest.main()
