"""來源健康度與信噪比（SNR）追蹤：記錄每次收集各來源的抓取／入選／失敗數，並結合回饋算出轉換率與異常狀態。

寫入端：packages/collect/run.py 每次 collect() 完成後 append 一列到 state/source_health.jsonl（有 Postgres 時一併寫入）。
讀取端：web-server 的 /api/feedback-stats 與 /api/ops/source-health 彙總最近 N 天，標記 failing／degraded／silent／low_snr／healthy。
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from newsletter_shared import ROOT, feedback, lock, state_store

PATH = ROOT / "state" / "source_health.jsonl"
STATUS_PRIORITY = {"failing": 0, "degraded": 1, "silent": 2, "low_snr": 3, "healthy": 4}


def record_run(  # noqa: PLR0913
    stamp: str,
    *,
    fetched: dict[str, int],
    curated: dict[str, int],
    dropped: dict[str, int],
    errors: dict[str, str],
    all_sources: list[str] | None = None,
    path: Path = PATH,
) -> dict:
    """記下該日各來源的收集成果（只 append，跨程序加鎖）。"""
    names = sorted(set(all_sources or []) | set(fetched) | set(curated) | set(dropped) | set(errors))
    sources = {
        name: {
            "fetched": int(fetched.get(name, 0)),
            "curated": int(curated.get(name, 0)),
            "dropped": int(dropped.get(name, 0)),
            "error": str(errors.get(name, ""))[:200],
        }
        for name in names
    }
    row = {"date": stamp, "at": datetime.now(timezone.utc).isoformat(), "sources": sources}
    with lock.locked(path):
        feedback.append_rows(path, [row])
    if state_store.use_postgres(path, PATH):
        try:
            state_store.record_source_run(stamp, sources, row["at"])
        except Exception as exc:
            print(f"! Postgres state_source_runs 同步失敗（檔案已寫入）：{exc}", file=sys.stderr)
    return row


def read_runs(path: Path = PATH, *, days: int = 30, today_str: str | None = None) -> list[dict]:
    """讀最近 days 天的收集紀錄（同一天重跑以最後一筆為準，由舊到新排序）。"""
    ref = date.fromisoformat(today_str) if today_str else datetime.now(timezone.utc).date()
    cutoff = (ref - timedelta(days=max(days, 1))).isoformat()
    if state_store.use_postgres(path, PATH):
        try:
            pg_runs = state_store.read_source_runs(cutoff)
            if pg_runs:
                return pg_runs
        except Exception as exc:
            print(f"! Postgres state_source_runs 讀取失敗，退回檔案：{exc}", file=sys.stderr)
    if not path.exists():
        return []
    by_date: dict[str, dict] = {}
    with lock.locked(path):
        lines = path.read_text(encoding="utf-8").splitlines()
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            print(f"! 跳過損壞的 {path.name} 第 {lineno} 列", file=sys.stderr)
            continue
        if (isinstance(row, dict) and isinstance(row.get("date"), str)
                and row["date"] >= cutoff and isinstance(row.get("sources"), dict)):
            by_date[row["date"]] = row
    return [by_date[d] for d in sorted(by_date)]


def _classify(st: dict, pos: int, neg: int) -> str:
    runs, fetched, curated = st["runs"], st["fetched"], st["curated"]
    errors, consec = st["errors"], st["consecutive_errors"]
    if consec >= 3 or (runs >= 3 and errors == runs):
        return "failing"
    if errors > 0 and (consec >= 2 or errors / max(runs, 1) >= 0.3):
        return "degraded"
    if runs >= 3 and fetched == 0:
        return "silent"
    total_fb = pos + neg
    if (fetched >= 20 and curated == 0) or (total_fb >= 5 and pos / total_fb <= 0.30):
        return "low_snr"
    return "healthy"


def summarize(
    path: Path = PATH,
    *,
    feedback_rows: dict[str, dict] | None = None,
    days: int = 30,
    today_str: str | None = None,
) -> list[dict]:
    """彙總近 days 天的各來源健康度與信噪比；異常來源排前面。"""
    runs = read_runs(path, days=days, today_str=today_str)
    fb_by_source = feedback.stats(feedback_rows or {})["source"]
    agg: dict[str, dict] = {}
    for run in runs:
        for name, rec in run["sources"].items():
            if not isinstance(rec, dict):
                continue
            st = agg.setdefault(name, {"runs": 0, "fetched": 0, "curated": 0, "dropped": 0,
                                       "errors": 0, "consecutive_errors": 0, "last_error": ""})
            st["runs"] += 1
            st["fetched"] += int(rec.get("fetched", 0))
            st["curated"] += int(rec.get("curated", 0))
            st["dropped"] += int(rec.get("dropped", 0))
            err = str(rec.get("error") or "").strip()
            if err:
                st["errors"] += 1
                st["consecutive_errors"] += 1
                st["last_error"] = err
            else:
                st["consecutive_errors"] = 0

    out: list[dict] = []
    for name, st in agg.items():
        pos, neg = fb_by_source.get(name, [0, 0])
        status = _classify(st, pos, neg)
        curated_rate = round(st["curated"] / st["fetched"], 3) if st["fetched"] else 0.0
        approval_rate = round(pos / (pos + neg), 3) if (pos + neg) else None
        out.append({
            "name": name,
            "status": status,
            "runs": st["runs"],
            "fetched": st["fetched"],
            "curated": st["curated"],
            "dropped": st["dropped"],
            "errors": st["errors"],
            "consecutive_errors": st["consecutive_errors"],
            "last_error": st["last_error"],
            "curated_rate": curated_rate,
            "pos": pos,
            "neg": neg,
            "approval_rate": approval_rate,
        })
    out.sort(key=lambda r: (STATUS_PRIORITY.get(r["status"], 9), -r["errors"], -r["fetched"], r["name"]))
    return out
