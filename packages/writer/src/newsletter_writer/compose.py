"""把筆記寫成晨報：選題 → 每篇專題、論文各問一次模型 → 程式組成 Markdown。

模型只給文字與出處編號；標題連結、出處、mark、排序、更正與備註都由程式產生，格式錯不了，也不會出現素材裡沒有的網址。
專題寫不出來就把它的新聞放回「其餘收錄」，不擋整份報告；選題失敗、授權失敗、額度用完才算失敗。
"""
from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from newsletter_llm import runner
from newsletter_shared import grounding
from newsletter_writer.hant import to_hant
from newsletter_writer.kg import grounded
from newsletter_writer.notes import PARALLEL_ASKS, PROMPT_DIR, Ask

MAX_SPECIALS, MAX_PAPERS = 6, 2
# 「其餘收錄」的主題順序：科技與 AI → 國際 → 商業與市場 → 科學；論文最後
TOPICS = ("ai-industry", "ai-research", "semiconductor", "tech-industry", "taiwan-tech", "world", "economy", "science")
MAX_BULLET = 180          # 提示要求 120 字內；超過這個才要求重寫
QUOTA_NOTE = 20           # 一個主題因配額少收這麼多則才寫進備註
INTERESTS_STALE_DAYS = 90
_REF = r"\[#\d+\]"
_REFS = rf"{_REF}(?:[、,，\s]*{_REF})*"
REFS = re.compile(rf"\s*(?:[（(]\s*({_REFS})\s*[)）]|({_REFS}))")
LATE_REFS = re.compile(rf"([。！？])\s*({_REFS})")  # 出處寫在句號後面的，移到前面
ADDRESS = re.compile(r"你|讀者|本專題|該專題|\btext\b|截斷")  # 對讀者說話、講到材料本身
QUOTED = re.compile(r"「[^」]*」")
LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
URL = re.compile(r"https?://[^\s）)」]+")


@dataclass
class Material:
    stamp: str
    curated: dict
    corrections: list[dict]
    items: dict[str, dict]   # 收錄的新聞
    near: dict[str, dict]    # 候補
    covers: dict[str, dict]  # 別家報導
    notes: dict[str, dict]
    groups: list[dict]       # {"uids", "coverage": [uid], "past": [...]}
    interests: str

    def get(self, uid: str) -> dict:
        return self.items.get(uid) or self.near.get(uid) or self.covers[uid]

    def note(self, uid: str) -> dict:
        item, note = self.get(uid), self.notes.get(uid) or {}
        summary = str(item.get("summary") or "")
        points = [p for p in note.get("points") or [] if isinstance(p, str)]
        return {"title": clean(note.get("title")) or item.get("title", ""), "line": clean(note.get("line")) or clean((points or [summary])[0])[:100],
                "points": points or [summary], "org": clean(note.get("org")), "suspicious": note.get("suspicious") is True}


@dataclass
class Special:
    title: str
    uids: list[str]            # 收錄與候補：要寫 mark 的
    coverage: list[str]
    angle: str
    links: dict[int | str, str] = field(default_factory=dict)  # 另一篇在 plan.specials 的位置，或「其餘收錄」的 uid → 關聯
    body: dict | None = None


@dataclass
class Plan:
    headline: dict
    specials: list[Special]
    papers: list[str]
    extras: list[str]
    corrections: dict[int, str]  # m.corrections 的位置 → 現在的說法；空字串＝看不出改了什麼，不登


def clean(text: object) -> str:
    """模型給的文字收成一行繁體字，去掉註解、連結與網址：報告裡的連結只能由程式放。"""
    s = LINK.sub(r"\1", to_hant(str(text or "")))
    return re.sub(r"(?<=「) | (?=」)", "", " ".join(URL.sub("", re.sub(r"<!--|-->", "", s)).split()))


def is_paper(item: dict) -> bool:
    return str(item.get("source", "")).startswith("arXiv")


def unbracket(text: str) -> str:
    return re.sub(r"[\[\]]", "", text)


def outlet(item: dict) -> str:
    """媒體名：去掉來源設定裡的「搜尋：」與版別（BBC World → BBC）。"""
    return re.sub(r" (World|Economy)$", "", unbracket(str(item.get("source") or "來源")).removeprefix("搜尋：").strip())


