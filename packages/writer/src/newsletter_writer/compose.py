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
        return {"title": clean(note.get("title")) or item.get("title", ""), "line": clean(note.get("line")) or clean(summary)[:80],
                "points": points or [summary], "org": clean(note.get("org")), "suspicious": note.get("suspicious") is True}


@dataclass
class Special:
    title: str
    uids: list[str]            # 收錄與候補：要寫 mark 的
    coverage: list[str]
    angle: str
    links: dict[int, str] = field(default_factory=dict)  # 另一篇在 plan.specials 的位置 → 關聯
    body: dict | None = None


@dataclass
class Plan:
    headline: dict
    specials: list[Special]
    papers: list[str]
    extras: list[str]


def clean(text: object) -> str:
    """模型給的文字收成一行繁體字，去掉註解、連結與網址：報告裡的連結只能由程式放。"""
    s = LINK.sub(r"\1", to_hant(str(text or "")))
    return " ".join(URL.sub("", re.sub(r"<!--|-->", "", s)).split())


def is_paper(item: dict) -> bool:
    return str(item.get("source", "")).startswith("arXiv")


def unbracket(text: str) -> str:
    return re.sub(r"[\[\]]", "", text)


def outlet(item: dict) -> str:
    """媒體名：去掉來源設定裡的「搜尋：」與版別（BBC World → BBC）。"""
    return re.sub(r" (World|Economy)$", "", unbracket(str(item.get("source") or "來源")).removeprefix("搜尋：").strip())


def link(label: str, url: str) -> str:
    return f"[{unbracket(label)}]({url})"


def _side_file(root: Path, folder: str, stamp: str, key: str) -> list | None:
    """data/<folder>/<date>.json 的 key；那一步失敗就沒有這個檔。"""
    try:
        return json.loads((root / "data" / folder / f"{stamp}.json").read_text(encoding="utf-8"))[key]
    except (OSError, ValueError, KeyError):
        return None


def load(root: Path, stamp: str, curated: dict, notes: dict[str, dict]) -> Material:
    items = {i["uid"]: i for i in curated["items"]}
    covers = {c["uid"]: c for s in curated.get("stories") or [] for c in s.get("coverage") or []}
    # 知識圖譜併過、帶前因的分組；沒有就用 collect 的
    groups = _side_file(root, "stories", stamp, "stories") or curated.get("stories") or []
    try:
        interests = (root / "config" / "interests.md").read_text(encoding="utf-8")
    except OSError:
        interests = ""
    return Material(
        stamp=stamp, curated=curated, corrections=_side_file(root, "kg", stamp, "corrections") or [], items=items,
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
        "papers": [{**brief(u), "org": m.note(u)["org"], "venue": m.items[u].get("venue")} for u in papers],
    }


def _plan(m: Material, reply: dict) -> Plan:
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
        a, b, why = position.get(ln.get("a")), position.get(ln.get("b")), clean(ln.get("why"))
        if a is not None and b is not None and a != b and why:
            specials[a].links[b] = specials[b].links[a] = why
    papers = [u for u in dict.fromkeys(reply.get("papers") or []) if u in m.items and is_paper(m.items[u])]
    extras = [u for u in dict.fromkeys(reply.get("extras") or []) if u in m.near and u not in used]
    return Plan(headline, specials, papers[:MAX_PAPERS], extras)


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
    seen: set[str] = set()
    past = []
    for p in sorted((p for g in m.groups if mine & {*g["uids"], *g["coverage"]} for p in g["past"]),
                    key=lambda p: p.get("date", "")):
        if p.get("url") and p["url"] not in seen:
            seen.add(p["url"])
            past.append({"n": number(p), "source": outlet(p), "date": p.get("date"), "summary": p.get("summary"),
                         "kind": p.get("kind"), "status": p.get("status"), "outlets": p.get("sources")})
    related = [{"id": i, "title": plan.specials[i].title, "why": why,
                "sources": [{"n": number(m.get(u)), "source": outlet(m.get(u)), "points": m.note(u)["points"]}
                            for u in plan.specials[i].uids]} for i, why in special.links.items()]
    return {"interests": m.interests, "title": special.title, "angle": special.angle,
            "sources": sources, "past": past, "related": related}, refs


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
    return REFS.sub(sub, LATE_REFS.sub(r"\2\1", text))


