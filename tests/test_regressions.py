"""Regression tests covering Option A P0/P1 fixes and translation quality upgrades."""
from __future__ import annotations

import copy
import io
import json
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src.config import load_json_config
from src.delivery.feishu import MAX_FEISHU_PDF_BYTES, _build_idempotency_key, push_edition_to_feishu
from src.discovery import bestblogs
from src.extraction.fxtwitter import _apply_draftjs_inline_formatting, estimate_word_count
from src.pipeline import _interleave_candidates_by_origin, cmd_check_env, cmd_delivery_reset
from src.ranking.scorer import _parse_bool, score_candidates_with_openai
from src.rendering.build_html import _render_inline_markdown, _render_inline_styles_only, build_edition_html
from src.rendering.qa_pdf import check_text_integrity
from src.storage.db import WorkflowDB, sanitize_error_for_ledger
from src.translation.openai_translator import (
    _extract_annotated_terms,
    _polish_zh_punctuation,
    resolve_review_config,
    translate_article_with_openai,
)
from src.translation.validator import validate_translated_doc


class _FakeResp:
    def __init__(self, body: str, content_type: str = "application/json") -> None:
        self._bytes = body.encode("utf-8")
        self.headers = {"Content-Type": content_type}

    def read(self) -> bytes:
        return self._bytes

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args) -> None:
        return None


class StorageLedgerRegressionTests(unittest.TestCase):
    def test_import_ledger_updates_non_empty_db_without_downgrading_sent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db = WorkflowDB(td_path / "local.sqlite")
            try:
                db.upsert_delivery(
                    edition_id="2026-12-21",
                    part="card",
                    idempotency_key="dai-2026-12-21-card",
                    status="sent",
                    message_id="om_local_sent",
                )
                db.upsert_delivery(
                    edition_id="2026-12-21",
                    part="pdf",
                    idempotency_key="dai-2026-12-21-pdf",
                    status="failed",
                    error="old failure",
                )

                ledger = td_path / "ledger.json"
                ledger.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "exported_at": "2099-01-01T00:00:00+00:00",
                            "seen_articles": [],
                            "deliveries": [
                                {
                                    "edition_id": "2026-12-21",
                                    "part": "card",
                                    "channel": "feishu",
                                    "idempotency_key": "dai-2026-12-21-card",
                                    "status": "failed",
                                    "message_id": "",
                                    "file_key": "",
                                    "error": "stale failure",
                                    "updated_at": "2099-01-01T00:00:00+00:00",
                                },
                                {
                                    "edition_id": "2026-12-21",
                                    "part": "pdf",
                                    "channel": "feishu",
                                    "idempotency_key": "dai-2026-12-21-pdf",
                                    "status": "sent",
                                    "message_id": "om_cloud_pdf",
                                    "file_key": "file_cloud_1",
                                    "error": "",
                                    "updated_at": "2099-01-01T00:00:00+00:00",
                                },
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                db.import_ledger(ledger)

                # Local `sent` MUST NOT be downgraded to `failed`
                self.assertEqual(db.get_delivery("2026-12-21", "card")["status"], "sent")
                self.assertEqual(db.get_delivery("2026-12-21", "card")["message_id"], "om_local_sent")
                # Local `failed` MUST be upgraded to cloud `sent`
                pdf_row = db.get_delivery("2026-12-21", "pdf")
                self.assertEqual(pdf_row["status"], "sent")
                self.assertEqual(pdf_row["message_id"], "om_cloud_pdf")
            finally:
                db.close()

    def test_export_ledger_redacts_error_and_skips_noop_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ledger = td_path / "ledger.json"
            db = WorkflowDB(td_path / "db.sqlite")
            try:
                raw_err = 'HTTPError 401 code=99991663 {"app_secret":"SUPERSECRET123","tenant_access_token":"t-xyz"}'
                redacted = sanitize_error_for_ledger(raw_err)
                self.assertNotIn("SUPERSECRET123", redacted)
                self.assertNotIn("t-xyz", redacted)
                self.assertLessEqual(len(redacted), 120)

                db.upsert_delivery(
                    edition_id="2026-12-22",
                    part="pdf",
                    idempotency_key="dai-2026-12-22-pdf",
                    status="failed",
                    error=raw_err,
                )
                wrote1 = db.export_ledger(ledger)
                self.assertTrue(wrote1)
                text1 = ledger.read_text(encoding="utf-8")
                self.assertNotIn("SUPERSECRET123", text1)
                self.assertNotIn("t-xyz", text1)

                # Second export with identical state skips write
                wrote2 = db.export_ledger(ledger)
                self.assertFalse(wrote2)
            finally:
                db.close()

    def test_delivery_reset_unblocks_unknown_but_never_touches_sent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            db_path = td_path / "daily-ai.sqlite"
            ledger_path = td_path / "ledger.json"
            db = WorkflowDB(db_path)
            try:
                db.upsert_delivery(edition_id="2026-12-21", part="card", idempotency_key="k-card", status="sent", message_id="om_1")
                db.upsert_delivery(edition_id="2026-12-21", part="pdf", idempotency_key="k-pdf", status="unknown", error="timeout")
                db.export_ledger(ledger_path)
            finally:
                db.close()

            buf = io.StringIO()
            with (
                mock.patch("src.pipeline.DATA_DIR", td_path),
                mock.patch("src.pipeline.STATE_DIR", td_path),
                redirect_stdout(buf),
            ):
                rc = cmd_delivery_reset(SimpleNamespace(edition_id="2026-12-21", part="all"))
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["rows_reset"], 1)

            db2 = WorkflowDB(db_path)
            try:
                self.assertEqual(db2.get_delivery("2026-12-21", "card")["status"], "sent")
                self.assertEqual(db2.get_delivery("2026-12-21", "pdf")["status"], "failed")
            finally:
                db2.close()


