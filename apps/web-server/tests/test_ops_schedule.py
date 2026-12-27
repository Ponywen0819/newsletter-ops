"""/api/ops/schedule：維運頁的排程開關，轉給 worker 的 POST /schedule；/api/ops 帶出 worker 的開關與白天時間。"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from helpers import served
from test_ops import FakeWorker

from newsletter_web_server.server import Site


@pytest.fixture
def worker():
    fake = FakeWorker()
    fake.reply = (200, {"switches": {"daily": False, "rounds": True}})
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def req(tmp_path: Path, worker: FakeWorker):
    with served(Site(tmp_path, today=lambda: "2026-09-28", worker_url=worker.url)) as r:
        yield r


def call(req, method: str, path: str, body=None) -> tuple[int, dict]:
    status, _, text = req(method, path, body=body)
    return status, json.loads(text)


def test_status_forwards_switches(req, worker: FakeWorker) -> None:
    worker.status.update(rounds=["13:00", "18:00"], switches={"daily": False, "rounds": True}, next_run_at=None)
    st = call(req, "GET", "/api/ops")[1]["worker"]
    assert st["switches"] == {"daily": False, "rounds": True} and st["rounds"] == ["13:00", "18:00"]
    assert st["next_run_at"] is None


def test_schedule(req, worker: FakeWorker) -> None:
    assert call(req, "POST", "/api/ops/schedule", {"daily": False}) == (200, {"switches": {"daily": False, "rounds": True}})
    assert call(req, "POST", "/api/ops/schedule", {"rounds": True})[0] == 200
    assert call(req, "POST", "/api/ops/schedule", {"daily": True, "rounds": False})[0] == 200
    assert worker.posts == ["/schedule?daily=off", "/schedule?rounds=on", "/schedule?daily=on&rounds=off"]


@pytest.mark.parametrize("body", [{}, {"daily": "off"}, {"daily": 1}, {"weekly": True}, {"daily": True, "x": False}, []])
def test_schedule_bad_body(req, worker: FakeWorker, body) -> None:
    assert call(req, "POST", "/api/ops/schedule", body)[0] == 400
    assert worker.posts == []


def test_schedule_worker_refuses(req, worker: FakeWorker) -> None:
    worker.reply = (403, {"error": "測試區（NEWSLETTER_SCHEDULE=off）沒有排程"})
    assert call(req, "POST", "/api/ops/schedule", {"daily": True}) == (403, {"error": "測試區（NEWSLETTER_SCHEDULE=off）沒有排程"})
    worker.reply = (500, {"error": "boom"})
    assert call(req, "POST", "/api/ops/schedule", {"daily": True})[0] == 502


def test_schedule_worker_down(tmp_path: Path) -> None:
    with served(Site(tmp_path, today=lambda: "2026-09-28", worker_url="http://127.0.0.1:9")) as r:
        assert call(r, "POST", "/api/ops/schedule", {"daily": False})[0] == 503


def sent(worker: FakeWorker) -> list[dict[str, list[str]]]:
    """worker 收到的 /schedule query（解碼後比較，不在意 : , 有沒有被編碼）。"""
    return [parse_qs(urlsplit(p).query, keep_blank_values=True) for p in worker.posts]


def test_status_forwards_defaults(req, worker: FakeWorker) -> None:
    worker.status.update(run_at="09:30", run_at_default="08:00", rounds=["12:00"], rounds_default=["13:00", "18:00"],
                         switches={"daily": True, "rounds": True})
    st = call(req, "GET", "/api/ops")[1]["worker"]
    assert st["run_at"] == "09:30" and st["run_at_default"] == "08:00"
    assert st["rounds"] == ["12:00"] and st["rounds_default"] == ["13:00", "18:00"]


def test_schedule_times(req, worker: FakeWorker) -> None:
    worker.reply = (200, {"switches": {"daily": True, "rounds": True}, "run_at": "09:30", "rounds": ["12:00", "17:30"]})
    assert call(req, "POST", "/api/ops/schedule", {"daily_at": "09:30"}) == (200, worker.reply[1])
    assert call(req, "POST", "/api/ops/schedule", {"rounds_at": ["12:00", "17:30"]})[0] == 200
    assert call(req, "POST", "/api/ops/schedule", {"daily_at": None, "rounds_at": None})[0] == 200
    assert call(req, "POST", "/api/ops/schedule", {"daily": False, "daily_at": "07:00"})[0] == 200
    assert sent(worker) == [
        {"daily_at": ["09:30"]},
        {"rounds_at": ["12:00,17:30"]},
        {"daily_at": ["default"], "rounds_at": ["default"]},
        {"daily": ["off"], "daily_at": ["07:00"]},
    ]


@pytest.mark.parametrize("body", [
    {"daily_at": "9:30"}, {"daily_at": "25:00"}, {"daily_at": 930}, {"daily_at": ""},
    {"rounds_at": "12:00"}, {"rounds_at": []}, {"rounds_at": ["25:00"]}, {"rounds_at": [1200]},
    {"rounds_at": [f"{h:02d}:00" for h in range(13)]},
])
def test_schedule_times_bad(req, worker: FakeWorker, body) -> None:
    assert call(req, "POST", "/api/ops/schedule", body)[0] == 400
    assert worker.posts == []
