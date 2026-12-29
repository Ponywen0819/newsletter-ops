#!/usr/bin/env python3
"""寫報告：讀完當日 curated 的每一篇原文做筆記，選題、逐篇寫，由程式組成 reports/<date>.md。

用法：uv run --project packages/writer newsletter-write [--date YYYY-MM-DD]

順序：notes（逐篇筆記）→ kg（事件比對）→ stories（同一件事的分組與前因）→ compose（選題、寫、組合）。
不上網，模型也沒有任何工具：curated 是外部網頁的文字（不受信任），模型只收材料、回 JSON，檔案由程式寫。
訊息一律走 stderr。
exit code：0 成功／1 模型失敗／2 環境問題（後端不可用、沒認證）／3 當天沒有可寫的新聞／4 格式不符／5 授權失敗／6 額度用完
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from newsletter_llm import runner
from newsletter_shared import ROOT, atomic, grounding, metrics, tz
from newsletter_shared.report_data import parse_report, uids_of
from newsletter_writer import compose, kg, notes, stories


NOTES_UNTIL, KG_UNTIL, WRITE_UNTIL = 25 * 60, 35 * 60, 55 * 60  # 從開始算的秒數；worker 給整步 60 分鐘


class BadFormat(Exception):
    pass


class Meter:
    """合計這次寫報告的模型用量，寫成一筆 stage "claude"（metrics 的彙總類別名，沿用不改）。"""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.calls = 0
        self.tokens = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
        self._lock = threading.Lock()  # 專題同時寫好幾篇

    def add(self, usage: runner.Usage) -> None:
        rec = usage.record(0)
        with self._lock:
            self.calls += rec["api_turns"]
            for k in self.tokens:
                self.tokens[k] += rec["tokens"][k]

    def record(self, status: str) -> None:
        metrics.record("claude", runner="step", seconds=round(time.monotonic() - self.started, 1),
                       api_turns=self.calls, tokens=self.tokens, status=status)


def coverage(root: Path, stamp: str) -> tuple[list[str], list[str], list[str]]:
    """(curated 有但報告漏掉的 uid, 報告有但 curated 沒有的 uid, 報告寫進去的 near_misses uid)。
    漏掉的收不到回饋；只警告，不算失敗。near_misses 是選用的候選：寫了不算多出來，沒寫也不算漏。"""
    payload = json.loads((root / "data" / "curated" / f"{stamp}.json").read_text(encoding="utf-8"))
    want = [i["uid"] for i in payload["items"]]
    optional = {i["uid"] for i in payload.get("near_misses", [])}
    got = uids_of(parse_report((root / "reports" / f"{stamp}.md").read_text(encoding="utf-8")))
    return ([u for u in want if u not in set(got)], sorted(set(got) - set(want) - optional),
            sorted(set(got) & optional))


def check_grounding(root: Path, stamp: str) -> dict:
    """報告的 uid、外連網址與關鍵數字是不是都在當日素材裡。"""
    curated = json.loads((root / "data" / "curated" / f"{stamp}.json").read_text(encoding="utf-8"))
    kg_path = root / "data" / "kg" / f"{stamp}.json"
    background = json.loads(kg_path.read_text(encoding="utf-8")) if kg_path.is_file() else {}
    past = [p for g in compose.side_file(root, "stories", stamp, "stories") or [] for p in g.get("past") or []]
    background["events"] = [*(background.get("events") or []), *past]
    return grounding.check_report((root / "reports" / f"{stamp}.md").read_text(encoding="utf-8"), curated, background)


def _curated_ready(root: Path, stamp: str) -> str | None:
    curated = root / "data" / "curated" / f"{stamp}.json"
    try:
        items = json.loads(curated.read_text(encoding="utf-8")).get("items")
    except (OSError, ValueError):
        return f"找不到可讀的 {curated}"
    return None if items else f"{curated.name} 沒有收錄項目（抓取全失敗時不寫報告）"


def _log_coverage(root: Path, stamp: str) -> None:
    missing, unknown, used = coverage(root, stamp)
    metrics.record("coverage", missing=len(missing), unknown=len(unknown), near_misses_used=len(used))
    if used:
        print(f"[writer] 寫進 {len(used)} 則 near_misses：{', '.join(used)}", file=sys.stderr)
    if missing:
        print(f"[writer] ! 報告漏掉 {len(missing)} 則 curated 項目（收不到回饋）：{', '.join(missing)}", file=sys.stderr)
    if unknown:
        print(f"[writer] ! 報告有 {len(unknown)} 個 curated 裡沒有的 uid：{', '.join(unknown)}", file=sys.stderr)
    gr = check_grounding(root, stamp)
    metrics.record("grounding", unknown_uids=len(gr["unknown_uids"]), url_mismatches=len(gr["url_mismatches"]),
                   ungrounded_numbers=len(gr["ungrounded_numbers"]))
    for line in (*gr["errors"], *gr["warnings"]):
        print(f"[writer] ! grounding：{line}", file=sys.stderr)


def write(root: Path, stamp: str, token: str) -> None:
    """產生報告檔。模型失敗拋 LLMError 或 ValueError、格式不符拋 BadFormat，舊檔不動；
    專題全部寫失敗時先留下只有「其餘收錄」的報告，再拋 LLMError 讓排程重跑。"""
    start = time.monotonic()
    curated = json.loads((root / "data" / "curated" / f"{stamp}.json").read_text(encoding="utf-8"))
    rows = notes.read(root, stamp, [*kg.items_of(curated), *(curated.get("near_misses") or [])], kg.model_ask(token, start + NOTES_UNTIL))
    if missing := sum(i["uid"] not in rows for i in curated["items"]):
        print(f"[notes] ! {missing} 則沒有筆記，改用摘要", file=sys.stderr)
    kg.prepare(stamp, token, root, kg.model_ask(token, start + KG_UNTIL), rows)
    stories.prepare(stamp, root)
    meter = Meter()

    def ask(prompt: str, stage: str) -> dict:
        return runner.ask_json(prompt, token=token, stage=stage, tag="writer", on_usage=meter.add,
                               **notes.limits(start + WRITE_UNTIL))

    try:
        report, complete = compose.compose(root, stamp, curated, rows, ask)
    except Exception:
        meter.record("agent_failed")
        raise
    meter.record("ok" if complete else "agent_failed")
    try:
        parse_report(report)
    except ValueError as exc:
        raise BadFormat(f"{stamp}.md 格式不符：{exc}") from exc
    atomic.write_text(root / "reports" / f"{stamp}.md", report)
    if not complete:
        raise runner.LLMError(1, "專題全部寫失敗，報告只有其餘收錄")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="依當日 curated JSON 寫晨報")
    ap.add_argument("--date", help="重寫哪天的報告（YYYY-MM-DD，要有那天的 curated），預設今天；測試區比較改寫結果用")
    args = ap.parse_args(argv)
    if args.date is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
        ap.error("--date 要是 YYYY-MM-DD")
    if not runner.ready():
        print(runner.unavailable_hint(), file=sys.stderr)
        return 2
    auth = runner.pick_auth("writer")
    if auth is None:
        return 2

    stamp = args.date or f"{datetime.now(tz(ROOT)):%Y-%m-%d}"
    if reason := _curated_ready(ROOT, stamp):
        print(f"[writer] 失敗（exit 3）：{reason}", file=sys.stderr)
        return 3
    try:
        write(ROOT, stamp, auth.token)
    except (runner.LLMError, ValueError, BadFormat) as exc:
        code = exc.code if isinstance(exc, runner.LLMError) else 4 if isinstance(exc, BadFormat) else 1
        print(f"[writer] 失敗（exit {code}）：{exc}", file=sys.stderr)
        return code
    _log_coverage(ROOT, stamp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