def link(label: str, url: str) -> str:
    return f"[{unbracket(label)}]({url})"


def side_file(root: Path, folder: str, stamp: str, key: str) -> list | None:
    """data/<folder>/<date>.json 的 key；那一步失敗就沒有這個檔。"""
    try:
        return json.loads((root / "data" / folder / f"{stamp}.json").read_text(encoding="utf-8"))[key]
    except (OSError, ValueError, KeyError):
        return None


def load(root: Path, stamp: str, curated: dict, notes: dict[str, dict]) -> Material:
    items = {i["uid"]: i for i in curated["items"]}
    covers = {c["uid"]: c for s in curated.get("stories") or [] for c in s.get("coverage") or []}
    # 知識圖譜併過、帶前因的分組；沒有就用 collect 的
    groups = side_file(root, "stories", stamp, "stories") or curated.get("stories") or []
    try:
        interests = (root / "config" / "interests.md").read_text(encoding="utf-8")
    except OSError:
        interests = ""
    return Material(
        stamp=stamp, curated=curated, corrections=side_file(root, "kg", stamp, "corrections") or [], items=items,
        near={i["uid"]: i for i in curated.get("near_misses") or []},
        covers={u: c for u, c in covers.items() if u not in items}, notes=notes, interests=interests,
        groups=[{"uids": [u for u in g.get("uids") or [] if u in items],
                 "coverage": [c["uid"] for c in g.get("coverage") or [] if c.get("uid") in covers],
                 "past": g.get("past") or []} for g in groups])


def _prompt(name: str, payload: dict) -> str:
    return f"{(PROMPT_DIR / name).read_text(encoding='utf-8')}\n{json.dumps(payload, ensure_ascii=False)}"


def _retry(ask: Ask, prompt: str, stage: str, accept: Callable[[dict], tuple[object, str | None]]) -> object:
    """問模型並驗收，最多兩次。accept 回傳 (結果, 問題)：有問題就帶著問題重問；第二次仍有問題就照用。
    accept 拋 ValueError 表示不能用；兩次都不能用就往外拋。"""
    result, problem = None, None
    for last in (False, True):
        again = f"\n\n上一版的問題：{problem}。請修正後重新輸出完整的 JSON。" if problem else ""
        try:
            result, problem = accept(ask(prompt + again, stage))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            problem = f"回覆不能用（{exc}）"
            if last and result is None:
                raise ValueError(problem) from exc
        except runner.LLMError as exc:
            if exc.code in (runner.EXIT_AUTH, runner.EXIT_QUOTA) or (last and result is None):
                raise
            problem = None
        if not problem and result is not None:
            break
    if problem:
        print(f"[writer] ! {stage}：{problem}", file=sys.stderr)
    return result


# ---- 選題 ----

def _select_payload(m: Material) -> dict:
    def brief(uid: str) -> dict:
        item, note = m.get(uid), m.note(uid)
        row = {"uid": uid, "title": note["title"], "source": item.get("source", ""), "points": note["points"]}
        if uid in m.near:
            row["optional"] = True
        if item.get("origin") == "search":
            row["search"] = True
        return row

    news = [u for u in (*m.items, *m.near) if not is_paper(m.get(u))]
    papers = [u for u in m.items if is_paper(m.items[u])]
    return {
        "interests": m.interests,
        "news": [{**brief(u), "topic": m.get(u).get("topic", ""), "also_in": m.get(u).get("also_in") or []} for u in news],
        "groups": [{"uids": g["uids"], "coverage": [brief(u) for u in g["coverage"] if u in m.covers],
                    "past": [{k: p.get(k) for k in ("date", "summary", "source", "kind", "status")} for p in g["past"]]}
                   for g in m.groups],
        "corrections": [{"id": i, "date": c.get("date"), "reported": c.get("summary"), "quote": c.get("evidence")} for i, c in enumerate(m.corrections)],
        "papers": [{**brief(u), "org": m.note(u)["org"], "venue": m.items[u].get("venue")} for u in papers],
    }


