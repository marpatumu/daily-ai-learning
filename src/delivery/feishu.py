"""Feishu Bot delivery supporting direct Cloud Open Platform HTTPS API and local lark-cli."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from src.config import child_env
from src.storage.db import WorkflowDB

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
MAX_FEISHU_PDF_BYTES = 29 * 1024 * 1024  # Feishu /im/v1/files limit is 30MB
CATEGORY_LABELS = {
    "theory": "原理与理论",
    "frontier": "前沿与洞察",
    "engineering": "工程与实战",
}


def _build_idempotency_key(edition_id: str, suffix: str, max_len: int = 50) -> str:
    """Build <=50-char idempotency key preserving the trailing -suffix to prevent truncation collisions."""
    raw = f"dai-{edition_id}-{suffix}"
    if len(raw) <= max_len:
        return raw
    digest = hashlib.sha1(edition_id.encode("utf-8")).hexdigest()[:8]
    prefix = "dai-"
    tail = f"-{digest}-{suffix}"
    keep = max(0, max_len - len(prefix) - len(tail))
    body = edition_id[:keep].rstrip("-")
    if body:
        return f"{prefix}{body}{tail}"[:max_len]
    return f"{prefix}{digest}-{suffix}"[:max_len]


def _read_http_error_summary(exc: urllib.error.HTTPError) -> str:
    """Safely extract a short error code/message from a Feishu HTTPError without leaking large bodies."""
    try:
        raw = exc.read().decode("utf-8", "replace")[:400].strip()
    except Exception:
        return ""
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            code = parsed.get("code")
            msg = str(parsed.get("msg") or parsed.get("message") or "").strip()
            msg = re.sub(r"\s+", " ", msg)[:80]
            if code is not None or msg:
                return f"code={code} msg={msg}".strip()
    except Exception:
        pass
    compact = re.sub(r"\s+", " ", raw)[:100]
    return compact


def _require_cloud_credentials() -> tuple[str, str]:
    app_id = (os.environ.get("FEISHU_APP_ID") or "").strip()
    app_secret = (os.environ.get("FEISHU_APP_SECRET") or "").strip()
    missing = []
    if not app_id:
        missing.append("FEISHU_APP_ID")
    if not app_secret:
        missing.append("FEISHU_APP_SECRET")
    if missing:
        raise RuntimeError(f"Missing required Feishu cloud_api credentials: {', '.join(missing)}")
    return app_id, app_secret


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return True
    return "timed out" in str(exc).lower()


def _feishu_get_tenant_token(app_id: str, app_secret: str, timeout: int = 20) -> str:
    url = f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal"
    body = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8")
    last_exc: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("code") != 0 or not data.get("tenant_access_token"):
                raise RuntimeError(f"Feishu token error: code={data.get('code')} msg={data.get('msg')}")
            return str(data["tenant_access_token"])
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in RETRYABLE_HTTP_CODES and attempt < 2:
                time.sleep(1.5 * (2**attempt))
                continue
            detail = _read_http_error_summary(exc)
            suffix = f" ({detail})" if detail else ""
            raise RuntimeError(f"Feishu token HTTP {exc.code}{suffix}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
    raise RuntimeError(f"Feishu token failed: {last_exc}")


def _feishu_upload_file(token: str, pdf_path: Path, timeout: int = 60) -> str:
    """Upload PDF via multipart/form-data to /im/v1/files and return file_key."""
    boundary = f"----DailyAIBoundary{uuid.uuid4().hex}"
    filename = pdf_path.name
    file_bytes = pdf_path.read_bytes()

    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="file_type"\r\n\r\npdf\r\n'.encode("utf-8"),
        f'--{boundary}\r\nContent-Disposition: form-data; name="file_name"\r\n\r\n{filename}\r\n'.encode("utf-8"),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: application/pdf\r\n\r\n"
        ).encode("utf-8")
        + file_bytes
        + b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    last_exc: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(
            f"{FEISHU_API_BASE}/im/v1/files",
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            file_key = (data.get("data") or {}).get("file_key")
            if data.get("code") != 0 or not file_key:
                raise RuntimeError(f"Feishu file upload failed: code={data.get('code')} msg={data.get('msg')}")
            return str(file_key)
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in RETRYABLE_HTTP_CODES and attempt < 2:
                time.sleep(1.5 * (2**attempt))
                continue
            detail = _read_http_error_summary(exc)
            suffix = f" ({detail})" if detail else ""
            raise RuntimeError(f"Feishu file upload HTTP {exc.code}{suffix}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(1.5 * (2**attempt))
                continue
            raise
    raise RuntimeError(f"Feishu file upload failed: {last_exc}")


def _feishu_send_message(
    token: str,
    open_id: str,
    *,
    msg_type: str,
    content_obj: dict[str, Any],
    idempotency_key: str,
    timeout: int = 25,
) -> str:
    url = f"{FEISHU_API_BASE}/im/v1/messages?{urllib.parse.urlencode({'receive_id_type': 'open_id'})}"
    payload = {
        "receive_id": open_id,
        "msg_type": msg_type,
        "content": json.dumps(content_obj, ensure_ascii=False),
        "uuid": idempotency_key[:50],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = _read_http_error_summary(exc)
        suffix = f" ({detail})" if detail else ""
        raise RuntimeError(f"Feishu message send HTTP {exc.code}{suffix}") from exc
    msg_id = (data.get("data") or {}).get("message_id")
    if data.get("code") != 0 or not msg_id:
        raise RuntimeError(f"Feishu message send failed: code={data.get('code')} msg={data.get('msg')}")
    return str(msg_id)


def _format_author(meta: dict[str, Any]) -> str:
    name = (meta.get("author_name") or "").strip()
    handle = (meta.get("author_handle") or "").strip().lstrip("@")
    if name and handle:
        return f"{name}（@{handle}）"
    if handle:
        return f"@{handle}"
    return name or "未知作者"


def build_summary_markdown(edition_date: str, articles: list[dict[str, Any]]) -> str:
    """Build minimalist, editorial-grade Feishu notification copy (zero AI brief fluff)."""
    if len(articles) == 1:
        m = articles[0].get("meta") or {}
        cat = CATEGORY_LABELS.get((m.get("category") or "frontier").strip().lower(), "前沿与洞察")
        title_zh = (m.get("title_zh") or m.get("title") or "未命名文章").strip()
        title_en = (m.get("title") or "").strip()
        author = _format_author(m)
        mins = int(m.get("reading_minutes") or 5)
        url = (m.get("url") or "").strip()

        lines = [
            f"**每日 AI 研读｜{edition_date} · {cat}**",
            "",
            f"**{title_zh}**",
        ]
        if title_en and title_en != title_zh:
            lines.append(f"*{title_en}*")
        lines.extend(
            [
                "",
                f"作者：{author}",
                f"预计阅读：约 {mins} 分钟",
            ]
        )
        if url:
            lines.append(f"原文链接：{url}")
        lines.extend(
            [
                "",
                "完整精译排版 PDF 见下一条附件。",
            ]
        )
        return "\n".join(lines).strip()

    total_mins = sum(int((a.get("meta") or {}).get("reading_minutes") or 5) for a in articles)
    lines = [
        f"**每日 AI 研读｜{edition_date}**",
        f"今日精选 **{len(articles)} 篇**深文，预计总阅读约 **{total_mins} 分钟**：",
        "",
    ]
    for idx, a in enumerate(articles, 1):
        m = a.get("meta") or {}
        cat = CATEGORY_LABELS.get((m.get("category") or "frontier").strip().lower(), "前沿与洞察")
        title_zh = (m.get("title_zh") or m.get("title") or "").strip()
        title_en = (m.get("title") or "").strip()
        author = _format_author(m)
        mins = int(m.get("reading_minutes") or 5)
        lines.append(f"**{idx:02d}｜{cat} · {title_zh}**")
        if title_en and title_en != title_zh:
            lines.append(f"*{title_en}*")
        lines.append(f"作者：{author} · 约 {mins} 分钟")
        if m.get("url"):
            lines.append(f"原文链接：{m.get('url')}")
        lines.append("")
    lines.append("完整精译排版 PDF 见下一条附件。")
    return "\n".join(lines).strip()


def _resolve_mode() -> str:
    mode = (os.environ.get("FEISHU_DELIVERY_MODE") or "auto").strip().lower()
    if mode in {"cloud_api", "lark_cli"}:
        return mode
    if os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET"):
        return "cloud_api"
    return "lark_cli"


def _lark_cli_send(args: list[str], cwd: Path) -> dict[str, Any]:
    cmd = ["lark-cli", "im", "+messages-send", "--as", "bot", "--json", *args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=child_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"lark-cli failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    return json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {"raw": proc.stdout.strip()}


def push_edition_to_feishu(
    *,
    db: WorkflowDB,
    edition_id: str,
    edition_date: str,
    articles: list[dict[str, Any]],
    pdf_path: Path,
    open_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently deliver summary card + PDF file via Feishu Bot (cloud API or local lark-cli)."""
    target_open_id = (open_id or os.environ.get("FEISHU_OPEN_ID") or "").strip()
    if not target_open_id:
        raise RuntimeError("FEISHU_OPEN_ID is required for Feishu delivery.")
    pdf_path = Path(pdf_path).resolve()
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF not found: {pdf_path}")
    pdf_bytes = pdf_path.stat().st_size
    if pdf_bytes > MAX_FEISHU_PDF_BYTES:
        raise RuntimeError(
            f"PDF size ({pdf_bytes} bytes) exceeds Feishu upload safety limit ({MAX_FEISHU_PDF_BYTES} bytes)."
        )

    mode = _resolve_mode()
    summary_md = build_summary_markdown(edition_date, articles)
    card_key = _build_idempotency_key(edition_id, "card")
    pdf_key = _build_idempotency_key(edition_id, "pdf")

    results: dict[str, Any] = {"mode": mode, "dry_run": dry_run, "card": None, "pdf": None}
    allow_card, card_reason = db.should_send_part(edition_id, "card")
    allow_pdf, pdf_reason = db.should_send_part(edition_id, "pdf")
    token = ""
    if not dry_run and mode == "cloud_api" and (allow_card or allow_pdf):
        app_id, app_secret = _require_cloud_credentials()
        token = _feishu_get_tenant_token(app_id, app_secret)

    # Upload PDF FIRST in cloud_api mode so upload failure/timeout never leaves an orphan card
    # and upload timeouts mark pdf as 'failed' (safe to retry) rather than 'unknown'.
    uploaded_file_key = ""
    if not dry_run and mode == "cloud_api" and allow_pdf:
        try:
            uploaded_file_key = _feishu_upload_file(token, pdf_path)
        except Exception as exc:
            db.upsert_delivery(
                edition_id=edition_id, part="pdf", idempotency_key=pdf_key, status="failed", error=str(exc)
            )
            raise

    # Part 1: Summary card
    if not allow_card:
        results["card"] = {"skipped": True, "reason": card_reason}
    elif dry_run:
        results["card"] = {"dry_run": True, "idempotency_key": card_key, "preview": summary_md[:600]}
    else:
        db.upsert_delivery(edition_id=edition_id, part="card", idempotency_key=card_key, status="sending")
        try:
            if mode == "cloud_api":
                card_content = {
                    "schema": "2.0",
                    "header": {
                        "title": {"tag": "plain_text", "content": f"每日 AI 研读｜{edition_date}"},
                        "template": "blue",
                    },
                    "body": {"elements": [{"tag": "markdown", "content": summary_md}]},
                }
                msg_id = _feishu_send_message(
                    token, target_open_id, msg_type="interactive", content_obj=card_content, idempotency_key=card_key
                )
            else:
                res = _lark_cli_send(
                    ["--user-id", target_open_id, "--markdown", summary_md, "--idempotency-key", card_key],
                    cwd=pdf_path.parent,
                )
                msg_id = str((res.get("data") or {}).get("message_id") or res.get("message_id") or "sent")
            db.upsert_delivery(
                edition_id=edition_id, part="card", idempotency_key=card_key, status="sent", message_id=msg_id
            )
            results["card"] = {"sent": True, "message_id": msg_id}
        except Exception as exc:
            status = "unknown" if _is_timeout_error(exc) else "failed"
            db.upsert_delivery(
                edition_id=edition_id, part="card", idempotency_key=card_key, status=status, error=str(exc)
            )
            raise

    # Part 2: PDF attachment
    if not allow_pdf:
        results["pdf"] = {"skipped": True, "reason": pdf_reason}
    elif dry_run:
        results["pdf"] = {
            "dry_run": True,
            "idempotency_key": pdf_key,
            "relative_file": f"./{pdf_path.name}",
            "bytes": pdf_bytes,
        }
    else:
        db.upsert_delivery(
            edition_id=edition_id,
            part="pdf",
            idempotency_key=pdf_key,
            status="sending",
            file_key=uploaded_file_key,
        )
        try:
            if mode == "cloud_api":
                fkey = uploaded_file_key
                msg_id = _feishu_send_message(
                    token, target_open_id, msg_type="file", content_obj={"file_key": fkey}, idempotency_key=pdf_key
                )
            else:
                # lark-cli requires cwd-relative path (absolute paths and .. are rejected)
                res = _lark_cli_send(
                    ["--user-id", target_open_id, "--file", f"./{pdf_path.name}", "--idempotency-key", pdf_key],
                    cwd=pdf_path.parent,
                )
                fkey = str((res.get("data") or {}).get("file_key") or "")
                msg_id = str((res.get("data") or {}).get("message_id") or res.get("message_id") or "sent")
            db.upsert_delivery(
                edition_id=edition_id,
                part="pdf",
                idempotency_key=pdf_key,
                status="sent",
                message_id=msg_id,
                file_key=fkey,
            )
            results["pdf"] = {"sent": True, "message_id": msg_id, "file_key": fkey}
        except Exception as exc:
            status = "unknown" if _is_timeout_error(exc) else "failed"
            db.upsert_delivery(
                edition_id=edition_id,
                part="pdf",
                idempotency_key=pdf_key,
                status=status,
                file_key=uploaded_file_key,
                error=str(exc),
            )
            raise

    return results


