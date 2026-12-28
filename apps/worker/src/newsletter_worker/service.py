#!/usr/bin/env python3
"""排程服務：每天 NEWSLETTER_RUN_AT 跑一次 run_pipeline，啟動時補跑今天錯過的；GET /status、POST /run 只給 compose 內網。
另外每天 NEWSLETTER_AUTH_CHECK_AT 對 LLM 端點做健康檢查，結果寫 state/auth_health.json 給 web 顯示。

用法：uv run --project apps/worker worker [--host 0.0.0.0] [--port 8790]
      uv run --project apps/worker worker --once [newsletter-collect 的參數，如 --lookback 72]

要不要跑只看 state/last_run.json（run_pipeline 寫的，手動跑的也算）和 pipeline 的鎖：
今天成功就等明天；失敗（端點驗證失敗、限速、被停止以外）過 RETRY_AFTER 從失敗的那步自動重跑一次，trigger 記 retry，重跑也失敗就等明天。
端點檢查只看 auth_health.json 的時間：今天排定時間之後驗過（web 的 /auth 測試也算）就不再驗。
白天的 NEWSLETTER_ROUNDS（預設 13:00,18:00,23:00，空字串＝關掉）各跑一輪 round 工作：抓新聞進候選池、補原文、萃取進知識圖譜，
給下一份晨報用；不寫報告、不寄信。錯過超過 ROUND_GRACE 的那輪就不補（下一輪會一起抓）。
NEWSLETTER_SCHEDULE=off（測試區）：不排程、不補跑、不驗端點、不寄備份，只接受 POST /run 與 POST /job。
執行期的排程設定（state/schedule.json）：POST /schedule 可分別暫停 daily（每日流程）與 rounds（白天累積），
也能覆寫每日執行時間（daily_at）與白天累積時間點（rounds_at），重啟後照舊（NEWSLETTER_RUN_AT／NEWSLETTER_ROUNDS 變成預設，被覆寫後要改回預設才會再吃環境變數）；
關著時不跑、不寄失敗通知，重新打開或改到今天已過的時間都不補跑；端點檢查與備份不受影響；測試區回 403。
手動的執行（POST /run、POST /job）記在 state/last_job.json：web 的維運頁（/ops）經 HTTP 呼叫這裡，讀這個檔顯示結果與 log。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime, time, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from newsletter_shared import ROOT, atomic, auth_health, lock, tz

from . import daily

DEFAULT_PORT = 8790
CATCHUP_AFTER = timedelta(minutes=5)  # 晚於排定時間這麼久才開始＝補跑
TICK = 30  # 秒；每次醒來重讀牆上時鐘，不怕主機睡眠、校時
# POST /job?kind= 可以發起的工作：模組、參數、時限（秒）。同一把 pipeline 鎖，不會和每日流程重疊
JOBS = {
    "kg-rebuild": ("newsletter_writer.kg", ("--rebuild",), 4 * 3600),  # 依日期重跑全部 curated，會用模型額度
    "sources-check": ("newsletter_collect.run", ("--dry-run", "--no-search"), 30 * 60),  # 只抓不寫，不用模型
    # 用某天的 curated 重寫那天的報告（覆蓋 reports/<date>.md），會用模型額度；devtools compare 用來比較改寫結果
    "rewrite": ("newsletter_writer.write", ("--date", "{date}"), 60 * 60),
    "round": ("newsletter_collect.run", ("--pool",), 30 * 60),  # 白天的一輪，接著跑 THEN
}
THEN = {"round": ("newsletter_writer.kg", ("--pool",), 60 * 60)}  # 前一步成功才跑
OWN_LABEL = {"round"}  # 排程的一部分：metrics 標籤照環境變數，不記成 ops
ROUND_GRACE = timedelta(hours=2)
JOB_PARAMS = {"rewrite": {"date": re.compile(r"\d{4}-\d{2}-\d{2}")}}  # 要帶的參數（query string）與格式
TEST_ONLY = {"rewrite"}  # 只在測試區（NEWSLETTER_SCHEDULE=off）開放：正式區的報告不該被覆蓋
JOB_LABEL = "ops"  # 這些工作的 metrics 標籤：不混進每日執行的統計（summary 預設只看 prod）
TAIL = 20  # 失敗時印出本次 log 的最後幾行
HHMM_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
AUTH_EXIT = {5: "auth", 6: "quota"}  # newsletter-write 的 LLM 端點驗證失敗／限速（其他步驟不用 5、6）
RETRY_AFTER = timedelta(minutes=30)  # 暫時性失敗（網路、來源掛掉）等這麼久重跑一次
NO_RETRY = {0, daily.EXIT_STOPPED, *AUTH_EXIT}  # 重跑也沒用、或是人要它停的
ASK_TIMEOUT = 300  # 追問單次執行時限（秒）；要比 newsletter_ask 的 DEADLINE 長，讓它自己收尾並寫紀錄
ASK_MAX_BODY = 16384  # POST /ask body 上限（bytes）
SWITCHES = ("daily", "rounds")  # 執行期可暫停／改時間的排程項目（存 state/schedule.json）
MAX_ROUNDS = 12  # 白天累積時間點上限
SCHEDULE_KEYS = (*SWITCHES, "daily_at", "rounds_at")


def parse_hhmm(value: str) -> time:
    if not (m := HHMM_RE.fullmatch(value)):
        raise ValueError(f"要是 HH:MM，收到「{value}」")
    return time(int(m[1]), int(m[2]))


def next_run_at(now: datetime, at: time, tz: ZoneInfo) -> datetime:
    """now 之後（不含）的下一個 at（以 UTC 比較避免 DST 切換誤差）。"""
    now_utc = now.astimezone(timezone.utc)
    local = now_utc.astimezone(tz)
    run = datetime.combine(local.date(), at, tz)
    return run if run.astimezone(timezone.utc) > now_utc else datetime.combine(local.date() + timedelta(days=1), at, tz)


def due(now: datetime, record: dict | None, lock_held: bool, at: time, tz: ZoneInfo, *,  # noqa: PLR0913 since 是 keyword-only
        since: datetime | None = None) -> str | None:
    """現在該做什麼：None＝等下次、"busy"＝別條正在跑、"schedule"／"catchup"／"retry"＝現在跑（值就是 trigger）。
    since：開關最後一次從關變開的時間；今天的排定時間早於它＝關著時錯過的，不補跑、不重跑。"""
    now_utc = now.astimezone(timezone.utc)
    local = now_utc.astimezone(tz)
    scheduled = datetime.combine(local.date(), at, tz)
    sched_utc = scheduled.astimezone(timezone.utc)
    if now_utc < sched_utc or (since is not None and sched_utc < since.astimezone(timezone.utc)):
        return None
    if record is not None and record.get("date") == f"{local:%Y-%m-%d}" and record.get("finished_at"):
        if record.get("exit_code") in NO_RETRY or record.get("trigger") == "retry":
            return None  # 成功、不該重跑、或已經重跑過：等明天
        try:
            fin = datetime.fromisoformat(str(record["finished_at"]))
            fin_utc = (fin if fin.tzinfo else fin.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        except ValueError:
            fin_utc = datetime.min.replace(tzinfo=timezone.utc)
        if now_utc - fin_utc < RETRY_AFTER:
            return None
        return "busy" if lock_held else "retry"
    if lock_held:
        return "busy"  # 包括「今天開始了還沒結束」：鎖被握著＝還在跑；鎖空著＝被打斷，下面重跑
    return "catchup" if now_utc - sched_utc > CATCHUP_AFTER else "schedule"


def round_due(now: datetime, rounds: tuple[time, ...], tz: ZoneInfo,
              since: datetime | None = None) -> str | None:
    """今天最近一個已經到了、還沒過 ROUND_GRACE（且不早於 since）的白天時間點（"YYYY-MM-DD HH:MM"），沒有就 None。"""
    now_utc = now.astimezone(timezone.utc)
    local = now_utc.astimezone(tz)
    since_utc = since.astimezone(timezone.utc) if since is not None else None
    past = [s for at in rounds
            if (s := datetime.combine(local.date(), at, tz)).astimezone(timezone.utc) <= now_utc
            and (since_utc is None or s.astimezone(timezone.utc) >= since_utc)]
    if not past:
        return None
    latest = max(past, key=lambda dt: dt.astimezone(timezone.utc))
    if now_utc - latest.astimezone(timezone.utc) > ROUND_GRACE:
        return None
    return f"{latest:%Y-%m-%d %H:%M}"


def check_due(now: datetime, last: dict | None, at: time, tz: ZoneInfo) -> bool:
    """今天排定時間到了、而且那之後還沒驗過。last 是 auth_health.read() 的結果。"""
    now_utc = now.astimezone(timezone.utc)
    local = now_utc.astimezone(tz)
    sched_utc = datetime.combine(local.date(), at, tz).astimezone(timezone.utc)
    return now_utc >= sched_utc and (last is None or last["at"].astimezone(timezone.utc) < sched_utc)


def lock_held() -> bool:
    try:
        with lock.locked(daily.LOCK, timeout=0):
            return False
    except lock.LockBusy:
        return True


def say(message: str) -> None:
    print(f"[worker] {datetime.now(daily.TZ):%Y-%m-%d %H:%M:%S} {message}", flush=True)


STEP_LABEL = {"collect": "蒐集新聞", "write": "撰寫報告", "render": "排版", "send": "寄信"}
EXIT_HINT = {5: "LLM 端點驗證失敗：檢查 NEWSLETTER_LLM_API_KEY 與端點設定（見 deploy/newsletter.env.example）",
             6: "模型伺服器限速／過載：稍後自動再跑", daily.EXIT_TIMEOUT: "超過時限被停掉"}


RUN_COMMAND = ("docker compose exec worker python -c \"import urllib.request as u; "
               "print(u.urlopen(u.Request('http://127.0.0.1:8790/run{query}', method='POST')).read().decode())\"")


def failure_notice(code: int, record: dict | None, tail: list[str], retried: bool) -> dict:
    """失敗通知信的 {subject, text}：今天不會再自動重跑時才寄。"""
    rec = record or {}
    step = STEP_LABEL.get(rec.get("step") or "", rec.get("step") or "?")
    why = EXIT_HINT.get(code, "")
    lines = [f"今天（{rec.get('date', '?')}）的晨報沒有寄出：在「{step}」這步失敗，exit {code}。"]
    if why:
        lines.append(why + "。")
    lines.append("已經自動重跑過一次，今天不會再試；修好後用 worker 的 POST /run 補跑。" if retried else
                 "這種失敗重跑也沒用，今天不會自動重跑；修好後用 worker 的 POST /run 補跑。")
    first = daily.resume_from(rec.get("step"))
    query = "" if first == "collect" else f"?from={first}"  # 前面的步驟今天已經有產出，不用重來
    lines += ["", f"Docker 部署的補跑（從「{STEP_LABEL[first]}」開始；在專案目錄執行，systemd 版見 deploy/README.md）：",
              RUN_COMMAND.format(query=query)]
    lines += ["", f"log 最後 {len(tail)} 行：", *tail]
    return {"subject": f"晨報失敗 {rec.get('date', '')}：{step}（exit {code}）", "text": "\n".join(lines) + "\n"}


def send_notice(notice: dict) -> bool:
    """另開程序寄（worker 不 import notify）；寄不出去只記 log。"""
    try:
        proc = subprocess.run([sys.executable, "-m", "newsletter_notify.send_email", "--notice"], cwd=ROOT,
                              input=json.dumps(notice, ensure_ascii=False), encoding="utf-8",
                              env={**os.environ, "PYTHONUTF8": "1"},  # 子程序也用 UTF-8 讀 stdin（Windows 預設是系統編碼）
                              capture_output=True, timeout=120, check=False)
        ok = proc.returncode == 0
        detail = proc.stderr.strip().splitlines()[-1:] if not ok else []
    except (OSError, subprocess.TimeoutExpired) as exc:
        ok, detail = False, [str(exc)]
    say(f"已寄：{notice['subject']}" if ok else f"通知寄不出去（{notice['subject']}）：{' '.join(detail)}")
    return ok


HEARTBEAT_ENV = "NEWSLETTER_HEARTBEAT_URL"
BACKUP_WEEKDAY = 6  # 週日


def backup_notice(src: Path, copy: Path, date: str) -> dict | None:
    """state/feedback.jsonl 的備份信（在鎖內複製一份再附上）；沒有回饋就 None。
    ponytail: 整個檔案當附件，Gmail 上限 25 MB；一則約 300 bytes，要很多年才會碰到，到時再壓縮。"""
    if not src.exists():
        return None
    with lock.locked(src):
        data = src.read_bytes()
    atomic.write_text(copy, data.decode("utf-8"))
    rows = data.count(b"\n")
    return {"subject": f"newsletter 回饋備份 {date}（{rows} 列）",
            "text": f"附件是 state/feedback.jsonl（{rows} 列），每週日寄一次。\n"
                    "還原：把附件放回 volume 的 state/feedback.jsonl（容器裡是 /var/lib/newsletter/state/）。\n",
            "attachments": [{"path": str(copy), "filename": f"feedback-{date}.jsonl"}]}


def heartbeat(ok: bool) -> None:
    """外部監控（例如 healthchecks.io）：成功 GET <url>，最終失敗 GET <url>/fail；太久沒 ping 由對方通知。
    沒設就不做事；ping 不到只記 log。"""
    url = os.environ.get(HEARTBEAT_ENV, "").rstrip("/")
    if not url:
        return
    try:
        urllib.request.urlopen(url if ok else f"{url}/fail", timeout=10).close()
    except Exception as exc:
        say(f"heartbeat 送不出去：{exc}")


def _parse_stored_at(name: str, raw: object) -> time | tuple[time, ...] | None:
    if name == "daily" and isinstance(raw, str):
        with contextlib.suppress(ValueError):
            return parse_hhmm(raw)
    if name == "rounds" and isinstance(raw, list) and 0 < len(raw) <= MAX_ROUNDS and all(isinstance(x, str) for x in raw):
        with contextlib.suppress(ValueError):
            parsed = tuple(sorted({parse_hhmm(x) for x in raw}))
            if 0 < len(parsed) <= MAX_ROUNDS:
                return parsed
    return None


def _parse_schedule_query(raw: dict[str, list[str]]) -> tuple[dict[str, bool], dict[str, time | tuple[time, ...] | None]]:
    if not raw or set(raw) - set(SCHEDULE_KEYS) or any(len(v) != 1 for v in raw.values()):
        raise ValueError(f"參數只能是 {'、'.join(SCHEDULE_KEYS)}，且不可重複")
    switches: dict[str, bool] = {}
    times: dict[str, time | tuple[time, ...] | None] = {}
    for k, (val,) in raw.items():
        if k in SWITCHES:
            if val not in ("on", "off"):
                raise ValueError(f"{k} 只能是 on 或 off")
            switches[k] = val == "on"
        elif k == "daily_at":
            times["daily"] = None if val == "default" else parse_hhmm(val)
        elif val == "default":
            times["rounds"] = None
        else:
            parts = [p.strip() for p in val.split(",")]
            if not val.strip() or any(not p for p in parts):
                raise ValueError("rounds_at 需為逗號分隔的 HH:MM，或 default")
            parsed = tuple(sorted({parse_hhmm(p) for p in parts}))
            if not 0 < len(parsed) <= MAX_ROUNDS:
                raise ValueError(f"rounds_at 需要 1~{MAX_ROUNDS} 個時間點")
            times["rounds"] = parsed
    return switches, times


class Service:
    def __init__(self, at: time, tz: ZoneInfo, check_at: time, log_dir: Path = ROOT / "logs",
                 health: Path | None = None):
        self.at, self.tz, self.check_at, self.log_dir = at, tz, check_at, log_dir
        self.scheduled = True  # False＝測試區，只接受 POST /run
        self.rounds: tuple[time, ...] = ()
        self.round_slot: str | None = None  # 已經跑過（或開始了）的那輪
        self.health = health or auth_health.health_path()
        self.checker = auth_health.run_check
        self.notifier = send_notice
        self.beat = heartbeat
        self.state = self.health.parent
        self.backed_up: str | None = None  # 這週寄過備份了沒（ISO 週）；重啟後讀 state/backup_week
        self.stop = threading.Event()
        self.current: dict | None = None  # {kind, trigger, started_at}
        self._mu = threading.Lock()
        self._worker: threading.Thread | None = None
        self.root = self.health.parent.parent  # state/ 的上一層；job 的 log 路徑相對於它
        self.job_path = self.state / "last_job.json"
        self.ask_cmd: list[str] = [sys.executable, "-m", "newsletter_ask"]
        self.asking = False
        self._ask_mu = threading.Lock()
        self._ask_proc: subprocess.Popen[bytes] | None = None
        self.schedule_path = self.state / "schedule.json"
        self.round_slot_path = self.state / "round_slot"
        self._switches = self._load_switches()
        self.round_slot = self._load_round_slot()

    def _load_round_slot(self) -> str | None:
        try:
            text = self.round_slot_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return text or None

    def _save_round_slot(self, slot: str) -> None:
        with contextlib.suppress(OSError):
            atomic.write_text(self.round_slot_path, slot)

    def acquire_ask(self) -> bool:
        with self._ask_mu:
            if self.stop.is_set() or self.asking:
                return False
            self.asking = True
            return True

    def set_ask_proc(self, proc: subprocess.Popen[bytes] | None) -> None:
        with self._ask_mu:
            self._ask_proc = proc

    def release_ask(self) -> None:
        with self._ask_mu:
            self._ask_proc = None
            self.asking = False

    def _load_switches(self) -> dict[str, dict]:
        default = {k: {"enabled": True, "since": None, "at": None} for k in SWITCHES}
        try:
            data = json.loads(self.schedule_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default
        if not isinstance(data, dict):
            return default
        out: dict[str, dict] = {}
        for k in SWITCHES:
            entry = data.get(k)
            if not isinstance(entry, dict) or not isinstance(entry.get("enabled"), bool):
                out[k] = {"enabled": True, "since": None, "at": None}
                continue
            since_raw = entry.get("since")
            since: datetime | None = None
            if isinstance(since_raw, str):
                try:
                    dt = datetime.fromisoformat(since_raw)
                    since = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
                except ValueError:
                    since = None
            out[k] = {"enabled": entry["enabled"], "since": since, "at": _parse_stored_at(k, entry.get("at"))}
        return out

    def _save_switches(self, switches: dict[str, dict] | None = None) -> None:
        src = self._switches if switches is None else switches
        payload: dict[str, dict] = {}
        for k, v in src.items():
            item: dict = {"enabled": v["enabled"], "since": v["since"].isoformat() if v["since"] is not None else None}
            if v["at"] is not None:
                item["at"] = f"{v['at']:%H:%M}" if k == "daily" else [f"{t:%H:%M}" for t in v["at"]]
            payload[k] = item
        atomic.write_text(self.schedule_path, json.dumps(payload, ensure_ascii=False))

    def switches(self) -> dict[str, bool]:
        with self._mu:
            return {k: self._switches[k]["enabled"] for k in SWITCHES}

    def run_at(self) -> time:
        with self._mu:
            return self._switches["daily"]["at"] or self.at

    def round_times(self) -> tuple[time, ...]:
        with self._mu:
            override = self._switches["rounds"]["at"]
            return self.rounds if override is None else override

    @staticmethod
    def _validate_time_value(name: str, value: time | tuple[time, ...] | list[time] | None) -> time | tuple[time, ...] | None:
        if name not in SWITCHES:
            raise ValueError(f"開關只能是 {'、'.join(SWITCHES)}，收到「{name}」")
        if value is None:
            return None
        if name == "daily":
            if not isinstance(value, time):
                raise ValueError("daily 的時間必須是 datetime.time 或 None")
            return value
        if not isinstance(value, (tuple, list)) or any(not isinstance(t, time) for t in value):
            raise ValueError("rounds 的時間必須是 datetime.time 的序列或 None")
        parsed = tuple(sorted(set(value)))
        if not 0 < len(parsed) <= MAX_ROUNDS:
            raise ValueError(f"rounds 需要 1~{MAX_ROUNDS} 個時間點")
        return parsed

    def apply_schedule(self, switches: dict[str, bool], times: dict[str, time | tuple[time, ...] | None]) -> None:
        """原子套用排程變更：先寫檔成功再更新記憶體，避免寫檔失敗時記憶體與磁碟分歧。"""
        for name in switches:
            if name not in SWITCHES:
                raise ValueError(f"開關只能是 {'、'.join(SWITCHES)}，收到「{name}」")
        parsed_times = {name: self._validate_time_value(name, val) for name, val in times.items()}
        with self._mu:
            staged = {k: dict(v) for k, v in self._switches.items()}
            now = datetime.now(timezone.utc)
            changed = False
            for name, raw_enabled in switches.items():
                enabled = bool(raw_enabled)
                if staged[name]["enabled"] != enabled:
                    if enabled:
                        staged[name]["since"] = now
                    staged[name]["enabled"] = enabled
                    changed = True
            for name, parsed in parsed_times.items():
                staged[name]["at"] = parsed
                staged[name]["since"] = now
                changed = True
            if changed:
                self._save_switches(staged)
                self._switches = staged

    def set_switch(self, name: str, enabled: bool) -> dict[str, bool]:
        self.apply_schedule({name: bool(enabled)}, {})
        return self.switches()

    def set_time(self, name: str, value: time | tuple[time, ...] | list[time] | None) -> None:
        self.apply_schedule({}, {name: value})

    def start(self, trigger: str, first: str | None = None, job: dict | None = None) -> dict | None:
        """背景跑一次；已經在跑（這個服務或別的程序）就回 None。first：從哪一步開始（沒給就依 trigger 決定）。
        job：手動的執行（POST /run），開始與結束都寫進 state/last_job.json。"""
        with self._mu:
            if self.stop.is_set() or self.current is not None or lock_held():
                return None
            self.current = {"kind": "run", "trigger": trigger, "started_at": daily.now_iso()}
            # 自動重跑從失敗的那步開始：send 沒寄出不必再花 token 重寫報告
            if first is None:
                first = daily.resume_from((daily.read_record() or {}).get("step")) if trigger == "retry" else "collect"
            self._worker = threading.Thread(target=self._work, args=(trigger, first, job))
            self._worker.start()
            return self.current

    def _rel(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    def _record_job(self, job: dict, **fields) -> dict:
        record = {**job, **fields}
        atomic.write_text(self.job_path, json.dumps(record, ensure_ascii=False))
        return record

    def _work(self, trigger: str, first: str = "collect", job: dict | None = None) -> None:
        say(f"開始（{trigger}）" if first == "collect" else f"開始（{trigger}，從 {first} 起）")
        code: int | None = None
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            path = self.log_dir / f"{datetime.now(self.tz):%Y-%m}.log"  # 月份以開始時間為準
            with path.open("a+", encoding="utf-8") as log:
                start = log.tell()
                if job is not None:  # 網頁只顯示這次的部分：從 offset 開始讀
                    job = self._record_job(job, started_at=self.current["started_at"] if self.current else daily.now_iso(),
                                           finished_at=None, exit_code=None, log=self._rel(path), offset=start)
                code = daily.run_pipeline([], log, trigger=trigger, stop=self.stop, start=first)
                log.flush()
                end = log.tell()
                log.seek(max(start, end - 65536))
                tail = log.read().splitlines()[-TAIL:]
            say(f"結束，exit {code}")
            rec = daily.read_record()
            if code in AUTH_EXIT and (rec is None or rec.get("step") == "write"):
                auth_health.write(False, AUTH_EXIT[code], self.health)
            if code not in (0, daily.EXIT_BUSY):
                print("\n".join(tail), flush=True)
            if self.scheduled:
                if code == 0:
                    self.beat(True)
                elif code not in (daily.EXIT_BUSY, daily.EXIT_STOPPED) and (trigger == "retry" or code in NO_RETRY):
                    self.notifier(failure_notice(code, rec, tail, retried=trigger == "retry"))
                    self.beat(False)
        finally:
            if job is not None:
                with contextlib.suppress(OSError):
                    self._record_job(job, finished_at=daily.now_iso(), exit_code=code if code is not None else 1)
            with self._mu:
                self.current = None

    def start_job(self, job: dict) -> dict | None:
        """背景跑 JOBS 裡的一項；已經有東西在跑（這個服務或別的程序）就回 None。"""
        with self._mu:
            if self.stop.is_set() or self.current is not None or lock_held():
                return None
            self.current = {"kind": job["kind"], "trigger": job.get("trigger", "manual"), "started_at": daily.now_iso()}
            self._worker = threading.Thread(target=self._job, args=(job,))
            self._worker.start()
            return self.current

    def _job(self, job: dict) -> None:
        kind = job["kind"]
        steps = [JOBS[kind], *([THEN[kind]] if kind in THEN else [])]
        say(f"開始（{kind}）")
        code: int | None = None
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            path = self.log_dir / f"ops-{kind}.log"  # 每次覆寫，只留最近一次
            job = self._record_job(job, started_at=self.current["started_at"] if self.current else daily.now_iso(),
                                   finished_at=None, exit_code=None, log=self._rel(path), offset=0)
            with path.open("w", encoding="utf-8") as log:
                try:
                    with lock.locked(daily.LOCK, timeout=0):
                        env = {**os.environ} if kind in OWN_LABEL else {**os.environ, "NEWSLETTER_RUN_LABEL": JOB_LABEL}
                        for module, template, limit in steps:
                            args = tuple(a.format(**job) for a in template)  # JOB_PARAMS 已驗過格式
                            daily.say(log, " ".join([module, *args]))
                            code, _ = daily.spawn(log, module, *args, limit=limit, stop=self.stop, env=env)
                            daily.say(log, "完成" if code == 0 else f"失敗，exit {code}")
                            if code:
                                break
                except lock.LockBusy:
                    daily.say(log, "已有另一條 pipeline 在跑（state/pipeline.lock 被占用），這次不執行")
                    code = daily.EXIT_BUSY
            say(f"結束（{kind}），exit {code}")
        finally:
            with contextlib.suppress(OSError):
                self._record_job(job, finished_at=daily.now_iso(), exit_code=code if code is not None else 1)
            with self._mu:
                self.current = None

    def status(self) -> dict:
        switches = self.switches()
        at, rounds = self.run_at(), self.round_times()
        nxt = (next_run_at(datetime.now(timezone.utc), at, self.tz).isoformat()
               if self.scheduled and switches["daily"] else None)
        current = self.current
        return {"state": "running" if current else "idle", "scheduled": self.scheduled, "switches": switches,
                "run_at": f"{at:%H:%M}", "run_at_default": f"{self.at:%H:%M}",
                "rounds": [f"{r:%H:%M}" for r in rounds], "rounds_default": [f"{r:%H:%M}" for r in self.rounds],
                "next_run_at": nxt, "current": current, "last": daily.read_record(), "job": self.last_job()}

    def last_job(self) -> dict | None:
        try:
            job = json.loads(self.job_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return job if isinstance(job, dict) else None

    def check_auth(self) -> None:
        result = self.checker()
        auth_health.write(bool(result.get("ok")), str(result.get("kind", "other")), self.health)
        say(f"LLM 端點檢查：{result.get('kind')}")

    def backup(self, now: datetime) -> None:
        local = now.astimezone(self.tz)
        week, marker = f"{local:%G-W%V}", self.state / "backup_week"
        if local.weekday() != BACKUP_WEEKDAY or local.time() < self.check_at or self.backed_up == week:
            return
        self.backed_up = week  # 寄不出去也等下週，不要每分鐘重試
        with contextlib.suppress(OSError):
            if marker.read_text(encoding="utf-8").strip() == week:
                return
        date_str = f"{local:%Y-%m-%d}"
        notice = backup_notice(self.state / "feedback.jsonl", self.state / "feedback-backup.jsonl", date_str)
        flags = self.state / "kg_flags.jsonl"  # 「事實有誤」也是一則一則按出來的
        if flags.exists():
            with lock.locked(flags):
                data = flags.read_bytes()
            copy = self.state / "kg_flags-backup.jsonl"
            atomic.write_text(copy, data.decode("utf-8", errors="replace"))
            att = {"path": str(copy), "filename": f"kg_flags-{date_str}.jsonl"}
            if notice is None:
                rows = data.count(b"\n")
                notice = {"subject": f"newsletter 事實標記備份 {date_str}（{rows} 列）",
                          "text": f"附件是 state/kg_flags.jsonl（{rows} 列），每週日寄一次。\n"
                                  "還原：把附件放回 volume 的 state/kg_flags.jsonl。\n",
                          "attachments": [att]}
            else:
                notice["attachments"].append(att)
                notice["text"] += "另一個附件是 state/kg_flags.jsonl（事實有誤的標記），還原方式相同。\n"
        if notice is not None and self.notifier(notice) is not False:
            atomic.write_text(marker, week)

    def tick(self, now: datetime) -> None:
        if not self.scheduled:
            return
        self.backup(now)
        if check_due(now, auth_health.read(self.health), self.check_at, self.tz):
            self.check_auth()  # 同步跑：同一輪要開始的 pipeline 排在它後面
        with self._mu:
            daily_on, daily_since = self._switches["daily"]["enabled"], self._switches["daily"]["since"]
            rounds_on, rounds_since = self._switches["rounds"]["enabled"], self._switches["rounds"]["since"]
            at = self._switches["daily"]["at"] or self.at
            rounds = self.rounds if self._switches["rounds"]["at"] is None else self._switches["rounds"]["at"]
        if daily_on and self.current is None and (
            action := due(now, daily.read_record(), lock_held(), at, self.tz, since=daily_since)
        ) not in (None, "busy"):
            self.start(action)
        if rounds_on and self.current is None and (
            slot := round_due(now, rounds, self.tz, rounds_since)
        ) not in (None, self.round_slot):
            job = {"id": secrets.token_hex(6), "requested_at": daily.now_iso(), "kind": "round", "trigger": "schedule"}
            if self.start_job(job) is not None:
                self.round_slot = slot
                self._save_round_slot(slot)

    def loop(self) -> None:
        if self.scheduled:
            switches = self.switches()
            at, rounds = self.run_at(), self.round_times()
            if switches["daily"]:
                say(f"下次執行：{next_run_at(datetime.now(timezone.utc), at, self.tz):%Y-%m-%d %H:%M %Z}")
            if rounds and switches["rounds"]:
                say(f"白天累積：{'、'.join(f'{r:%H:%M}' for r in rounds)}")
            off = [k for k in SWITCHES if not switches[k]]
            if off:
                say(f"排程開關已暫停：{'、'.join(off)}（state/schedule.json）")
        else:
            say("排程關閉（NEWSLETTER_SCHEDULE=off），只接受 POST /run 與 POST /job")
        while not self.stop.is_set():
            try:
                self.tick(datetime.now(timezone.utc))
            except Exception as exc:
                say(f"tick 發生未預期錯誤（將於下輪重試）：{type(exc).__name__}: {exc}")
            self.stop.wait(TICK)

    def shutdown(self) -> None:
        """送停止給執行中的子程序並等它收尾（被打斷的紀錄由 run_pipeline 寫）。"""
        self.stop.set()
        with self._ask_mu:
            proc = self._ask_proc
        if proc is not None:
            daily._signal_proc(proc, signal.SIGKILL)
        if self._worker is not None:
            self._worker.join()


class Handler(BaseHTTPRequestHandler):
    server_version = "worker"
    timeout = 30

    def log_message(self, format: str, *args) -> None:
        if not getattr(self.server, "quiet", False):
            super().log_message(format, *args)

    def _send(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            self.wfile.write(data)

    def _reject_cross_origin(self) -> bool:
        """擋跨站瀏覽器 CSRF（<form> / no-cors fetch）；後端對後端呼叫不帶 Origin，不受影響。"""
        origin = (self.headers.get("Origin") or "").strip()
        sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site == "cross-site":
            self._send(403, {"error": "拒絕跨站請求"})
            return True
        if origin:
            host = (self.headers.get("Host") or "").strip().lower()
            if urlsplit(origin).netloc.lower() != host:
                self._send(403, {"error": "拒絕跨站請求"})
                return True
        return False

    def do_GET(self) -> None:
        if urlsplit(self.path).path.rstrip("/") == "/status":
            self._send(200, self.server.service.status())  # type: ignore[attr-defined]
        else:
            self._send(404, {"error": "not found"})

    def _read_ask_body(self) -> bytes | None:
        ctype = (self.headers.get("Content-Type") or "").lower()
        if not ctype.startswith("application/json"):
            self._send(400, {"error": "Content-Type 必須是 application/json"})
            return None
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = 0
        if length <= 0:
            self._send(400, {"error": "缺 Content-Length 或 body 為空"})
            return None
        if length > ASK_MAX_BODY:
            self._send(413, {"error": f"body 超過上限（{ASK_MAX_BODY} bytes）"})
            return None
        return self.rfile.read(length)

    def _write_ndjson(self, payload: dict) -> None:
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            self.wfile.write(line)
            self.wfile.flush()

    def _stream_ask(self, proc: subprocess.Popen[bytes], timeout: float,
                    timed_out: threading.Event) -> None:
        saw_final = False
        disconnected = False
        assert proc.stdout is not None
        for raw in proc.stdout:
            try:
                self.wfile.write(raw)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                disconnected = True
                daily._signal_proc(proc, signal.SIGKILL)
                break
            if _is_final_event(raw):
                saw_final = True
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            daily._signal_proc(proc, signal.SIGKILL)
            code = proc.wait(timeout=5)
        if not disconnected and not saw_final:
            if timed_out.is_set():
                self._write_ndjson({"type": "error", "kind": "timeout", "message": f"追問超過 {timeout} 秒，已停止"})
            else:
                self._write_ndjson({"type": "error", "kind": "failed", "message": f"追問程序異常結束（exit {code}）"})

    def _post_ask(self) -> None:
        body = self._read_ask_body()
        if body is None:
            return
        service: Service = self.server.service  # type: ignore[attr-defined]
        if not service.acquire_ask():
            self._send(409, {"error": "另一個追問正在進行，請稍候"})
            return
        proc: subprocess.Popen[bytes] | None = None
        timer: threading.Timer | None = None
        timed_out = threading.Event()
        try:
            popen_kw: dict = {"start_new_session": True} if os.name != "nt" else {}
            proc = subprocess.Popen(service.ask_cmd, cwd=service.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    env={**os.environ, "PYTHONUTF8": "1"}, **popen_kw)
            service.set_ask_proc(proc)

            def on_timeout() -> None:
                timed_out.set()
                daily._signal_proc(proc, signal.SIGKILL)

            timer = threading.Timer(ASK_TIMEOUT, on_timeout)
            timer.daemon = True
            timer.start()
            assert proc.stdin is not None
            with contextlib.suppress(BrokenPipeError, OSError):
                proc.stdin.write(body)
                proc.stdin.close()
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self._stream_ask(proc, ASK_TIMEOUT, timed_out)
        finally:
            if timer is not None:
                timer.cancel()
            if proc is not None:
                if proc.poll() is None:
                    daily._signal_proc(proc, signal.SIGKILL)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    with contextlib.suppress(OSError):
                        proc.stdout.close()
            service.release_ask()

    def _post_schedule(self, service: Service, raw_query: str) -> None:
        if not service.scheduled:
            self._send(403, {"error": "排程已由 NEWSLETTER_SCHEDULE=off 關閉，無法修改排程"})
            return
        try:
            switches, times = _parse_schedule_query(parse_qs(raw_query, keep_blank_values=True))
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
            return
        service.apply_schedule(switches, times)
        self._send(200, {
            "switches": service.switches(),
            "run_at": f"{service.run_at():%H:%M}",
            "rounds": [f"{r:%H:%M}" for r in service.round_times()],
        })

    def do_POST(self) -> None:
        if self._reject_cross_origin():
            return
        url = urlsplit(self.path)
        service: Service = self.server.service  # type: ignore[attr-defined]
        if url.path == "/ask":
            self._post_ask()
        elif url.path == "/schedule":
            self._post_schedule(service, url.query)
        else:
            self._post_work(service, url.path, parse_qs(url.query))

    def _post_work(self, service: Service, path: str, query: dict[str, list[str]]) -> None:
        """/run 與 /job：背景開始一件工作，回 202；已有工作在跑回 409。"""
        job = {"id": secrets.token_hex(6), "requested_at": daily.now_iso()}
        if path == "/run":
            step = query.get("from", ["collect"])[0]
            if step not in daily.STEPS:
                self._send(400, {"error": f"from 只能是 {'、'.join(daily.STEPS)}"})
                return
            started = service.start("manual", daily.resume_from(step), job={**job, "kind": "run", "from": step})
        elif path == "/job":
            kind = query.get("kind", [""])[0]
            if kind not in JOBS:
                self._send(400, {"error": f"kind 只能是 {'、'.join(JOBS)}"})
                return
            if kind in TEST_ONLY and service.scheduled:
                self._send(403, {"error": f"{kind} 只在測試區（NEWSLETTER_SCHEDULE=off）開放"})
                return
            params = {k: query.get(k, [""])[0] for k in JOB_PARAMS.get(kind, {})}
            bad = [k for k, v in params.items() if not JOB_PARAMS[kind][k].fullmatch(v)]
            if bad:
                self._send(400, {"error": f"{kind} 需要參數 {'、'.join(bad)}（格式不對或沒給）"})
                return
            started = service.start_job({**job, "kind": kind, **params})
        else:
            self._send(404, {"error": "not found"})
            return
        if started is None:
            self._send(409, {"error": "已有工作在跑，等它結束再試"})
        else:
            self._send(202, {"started_at": started["started_at"], "id": job["id"]})


def _is_final_event(line: bytes) -> bool:
    try:
        ev = json.loads(line)
    except ValueError:
        return False
    return isinstance(ev, dict) and ev.get("type") in ("done", "error")


class WorkerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def make_server(service: Service, host: str, port: int, quiet: bool = False) -> ThreadingHTTPServer:
    server = WorkerHTTPServer((host, port), Handler)
    server.service = service  # type: ignore[attr-defined]
    server.quiet = quiet  # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="worker 常駐服務：每日排程與內網 API")
    ap.add_argument("--host", default="127.0.0.1", help="預設 127.0.0.1；容器部署由 Dockerfile 明確傳 0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("NEWSLETTER_WORKER_PORT", DEFAULT_PORT)))
    ap.add_argument("--once", action="store_true", help="跑一次每日流程就結束，輸出印在終端機；其餘參數轉給 newsletter-collect")
    args, rest = ap.parse_known_args(argv)
    if args.once:
        return daily.run_pipeline(rest, sys.stderr)
    if rest:
        ap.error(f"不認得的參數：{' '.join(rest)}（只有 --once 會把參數轉給 newsletter-collect）")
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        say(f"綁在 {args.host}：worker API 不做身分驗證，請確認僅暴露於受信任內網")
    times = {}
    for name, default in (("NEWSLETTER_RUN_AT", "08:00"), ("NEWSLETTER_AUTH_CHECK_AT", "07:30")):
        try:
            times[name] = parse_hhmm(os.environ.get(name, default))
        except ValueError as exc:
            print(f"[worker] {name} {exc}", file=sys.stderr)
            return 2
    service = Service(times["NEWSLETTER_RUN_AT"], tz(), times["NEWSLETTER_AUTH_CHECK_AT"])
    try:
        service.rounds = tuple(parse_hhmm(t.strip()) for t in os.environ.get("NEWSLETTER_ROUNDS", "13:00,18:00,23:00").split(",") if t.strip())
    except ValueError as exc:
        print(f"[worker] NEWSLETTER_ROUNDS {exc}", file=sys.stderr)
        return 2
    service.scheduled = os.environ.get("NEWSLETTER_SCHEDULE", "on") != "off"
    server = make_server(service, args.host, args.port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: service.stop.set())
    say(f"http://{args.host}:{args.port}/status")
    service.loop()
    say("收到停止，關閉 API 並等執行中的 pipeline 收尾")
    server.shutdown()
    server.server_close()
    service.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
