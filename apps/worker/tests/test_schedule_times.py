"""維運頁改排程時間：每日流程的時間與白天累積的時間點，覆寫環境變數的預設，存在 state/schedule.json，重啟後照舊。
改了之後今天已經過的時間不補跑（和重新打開開關一樣），從下一個時間點起生效。"""
import http.client
import json
import threading
from datetime import datetime, time, timezone

import pytest
from helpers import AT, TPE, service_for

from newsletter_worker.service import Service, make_server

ROUNDS = (time(13, 0), time(18, 0), time(23, 0))


def fresh(steps) -> Service:
    """模擬重啟：同一個 state/，環境變數給的預設照舊。"""
    service = Service(AT, TPE, time(7, 30), steps / "logs", steps / "state" / "auth_health.json")
    service.rounds = ROUNDS
    return service


def test_defaults(steps):
    service = service_for(steps, AT)
    service.rounds = ROUNDS
    st = service.status()
    assert st["run_at"] == "08:00" and st["run_at_default"] == "08:00"
    assert st["rounds"] == ["13:00", "18:00", "23:00"] and st["rounds_default"] == ["13:00", "18:00", "23:00"]


def test_set_time_persists_and_resets(steps):
    service = service_for(steps, AT)
    service.rounds = ROUNDS
    service.set_time("daily", time(9, 30))
    service.set_time("rounds", (time(17, 30), time(12, 0), time(12, 0)))  # 排序、去重
    st = service.status()
    assert st["run_at"] == "09:30" and st["run_at_default"] == "08:00"
    assert st["rounds"] == ["12:00", "17:30"] and st["rounds_default"] == ["13:00", "18:00", "23:00"]

    again = fresh(steps).status()  # 重啟後照舊
    assert again["run_at"] == "09:30" and again["rounds"] == ["12:00", "17:30"]

    service.set_time("daily", None)  # None＝回到預設（環境變數）
    service.set_time("rounds", None)
    st = fresh(steps).status()
    assert st["run_at"] == "08:00" and st["rounds"] == ["13:00", "18:00", "23:00"]


def test_set_time_keeps_switches(steps):
    service = service_for(steps, AT)
    service.set_switch("daily", False)
    service.set_time("daily", time(6, 0))
    assert fresh(steps).switches() == {"daily": False, "rounds": True}
    service.set_switch("rounds", False)
    assert fresh(steps).status()["run_at"] == "06:00"


def test_set_time_invalid(steps):
    service = service_for(steps, AT)
    with pytest.raises(ValueError):
        service.set_time("rounds", ())  # 要停用請用開關
    with pytest.raises(ValueError):
        service.set_time("rounds", tuple(time(h, 0) for h in range(13)))  # 最多 12 個
    with pytest.raises(ValueError):
        service.set_time("weekly", time(9, 0))
    assert service.status()["run_at"] == "08:00"


def test_moved_to_passed_time_waits_for_tomorrow(steps):
    """改到今天已經過的時間：今天不補跑；next_run_at 是明天的新時間。"""
    service = service_for(steps, time(23, 59), time(23, 59))
    service.set_time("daily", time(0, 0))
    service.tick(datetime.now(timezone.utc))
    assert service.current is None
    nxt = datetime.fromisoformat(service.status()["next_run_at"]).astimezone(TPE)
    assert nxt > datetime.now(timezone.utc) and (nxt.hour, nxt.minute) == (0, 0)


def test_rounds_moved_to_passed_time_skipped(steps, monkeypatch):
    service = service_for(steps, time(23, 59), time(23, 59))
    now = datetime.now(TPE)
    started: list[dict] = []
    monkeypatch.setattr(service, "start_job", lambda job: started.append(job) or None)
    service.set_time("rounds", (time(now.hour, now.minute),))
    service.tick(datetime.now(timezone.utc))
    assert started == []


def test_http_times(steps):
    service = service_for(steps, AT)
    service.rounds = ROUNDS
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
        status, body = req("POST", "/schedule?daily_at=09:30")
        assert status == 200 and body == {"switches": {"daily": True, "rounds": True}, "run_at": "09:30",
                                          "rounds": ["13:00", "18:00", "23:00"]}
        status, body = req("POST", "/schedule?rounds_at=17:30,12:00")
        assert status == 200 and body["rounds"] == ["12:00", "17:30"]
        status, body = req("POST", "/schedule?rounds_at=12%3A00%2C17%3A30&daily=off")  # 編碼過的也收；可以和開關一起送
        assert status == 200 and body["rounds"] == ["12:00", "17:30"] and body["switches"]["daily"] is False
        st = req("GET", "/status")[1]
        assert st["run_at"] == "09:30" and st["run_at_default"] == "08:00" and st["rounds"] == ["12:00", "17:30"]

        for bad in ("daily_at=25:00", "daily_at=9:30", "daily_at=", "rounds_at=", "rounds_at=12:00,x",
                    "daily_at=09:00&daily_at=10:00", "daily_at=07:00&daily=maybe"):
            assert req("POST", f"/schedule?{bad}")[0] == 400, bad
        st = req("GET", "/status")[1]
        assert st["run_at"] == "09:30" and st["switches"]["daily"] is False  # 400 什麼都不改

        status, body = req("POST", "/schedule?daily_at=default&rounds_at=default")
        assert status == 200 and body["run_at"] == "08:00" and body["rounds"] == ["13:00", "18:00", "23:00"]

        service.scheduled = False
        assert req("POST", "/schedule?daily_at=09:00")[0] == 403
    finally:
        server.shutdown()
        server.server_close()