def _plan(m: Material, reply: dict) -> tuple[Plan, str | None]:
    head = reply["headline"]
    headline = {"uid": head["uid"], "text": clean(head["text"]).rstrip("。"), "subject": clean(head["subject"])}
    m.get(headline["uid"])  # 不認得的 uid 就是 KeyError
    if not headline["text"] or not headline["subject"]:
        raise ValueError("headline 缺 text 或 subject")
    used: set[str] = set()
    specials: list[Special] = []
    position: dict[int, int] = {}  # 模型的順序（從 1 開始）→ specials 的位置
    for n, s in enumerate(reply.get("specials") or [], 1):
        listed = list(dict.fromkeys(s.get("uids") or []))
        uids = [u for u in listed if (u in m.items or u in m.near) and u not in used and not is_paper(m.get(u))]
        if not uids or not clean(s.get("title")) or len(specials) == MAX_SPECIALS:
            continue
        used.update(uids)
        position[n] = len(specials)
        specials.append(Special(unbracket(clean(s["title"])), uids, [u for u in listed if u in m.covers],
                                clean(s.get("angle"))))
    for ln in reply.get("links") or []:
        a, b, why = position.get(ln.get("a")), ln.get("b"), clean(ln.get("why"))
        if a is None or not why:
            continue
        if isinstance(b, str) and b in m.items and b not in used:
            specials[a].links[b] = why
        elif (b := position.get(b)) is not None and a != b:
            specials[a].links[b] = specials[b].links[a] = why
    papers = [u for u in dict.fromkeys(reply.get("papers") or []) if u in m.items and is_paper(m.items[u])]
    extras = [u for u in dict.fromkeys(reply.get("extras") or []) if u in m.near and u not in used]
    lead = next((s for s in specials if headline["uid"] in s.uids), None)
    lost = grounding.missing_numbers(headline["text"], _texts(m, [*lead.uids, *lead.coverage] if lead else [headline["uid"]]))
    for s in specials:
        lost += grounding.missing_numbers(s.title, _texts(m, [*s.uids, *s.coverage]))
    changes = {c["id"]: clean(c.get("text")).rstrip("。") for c in reply.get("corrections") or [] if isinstance(c.get("id"), int)}
    changes = {i: t for i, t in changes.items() if 0 <= i < len(m.corrections) and not grounding.missing_numbers(t, [_evidence(m, i)])}
    return Plan(headline, specials, papers[:MAX_PAPERS], extras, changes), f"頭條或標題的數字和原文對不上：{'、'.join(lost)}" if lost else None


def _evidence(m: Material, i: int) -> dict:
    c = m.corrections[i]
    return {"summary": c.get("summary"), "quote": c.get("evidence")}


def _texts(m: Material, uids: list[str]) -> list[dict]:
    return [m.get(u) for u in uids]


# ---- 專題 ----

def _sources(m: Material, special: Special, plan: Plan) -> tuple[dict, list[dict]]:
    """(給模型的材料, 編號從 1 開始對應的來源)。"""
    refs: list[dict] = []

    def number(item: dict) -> int:
        refs.append(item)
        return len(refs)

    sources = [{"n": number(item := m.get(u)), "source": outlet(item), "title": item.get("title", ""),
                "published": item.get("published", ""), "partial": bool(item.get("fulltext_note")),
                "text": item.get("fulltext") or item.get("summary") or ""} for u in (*special.uids, *special.coverage)]
    mine = set(special.uids) | set(special.coverage)
    seen: dict[str, int] = {}  # 同一篇報導可以有好幾個事件：共用編號，各自的說法與狀態都留著
    before, today = [], []
    for p in sorted((p for g in m.groups if mine & {*g["uids"], *g["coverage"]} for p in g["past"]),
                    key=lambda p: p.get("date", "")):
        if not p.get("url"):
            continue
        if p["url"] not in seen:
            seen[p["url"]] = number(p)
        else:
            refs[seen[p["url"]] - 1] = {**(old := refs[seen[p["url"]] - 1]), "summary": f"{old.get('summary')} {p.get('summary')}"}
        row = {"n": seen[p["url"]], "source": outlet(p), "reported": p.get("date"), "summary": p.get("summary"),
               "kind": p.get("kind"), "status": p.get("status"), "outlets": p.get("sources")}
        (before if (p.get("date") or "") < m.stamp else today).append(row)
    related = [{"id": i, "title": _title(m, plan, i), "why": why,
                "sources": [{"n": number(m.get(u)), "source": outlet(m.get(u)), "points": m.note(u)["points"]}
                            for u in _uids(plan, i)]} for i, why in special.links.items()]
    return {"interests": m.interests, "title": special.title, "angle": special.angle, "headline": plan.headline["uid"] in special.uids,
            "sources": sources, "also_today": today, "past": before, "related": related}, refs


