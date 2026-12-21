"""SQLite ledger for 4-layer article deduplication and idempotent delivery state."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "s",
    "t",
    "a",
    "ref",
    "ref_src",
    "ref_url",
    "fbclid",
    "gclid",
    "entry",
}


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def normalize_url(url: str) -> str:
    """Canonicalize URL by stripping tracking params and unifying twitter.com -> x.com."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc in {"twitter.com", "www.twitter.com", "mobile.twitter.com", "www.x.com", "mobile.x.com"}:
        netloc = "x.com"
    path = re.sub(r"/+$", "", parsed.path or "")
    # Canonicalize /<user>/status/<id> to /i/status/<id> so handle changes still dedup.
    m = re.match(r"^/[^/]+/status/(\d+)$", path)
    if netloc == "x.com" and m:
        path = f"/i/status/{m.group(1)}"
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS
    ]
    query = urlencode(sorted(clean_query))
    return urlunparse((scheme, netloc, path, "", query, ""))


def compute_content_hash(text: str) -> str:
    normalized = re.sub(r"\s+", " ", (text or "").strip().lower())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def sanitize_error_for_ledger(error: str | None, max_len: int = 120) -> str:
    """Reduce delivery error text to a safe short summary (<=120 chars, no JSON bodies or secrets)."""
    raw = re.sub(r"\s+", " ", str(error or "")).strip()
    if not raw:
        return ""
    code_match = re.search(r"""['"]code['"]\s*:\s*(-?\d+)""", raw)
    cleaned = re.split(r"[\{\[]", raw, maxsplit=1)[0].strip().rstrip(":,; -")
    if code_match and f"code={code_match.group(1)}" not in cleaned:
        cleaned = f"{cleaned} (code={code_match.group(1)})" if cleaned else f"error code={code_match.group(1)}"
    cleaned = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [redacted]", cleaned)
    cleaned = re.sub(
        r"(?i)\b(?:app_?secret|api_?key|access_?token|tenant_?access_?token|token|secret|password|authorization)\b\s*[:=]?\s*\S*",
        "[redacted]",
        cleaned,
    )
    cleaned = re.sub(r"\b(?:sk|t|cli|sec)-[A-Za-z0-9._-]{6,}\b", "[redacted]", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


class WorkflowDB:
    """Lightweight SQLite store with JSON ledger import/export for GitHub Actions."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen_articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tweet_id TEXT,
                article_id TEXT,
                canonical_url TEXT,
                content_hash TEXT,
                title TEXT,
                author_handle TEXT,
                category TEXT,
                score REAL,
                status TEXT NOT NULL DEFAULT 'selected',
                edition_id TEXT,
                published_at TEXT,
                seen_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_seen_tweet ON seen_articles(tweet_id);
            CREATE INDEX IF NOT EXISTS idx_seen_article ON seen_articles(article_id);
            CREATE INDEX IF NOT EXISTS idx_seen_url ON seen_articles(canonical_url);
            CREATE INDEX IF NOT EXISTS idx_seen_hash ON seen_articles(content_hash);

            CREATE TABLE IF NOT EXISTS deliveries (
                edition_id TEXT NOT NULL,
                part TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT 'feishu',
                idempotency_key TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                message_id TEXT,
                file_key TEXT,
                error TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (edition_id, part, channel)
            );

            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                discovered_count INTEGER DEFAULT 0,
                selected_count INTEGER DEFAULT 0,
                edition_id TEXT,
                notes TEXT
            );
            """
        )
        self.conn.commit()

    # ---- 4-layer deduplication ----
    def check_duplicate(
        self,
        *,
        tweet_id: str = "",
        article_id: str = "",
        url: str = "",
        content_hash: str = "",
    ) -> str | None:
        """Return matching layer reason if already delivered/seen, else None."""
        cur = self.conn.cursor()
        if tweet_id:
            row = cur.execute(
                "SELECT edition_id FROM seen_articles WHERE tweet_id = ? AND status = 'delivered' LIMIT 1",
                (tweet_id,),
            ).fetchone()
            if row:
                return f"L1:tweet_id({tweet_id}) in {row['edition_id']}"
        if article_id:
            row = cur.execute(
                "SELECT edition_id FROM seen_articles WHERE article_id = ? AND status = 'delivered' LIMIT 1",
                (article_id,),
            ).fetchone()
            if row:
                return f"L1:article_id({article_id}) in {row['edition_id']}"
        canon = normalize_url(url)
        if canon:
            row = cur.execute(
                "SELECT edition_id FROM seen_articles WHERE canonical_url = ? AND status = 'delivered' LIMIT 1",
                (canon,),
            ).fetchone()
            if row:
                return f"L2:canonical_url({canon}) in {row['edition_id']}"
        if content_hash:
            row = cur.execute(
                "SELECT edition_id FROM seen_articles WHERE content_hash = ? AND status = 'delivered' LIMIT 1",
                (content_hash,),
            ).fetchone()
            if row:
                return f"L3:content_hash in {row['edition_id']}"
        return None

    def recent_delivered_summaries(self, days: int = 14) -> list[dict[str, Any]]:
        """Return recent titles/categories for L4 semantic dedup & weekly balance."""
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
        rows = self.conn.execute(
            """
            SELECT tweet_id, article_id, title, author_handle, category, edition_id, seen_at
            FROM seen_articles
            WHERE status = 'delivered' AND seen_at >= ?
            ORDER BY seen_at DESC
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_article(
        self,
        *,
        tweet_id: str,
        article_id: str,
        url: str,
        content_hash: str,
        title: str,
        author_handle: str,
        category: str,
        score: float,
        status: str,
        edition_id: str,
        published_at: str = "",
    ) -> None:
        exists = self.conn.execute(
            """
            SELECT 1 FROM seen_articles
            WHERE COALESCE(tweet_id,'') = ? AND COALESCE(article_id,'') = ?
              AND COALESCE(edition_id,'') = ? AND status = ?
            LIMIT 1
            """,
            (tweet_id or "", article_id or "", edition_id or "", status),
        ).fetchone()
        if exists:
            return
        self.conn.execute(
            """
            INSERT INTO seen_articles (
                tweet_id, article_id, canonical_url, content_hash,
                title, author_handle, category, score, status,
                edition_id, published_at, seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tweet_id,
                article_id,
                normalize_url(url),
                content_hash,
                title,
                author_handle,
                category,
                score,
                status,
                edition_id,
                published_at,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    # ---- Cross-day delivery state machine ----
    def get_delivery(self, edition_id: str, part: str, channel: str = "feishu") -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM deliveries WHERE edition_id = ? AND part = ? AND channel = ?",
            (edition_id, part, channel),
        ).fetchone()
        return dict(row) if row else None

    def has_any_delivery(self, edition_id: str, channel: str = "feishu") -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM deliveries WHERE edition_id = ? AND channel = ? LIMIT 1",
            (edition_id, channel),
        ).fetchone()
        return row is not None

    def reset_delivery(
        self,
        edition_id: str,
        part: str | None = None,
        channel: str = "feishu",
    ) -> int:
        """Safely reset non-sent (e.g. unknown/sending) delivery rows to failed so retry is unblocked."""
        now = utc_now_iso()
        norm_part = (part or "").strip().lower()
        if norm_part in {"", "all"}:
            cur = self.conn.execute(
                """
                UPDATE deliveries
                SET status = 'failed', error = 'manual_reset', updated_at = ?
                WHERE edition_id = ? AND channel = ? AND status != 'sent'
                """,
                (now, edition_id, channel),
            )
        elif norm_part in {"card", "pdf"}:
            cur = self.conn.execute(
                """
                UPDATE deliveries
                SET status = 'failed', error = 'manual_reset', updated_at = ?
                WHERE edition_id = ? AND part = ? AND channel = ? AND status != 'sent'
                """,
                (now, edition_id, norm_part, channel),
            )
        else:
            raise ValueError(f"Invalid delivery part: {part!r} (expected card, pdf, or all)")
        self.conn.commit()
        return int(cur.rowcount)

    def upsert_delivery(
        self,
        *,
        edition_id: str,
        part: str,
        idempotency_key: str,
        status: str,
        channel: str = "feishu",
        message_id: str = "",
        file_key: str = "",
        error: str = "",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO deliveries (
                edition_id, part, channel, idempotency_key, status,
                message_id, file_key, error, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(edition_id, part, channel) DO UPDATE SET
                idempotency_key = excluded.idempotency_key,
                status = excluded.status,
                message_id = CASE WHEN excluded.message_id != '' THEN excluded.message_id ELSE deliveries.message_id END,
                file_key = CASE WHEN excluded.file_key != '' THEN excluded.file_key ELSE deliveries.file_key END,
                error = excluded.error,
                updated_at = excluded.updated_at
            """,
            (
                edition_id,
                part,
                channel,
                idempotency_key[:50],
                status,
                message_id,
                file_key,
                error,
                utc_now_iso(),
            ),
        )
        self.conn.commit()

    def should_send_part(self, edition_id: str, part: str, channel: str = "feishu") -> tuple[bool, str]:
        """Guard against duplicate sends: skip sent and block unknown until verified."""
        rec = self.get_delivery(edition_id, part, channel)
        if not rec:
            return True, "new"
        st = rec["status"]
        if st == "sent":
            return False, f"already_sent({rec.get('message_id') or 'ok'})"
        if st == "unknown":
            return False, "blocked_unknown_state_verify_before_retry"
        if st == "sending":
            return False, "blocked_in_flight_verify_before_retry"
        return True, f"retry_from_{st}"

    # ---- Run log ----
    def log_run(
        self,
        *,
        run_id: str,
        status: str,
        discovered_count: int = 0,
        selected_count: int = 0,
        edition_id: str = "",
        notes: str = "",
        started_at: str | None = None,
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT INTO runs (run_id, started_at, finished_at, status, discovered_count, selected_count, edition_id, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                finished_at = excluded.finished_at,
                status = excluded.status,
                discovered_count = excluded.discovered_count,
                selected_count = excluded.selected_count,
                edition_id = excluded.edition_id,
                notes = excluded.notes
            """,
            (run_id, started_at or now, now, status, discovered_count, selected_count, edition_id, notes),
        )
        self.conn.commit()

    # ---- Stateless JSON ledger sync (safe to commit to GitHub, zero article bodies/secrets) ----
    def export_ledger(self, ledger_path: Path, max_rows: int = 500) -> bool:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        seen_out = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT tweet_id, article_id, canonical_url, content_hash, title,
                       author_handle, category, score, status, edition_id, published_at, seen_at
                FROM (
                    SELECT id, tweet_id, article_id, canonical_url, content_hash, title,
                           author_handle, category, score, status, edition_id, published_at, seen_at
                    FROM seen_articles
                    ORDER BY CASE WHEN status = 'delivered' THEN 0 ELSE 1 END ASC, id DESC
                    LIMIT ?
                )
                ORDER BY id ASC
                """,
                (max_rows,),
            ).fetchall()
        ]
        deliveries_raw = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT * FROM deliveries
                ORDER BY updated_at DESC, edition_id DESC, part DESC, channel DESC
                LIMIT ?
                """,
                (max_rows,),
            ).fetchall()
        ]
        deliveries_out: list[dict[str, Any]] = []
        for d in reversed(deliveries_raw):
            d["error"] = sanitize_error_for_ledger(d.get("error"))
            deliveries_out.append(d)

        if ledger_path.is_file():
            try:
                existing = json.loads(ledger_path.read_text(encoding="utf-8"))
                if (
                    isinstance(existing, dict)
                    and existing.get("schema_version") == 1
                    and existing.get("seen_articles") == seen_out
                    and existing.get("deliveries") == deliveries_out
                ):
                    return False
            except Exception:
                pass

        payload = {
            "schema_version": 1,
            "exported_at": utc_now_iso(),
            "seen_articles": seen_out,
            "deliveries": deliveries_out,
        }
        ledger_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return True

    def import_ledger(self, ledger_path: Path) -> int:
        if not ledger_path.is_file():
            return 0
        payload = json.loads(ledger_path.read_text(encoding="utf-8"))
        imported = 0
        for row in payload.get("seen_articles", []):
            exists = self.conn.execute(
                """
                SELECT 1 FROM seen_articles
                WHERE COALESCE(tweet_id,'') = ? AND COALESCE(article_id,'') = ?
                  AND COALESCE(edition_id,'') = ? AND status = ?
                LIMIT 1
                """,
                (
                    row.get("tweet_id") or "",
                    row.get("article_id") or "",
                    row.get("edition_id") or "",
                    row.get("status") or "delivered",
                ),
            ).fetchone()
            if not exists:
                self.conn.execute(
                    """
                    INSERT INTO seen_articles (
                        tweet_id, article_id, canonical_url, content_hash, title,
                        author_handle, category, score, status, edition_id, published_at, seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row.get("tweet_id") or "",
                        row.get("article_id") or "",
                        row.get("canonical_url") or "",
                        row.get("content_hash") or "",
                        row.get("title") or "",
                        row.get("author_handle") or "",
                        row.get("category") or "",
                        row.get("score") or 0.0,
                        row.get("status") or "delivered",
                        row.get("edition_id") or "",
                        row.get("published_at") or "",
                        row.get("seen_at") or utc_now_iso(),
                    ),
                )
                imported += 1
        for d in payload.get("deliveries", []):
            self.conn.execute(
                """
                INSERT INTO deliveries (
                    edition_id, part, channel, idempotency_key, status,
                    message_id, file_key, error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(edition_id, part, channel) DO UPDATE SET
                    idempotency_key = excluded.idempotency_key,
                    status = excluded.status,
                    message_id = CASE WHEN excluded.message_id != '' THEN excluded.message_id ELSE deliveries.message_id END,
                    file_key = CASE WHEN excluded.file_key != '' THEN excluded.file_key ELSE deliveries.file_key END,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                WHERE NOT (deliveries.status = 'sent' AND excluded.status != 'sent')
                  AND (
                      excluded.updated_at >= deliveries.updated_at
                      OR (excluded.status = 'sent' AND deliveries.status != 'sent')
                  )
                """,
                (
                    d["edition_id"],
                    d["part"],
                    d.get("channel") or "feishu",
                    str(d["idempotency_key"])[:50],
                    d["status"],
                    d.get("message_id") or "",
                    d.get("file_key") or "",
                    d.get("error") or "",
                    d.get("updated_at") or utc_now_iso(),
                ),
            )
        self.conn.commit()
        return imported
