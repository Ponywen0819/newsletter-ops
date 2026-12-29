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

# 具單位／百分比／金額的高訊號數字（避開年份與純小序號）
METRIC_RE = re.compile(
    r"(?:US\$|\$|€|£|¥)\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*(B|M|K|T|億|萬|兆|billion|million|thousand)?"
    r"|(\d+(?:,\d{3})*(?:\.\d+)?)\s*(%|％|億美元|萬元|億元|兆元|億|萬|倍|x\b|nm\b|GB\b|TB\b|PB\b|MW\b|GW\b|TOPS\b|TFLOPS\b|[BMK]\b)",
    re.I,
)
URL_RE = re.compile(r"https?://[^\s)>\]\"']+")
NUM_TOKEN_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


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


def _source_numbers(text: str) -> set[str]:
    """把來源原文的所有數字做標準化集合（含常見單位換算：如 1.5B ↔ 15 億／1500）。"""
    out: set[str] = set()
    for raw in NUM_TOKEN_RE.findall(text):
        clean = raw.replace(",", "")
        out.add(clean)
        try:
            val = float(clean)
        except ValueError:
            continue
        if val == int(val):
            out.add(str(int(val)))
        else:
            out.add(f"{val:g}")
            out.add(str(round(val)))
        # 常見單位換算（英文 billion ↔ 中文 億＝×10，million ↔ 萬＝×100）
        for factor in (10.0, 0.1, 100.0, 0.01, 1000.0, 0.001):
            scaled = val * factor
            if scaled >= 1 and abs(scaled - round(scaled)) < 1e-6:
                out.add(str(round(scaled)))
    return out


def _extract_metrics(text: str) -> list[tuple[str, str]]:
    """回傳 [(完整片語, 數字字串)]。"""
    found: list[tuple[str, str]] = []
    for m in METRIC_RE.finditer(text):
        num = (m.group(1) or m.group(3) or "").replace(",", "")
        if not num:
            continue
        # 略過明顯的年份或單純 1-2 位無小數倍數
        try:
            val = float(num)
        except ValueError:
            continue
        if 1990 <= val <= 2039 and "." not in num and not m.group(2) and (m.group(4) or "") not in ("%", "％"):
            continue
        found.append((m.group(0).strip(), num))
    return found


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


def _blocks_with_uids(report: dict) -> list[tuple[list[str], str, list[str]]]:
    """取出報告裡所有掛有 uid 的項目：(uids, 純文字, 連結網址清單)。"""
    blocks: list[tuple[list[str], str, list[str]]] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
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
    src_nums = _source_numbers(corpus)
    out: list[dict] = []
    seen_phrase: set[str] = set()
    for phrase, num in _extract_metrics(text):
        if phrase in seen_phrase:
            continue
        seen_phrase.add(phrase)
        fval = float(num)
        norm_num = str(int(fval)) if fval == int(fval) else f"{fval:g}"
        if num not in src_nums and norm_num not in src_nums:
            out.append({"uids": uids, "phrase": phrase})
    return out


def missing_numbers(text: str, sources: list[dict]) -> list[str]:
    """text 裡有單位的關鍵數字，在 sources（title／summary／fulltext／quote）找不到的。"""
    return [m["phrase"] for m in _check_block_numbers([], text, sources)]


def check_report(report_md: str, curated: dict, kg_bg: dict | None = None) -> dict:
    """檢查單份晨報的事實忠實度。"""
    parsed = parse_report(report_md)
    by_uid, story_peers = _build_sources(curated, kg_bg)
    known_urls = {_norm_url(i["url"]) for i in by_uid.values() if isinstance(i.get("url"), str) and i["url"]}
    if isinstance(kg_bg, dict):
        known_urls.update(_norm_url(ev["url"]) for ev in (kg_bg.get("events") or [])
                          if isinstance(ev, dict) and isinstance(ev.get("url"), str) and ev["url"])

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