def _uids(plan: Plan, i: int | str) -> list[str]:
    return [i] if isinstance(i, str) else plan.specials[i].uids


def _title(m: Material, plan: Plan, i: int | str) -> str:
    return m.note(i)["title"] if isinstance(i, str) else plan.specials[i].title


def sentence(text: str) -> str:
    return text if text.endswith(("。", "！", "？", "」")) else text.rstrip(".") + "。"


def cite(text: str, refs: list[dict]) -> str:
    """把 [#n] 換成「（[媒體](網址)）」；不認得的編號拿掉。"""
    def sub(match: re.Match) -> str:
        found: dict[str, str] = {}
        for n in re.findall(r"\d+", match[1] or match[2]):
            if 0 < int(n) <= len(refs) and refs[int(n) - 1].get("url"):
                found.setdefault(refs[int(n) - 1]["url"], outlet(refs[int(n) - 1]))
        return f"（{'、'.join(link(name, url) for url, name in found.items())}）" if found else ""
    return re.sub(r"(?<=[。！？；]) ", "", REFS.sub(sub, LATE_REFS.sub(r"\2\1", text)))


def _cited(text: str, refs: list[dict]) -> list[dict]:
    return [refs[int(n) - 1] for n in re.findall(r"\[#(\d+)\]", text) if 0 < int(n) <= len(refs)]


def _addressed(text: str) -> bool:
    return bool(ADDRESS.search(QUOTED.sub("", text)))


def _unsourced(text: str, corpus: list[dict]) -> list[str]:
    return grounding.missing_numbers(re.sub(_REF, "", text), corpus)


def _bullet_problems(bullets: list[tuple[str, str]], refs: list[dict]) -> list[str]:
    problems = []
    if long := [label for label, t in bullets if len(re.sub(_REF, "", t)) > MAX_BULLET]:
        problems.append(f"這幾個 bullet 太長，刪到 120 字內：{'、'.join(long)}")
    if bare := [label for label, t in bullets if not _cited(t, refs)]:
        problems.append(f"這幾個 bullet 沒有出處，或編號不存在：{'、'.join(bare)}")
    if lost := [n for _, t in bullets if (cited := _cited(t, refs)) for n in _unsourced(t, cited)]:
        problems.append(f"這些數字在該句標的出處裡找不到，數字錯了就改、出處標錯就換：{'、'.join(lost[:5])}")
    if len({label for label, _ in bullets}) < len(bullets):
        problems.append("小標重複，合併或換一個")
    return problems


def _usable(text: str, refs: list[dict]) -> bool:
    """有出處、數字都找得到；兩次都做不到的句子就不寫。"""
    return bool(_cited(text, refs)) and not _unsourced(text, refs)


def write_special(m: Material, plan: Plan, special: Special, ask: Ask) -> dict:
    """{"title", "intro", "headline", "bullets": [(小標, 內文)], "relations": {對象: 內文}}，出處已換成連結。"""
    payload, refs = _sources(m, special, plan)

    def accept(reply: dict) -> tuple[dict, str | None]:
        """回傳的草稿以段落 id 為 key：title、intro、headline、b1、b2…、r1、r2…；內文還帶著出處編號。"""
        intro, title, head = clean(reply["intro"]), unbracket(clean(reply.get("title"))), clean(reply.get("headline"))
        bullets = [(clean(b["label"]).rstrip("：:"), clean(b["text"])) for b in reply["bullets"] if clean(b.get("text"))]
        relations = {r["id"]: clean(r.get("text")) for r in reply.get("relations") or [] if r.get("id") in special.links}
        problems = _bullet_problems(bullets, refs)
        if lost := _unsourced(" ".join([title, intro, head, *relations.values()]), refs):
            problems.append(f"標題、導言、頭條或關聯的這些數字在材料裡找不到：{'、'.join(lost[:5])}")
        if _addressed(" ".join([title, intro, head, *(t for _, t in bullets), *relations.values()])):
            problems.append("不要對讀者說話，也不要提到材料或專題本身")
        bullets = [(label, t) for label, t in bullets if _usable(t, refs)]
        if not intro or _unsourced(intro, refs) or len(bullets) < 2:
            raise ValueError("；".join(problems) or "缺導言，或重點不到兩個")
        return ({"title": title if title and not _unsourced(title, refs) else special.title, "intro": intro, "bullets": bullets,
                 "headline": head if payload["headline"] and _usable(head, refs) else "",
                 # 空字串＝讀完原文覺得沒有具體關聯，兩邊都不寫
                 "relations": {i: t for i, t in relations.items() if not t or _usable(t, refs)}}, "；".join(problems) or None)

    draft = _checked(_retry(ask, _prompt("story.md", payload), "write_story", accept), payload, refs, ask)
    return {**draft, "intro": cite(draft["intro"], []), "headline": cite(draft["headline"], refs).rstrip("。"),
            "bullets": [(label, sentence(cite(t, refs))) for label, t in draft["bullets"]],
            "relations": {i: cite(t, refs) for i, t in draft["relations"].items()}}


