"""來源載入層：掃 config/sources.d/*.json，合併成 fetch 用的來源清單。

每個檔案一個主題：
{
  "topic": "ai-research",
  "label": "AI / 研究論文動態",
  "enabled": true,                  // 選填
  "defaults": {"weight": 1.0},      // 選填，套用到本檔所有 feed
  "feeds": [{"name": "arXiv cs.CV", "type": "arxiv", "query": "cat:cs.CV"},
            {"name": "HF Blog", "type": "rss", "url": "https://...", "weight": 1.2, "enabled": false},
            {"name": "BBC", "type": "rss", "url": "https://...", "skip": "^Watch:|/videos/", "order_boost": 1.0}]
  // skip：標題或網址命中就不收；order_boost：feed 是編輯排過的，前 10 則依序加 rank（不影響是否過門檻）
}
topic 缺少時用檔名 stem。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

VALID_TYPES = {"rss", "arxiv"}


class SourceConfigError(ValueError):
    pass


def _validate(feed: dict, origin: str) -> None:
    name = feed.get("name") or "<未命名>"
    if not feed.get("name"):
        raise SourceConfigError(f"{origin}: 有 feed 缺少 name")
    ftype = feed.get("type")
    if ftype not in VALID_TYPES:
        raise SourceConfigError(
            f"{origin}: {name} 的 type={ftype!r} 無效，只接受 {sorted(VALID_TYPES)}")
    if ftype == "rss":
        url = feed.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise SourceConfigError(f"{origin}: {name} 是 rss 但沒有合法的 http(s) url")
    if ftype == "arxiv" and not feed.get("query"):
        raise SourceConfigError(f"{origin}: {name} 是 arxiv 但沒有 query")
    try:
        float(feed.get("weight", 1.0))
    except (TypeError, ValueError):
        raise SourceConfigError(f"{origin}: {name} 的 weight 不是數字") from None
    try:
        int(feed.get("stale_days", 0))
    except (TypeError, ValueError):
        raise SourceConfigError(f"{origin}: {name} 的 stale_days 不是整數") from None
    try:
        float(feed.get("order_boost", 0.0))
    except (TypeError, ValueError):
        raise SourceConfigError(f"{origin}: {name} 的 order_boost 不是數字") from None
    try:
        re.compile(feed.get("skip") or "")
    except (TypeError, re.error) as exc:
        raise SourceConfigError(f"{origin}: {name} 的 skip 不是正規表示式：{exc}") from None


def _normalize_feed(defaults: dict, feed: dict, topic: str) -> dict:
    merged = {**defaults, **feed, "topic": topic}
    merged["weight"] = float(merged.get("weight", 1.0))
    if "stale_days" in merged:
        merged["stale_days"] = int(merged["stale_days"])
    if "order_boost" in merged:
        merged["order_boost"] = float(merged["order_boost"])
    merged.pop("enabled", None)
    return merged


def load_sources(config_dir: Path) -> tuple[list[dict], dict[str, str], list[str]]:
    """回傳 (sources, topics, notes)。notes 記錄被停用/跳過的項目。"""
    directory = Path(config_dir) / "sources.d"
    if not directory.is_dir():
        raise SourceConfigError(f"找不到來源目錄：{directory}")

    sources: list[dict] = []
    topics: dict[str, str] = {}
    notes: list[str] = []
    seen_keys: dict[str, str] = {}

    for path in sorted(directory.glob("*.json")):
        if path.name.startswith("_"):
            notes.append(f"略過 {path.name}（底線開頭視為草稿）")
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SourceConfigError(f"{path.name} 不是合法 JSON：{exc}") from None

        topic = doc.get("topic") or path.stem
        topics[topic] = doc.get("label", topic)
        if doc.get("enabled", True) is False:
            notes.append(f"主題 {topic} 整組停用（{path.name}）")
            continue

        defaults = doc.get("defaults", {})
        for feed in doc.get("feeds", []):
            _validate({**defaults, **feed}, path.name)
            if feed.get("enabled", True) is False:
                notes.append(f"停用：{feed['name']}（{path.name}）")
                continue
            merged = _normalize_feed(defaults, feed, topic)

            key = merged.get("url") or f"arxiv:{merged.get('query')}"
            if key in seen_keys:
                notes.append(
                    f"重複來源跳過：{merged['name']}（{path.name}）"
                    f"與 {seen_keys[key]} 指向同一個 {key}")
                continue
            seen_keys[key] = merged["name"]
            sources.append(merged)

    if not sources:
        raise SourceConfigError(f"{directory} 裡沒有任何啟用的來源")
    return sources, topics, notes
