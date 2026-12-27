"""晨報追問紀錄：state/asks.jsonl（只 append，依時間順序）。"""
from __future__ import annotations

import json
from pathlib import Path

from newsletter_shared import ROOT
from newsletter_shared.feedback import append_rows
from newsletter_shared.lock import locked


def path(root: Path = ROOT) -> Path:
    return root / "state" / "asks.jsonl"


def append(root: Path, record: dict) -> None:
    target = path(root)
    with locked(target):
        append_rows(target, [record])


def read(root: Path = ROOT, date: str | None = None) -> list[dict]:
    target = path(root)
    if not target.exists():
        return []
    with locked(target):
        lines = target.read_text(encoding="utf-8").splitlines()
    rows: list[dict] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (date is None or row.get("date") == date):
            rows.append(row)
    return rows