def _checked(draft: dict, payload: dict, refs: list[dict], ask: Ask) -> dict:
    """請模型對照原文再查一遍：附得出原文引句的錯才改。查核失敗就用原稿。"""
    texts = {k: draft[k] for k in ("title", "intro", "headline") if draft[k]}
    texts |= {f"b{n}": t for n, (_, t) in enumerate(draft["bullets"])}
    texts |= {f"r{i}": t for i, t in draft["relations"].items() if t}
    material = {k: payload[k] for k in ("sources", "also_today", "past", "related")}
    try:
        reply = ask(_prompt("check.md", {"draft": [{"id": k, "text": t} for k, t in texts.items()], **material}), "write_check")
        found = [(p["id"], str(p.get("quote") or ""), clean(p.get("fixed"))) for p in reply.get("problems") or []]
    except (runner.LLMError, ValueError, KeyError, TypeError, AttributeError) as exc:
        if isinstance(exc, runner.LLMError) and exc.code in (runner.EXIT_AUTH, runner.EXIT_QUOTA):
            raise
        print(f"[writer] ! 「{draft['title']}」沒有查核：{exc}", file=sys.stderr)
        return draft
    corpus = json.dumps(material, ensure_ascii=False) + " ".join(str(r.get(k) or "") for r in refs for k in ("title", "summary", "fulltext"))
    fixes = {}
    for key, quote, fixed in found:
        cited = key[:1] in "br" or key == "headline"
        if key not in texts or not grounded(quote, corpus) or (not fixed and not cited):
            continue
        text = fixed if cited else re.sub(_REF, "", fixed)
        if not text or (_usable(text, refs) if cited else not _unsourced(text, refs)):
            fixes[key] = text
    print(f"[writer] 查核「{draft['title']}」：指出 {len(found)} 處，改 {len(fixes)} 處", file=sys.stderr)
    bullets = [(label, re.sub(rf"^-?\s*{re.escape(label)}[：:]\s*", "", fixes.get(f"b{n}", t)))  # 有時會把小標也寫進來
               for n, (label, t) in enumerate(draft["bullets"])]
    return {**draft, **{k: fixes[k] for k in ("title", "intro", "headline") if k in fixes},
            "bullets": [(label, t) for label, t in bullets if t],
            "relations": {i: fixes.get(f"r{i}", t) for i, t in draft["relations"].items()}}


def write_paper(m: Material, uid: str, ask: Ask) -> dict:
    item = m.items[uid]
    payload = {"interests": m.interests, "title": item.get("title", ""),
               "text": "\n".join(str(item.get(k) or "") for k in ("summary", "fulltext"))}

    def accept(reply: dict) -> tuple[dict, str | None]:
        row = {k: clean(reply.get(k)) for k in ("problem", "method", "result", "why", "org")}
        if not row["problem"] or not row["method"]:
            raise ValueError("缺 problem 或 method")
        problems = []
        if lost := grounding.missing_numbers(" ".join(row.values()), [item]):
            problems.append(f"這些數字在原文裡找不到：{'、'.join(lost[:5])}")
        if _addressed(" ".join(row.values())):
            problems.append("不要對讀者說話，也不要提到材料本身；原文沒寫的那一欄留空字串")
        row.update({k: "" for k in ("result", "why") if grounding.missing_numbers(row[k], [item])})
        return row, "；".join(problems) or None

    return _retry(ask, _prompt("paper.md", payload), "write_paper", accept)


