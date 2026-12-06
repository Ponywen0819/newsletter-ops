"""POST /ask：把 body 交給追問子程序（stdin），把它的 stdout（NDJSON）逐行串流回去。不握 pipeline 的鎖，同時只跑一個。"""
from __future__ import annotations

import http.client
import json
import sys
import threading

import pytest
from helpers import AT, service_for, wait

from newsletter_shared import lock
from newsletter_worker import daily
from newsletter_worker import service as svc
from newsletter_worker.service import make_server

# FAKE_ASK_MODE：ok（照常）、silent（不印結尾事件就結束）、hang（卡住）、wait（等 gate 檔出現才結束）
FAKE_ASK = '''import json, os, sys, time
body = sys.stdin.read()
mode = os.environ.get("FAKE_ASK_MODE", "ok")
print(json.dumps({"type": "start", "id": "abc"}), flush=True)
print(json.dumps({"type": "status", "text": "got " + body}), flush=True)
if mode == "hang":
    time.sleep(60)
if mode == "wait":
    gate = os.environ["FAKE_ASK_GATE"]
    while not os.path.exists(gate):
        time.sleep(0.05)
if mode != "silent":
    print(json.dumps({"type": "done", "id": "abc", "answer": "a", "blocks": [], "sources": []}), flush=True)
'''


@pytest.fixture
def api(steps, monkeypatch):
    fake = steps / "fake_ask.py"
    fake.write_text(FAKE_ASK, encoding="utf-8")
    monkeypatch.setenv("FAKE_ASK_MODE", "ok")
    service = service_for(steps, AT)
    service.ask_cmd = [sys.executable, str(fake)]
    server = make_server(service, "127.0.0.1", 0, quiet=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post(body: bytes | None, ctype: str = "application/json") -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
        try:
            headers = {"Content-Type": ctype} if body is not None else {}
            conn.request("POST", "/ask", body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
        finally:
            conn.close()

    yield service, post
    server.shutdown()
    server.server_close()


def lines(data: bytes) -> list[dict]:
    return [json.loads(x) for x in data.decode("utf-8").splitlines() if x.strip()]


BODY = json.dumps({"question": "什麼是 HBM"}, ensure_ascii=False).encode("utf-8")


def test_streams_child_output(api):
    _, post = api
    status, headers, data = post(BODY)
    assert status == 200
    assert headers["content-type"].startswith("application/x-ndjson")
    assert "content-length" not in headers
    events = lines(data)
    assert [e["type"] for e in events] == ["start", "status", "done"]
    assert events[1]["text"] == "got " + BODY.decode("utf-8")


def test_child_without_final_event(api, monkeypatch):
    _, post = api
    monkeypatch.setenv("FAKE_ASK_MODE", "silent")
    events = lines(post(BODY)[2])
    assert events[-1]["type"] == "error" and events[-1]["kind"] == "failed"


def test_timeout(api, monkeypatch):
    _, post = api
    monkeypatch.setenv("FAKE_ASK_MODE", "hang")
    monkeypatch.setattr(svc, "ASK_TIMEOUT", 1)
    events = lines(post(BODY)[2])
    assert events[-1]["type"] == "error" and events[-1]["kind"] == "timeout"


@pytest.mark.parametrize("body,ctype,code", [
    (None, "application/json", 400),
    (BODY, "text/plain", 400),
    (b"x" * 20000, "application/json", 413),
])
def test_bad_request(api, body, ctype, code):
    _, post = api
    status, _, data = post(body, ctype)
    assert status == code and "error" in json.loads(data)


def test_one_at_a_time(api, monkeypatch, steps):
    service, post = api
    gate = steps / "gate"
    monkeypatch.setenv("FAKE_ASK_MODE", "wait")
    monkeypatch.setenv("FAKE_ASK_GATE", str(gate))
    first: list = []
    t = threading.Thread(target=lambda: first.append(post(BODY)))
    t.start()
    wait(lambda: service.asking)
    status, _, data = post(BODY)
    assert status == 409 and "error" in json.loads(data)
    gate.write_text("go")
    t.join(20)
    assert first[0][0] == 200 and lines(first[0][2])[-1]["type"] == "done"
    assert service.asking is False


def test_runs_while_pipeline_lock_held(api):
    _, post = api
    with lock.locked(daily.LOCK, timeout=0):
        status, _, data = post(BODY)
    assert status == 200 and lines(data)[-1]["type"] == "done"