def send_feishu_notice(title: str, body_md: str, *, open_id: str | None = None, idempotency_key: str = "") -> None:
    """Send operational alert or honest empty-day notice (never disguising errors as empty days)."""
    target_open_id = (open_id or os.environ.get("FEISHU_OPEN_ID") or "").strip()
    if not target_open_id:
        return
    mode = _resolve_mode()
    if idempotency_key and len(idempotency_key) > 50:
        digest = hashlib.sha1(idempotency_key.encode("utf-8")).hexdigest()[:8]
        key = f"{idempotency_key[:41].rstrip('-')}-{digest}"[:50]
    else:
        key = (idempotency_key or f"dai-notice-{uuid.uuid4().hex[:12]}")[:50]
    if mode == "cloud_api":
        app_id, app_secret = _require_cloud_credentials()
        token = _feishu_get_tenant_token(app_id, app_secret)
        card = {
            "schema": "2.0",
            "header": {"title": {"tag": "plain_text", "content": title}, "template": "orange"},
            "body": {"elements": [{"tag": "markdown", "content": body_md}]},
        }
        _feishu_send_message(token, target_open_id, msg_type="interactive", content_obj=card, idempotency_key=key)
    else:
        _lark_cli_send(
            ["--user-id", target_open_id, "--markdown", f"**{title}**\n\n{body_md}", "--idempotency-key", key],
            cwd=Path.cwd(),
        )
