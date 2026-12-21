"""Automated unit & integration tests for the Daily AI Learning Workflow."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from src.extraction.fxtwitter import fxtwitter_to_ir, parse_tweet_id
from src.ranking.scorer import rule_prefilter
from src.rendering.qa_pdf import _select_default_sample_pages, check_text_integrity
from src.storage.db import WorkflowDB, compute_content_hash, normalize_url
from src.translation.validator import validate_translated_doc


def _sample_fxtwitter_payload() -> dict:
    return {
        "code": 200,
        "message": "OK",
        "tweet": {
            "id": "999000111",
            "url": "https://x.com/testbuilder/status/999000111",
            "text": "https://x.com/i/article/888000",
            "author": {"name": "Test Builder", "screen_name": "testbuilder"},
            "created_at": "Sun Dec 20 10:00:00 +0000 2026",
            "views": 120000,
            "likes": 900,
            "bookmarks": 1500,
            "lang": "en",
            "article": {
                "id": "888000",
                "title": "Agent Harnesses in Practice",
                "cover_media": {
                    "media_id": "m_cover",
                    "media_info": {"original_img_url": "https://example.com/cover.jpg"},
                },
                "media_entities": [
                    {
                        "media_id": "m_1",
                        "media_info": {
                            "original_img_url": "https://example.com/fig1.png",
                            "original_img_width": 1200,
                            "original_img_height": 600,
                        },
                    }
                ],
                "content": {
                    "blocks": [
                        {"type": "header-two", "text": "Why loops fail", "inlineStyleRanges": [], "entityRanges": []},
                        {
                            "type": "unstyled",
                            "text": "🚀 Bold claim and OpenAI link here.",
                            # Note UTF-16: 🚀 is 2 UTF-16 code units, space is 1 -> "Bold" starts at UTF-16 offset 3, len 4; "OpenAI" at 18, len 6
                            "inlineStyleRanges": [{"offset": 3, "length": 4, "style": "Bold"}],
                            "entityRanges": [{"offset": 18, "length": 6, "key": 0}],
                        },
                        {"type": "atomic", "text": " ", "inlineStyleRanges": [], "entityRanges": [{"offset": 0, "length": 1, "key": 1}]},
                        {"type": "atomic", "text": " ", "inlineStyleRanges": [], "entityRanges": [{"offset": 0, "length": 1, "key": 2}]},
                        {"type": "atomic", "text": " ", "inlineStyleRanges": [], "entityRanges": [{"offset": 0, "length": 1, "key": 3}]},
                    ],
                    "entityMap": {
                        "0": {"type": "LINK", "data": {"url": "https://openai.com/"}},
                        "1": {"type": "MARKDOWN", "data": {"markdown": "```python\ndef run():\n    return 42\n```"}},
                        "2": {"type": "MEDIA", "data": {"mediaItems": [{"mediaId": "m_1"}]}},
                        "3": {"type": "DIVIDER", "data": {}},
                    },
                },
            },
        },
    }


class PipelineCoreTests(unittest.TestCase):
    def test_parse_tweet_id_and_url_normalization(self) -> None:
        self.assertEqual(parse_tweet_id("https://x.com/thedelost/status/2130631025994629299?a=abc&s=46"), "2130631025994629299")
        self.assertEqual(
            normalize_url("https://twitter.com/eladgil/status/2133665154470683001?s=46&utm_source=x"),
            normalize_url("https://x.com/otherhandle/status/2133665154470683001"),
        )

    def test_draftjs_utf16_extraction_and_code_locking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            doc = fxtwitter_to_ir(_sample_fxtwitter_payload(), Path(td), download_images=False)
            self.assertEqual(doc["meta"]["source_type"], "x_article")
            types = [b["type"] for b in doc["blocks"]]
            self.assertEqual(types, ["h2", "p", "code", "image", "divider"])
            # UTF-16 emoji offset must align Bold on "Bold" and Link on "OpenAI"
            self.assertIn("**Bold**", doc["blocks"][1]["text"])
            self.assertIn("[OpenAI](https://openai.com/)", doc["blocks"][1]["text"])
            self.assertEqual(doc["blocks"][2]["code_lang"], "python")
            self.assertIn("def run():", doc["blocks"][2]["text"])
            self.assertTrue(doc["blocks"][2]["locked"])

    def test_structural_diff_validator_catches_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = fxtwitter_to_ir(_sample_fxtwitter_payload(), Path(td), download_images=False)
            dst = copy.deepcopy(src)
            dst["meta"]["title_zh"] = "实战中的智能体框架"
            dst["blocks"][0]["text_zh"] = "为什么循环会失败"
            dst["blocks"][1]["text_zh"] = "🚀 **核心论断**以及 [OpenAI](https://openai.com/) 链接。"
            self.assertEqual(validate_translated_doc(src, dst), [])

            # Tamper with code block -> must fail
            bad_code = copy.deepcopy(dst)
            bad_code["blocks"][2]["text"] = "def run():\n    return 43"
            errs = validate_translated_doc(src, bad_code)
            self.assertTrue(any("code_block_modified" in e for e in errs))

            # Drop link URL -> must fail
            bad_link = copy.deepcopy(dst)
            bad_link["blocks"][1]["text_zh"] = "🚀 **核心论断**以及链接。"
            errs2 = validate_translated_doc(src, bad_link)
            self.assertTrue(any("missing_link" in e for e in errs2))

    def test_sqlite_4layer_dedup_and_delivery_state_machine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = WorkflowDB(Path(td) / "test.sqlite")
            try:
                h = compute_content_hash("Hello   World")
                db.record_article(
                    tweet_id="1001",
                    article_id="A1",
                    url="https://x.com/alice/status/1001?s=46",
                    content_hash=h,
                    title="Test",
                    author_handle="alice",
                    category="engineering",
                    score=91.0,
                    status="delivered",
                    edition_id="2026-12-21",
                )
                self.assertIsNotNone(db.check_duplicate(tweet_id="1001"))
                self.assertIsNotNone(db.check_duplicate(article_id="A1"))
                self.assertIsNotNone(db.check_duplicate(url="https://twitter.com/bob/status/1001?utm_source=rss"))
                self.assertIsNotNone(db.check_duplicate(content_hash=h))
                self.assertIsNone(db.check_duplicate(tweet_id="2002", url="https://x.com/c/status/2002"))

                # Delivery state machine: sent skips, failed retries, unknown blocks
                self.assertTrue(db.should_send_part("2026-12-21", "card")[0])
                db.upsert_delivery(edition_id="2026-12-21", part="card", idempotency_key="k1", status="sent", message_id="om_1")
                self.assertFalse(db.should_send_part("2026-12-21", "card")[0])

                db.upsert_delivery(edition_id="2026-12-21", part="pdf", idempotency_key="k2", status="failed", error="net")
                self.assertTrue(db.should_send_part("2026-12-21", "pdf")[0])

                db.upsert_delivery(edition_id="2026-12-21", part="pdf", idempotency_key="k2", status="unknown", error="timeout")
                self.assertFalse(db.should_send_part("2026-12-21", "pdf")[0])

                # Export / import round-trip
                ledger = Path(td) / "ledger.json"
                db.export_ledger(ledger)
                db2 = WorkflowDB(Path(td) / "test2.sqlite")
                try:
                    db2.import_ledger(ledger)
                    self.assertIsNotNone(db2.check_duplicate(tweet_id="1001"))
                    self.assertFalse(db2.should_send_part("2026-12-21", "card")[0])
                finally:
                    db2.close()
            finally:
                db.close()

    def test_prefilter_and_garbled_qa_checks(self) -> None:
        bait = {
            "meta": {"source_type": "tweet", "word_count": 300},
            "blocks": [{"type": "p", "plain_text": "Comment 'AI' to get my free prompt pack!"}],
        }
        ok, _ = rule_prefilter(bait)
        self.assertFalse(ok)
        self.assertTrue(len(check_text_integrity("正常中文???乱码\ufffd")) >= 2)
        self.assertEqual(check_text_integrity("正常中文与英文 AI Agent 架构。"), [])

    def test_qa_default_sample_pages_cover_body_mid_and_last(self) -> None:
        page_stats = [
            {"page": 1, "chars": 420, "cjk": 80, "images": 1},
            {"page": 2, "chars": 580, "cjk": 350, "images": 1},
            {"page": 3, "chars": 500, "cjk": 310, "images": 0},
            {"page": 4, "chars": 560, "cjk": 360, "images": 0},
            {"page": 5, "chars": 520, "cjk": 320, "images": 1},
            {"page": 6, "chars": 670, "cjk": 450, "images": 1},
            {"page": 7, "chars": 600, "cjk": 390, "images": 0},
            {"page": 8, "chars": 550, "cjk": 340, "images": 0},
            {"page": 9, "chars": 920, "cjk": 610, "images": 0},
            {"page": 10, "chars": 910, "cjk": 600, "images": 0},
            {"page": 11, "chars": 890, "cjk": 520, "images": 1},
        ]
        self.assertEqual(_select_default_sample_pages(page_stats, 11), [1, 2, 6, 11])
        self.assertEqual(_select_default_sample_pages(page_stats[:2], 2), [1, 2])
        self.assertEqual(_select_default_sample_pages([], 0), [])

    def test_recent_delivered_14d_and_unknown_state_ledger_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = WorkflowDB(Path(td) / "sync.sqlite")
            try:
                db.record_article(
                    tweet_id="3001",
                    article_id="A3001",
                    url="https://x.com/alice/status/3001",
                    content_hash=compute_content_hash("article 3001"),
                    title="Recent Engineering",
                    author_handle="alice",
                    category="engineering",
                    score=88.0,
                    status="delivered",
                    edition_id="2026-12-20",
                )
                db.record_article(
                    tweet_id="3002",
                    article_id="A3002",
                    url="https://x.com/bob/status/3002",
                    content_hash=compute_content_hash("article 3002"),
                    title="Not Delivered Draft",
                    author_handle="bob",
                    category="theory",
                    score=84.0,
                    status="selected",
                    edition_id="2026-12-21",
                )
                recent = db.recent_delivered_summaries(days=14)
                self.assertEqual(len(recent), 1)
                self.assertEqual(recent[0]["tweet_id"], "3001")
                self.assertEqual(recent[0]["category"], "engineering")

                db.upsert_delivery(
                    edition_id="2026-12-21",
                    part="card",
                    idempotency_key="dai-2026-12-21-card",
                    status="unknown",
                    error="timed out",
                )
                ledger = Path(td) / "ledger.json"
                db.export_ledger(ledger)

                db2 = WorkflowDB(Path(td) / "sync2.sqlite")
                try:
                    db2.import_ledger(ledger)
                    allow, reason = db2.should_send_part("2026-12-21", "card")
                    self.assertFalse(allow)
                    self.assertIn("unknown", reason)
                finally:
                    db2.close()
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