def write_special(m: Material, plan: Plan, special: Special, ask: Ask) -> dict:
    payload, refs = _sources(m, special, plan)
    corpus = [*refs, *({"summary": " ".join(m.note(u)["points"])} for i in special.links for u in plan.specials[i].uids)]

    def accept(reply: dict) -> tuple[dict, str | None]:
        intro = clean(reply["intro"])
        bullets = [(clean(b["label"]).rstrip("：:"), clean(b["text"])) for b in reply["bullets"] if clean(b.get("text"))]
        relations = {r["id"]: clean(r["text"]) for r in reply.get("relations") or [] if r.get("id") in special.links}
        if not intro or len(bullets) < 2:
            raise ValueError("缺導言，或重點不到兩個")
        text = " ".join([intro, *(t for _, t in bullets), *relations.values()])
        problems = []
        if long := [label for label, t in bullets if len(re.sub(_REF, "", t)) > MAX_BULLET]:
            problems.append(f"這幾個 bullet 太長，刪到 120 字內：{'、'.join(long)}")
        if bare := [label for label, t in bullets if not re.search(_REF, t)]:
            problems.append(f"這幾個 bullet 沒有出處：{'、'.join(bare)}")
        if lost := grounding.missing_numbers(re.sub(_REF, "", text), corpus):
            problems.append(f"這些數字在材料裡找不到：{'、'.join(lost[:5])}")
        return ({"intro": cite(intro, []), "bullets": [(label, sentence(cite(t, refs))) for label, t in bullets],
                 "relations": {i: cite(t, refs) for i, t in relations.items() if t}}, "；".join(problems) or None)

    return _retry(ask, _prompt("story.md", payload), "write_story", accept)


def write_paper(m: Material, uid: str, ask: Ask) -> dict:
    item = m.items[uid]
    payload = {"interests": m.interests, "title": item.get("title", ""),
               "text": "\n".join(str(item.get(k) or "") for k in ("summary", "fulltext"))}

    def accept(reply: dict) -> tuple[dict, str | None]:
        row = {k: clean(reply.get(k)) for k in ("problem", "method", "result", "why", "org")}
        if not row["problem"] or not row["method"]:
            raise ValueError("缺 problem 或 method")
        text = " ".join(row.values())
        lost = grounding.missing_numbers(text, [item])
        return row, f"這些數字在原文裡找不到：{'、'.join(lost[:5])}" if lost else None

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


def _corrections(m: Material) -> list[str]:
    lines = []
    for c in m.corrections:
        day = date.fromisoformat(c["date"])
        verdict = "後來有不同說法" if c.get("status") == "disputed" else "已被撤回或推翻"
        today = f"；見今天的〈{m.note(c['by_uid'])['title']}〉" if c.get("by_uid") in {**m.items, **m.near, **m.covers} else ""
        lines.append(f"- {day.month}/{day.day} 報導的「{clean(c['summary']).rstrip('。')}」，{verdict}（{link('原報導', c['url'])}）{today}。")
    return ["## 更正", "", *lines, ""] if lines else []


def _special(special: Special, titles: dict[int, str], url: str) -> list[str]:
    body = special.body
    out = [f"**{link(special.title, url)}**", "", body["intro"], ""]
    out += [f"- {label}：{text}" for label, text in body["bullets"]]
    for i, why in special.links.items():
        if i in titles:  # 另一篇沒寫出來就不提
            out.append(f"- 關聯：{(body['relations'].get(i) or why).rstrip('。')}（見〈{titles[i]}〉）。")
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
    out += [f"專題〈{title}〉沒寫成，相關新聞放在「其餘收錄」" for title in failed]
    return ["## 本期備註", "", *(f"- {clean(line)}" for line in out), ""] if out else []


def assemble(m: Material, plan: Plan, papers: dict[str, dict]) -> str:
    titles = {i: s.title for i, s in enumerate(plan.specials) if s.body}
    done = [s for s in plan.specials if s.body]
    used = {u for s in done for u in s.uids} | set(papers)
    lost = [u for s in plan.specials if not s.body for u in s.uids]
    rest = [u for u in dict.fromkeys([*m.items, *plan.extras, *lost]) if u not in used]
    head = m.get(plan.headline["uid"])
    out = [f"# 每日晨間簡報 {m.stamp}", "", f"<!-- subject: {plan.headline['subject']} -->", "",
           f"> **今日頭條：** {plan.headline['text']}（{link(outlet(head), head['url'])}）。", ""]
    out += _corrections(m)
    if done:
        out += ["## 專題報導", ""]
        for s in done:
            out += _special(s, titles, m.get(s.uids[0])["url"])
    if papers:
        out += ["## 機器學習與 Agent 論文", ""]
        for uid, body in papers.items():
            out += _paper(m, uid, body)
    out += _rest(m, rest)
    out += _remarks(m, [s.title for s in plan.specials if not s.body])
    return "\n".join(out).rstrip() + "\n"


def compose(root: Path, stamp: str, curated: dict, notes: dict[str, dict], ask: Ask) -> str:
    m = load(root, stamp, curated, notes)
    plan = _retry(ask, _prompt("select.md", _select_payload(m)), "write_select", lambda r: (_plan(m, r), None))
    print(f"[writer] 選題：{len(plan.specials)} 篇專題、{len(plan.papers)} 篇論文", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=PARALLEL_ASKS) as pool:
        bodies = [pool.submit(_soft, lambda s=s: write_special(m, plan, s, ask), s.title) for s in plan.specials]
        pages = {u: pool.submit(_soft, lambda u=u: write_paper(m, u, ask), m.items[u].get("title", "")) for u in plan.papers}
        for special, job in zip(plan.specials, bodies, strict=True):
            special.body = job.result()
        papers = {u: body for u, job in pages.items() if (body := job.result())}
    return assemble(m, plan, papers)