class DiscoveryAndScoringRegressionTests(unittest.TestCase):
    def test_bestblogs_raises_when_all_rss_feeds_fail(self) -> None:
        sources = {"bestblogs_supplement": {"enabled": True, "rss_urls": ["https://example.com/rss1.xml"]}}
        with mock.patch("src.discovery.bestblogs.urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(RuntimeError):
                bestblogs.discover_via_bestblogs(sources, max_items=5, force=True)

    def test_scorer_parse_bool_and_empty_eval_raises(self) -> None:
        self.assertFalse(_parse_bool("false"))
        self.assertFalse(_parse_bool("0"))
        self.assertFalse(_parse_bool("no"))
        self.assertTrue(_parse_bool("true"))
        self.assertTrue(_parse_bool(1))

        docs = [
            {
                "meta": {
                    "tweet_id": "901",
                    "article_id": "A901",
                    "url": "https://x.com/alice/status/901",
                    "title": "Test Article",
                    "author_name": "Alice",
                    "author_handle": "alice",
                    "word_count": 2000,
                    "source_type": "x_article",
                    "engagement": {},
                },
                "blocks": [{"type": "p", "plain_text": "Substantial systems engineering essay."}],
            }
        ]
        prefs = load_json_config("preferences.json")
        with (
            mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-mock"}, clear=False),
            mock.patch("src.ranking.scorer.urllib.request.urlopen", return_value=_FakeResp(json.dumps({"choices": [{"message": {"content": "{\"evaluations\": []}"}}]}))),
        ):
            with self.assertRaises(RuntimeError):
                score_candidates_with_openai(docs, [], prefs)

    def test_interleave_candidates_prevents_starving_curated_authors(self) -> None:
        cands = [
            {"tweet_id": f"s{i}", "discovery_origin": "x_article_search", "has_article": True, "bookmarks": 100 - i}
            for i in range(10)
        ] + [
            {"tweet_id": "c1", "discovery_origin": "curated_authors", "has_article": True, "bookmarks": 80},
            {"tweet_id": "b1", "discovery_origin": "bestblogs_rss", "has_article": True, "bookmarks": 70},
        ]
        mixed = _interleave_candidates_by_origin(cands)
        top3_origins = {c["discovery_origin"] for c in mixed[:3]}
        self.assertEqual(top3_origins, {"x_article_search", "curated_authors", "bestblogs_rss"})


class FeishuAndExtractionRegressionTests(unittest.TestCase):
    def test_idempotency_key_preserves_suffix_when_long(self) -> None:
        long_id = "2026-12-21-very-long-manual-edition-tag-that-exceeds-fifty-chars"
        card_k = _build_idempotency_key(long_id, "card")
        pdf_k = _build_idempotency_key(long_id, "pdf")
        self.assertLessEqual(len(card_k), 50)
        self.assertLessEqual(len(pdf_k), 50)
        self.assertTrue(card_k.endswith("-card"))
        self.assertTrue(pdf_k.endswith("-pdf"))
        self.assertNotEqual(card_k, pdf_k)

    def test_feishu_rejects_oversized_pdf_before_network(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            big_pdf = td_path / "big.pdf"
            with big_pdf.open("wb") as fh:
                fh.truncate(MAX_FEISHU_PDF_BYTES + 1)
            db = WorkflowDB(td_path / "big.sqlite")
            try:
                with (
                    mock.patch.dict(os.environ, {"FEISHU_OPEN_ID": "ou_test"}, clear=False),
                    mock.patch("src.delivery.feishu.urllib.request.urlopen") as mock_open,
                ):
                    with self.assertRaises(RuntimeError):
                        push_edition_to_feishu(
                            db=db,
                            edition_id="2026-12-21-big",
                            edition_date="2026-12-21",
                            articles=[{"meta": {"title": "Big", "url": "https://x.com/a/status/1"}, "editorial": {}}],
                            pdf_path=big_pdf,
                        )
                    mock_open.assert_not_called()
            finally:
                db.close()

    def test_feishu_upload_timeout_marks_failed_and_file_send_400_skips_card_on_retry(self) -> None:
        articles = [{"meta": {"title": "T", "title_zh": "测试", "author_handle": "a", "url": "https://x.com/a/status/1"}, "editorial": {"category": "engineering", "score": 90}}]
        mode = "upload_timeout"
        sent_types: list[str] = []

        def fake_urlopen(req, timeout=25):
            url = req.full_url
            if url.endswith("/auth/v3/tenant_access_token/internal"):
                return _FakeResp(json.dumps({"code": 0, "tenant_access_token": "t-ok"}))
            if url.endswith("/im/v1/files"):
                if mode == "upload_timeout":
                    raise urllib.error.URLError(TimeoutError("upload timed out"))
                return _FakeResp(json.dumps({"code": 0, "data": {"file_key": "fk-1"}}))
            if "/im/v1/messages?" in url:
                body = json.loads(req.data.decode("utf-8"))
                sent_types.append(body["msg_type"])
                if body["msg_type"] == "file" and mode == "file_send_400":
                    raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b'{"code":400,"msg":"bad"}'))
                return _FakeResp(json.dumps({"code": 0, "data": {"message_id": f"om_{body['msg_type']}"}}))
            raise AssertionError(url)

        env = {
            "FEISHU_DELIVERY_MODE": "cloud_api",
            "FEISHU_APP_ID": "cli_test",
            "FEISHU_APP_SECRET": "sec_test",
            "FEISHU_OPEN_ID": "ou_test",
        }
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pdf = td_path / "test.pdf"
            pdf.write_bytes(b"%PDF-1.4\nTEST\n")
            db = WorkflowDB(td_path / "t.sqlite")
            try:
                with (
                    mock.patch.dict(os.environ, env, clear=False),
                    mock.patch("src.delivery.feishu.urllib.request.urlopen", side_effect=fake_urlopen),
                ):
                    with self.assertRaises(urllib.error.URLError):
                        push_edition_to_feishu(db=db, edition_id="2026-12-21-ut", edition_date="2026-12-21", articles=articles, pdf_path=pdf)
                    self.assertEqual(db.get_delivery("2026-12-21-ut", "pdf")["status"], "failed")
                    self.assertEqual(sent_types, [])

                    # Upload succeeds, card succeeds, file *send* fails 400 -> card is sent, pdf is failed
                    mode = "file_send_400"
                    with self.assertRaises(RuntimeError):
                        push_edition_to_feishu(db=db, edition_id="2026-12-21-ut", edition_date="2026-12-21", articles=articles, pdf_path=pdf)
                    self.assertEqual(db.get_delivery("2026-12-21-ut", "card")["status"], "sent")
                    self.assertEqual(db.get_delivery("2026-12-21-ut", "pdf")["status"], "failed")
                    self.assertEqual(sent_types, ["interactive", "file"])

                    # Retry sends ONLY file message, skipping card
                    mode = "ok"
                    res = push_edition_to_feishu(db=db, edition_id="2026-12-21-ut", edition_date="2026-12-21", articles=articles, pdf_path=pdf)
                    self.assertTrue(res["card"]["skipped"])
                    self.assertTrue(res["pdf"]["sent"])
                    self.assertEqual(sent_types, ["interactive", "file", "file"])
            finally:
                db.close()

    def test_fxtwitter_word_count_and_bold_formatting(self) -> None:
        self.assertGreater(estimate_word_count("这是一段包含很多汉字的测试文本用于估算等效英文词数。"), 10)
        formatted, links = _apply_draftjs_inline_formatting(
            "Hello world",
            [{"offset": 0, "length": 5, "style": "Bold"}, {"offset": 5, "length": 1, "style": "Bold"}, {"offset": 6, "length": 5, "style": "Bold"}],
            [],
            {},
        )
        self.assertEqual(formatted, "**Hello world**")
        self.assertEqual(links, [])


