"""使用者對新聞事實的判定：state/kg_flags.jsonl（只 append，同一個 uid 以最後一筆為準）。

wrong＝這則的事實有誤（它的事件失效，它對別則的矛盾／撤回也不算）；trusted＝這則可信（不被自動判定失效）；''＝取消。
網頁的「事實有誤」與 newsletter-kg --flag 寫這裡，writer 的 KG 每次產生背景時讀。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from newsletter_shared import ROOT, state_store
from newsletter_shared.feedback import append_rows
from newsletter_shared.lock import locked

PATH = ROOT / "state" / "kg_flags.jsonl"
FLAGS = {"wrong", "trusted", ""}


def _merge_pg(path: Path, rows: dict[str, str]) -> None:
    if not state_store.use_postgres(path, PATH):
        return
    try:
        pg_flags = state_store.read_kg_flags()
        if pg_flags:
            rows.update(pg_flags)
        elif rows:
            for u, f in rows.items():
                if f:
                    state_store.upsert_kg_flag(u, f)
    except Exception as exc:
        print(f"! Postgres state_kg_flags 讀取失敗，退回檔案：{exc}", file=sys.stderr)


def read(path: Path = PATH) -> dict[str, str]:
    """uid → wrong／trusted（取消的不在裡面）；跳過損壞的列避免單行異常影響全站。"""
    rows: dict[str, str] = {}
    if path.exists():
        with locked(path):
            lines = path.read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                print(f"! 跳過損壞的 {path.name} 第 {lineno} 列", file=sys.stderr)
                continue
            if isinstance(row, dict) and isinstance(row.get("uid"), str) and isinstance(row.get("flag", ""), str):
                rows[row["uid"]] = row.get("flag", "")
    _merge_pg(path, rows)
    return {uid: flag for uid, flag in rows.items() if flag}


def append(uid: str, flag: str, path: Path = PATH) -> dict:
    if flag not in FLAGS:
        raise ValueError(f"flag 只能是 {sorted(FLAGS)}")
    row = {"uid": uid, "flag": flag, "at": datetime.now(timezone.utc).isoformat()}
    with locked(path):
        append_rows(path, [row])
    if state_store.use_postgres(path, PATH):
        try:
            state_store.upsert_kg_flag(uid, flag, row["at"])
        except Exception as exc:
            print(f"! Postgres state_kg_flags 同步失敗（檔案已寫入）：{exc}", file=sys.stderr)
    return row
