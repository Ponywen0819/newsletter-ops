"""晨報事實忠實度（Grounding）輕量檢查：writer 的 report_check 與 devtools 的 golden eval 共用。

檢查三件事：
  1. unknown_uids：報告引用了 curated（含 near_misses）裡不存在的 UID（硬錯誤）。
  2. url_mismatches：某則項目的外連網址不在該 UID 對應素材、所屬專題 coverage 或 KG 背景中（硬錯誤）。
  3. ungrounded_numbers：報告中具單位／百分比／金額的關鍵數字，在對應來源原文與背景裡找不到（警告）。
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

from newsletter_shared.report_data import parse_report

_NUM = r"\d+(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_SCALE = {"兆": 1e12, "trillion": 1e12, "tn": 1e12, "t": 1e12, "十億": 1e9, "billion": 1e9, "bn": 1e9, "b": 1e9, "億": 1e8, "亿": 1e8,
          "千萬": 1e7, "百萬": 1e6, "million": 1e6, "mn": 1e6, "m": 1e6, "十萬": 1e5, "萬": 1e4, "万": 1e4,
          "megapixel": 1e6, "thousand": 1e3, "k": 1e3, "千": 1e3}
_SCALE_RE = r"十億|千萬|百萬|十萬|兆|億|亿|萬|万|千|(?:megapixel|trillion|billion|million|thousand|bn|tn|mn|[BMKT])(?![A-Za-z])"
# 一個量：可以是「1億6,180萬」這種連寫
_QUANTITY = rf"(?:{_NUM})[\s-]?(?:{_SCALE_RE})?(?:(?<=[兆億萬])(?:{_NUM})(?:{_SCALE_RE})?)*"
# 具單位／百分比／金額的高訊號數字（避開年份與純小序號）
METRIC_RE = re.compile(
    rf"(?P<cur>US\$|\$|€|£|¥)?\s*(?P<num>{_QUANTITY})\s*"
    r"(?P<unit>%|％|美元|元|倍|x\b|nm\b|GB\b|TB\b|PB\b|MW\b|GW\b|TOPS\b|TFLOPS\b)?", re.I)
_PART_RE = re.compile(rf"({_NUM})[\s-]?({_SCALE_RE})?", re.I)
_SOURCE_RE = re.compile(_QUANTITY, re.I)
_RANGE_RE = re.compile(rf"({_NUM})\s*(?:to|and|or|至|到|、|[-–—~～])\s*\$?(?:{_NUM})[\s-]?({_SCALE_RE})", re.I)
_WORDS = {"a": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
          "half a": 0.5, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "百": 100}
_WORD_RE = re.compile(rf"(\b(?:half a|a|one|two|three|four|five|six|seven|eight|nine|ten)\b|[一二兩三四五六七八九十百])[\s-]?({_SCALE_RE}|成|times|fold)", re.I)
_TIMES = {"double": 2, "twice": 2, "triple": 3, "half": 50}
URL_RE = re.compile(r"https?://[^\s)>\]\"']+")


def _norm_url(url: str) -> str:
    p = urlparse(url.strip().rstrip(".,;"))
    path = p.path.rstrip("/")
    return f"{p.netloc.lower()}{path}"


def _add_story_peers(curated: dict, by_uid: dict[str, dict], peers: dict[str, list[dict]]) -> None:
    for story in curated.get("stories") or []:
        if not isinstance(story, dict):
            continue
        cov = [c for c in (story.get("coverage") or []) if isinstance(c, dict)]
        for c in cov:
            if isinstance(c.get("uid"), str):
                by_uid.setdefault(c["uid"], c)
        members = [by_uid[u] for u in (story.get("uids") or []) if u in by_uid] + cov
        for u in story.get("uids") or []:
            peers.setdefault(u, []).extend(members)


def _build_sources(curated: dict, kg_bg: dict | None) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    """回傳 (uid → item, uid → 所屬 story 的相關項目清單)。"""
    by_uid = {
        item["uid"]: item
        for item in [*(curated.get("items") or []), *(curated.get("near_misses") or [])]
        if isinstance(item, dict) and isinstance(item.get("uid"), str)
    }
    peers: dict[str, list[dict]] = {}
    _add_story_peers(curated, by_uid, peers)
    if isinstance(kg_bg, dict):
        for ev in kg_bg.get("events") or []:
            for rel in (ev.get("related_today") or []) if isinstance(ev, dict) else ():
                if isinstance(rel, dict) and isinstance(rel.get("uid"), str):
                    peers.setdefault(rel["uid"], []).append(ev)
    return by_uid, peers


def _parts(quantity: str) -> list[tuple[float, float]]:
    """「1億6,180萬」→ [(1.0, 1e8), (6180.0, 1e4)]。"""
    return [(float(n.replace(",", "")), _SCALE.get((unit or "").lower(), 1.0)) for n, unit in _PART_RE.findall(quantity)]


def _source_numbers(text: str) -> set[float]:
    """原文裡的量，換算成絕對值；有單位的另收不帶單位的讀法（12.8T 不一定是兆），比對帶單位的數字時對不上，不會放水。"""
    out: set[float] = set()
    for m in _SOURCE_RE.finditer(text):
        parts = _parts(m[0])
        out.add(sum(n * scale for n, scale in parts))
        out.update(v for n, scale in parts for v in (n, n * scale))
    for n, unit in _RANGE_RE.findall(text):  # 3 to 4 billion：前一個數字也是 billion
        out.add(float(n.replace(",", "")) * _SCALE[unit.lower()])
    for word, unit in _WORD_RE.findall(text):
        out.add(_WORDS[word.lower()] * (10 if unit == "成" else _SCALE.get(unit.lower(), 1)))
    lower = text.lower()
    out.update(v for word, v in _TIMES.items() if word in lower)
    return out


def _extract_metrics(text: str) -> list[tuple[str, float, float]]:
    """回傳 [(完整片語, 絕對值, 最後一位的大小)]。"""
    found = []
    for m in METRIC_RE.finditer(text):
        parts = _parts(m["num"])
        scale = parts[-1][1]
        if not (m["cur"] or m["unit"] or scale > 1):
            continue
        value = sum(n * k for n, k in parts)
        digits = re.findall(_NUM, m["num"])[-1]
        step = scale * 10.0 ** -len(digits.partition(".")[2])
        found.append((m[0].strip(), value, step))
    return found


def _supported(value: float, step: float, numbers: set[float]) -> bool:
    """四捨五入或捨去到報告寫的位數後相同；結尾是 0 的整數（300 億）多半是概數，容許 2%。"""
    slack = value * 0.02 if step >= 1 and value % (step * 10) == 0 else 0.0
    low, high = max(step / 2, slack) * (1 + 1e-6), max(step, slack) * (1 - 1e-6)
    return any(-low <= n - value <= high for n in numbers)


def _collect_inline(node: object, parts: list[str], urls: list[str]) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("text"), str):
            parts.append(node["text"])
            urls.extend(URL_RE.findall(node["text"]))
        if isinstance(node.get("href"), str) and node["href"].startswith(("http://", "https://")):
            urls.append(node["href"])
        for key in ("inline", "children", "paragraphs", "items"):
            if key in node:
                _collect_inline(node[key], parts, urls)
    elif isinstance(node, list):
        for elem in node:
            _collect_inline(elem, parts, urls)
    elif isinstance(node, str):
        parts.append(node)
        urls.extend(URL_RE.findall(node))


def _inherit_uids(items: list[dict]) -> list[dict]:
    """專題的 mark 只掛在最後一條，前面幾條也算它的。"""
    out: list[dict] = []
    uids = None
    for item in reversed(items):
        uids = item.get("uids") or uids
        out.append({**item, "uids": uids} if uids else item)
    return out[::-1]


def _by_url(items: list[dict]) -> dict[str, dict]:
    """網址 → 素材；同一篇報導的好幾個事件併成一筆。"""
    out: dict[str, dict] = {}
    for i in items:
        if isinstance(i.get("url"), str) and i["url"]:
            key = _norm_url(i["url"])
            old = out.get(key)
            out[key] = {**old, "summary": f"{old.get('summary') or ''} {i.get('summary') or ''}"} if old else i
    return out


def _blocks_with_uids(report: dict) -> list[tuple[list[str], str, list[str]]]:
    """取出報告裡所有掛有 uid 的項目：(uids, 純文字, 連結網址清單)。"""
    blocks: list[tuple[list[str], str, list[str]]] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") == "list":
                node = {"items": _inherit_uids(node["items"])}
            uids = node.get("uids")
            if isinstance(uids, list) and uids:
                parts: list[str] = []
                urls: list[str] = []
                _collect_inline(node, parts, urls)
                blocks.append(([str(u) for u in uids], " ".join(parts), list(dict.fromkeys(urls))))
                return
            for v in node.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(report)
    return blocks


def _check_block_urls(uids: list[str], urls: list[str], valid_items: list[dict],
                      known_urls: set[str]) -> list[dict]:
    allowed_urls = {_norm_url(i["url"]) for i in valid_items if isinstance(i.get("url"), str) and i["url"]}
    allowed_hosts = {urlparse(i["url"]).netloc.lower() for i in valid_items if isinstance(i.get("url"), str) and i["url"]}
    return [
        {"uids": uids, "url": url}
        for url in urls
        if _norm_url(url) not in allowed_urls
        and _norm_url(url) not in known_urls
        and urlparse(url).netloc.lower() not in allowed_hosts
    ]


def _check_block_numbers(uids: list[str], text: str, valid_items: list[dict]) -> list[dict]:
    corpus = " ".join(str(i.get(k) or "") for i in valid_items for k in ("title", "summary", "fulltext", "quote"))
    numbers = _source_numbers(corpus)
    return [{"uids": uids, "phrase": phrase}
            for phrase, (value, step) in {p: (v, s) for p, v, s in _extract_metrics(text)}.items()
            if not _supported(value, step, numbers)]


def missing_numbers(text: str, sources: list[dict]) -> list[str]:
    """text 裡有單位的關鍵數字，在 sources（title／summary／fulltext／quote）找不到的。"""
    return [m["phrase"] for m in _check_block_numbers([], text, sources)]


def check_report(report_md: str, curated: dict, kg_bg: dict | None = None) -> dict:
    """檢查單份晨報的事實忠實度。"""
    parsed = parse_report(report_md)
    by_uid, story_peers = _build_sources(curated, kg_bg)
    past = [ev for ev in (kg_bg.get("events") or []) if isinstance(ev, dict)] if isinstance(kg_bg, dict) else []
    by_url = _by_url([*by_uid.values(), *past])
    known_urls = set(by_url)

    unknown_uids: list[str] = []
    url_mismatches: list[dict] = []
    ungrounded_numbers: list[dict] = []

    for uids, text, urls in _blocks_with_uids(parsed):
        valid_items: list[dict] = []
        for u in uids:
            if u not in by_uid:
                if u not in unknown_uids:
                    unknown_uids.append(u)
            else:
                valid_items.append(by_uid[u])
                valid_items.extend(story_peers.get(u, []))
        if not valid_items:
            continue
        url_mismatches.extend(_check_block_urls(uids, urls, valid_items, known_urls))
        valid_items.extend(by_url[u] for u in map(_norm_url, urls) if u in by_url)  # 前因與關聯引用的是別組的新聞
        ungrounded_numbers.extend(_check_block_numbers(uids, text, valid_items))

    errors: list[str] = []
    warnings: list[str] = []
    if unknown_uids:
        errors.append(f"報告引用了 curated 裡不存在的 uid：{', '.join(unknown_uids[:5])}")
    if url_mismatches:
        errors.append(f"報告出現素材中沒有的連結網址：{', '.join(m['url'] for m in url_mismatches[:3])}")
    if ungrounded_numbers:
        items_str = "、".join(f"{n['phrase']} ({n['uids'][0][:6]})" for n in ungrounded_numbers[:5])
        warnings.append(f"以下數字在對應原文找不到，請核對是否誤植：{items_str}")
    return {
        "unknown_uids": unknown_uids,
        "url_mismatches": url_mismatches,
        "ungrounded_numbers": ungrounded_numbers,
        "errors": errors,
        "warnings": warnings,
    }
