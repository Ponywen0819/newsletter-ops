"""/api/ask：轉給 worker 的 POST /ask，把 NDJSON 逐行轉成 SSE（data: …）。/api/asks：讀 state/asks.jsonl 的歷史。"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from helpers import served

from newsletter_shared import asks
from newsletter_web_server.server import Site

EVENTS = [{"type": "start", "id": "abc"}, {"type": "status", "text": "搜尋：x"},
          {"type": "done", "id": "abc", "answer": "a", "blocks": [], "sources": []}]


class FakeWorker:
    """假的 worker：POST /ask 記下 body；mode＝stream 回 NDJSON（不帶長度、連線關閉結束），busy 回 409。"""

    def __init__(self):
        self.mode = "stream"
        self.bodies: list[bytes] = []
        self.types: list[str] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                fake.bodies.append(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                fake.types.append(self.headers.get("Content-Type", ""))
                if self.path != "/ask":
                    self.send_response(404)
                    self.end_headers()
                    return
                if fake.mode == "busy":
                    data = json.dumps({"error": "另一個追問正在進行"}).encode()
                    self.send_response(409)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                for e in EVENTS:
                    self.wfile.write(json.dumps(e, ensure_ascii=False).encode() + b"\n")
                    self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def worker():
    fake = FakeWorker()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "reports").mkdir()
    return tmp_path


@pytest.fixture
def req(root: Path, worker: FakeWorker):
    with served(Site(root, today=lambda: "2026-09-28", worker_url=worker.url)) as r:
        yield r


def sse(body: str) -> list[dict]:
    chunks = [c for c in body.split("\n\n") if c.strip()]
    assert all(c.startswith("data: ") for c in chunks), body
    return [json.loads(c[len("data: "):]) for c in chunks]


def test_ask_relays_as_sse(req, worker):
    body = {"question": "什麼是 HBM", "uids": ["0123456789abcdef"], "date": "2026-09-28", "quote": "HBM"}
    status, headers, text = req("POST", "/api/ask", body=body)
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["cache-control"] == "no-store"
    assert headers["x-accel-buffering"] == "no"
    assert sse(text) == EVENTS
    assert json.loads(worker.bodies[0]) == body
    assert worker.types[0].startswith("application/json")


def test_ask_large_quote_fits(req, worker):
    body = {"question": "q", "quote": "中" * 2000}  # UTF-8 約 6000 bytes，要能過
    assert req("POST", "/api/ask", body=body)[0] == 200


@pytest.mark.parametrize("body,headers,code", [
    (b"not json", None, 400),
    (json.dumps({"question": "q"}).encode(), {"Content-Type": "text/plain"}, 400),
    (json.dumps({"quote": "x"}).encode(), None, 400),
    (json.dumps({"question": 3}).encode(), None, 400),
    (json.dumps(["q"]).encode(), None, 400),
    (json.dumps({"question": "q", "quote": "x" * 20000}).encode(), None, 413),
])
def test_ask_rejects_bad_body(req, worker, body, headers, code):
    status, _, text = req("POST", "/api/ask", headers=headers, body=body)
    assert status == code and "error" in json.loads(text)
    assert worker.bodies == []


def test_ask_worker_busy(req, worker):
    worker.mode = "busy"
    status, _, text = req("POST", "/api/ask", body={"question": "q"})
    assert status == 409 and json.loads(text)["error"]


def test_ask_worker_offline(root):
    with served(Site(root, today=lambda: "2026-09-28", worker_url="http://127.0.0.1:9")) as r:
        status, _, text = r("POST", "/api/ask", body={"question": "q"})
    assert status == 503 and json.loads(text)["error"]


def test_asks_history(req, root):
    asks.append(root, {"id": "a", "at": "2026-09-28T09:00:00+08:00", "date": "2026-09-28", "question": "q1", "quote": "",
                       "uids": [], "status": "ok", "answer": "答案見 [報導](https://a.example/1)", "topics": []})
    asks.append(root, {"id": "b", "at": "2026-09-28T10:00:00+08:00", "date": "2026-09-28", "question": "q2", "quote": "x",
                       "uids": ["0123456789abcdef"], "status": "error", "kind": "quota", "answer": "", "topics": []})
    asks.append(root, {"id": "c", "at": "2026-09-27T10:00:00+08:00", "date": "2026-09-27", "question": "q3", "quote": "",
                       "uids": [], "status": "ok", "answer": "x", "topics": []})
    status, _, text = req("GET", "/api/asks?date=2026-09-28")
    assert status == 200
    data = json.loads(text)
    assert data["date"] == "2026-09-28"
    assert [a["id"] for a in data["asks"]] == ["a", "b"]
    first, second = data["asks"]
    assert first["question"] == "q1" and first["blocks"][0]["type"] == "paragraph"
    assert first["sources"] == [{"title": "報導", "url": "https://a.example/1"}]
    assert second["status"] == "error" and second["kind"] == "quota" and second["blocks"] == []


def test_asks_history_empty_and_bad_date(req):
    status, _, text = req("GET", "/api/asks?date=2026-09-28")
    assert status == 200 and json.loads(text) == {"date": "2026-09-28", "asks": []}
    assert req("GET", "/api/asks?date=bad")[0] == 400
    assert req("GET", "/api/asks")[0] == 400
