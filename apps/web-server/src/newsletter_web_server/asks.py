"""晨報追問的轉發與歷史：POST /api/ask 轉給 worker 串流、GET /api/asks 讀 state/asks.jsonl。"""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path

from newsletter_shared import asks as shared_asks
from newsletter_shared import report_data

from .errors import ApiError

WORKER_URL_ENV = "NEWSLETTER_WORKER_URL"
DEFAULT_WORKER_URL = "http://127.0.0.1:8790"
READ_TIMEOUT = 330  # 比 worker 的 ASK_TIMEOUT 長；worker 沒起來時是拒絕連線，會立刻失敗
MAX_ASK_BODY = 16384
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _format_record(rec: dict) -> dict:
    answer = rec.get("answer") if isinstance(rec.get("answer"), str) else ""
    parsed = report_data.parse_markdown(answer) if answer else {"blocks": [], "sources": []}
    out = {
        "id": rec.get("id", ""),
        "at": rec.get("at", ""),
        "question": rec.get("question", ""),
        "quote": rec.get("quote", ""),
        "uids": rec.get("uids") or [],
        "status": rec.get("status", ""),
        "answer": answer,
        "blocks": parsed["blocks"],
        "sources": parsed["sources"],
    }
    if rec.get("kind"):
        out["kind"] = rec["kind"]
    return out


class Asks:
    def __init__(self, root: Path, worker_url: str | None = None):
        self.root = root
        self.worker_url = (worker_url or os.environ.get(WORKER_URL_ENV) or DEFAULT_WORKER_URL).rstrip("/")

    def open_stream(self, body: bytes):
        """轉發原始 body 到 worker 的 POST /ask，回傳開啟中的 HTTP response（呼叫端負責關閉）。"""
        req = urllib.request.Request(
            self.worker_url + "/ask",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            resp = urllib.request.urlopen(req, timeout=READ_TIMEOUT)
        except urllib.error.HTTPError as exc:
            try:
                err_body = json.loads(exc.read())
            except ValueError:
                err_body = {}
            msg = err_body.get("error") if isinstance(err_body, dict) else None
            if exc.code == HTTPStatus.CONFLICT:
                raise ApiError(HTTPStatus.CONFLICT, msg or "另一個追問正在進行，請稍候") from None
            raise ApiError(HTTPStatus.BAD_GATEWAY, f"worker 回應 {exc.code}：{msg or ''}") from None
        except (OSError, http.client.HTTPException):
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "連不上 worker，無法追問") from None
        return resp

    def history(self, date: str) -> dict:
        if not DATE_RE.fullmatch(date):
            raise ApiError(HTTPStatus.BAD_REQUEST, "date 格式必須是 YYYY-MM-DD")
        return {"date": date, "asks": [_format_record(r) for r in shared_asks.read(self.root, date)]}