class TranslationAndHtmlRegressionTests(unittest.TestCase):
    def test_polish_punctuation_and_annotated_terms(self) -> None:
        polished = _polish_zh_punctuation("示例： 你好 `code: keep` https://a.com/x: y **重点：** 内容")
        self.assertIn("示例：你好", polished)
        self.assertIn("`code: keep`", polished)
        self.assertIn("https://a.com/x: y", polished)
        self.assertIn("**重点：**内容", polished)

        terms = _extract_annotated_terms("我们使用持久化执行（Durable Execution）与幂等性（Idempotency）。")
        self.assertIn("Durable Execution", terms)
        self.assertIn("Idempotency", terms)

    def test_validator_enforces_english_caption_translation(self) -> None:
        src = {
            "meta": {"title": "Cap Test", "source_type": "x_article"},
            "blocks": [
                {"id": "b0001", "type": "image", "local_path": "assets/a.png", "caption": "The inbox event log architecture.", "locked": True},
            ],
        }
        missing = copy.deepcopy(src)
        missing["meta"]["title_zh"] = "图注测试"
        errs = validate_translated_doc(src, missing)
        self.assertTrue(any("caption" in e for e in errs))

        good = copy.deepcopy(missing)
        good["blocks"][0]["caption_zh"] = "收件箱事件日志架构。"
        self.assertEqual(validate_translated_doc(src, good), [])

    def test_translate_pipeline_translates_caption_and_preserves_editorial_category(self) -> None:
        src = {
            "meta": {"title": "Durable Agents", "author_name": "Alice", "author_handle": "alice", "url": "https://x.com/a/status/1", "source_type": "x_article"},
            "editorial": {"category": "theory", "score": 92},
            "blocks": [
                {"id": "b0001", "type": "p", "text": "Durable execution matters.", "plain_text": "Durable execution matters.", "locked": False},
                {"id": "b0002", "type": "image", "local_path": "assets/fig.png", "caption": "Event log state machine diagram", "locked": True},
            ],
        }
        glossary = load_json_config("glossary.json")
        prefs = load_json_config("preferences.json")

        def fake_openai(messages, **_kwargs):
            sys_msg = messages[0]["content"]
            usr = messages[1]["content"]
            if "图注" in sys_msg or '"captions"' in usr:
                return {"captions": [{"id": "b0002", "caption_zh": "事件日志状态机示意图"}]}
            if "title_zh" in sys_msg:
                return {"title_zh": "持久化智能体", "category": "engineering", "article_glossary": {"State": "状态"}}
            return {"translations": [{"id": "b0001", "text_zh": "持久化执行（Durable Execution）至关重要。"}]}

        with (
            mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-mock"}, clear=False),
            mock.patch("src.translation.openai_translator._openai_json", side_effect=fake_openai),
            mock.patch("src.translation.openai_translator._run_fast_semantic_review", side_effect=RuntimeError("boom")),
        ):
            out = translate_article_with_openai(src, glossary, prefs)

        self.assertEqual(out["meta"]["title_zh"], "持久化智能体")
        self.assertEqual(out["meta"]["category"], "theory")
        self.assertEqual(out["blocks"][1]["caption_zh"], "事件日志状态机示意图")
        self.assertEqual(validate_translated_doc(src, out), [])

    def test_semantic_review_failure_degrades_gracefully_without_aborting(self) -> None:
        src = {
            "meta": {"title": "Fallback Test", "author_name": "Alice", "author_handle": "alice", "url": "https://x.com/a/status/2", "source_type": "x_article"},
            "editorial": {"category": "engineering", "score": 90},
            "blocks": [{"id": "b0001", "type": "p", "text": "Durable agent loops.", "plain_text": "Durable agent loops.", "locked": False}],
        }
        glossary = load_json_config("glossary.json")
        prefs = load_json_config("preferences.json")

        def fake_openai(messages, **_kwargs):
            if "title_zh" in messages[0]["content"]:
                return {"title_zh": "持久化智能体循环", "category": "engineering", "article_glossary": {}}
            return {"translations": [{"id": "b0001", "text_zh": "持久化智能体循环。"}]}

        with (
            mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-mock"}, clear=False),
            mock.patch("src.translation.openai_translator._openai_json", side_effect=fake_openai),
            mock.patch("src.translation.openai_translator._run_fast_semantic_review", side_effect=RuntimeError("transient error")),
        ):
            out = translate_article_with_openai(src, glossary, prefs)
        self.assertEqual(out["blocks"][0]["text_zh"], "持久化智能体循环。")

    def test_html_inline_math_code_and_long_code_card_and_lead_in(self) -> None:
        rendered = _render_inline_markdown("计算 2 * 3 * 4 以及 `a[b](c)` 和 [官网](https://example.com)")
        self.assertNotIn("<em>", rendered)
        self.assertIn("<code>a[b](c)</code>", rendered)
        self.assertIn('<a href="https://example.com"', rendered)

        rendered_plain = _render_inline_styles_only("计算 2 * 3 * 4 与 `x * y`")
        self.assertNotIn("<em>", rendered_plain)
        self.assertIn("<code>x * y</code>", rendered_plain)

        long_code = "\n".join(f"line_{i} = {i}" for i in range(30))
        lead = "下面这段较长的中文冒号导语用来验证长度放宽至九十五字后仍能与紧随其后的代码块绑定在一起："
        doc = {
            "meta": {"title": "HTML Test", "title_zh": "排版测试", "author_handle": "alice", "url": "https://x.com/a/status/1"},
            "editorial": {"category": "engineering", "score": 90},
            "blocks": [
                {"id": "b1", "type": "p", "text": lead, "text_zh": lead, "locked": False},
                {"id": "b2", "type": "code", "code_lang": "python", "text": long_code, "locked": True},
            ],
        }
        prefs = load_json_config("preferences.json")
        with tempfile.TemporaryDirectory() as td:
            out_html = Path(td) / "out.html"
            build_edition_html("2026-12-21", [(doc, Path(td))], prefs, out_html)
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn("lead-in", html_text)
            self.assertIn("code-card-long", html_text)

    def test_qa_accepts_kangxi_radicals(self) -> None:
        # Kangxi radicals \u2f00-\u2fdf sometimes emitted by Chromium Noto CJK ToUnicode maps
        self.assertEqual(check_text_integrity("⼀⼆正常中文排版"), [])


