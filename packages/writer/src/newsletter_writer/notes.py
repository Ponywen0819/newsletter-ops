"""逐篇筆記：每則新聞讀完整篇原文，記下重點與事件，存 data/notes/<date>.json（uid → 筆記）。

選題、「其餘收錄」與知識圖譜的萃取共用同一份，不重讀。白天候選池讀過的，晨報直接沿用；原文變長了才重讀。
一批失敗只影響那一批：補問一次，還是沒有就缺著，由呼叫端決定怎麼辦。授權失敗與額度用完會往外拋。
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from newsletter_llm import runner
from newsletter_shared import ROOT, atomic
from newsletter_shared.lock import locked

VERSION = 1  # read.md 改到舊筆記不能用時加一
PROMPT_DIR = ROOT / "packages" / "writer" / "prompts"
BATCH_ITEMS, BATCH_CHARS = 10, 40_000
RETRY_ITEMS = 3  # 補問時一批少放幾則：同樣的內容再問一次，多半一樣失敗
LIMITS = {"timeout": 600, "max_tokens": 48_000}  # 每次呼叫；平常用不到一半

Ask = Callable[[str, str], dict]  # (prompt, metrics stage) → 解析後的 JSON 回覆


def parallel_asks(raw: str | None) -> int:
    """同時問幾批。NEWSLETTER_KG_PARALLEL 設 1 就逐批問；不合法的值當預設的 2，最多 4（不能讓設定打錯就讓寫報告失敗）。"""
    try:
        n = int((raw or "").strip() or 2)
    except ValueError:
        return 2
    return min(max(n, 1), 4)


PARALLEL_ASKS = parallel_asks(os.environ.get("NEWSLETTER_KG_PARALLEL"))


def article(item: dict) -> str:
    return "\n".join(str(item.get(k) or "") for k in ("title", "summary", "fulltext"))


def batches(items: list, size: Callable[[object], int], max_items: int, max_chars: int) -> list[list]:
    """依序裝箱：一批最多 max_items 個、合計 max_chars 字；單個就超過的自成一批。"""
    out: list[list] = []
    total = 0
    for item in items:
        n = size(item)
        if not out or len(out[-1]) >= max_items or total + n > max_chars:
            out.append([])
            total = 0
        out[-1].append(item)
        total += n
    return out


def _path(root: Path, stamp: str) -> Path:
    return root / "data" / "notes" / f"{stamp}.json"


def _load(path: Path) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _ask_batch(ask: Ask, rules: str, batch: list[dict]) -> dict[str, dict]:
    payload = [{"uid": i["uid"], "title": i.get("title", ""), "source": i.get("source", ""), "text": article(i)}
               for i in batch]
    try:
        reply = ask(f"{rules}\n\n{json.dumps({'items': payload}, ensure_ascii=False)}", "kg_extract")
    except runner.LLMError as exc:
        if exc.code in (runner.EXIT_AUTH, runner.EXIT_QUOTA):
            raise
        print(f"[notes] ! 一批 {len(batch)} 則失敗：{exc}", file=sys.stderr)
        return {}
    except ValueError as exc:  # 回覆不是 JSON
        print(f"[notes] ! 一批 {len(batch)} 則的回覆不能用：{exc}", file=sys.stderr)
        return {}
    chars = {i["uid"]: len(article(i)) for i in batch}
    return {r["uid"]: {**r, "v": VERSION, "chars": chars[r["uid"]]} for r in reply.get("items") or []
            if isinstance(r, dict) and r.get("uid") in chars}


def read(root: Path, stamp: str, items: list[dict], ask: Ask) -> dict[str, dict]:
    """這些新聞的筆記（uid → 筆記）；還沒讀過的才問模型。讀不出來的不在回傳裡。"""
    wanted = {i["uid"]: i for i in items if i.get("uid")}
    path = _path(root, stamp)
    with locked(root / "state" / "notes"):
        saved = _load(path)
        rules = (PROMPT_DIR / "read.md").read_text(encoding="utf-8")
        for size in (BATCH_ITEMS, RETRY_ITEMS):
            todo = [i for u, i in wanted.items()
                    if saved.get(u, {}).get("v") != VERSION or saved[u].get("chars", 0) < len(article(i))]
            if not todo:
                break
            work = batches(todo, lambda i: len(article(i)), size, BATCH_CHARS)
            with ThreadPoolExecutor(max_workers=PARALLEL_ASKS) as pool:
                for rows in pool.map(lambda b: _ask_batch(ask, rules, b), work):
                    if rows:
                        saved.update(rows)
                        atomic.write_text(path, json.dumps(saved, ensure_ascii=False, indent=1))
        return {u: saved[u] for u in wanted if u in saved}
