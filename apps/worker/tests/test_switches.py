"""排程開關（state/schedule.json）：維運頁可以分別暫停每日流程與白天累積，重啟後照舊；測試區（NEWSLETTER_SCHEDULE=off）不受它影響。"""
import http.client
import json
import threading
from datetime import datetime, time, timezone

from helpers import AT, TPE, service_for, tpe

from newsletter_worker.service import Service, due, make_server, round_due

ROUNDS = (time(13, 0), time(18, 0), time(23, 0))


def test_due_since():
    """since：開關最後一次打開的時間。今天的排定時間早於它＝這天的排程是在關著的時候錯過的，不補跑、不重跑。"""
    now = tpe("2026-09-28T10:00")
    assert due(now, None, False, AT, TPE) == "catchup"
    assert due(now, None, False, AT, TPE, since=None) == "catchup"
    assert due(now, None, False, AT, TPE, since=tpe("2026-09-28T07:00")) == "catchup"  # 打開時還沒到 08:00
    assert due(now, None, False, AT, TPE, since=tpe("2026-09-28T09:00")) is None  # 08:00 時是關著的：等明天
    assert due(tpe("2026-09-29T08:00"), None, False, AT, TPE, since=tpe("2026-09-28T09:00")) == "schedule"  # 隔天照常
    failed = {"date": "2026-09-28", "trigger": "schedule", "finished_at": "2026-09-28T00:10:00+00:00", "exit_code": 4}
    assert due(now, failed, False, AT, TPE) == "retry"
    assert due(now, failed, False, AT, TPE, since=tpe("2026-09-28T09:00")) is None


def test_round_due_since():
    now = tpe("2026-09-28T13:30")
    assert round_due(now, ROUNDS, TPE) == "2026-09-28 13:00"
    assert round_due(now, ROUNDS, TPE, since=None) == "2026-09-28 13:00"
    assert round_due(now, ROUNDS, TPE, since=tpe("2026-09-28T12:00")) == "2026-09-28 13:00"
    assert round_due(now, ROUNDS, TPE, since=tpe("2026-09-28T13:10")) is None  # 13:00 那輪是關著的時候過的
    assert round_due(tpe("2026-09-28T18:00"), ROUNDS, TPE, since=tpe("2026-09-28T13:10")) == "2026-09-28 18:00"


def test_switches_default_and_persist(steps):
    service = service_for(steps, AT)
    assert service.switches() == {"daily": True, "rounds": True}  # 沒有檔案：都開
    assert service.set_switch("daily", False) == {"daily": True, "rounds": True} | {"daily": False}
    path = steps / "state" / "schedule.json"
    assert path.exists()
    again = Service(AT, TPE, time(7, 30), steps / "logs", steps / "state" / "auth_health.json")
    assert again.switches() == {"daily": False, "rounds": True}  # 重啟後照舊
    assert again.set_switch("rounds", False) == {"daily": False, "rounds": False}
    assert again.set_switch("daily", True) == {"daily": True, "rounds": False}


def test_switches_broken_file(steps):
    (steps / "state").mkdir(exist_ok=True)
    (steps / "state" / "schedule.json").write_text("{壞掉", encoding="utf-8")
    assert service_for(steps, AT).switches() == {"daily": True, "rounds": True}  # 讀不了當作都開


def test_daily_off_skips_pipeline(steps):
    """每日流程關著：不跑；LLM 端點檢查照常（不是蒐集）。status 沒有下次執行時間。"""
    service = service_for(steps, time(0, 0), time(0, 0))
    service.set_switch("daily", False)
    service.tick(datetime.now(timezone.utc))
    assert service.current is None and service.checks == [1]
    st = service.status()
    assert st["next_run_at"] is None and st["switches"] == {"daily": False, "rounds": True} and st["scheduled"] is True


def test_daily_reenabled_after_slot_waits_for_tomorrow(steps):
    """關掉再打開時今天的時間已經過了：今天不補跑，next_run_at 是明天。"""
    service = service_for(steps, time(0, 0), time(0, 0))
    service.set_switch("daily", False)
    service.set_switch("daily", True)
    service.tick(datetime.now(timezone.utc))
    assert service.current is None
    nxt = datetime.fromisoformat(service.status()["next_run_at"])
    assert nxt > datetime.now(timezone.utc)


def test_rounds_off_skips_round(steps, monkeypatch):
    service = service_for(steps, time(23, 59), time(23, 59))
    now = datetime.now(TPE)
    service.rounds = (time(now.hour, now.minute),)
    started: list[dict] = []
    monkeypatch.setattr(service, "start_job", lambda job: started.append(job) or None)
    service.set_switch("rounds", False)
    service.tick(datetime.now(timezone.utc))
    assert started == []


def test_http_schedule(steps):
    service = service_for(steps, AT)
    server = make_server(service, "127.0.0.1", 0, quiet=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def req(method: str, path: str) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        try:
            conn.request(method, path)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    try:
        assert req("GET", "/status")[1]["switches"] == {"daily": True, "rounds": True}
        status, body = req("POST", "/schedule?daily=off")
        assert status == 200 and body["switches"] == {"daily": False, "rounds": True}
        assert req("GET", "/status")[1]["next_run_at"] is None
        status, body = req("POST", "/schedule?rounds=off&daily=on")
        assert status == 200 and body["switches"] == {"daily": True, "rounds": False}
        assert req("POST", "/schedule")[0] == 400  # 什麼都沒給
        assert req("POST", "/schedule?daily=maybe")[0] == 400
        assert req("POST", "/schedule?weekly=off")[0] == 400
        assert service.switches() == {"daily": True, "rounds": False}  # 400 不改任何東西
        service.scheduled = False  # 測試區：排程由環境變數關掉，開關沒有意義
        status, body = req("POST", "/schedule?daily=on")
        assert status == 403 and "NEWSLETTER_SCHEDULE" in body["error"]
    finally:
        server.shutdown()
        server.server_close()