def _soft(job: Callable[[], dict], name: str) -> dict | None:
    """寫不出來回 None；授權失敗與額度用完照樣往外拋。"""
    try:
        return job()
    except (runner.LLMError, ValueError) as exc:
        if isinstance(exc, runner.LLMError) and exc.code in (runner.EXIT_AUTH, runner.EXIT_QUOTA):
            raise
        print(f"[writer] ! 寫不出「{name}」，改放其餘收錄：{exc}", file=sys.stderr)
        return None


# ---- 組合 ----

def _marks(uids: list[str]) -> list[str]:
    return [f"<!-- mark:    uid={u} -->" for u in uids]


def _corrections(m: Material, plan: Plan) -> list[str]:
    lines = []
    for i, c in enumerate(m.corrections):
        now = plan.corrections.get(i)
        if now == "":
            continue
        day = date.fromisoformat(c["date"])
        verdict = "後來有不同說法" if c.get("status") == "disputed" else "已有更新"
        links = [link("原報導", c["url"])]
        if c.get("by_url"):
            links.append(link(outlet({"source": c.get("by_source")}), c["by_url"]))
        today = f"；見今天的〈{m.note(c['by_uid'])['title']}〉" if c.get("by_uid") in {**m.items, **m.near, **m.covers} else ""
        lines.append(f"- {day.month}/{day.day} 報導的「{clean(c['summary']).rstrip('。')}」，{verdict}{f'：{now}' if now else ''}（{'、'.join(links)}）{today}。")
    return ["## 更正", "", *lines, ""] if lines else []


def _special(m: Material, plan: Plan, index: int, listed: set[str]) -> list[str]:
    """listed：「其餘收錄」裡的 uid。"""
    special = plan.specials[index]
    body = special.body
    out = [f"**{link(body['title'], m.get(special.uids[0])['url'])}**", "", body["intro"], ""]
    out += [f"- {label}：{text}" for label, text in body["bullets"]]
    for i, why in special.links.items():
        text = body["relations"].get(i, why)
        if isinstance(i, str):
            where = f"見其餘收錄的〈{m.note(i)['title']}〉" if i in listed else ""
        else:  # 另一篇沒寫出來，或那邊讀完覺得沒有關聯，就不提
            other = plan.specials[i].body
            where = f"見〈{other['title']}〉" if other and other["relations"].get(index) != "" else ""
        if text and where:
            out.append(f"- 關聯：{text.rstrip('。')}（{where}）。")
    return [*out, *_marks(special.uids), ""]


def _paper(m: Material, uid: str, body: dict) -> list[str]:
    item = m.items[uid]
    org = body["org"] or m.note(uid)["org"]
    rating = (item.get("venue") or {}).get("label") or (f"{org}（未見審查）" if org else "未見審查，僅供參考")
    rows = (("來源評級", rating), ("解決的問題", body["problem"]), ("方法", body["method"]),
            ("關鍵結果", body["result"]), ("為何有趣", body["why"]))
    return [f"**{link(item.get('title', ''), item['url'])}**", "", *(f"- {k}：{v}" for k, v in rows if v), *_marks([uid]), ""]


def _rest(m: Material, uids: list[str]) -> list[str]:
    def order(uid: str) -> tuple:
        item = m.get(uid)
        topic = item.get("topic")
        return is_paper(item), TOPICS.index(topic) if topic in TOPICS else len(TOPICS), -(item.get("rank") or 0)

    lines = []
    for uid in sorted(uids, key=order):
        item, note = m.get(uid), m.note(uid)
        others = {outlet(m.covers[c]): m.covers[c]["url"] for g in m.groups if uid in g["uids"] for c in g["coverage"] if c in m.covers}
        others.pop(outlet(item), None)
        names = "、".join([outlet(item), *(link(name, url) for name, url in list(others.items())[:3])])
        found = "（搜尋補充）" if item.get("origin") == "search" else ""
        lines += [f"- **{link(note['title'], item['url'])}**{found} — {note['line'].rstrip('。')}（{names}）", *_marks([uid])]
    return ["## 其餘收錄", "", *lines, ""] if lines else []