class GeminiDualModelRelayTests(unittest.TestCase):
    def test_gemini_native_full_article_fluency_review_and_per_block_rollback(self) -> None:
        src = {
            "meta": {
                "title": "Building Durable Agents",
                "author_name": "Alice",
                "author_handle": "alice",
                "url": "https://x.com/alice/status/777",
                "source_type": "x_article",
            },
            "editorial": {"category": "engineering", "score": 91},
            "blocks": [
                {
                    "id": "b0001",
                    "type": "p",
                    "text": "This architecture can take you a long way in production.",
                    "plain_text": "This architecture can take you a long way in production.",
                    "locked": False,
                },
                {
                    "id": "b0002",
                    "type": "p",
                    "text": "Read the [spec](https://example.com/spec) before shipping.",
                    "plain_text": "Read the spec before shipping.",
                    "links": ["https://example.com/spec"],
                    "locked": False,
                },
                {
                    "id": "b0003",
                    "type": "image",
                    "local_path": "assets/arch.png",
                    "caption": "Event loop retry timeline",
                    "locked": True,
                },
            ],
        }
        glossary = load_json_config("glossary.json")
        prefs = load_json_config("preferences.json")

        gemini_requests: list[tuple[str, dict, dict]] = []

        def fake_deepseek(messages, **_kwargs):
            sys_msg = messages[0]["content"]
            usr = messages[1]["content"]
            if "图注" in sys_msg or '"captions"' in usr:
                return {"captions": [{"id": "b0003", "caption_zh": "事件循环重试的时间线图"}]}
            if "title_zh" in sys_msg:
                return {"title_zh": "构建持久的智能体", "category": "engineering", "article_glossary": {}}
            return {
                "translations": [
                    {"id": "b0001", "text_zh": "这个架构可以在生产中让你走得很远。"},
                    {"id": "b0002", "text_zh": "上线前请先阅读[规范](https://example.com/spec)。"},
                ]
            }

        def fake_gemini_urlopen(req, timeout=240):
            body = json.loads(req.data.decode("utf-8"))
            gemini_requests.append((req.full_url, dict(req.header_items()), body))
            review_json = {
                "revised_title_zh": "构建持久化智能体",
                "title_note": "统一术语为持久化智能体",
                "issues": [
                    {
                        "id": "b0001",
                        "issue": "消除英文习语直译，改为地道中文表达",
                        "revised_text_zh": "这套架构足以支撑绝大多数生产级场景。",
                    },
                    {
                        "id": "b0002",
                        "issue": "误删链接测试（应触发单块回滚）",
                        "revised_text_zh": "上线前务必先看规范。",
                    },
                ],
                "caption_fixes": [
                    {
                        "id": "b0003",
                        "issue": "图注更精炼",
                        "revised_caption_zh": "事件循环重试时间线",
                    }
                ],
            }
            resp_envelope = {
                "id": "int_test_001",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": json.dumps(review_json, ensure_ascii=False)}],
                    }
                ],
            }
            return _FakeResp(json.dumps(resp_envelope, ensure_ascii=False))

        env = {
            "OPENAI_API_KEY": "sk-deepseek-mock",
            "OPENAI_BASE_URL": "https://api.deepseek.com/v1",
            "OPENAI_MODEL": "deepseek-chat",
            "GEMINI_API_KEY": "AIza-mock-gemini-key",
            "GEMINI_REVIEW_MODEL": "gemini-4-hydrogen",
            "GEMINI_REVIEW_THINKING_LEVEL": "medium",
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("src.translation.openai_translator._openai_json", side_effect=fake_deepseek),
            mock.patch("src.translation.openai_translator.urllib.request.urlopen", side_effect=fake_gemini_urlopen),
        ):
            out = translate_article_with_openai(src, glossary, prefs)

        # Verify native Gemini Interactions API contract
        self.assertEqual(len(gemini_requests), 1)
        url, headers, body = gemini_requests[0]
        self.assertEqual(url, "https://generativelanguage.googleapis.com/v1/interactions")
        self.assertEqual(headers.get("X-goog-api-key"), "AIza-mock-gemini-key")
        self.assertEqual(body["model"], "gemini-4-hydrogen")
        self.assertFalse(body["store"])
        self.assertEqual(body["generation_config"], {"thinking_level": "medium"})
        self.assertEqual(body["response_format"]["mime_type"], "application/json")
        # MUST NOT send deprecated sampling parameters to Gemini 4
        for forbidden in ("temperature", "top_p", "top_k"):
            self.assertNotIn(forbidden, body)
            self.assertNotIn(forbidden, body.get("generation_config") or {})

        # Verify valid title, body, and caption revisions applied while broken-link block rolled back
        self.assertEqual(out["meta"]["title_zh"], "构建持久化智能体")
        self.assertEqual(out["blocks"][0]["text_zh"], "这套架构足以支撑绝大多数生产级场景。")
        self.assertIn("https://example.com/spec", out["blocks"][1]["text_zh"])
        self.assertEqual(out["blocks"][2]["caption_zh"], "事件循环重试时间线")
        rev = out["semantic_review"]
        self.assertEqual(rev["provider"], "gemini_native")
        self.assertEqual(rev["model"], "gemini-4-hydrogen")
        self.assertEqual(rev["scope"], "full_article")
        self.assertTrue(rev["title_revised"])
        self.assertEqual(rev["captions_revised"], 1)
        self.assertEqual(rev["rejected_revisions"], 1)
        self.assertEqual(validate_translated_doc(src, out), [])

    def test_review_config_resolution_and_check_env_redacts_gemini_key(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-mock-deepseek-123",
                "OPENAI_BASE_URL": "https://api.deepseek.com/v1",
                "OPENAI_MODEL": "deepseek-chat",
                "GEMINI_API_KEY": "AIza-SECRET-DO-NOT-LEAK-999",
                "GEMINI_REVIEW_MODEL": "gemini-4-hydrogen",
                "REVIEW_API_KEY": "sk-review-secret-888",
            },
            clear=False,
        ):
            cfg = resolve_review_config(
                translator_model="deepseek-chat",
                translator_api_key="sk-mock-deepseek-123",
                translator_base_url="https://api.deepseek.com/v1",
            )
            self.assertEqual(cfg["provider"], "gemini_native")
            self.assertEqual(cfg["model"], "gemini-4-hydrogen")
            self.assertEqual(cfg["scope"], "full_article")

            buf = io.StringIO()
            with mock.patch("src.config.load_dotenv"), redirect_stdout(buf):
                rc = cmd_check_env(SimpleNamespace(strict=False))
            self.assertEqual(rc, 0)
            raw = buf.getvalue()
            self.assertNotIn("AIza-SECRET-DO-NOT-LEAK-999", raw)
            self.assertNotIn("sk-review-secret-888", raw)
            report = json.loads(raw)
            self.assertTrue(report["env"]["GEMINI_API_KEY"]["configured"])
            self.assertIn("gemini_native (gemini-4-hydrogen, full_article)", report["modes"]["translation_reviewer_mode"])


if __name__ == "__main__":
    unittest.main()