def _remarks(m: Material, failed: list[str]) -> list[str]:
    out = []
    curated = m.curated
    for error in curated.get("errors") or []:
        name, *detail = str(error).split(": ")
        out.append(f"{name} 抓取失敗（{': '.join(detail[-2:])}）" if detail else name)
    if err := (curated.get("search") or {}).get("error"):
        out.append(f"搜尋補充失敗：{err}")
    dropped = (curated.get("stats") or {}).get("dropped_by_quota") or {}
    if big := [f"{topic} {n} 則" for topic, n in sorted(dropped.items(), key=lambda kv: -kv[1]) if n >= QUOTA_NOTE]:
        out.append(f"因配額沒收錄：{'、'.join(big)}")
    updated = re.search(r"^updated:\s*(\d{4}-\d{2}-\d{2})\s*$", m.interests, re.M)
    if updated and (date.fromisoformat(m.stamp) - date.fromisoformat(updated[1])).days > INTERESTS_STALE_DAYS:
        out.append(f"興趣檔上次更新是 {updated[1]}，已超過 {INTERESTS_STALE_DAYS} 天")
    out += [f"〈{m.note(u)['title']}〉的原文含有可疑指令，已忽略" for u in (*m.items, *m.covers) if m.note(u)["suspicious"]]
    if unread := sum(u not in m.notes for u in m.items):
        out.append(f"{unread} 則沒有讀完全文，只照摘要列出")
    out += [f"專題〈{title}〉沒寫成，相關新聞放在「其餘收錄」" for title in failed]
    return ["## 本期備註", "", *(f"- {clean(line)}" for line in out), ""] if out else []


def assemble(m: Material, plan: Plan, papers: dict[str, dict]) -> str:
    done = [s for s in plan.specials if s.body]
    used = {u for s in done for u in s.uids} | set(papers)
    lost = [u for s in plan.specials if not s.body for u in s.uids]
    rest = [u for u in dict.fromkeys([*m.items, *plan.extras, *lost]) if u not in used]
    head = m.get(plan.headline["uid"])
    # 讀過全文、逐句標出處的那版優先；沒有才用選題時的
    top = next((s.body["headline"] for s in done if s.body["headline"]), None) or f"{plan.headline['text']}（{link(outlet(head), head['url'])}）"
    out = [f"# 每日晨間簡報 {m.stamp}", "", f"<!-- subject: {plan.headline['subject']} -->", "",
           f"> **今日頭條：** {top}。", ""]
    out += _corrections(m, plan)
    if done:
        out += ["## 專題報導", ""]
        for i, s in enumerate(plan.specials):
            if s.body:
                out += _special(m, plan, i, set(rest))
    if papers:
        out += ["## 機器學習與 Agent 論文", ""]
        for uid, body in papers.items():
            out += _paper(m, uid, body)
    out += _rest(m, rest)
    out += _remarks(m, [s.title for s in plan.specials if not s.body])
    return "\n".join(out).rstrip() + "\n"


def compose(root: Path, stamp: str, curated: dict, notes: dict[str, dict], ask: Ask) -> tuple[str, bool]:
    """(報告, 完整)。選了專題卻一篇都沒寫成就是不完整。"""
    m = load(root, stamp, curated, notes)
    plan = _retry(ask, _prompt("select.md", _select_payload(m)), "write_select", lambda r: _plan(m, r))
    print(f"[writer] 選題：{len(plan.specials)} 篇專題、{len(plan.papers)} 篇論文", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=PARALLEL_ASKS) as pool:
        bodies = [pool.submit(_soft, lambda s=s: write_special(m, plan, s, ask), s.title) for s in plan.specials]
        pages = {u: pool.submit(_soft, lambda u=u: write_paper(m, u, ask), m.items[u].get("title", "")) for u in plan.papers}
        for special, job in zip(plan.specials, bodies, strict=True):
            special.body = job.result()
        papers = {u: body for u, job in pages.items() if (body := job.result())}
    return assemble(m, plan, papers), not plan.specials or any(s.body for s in plan.specials)
