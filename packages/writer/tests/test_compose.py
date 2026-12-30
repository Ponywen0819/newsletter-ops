import json

import pytest

from newsletter_llm import runner
from newsletter_shared import grounding
from newsletter_shared.report_data import parse_report, uids_of
from newsletter_writer import compose
from newsletter_writer.hant import to_hant

A, B, C, D, P, N = (x * 16 for x in "abcdef")
STAMP = "2026-01-02"


def item(uid, title, source, topic="world", **kw):
    return {"uid": uid, "title": title, "source": source, "topic": topic, "url": f"https://{uid[:3]}.example/x",
            "summary": f"{title} 摘要", "fulltext": f"{title} 原文，漲了 12%。", "rank": 1, **kw}


CURATED = {
    "items": [item(A, "甲", "BBC"), item(B, "乙", "CNBC", "economy"), item(C, "丙", "iThome", "taiwan-tech"),
              item(P, "Paper", "arXiv cs.LG", "ai-research", venue={"status": "main", "label": "已被 NeurIPS 2026 接受"})],
    "near_misses": [item(N, "候補", "NPR", origin="search")],
    "stories": [{"uids": [A], "coverage": [item(D, "甲的別家報導", "Guardian")]}],
    "errors": ["Nature: RuntimeError: GET failed: https://n: HTTP Error 503: down"],
    "stats": {"dropped_by_quota": {"world": 86, "science": 2}},
}
SELECT = {"headline": {"uid": A, "text": "大事。", "subject": "大事"},
          "specials": [{"title": "專題一", "uids": [A, D, "0" * 16], "angle": "x"}, {"title": "專題二", "uids": [B, A], "angle": "y"}],
          "links": [{"a": 1, "b": 2, "why": "同一筆資金"}, {"a": 1, "b": C, "why": "供應鏈"}], "papers": [P, A], "extras": [N]}
STORY = {"intro": "導言", "bullets": [{"label": "最新進展", "text": "漲了 12%[#1][#2]。"}, {"label": "為何重要", "text": "影響大 [#1]。"}]}
PAPER = {"problem": "p", "method": "m", "result": "r", "why": "w", "org": "MIT"}


@pytest.fixture
def root(tmp_path, monkeypatch):
    for name in ("select.md", "story.md", "check.md", "paper.md"):
        (tmp_path / name).write_text(name, encoding="utf-8")
    monkeypatch.setattr(compose, "PROMPT_DIR", tmp_path)
    return tmp_path


def fake(**replies):
    """stage → 回覆、例外，或 (payload, 第幾次) → 回覆 的函式。"""
    calls: list[str] = []

    def ask(prompt, stage):
        calls.append(stage)
        reply = {"write_select": SELECT, "write_story": STORY, "write_check": {"problems": []}, "write_paper": PAPER, **replies}[stage]
        if callable(reply):
            reply = reply(json.loads(prompt.split("\n")[1]), prompt)
        if isinstance(reply, Exception):
            raise reply
        return reply
    ask.calls = calls
    return ask


def test_report(root):
    """每則剛好出現一次、出處由程式換成連結、兩篇都有關聯；沒有筆記時用標題與摘要。"""
    md, _ = compose.compose(root, STAMP, CURATED, {}, fake())
    report = parse_report(md)
    assert report["subject"] == "大事" and "大事（BBC）" in report["headline"]
    assert sorted(uids_of(report)) == sorted([A, B, C, P, N])
    assert f"漲了 12%（[BBC](https://{A[:3]}.example/x)、[Guardian](https://{D[:3]}.example/x)）。" in md
    assert "- 關聯：同一筆資金（見〈專題二〉）。" in md and "- 關聯：同一筆資金（見〈專題一〉）。" in md
    assert "- 關聯：供應鏈（見其餘收錄的〈丙〉）。" in md
    assert "來源評級：已被 NeurIPS 2026 接受" in md
    assert "**（搜尋補充） — " in md
    assert "Nature 抓取失敗（HTTP Error 503: down）" in md and "world 86 則" in md and "science" not in md
    assert not grounding.check_report(md, CURATED)["errors"]


def test_story_reads_whole_text_and_related(root):
    seen = []
    compose.compose(root, STAMP, CURATED, {}, fake(write_story=lambda payload, _: seen.append(payload) or STORY))
    first = next(p for p in seen if p["title"] == "專題一")
    assert [s["text"] for s in first["sources"]] == ["甲 原文，漲了 12%。", "甲的別家報導 原文，漲了 12%。"]
    assert first["related"][0]["title"] == "專題二" and first["related"][0]["sources"][0]["n"] == 3


def test_failed_story_goes_to_rest(root):
    """一篇寫不出來：它的新聞改放其餘收錄，另一篇也不提關聯。"""
    def story(payload, _):
        return ValueError("壞掉") if payload["title"] == "專題一" else STORY
    md, _ = compose.compose(root, STAMP, CURATED, {}, fake(write_story=story))
    assert sorted(uids_of(parse_report(md))) == sorted([A, B, C, P, N])
    assert "關聯" not in md and "專題〈專題一〉沒寫成" in md


def test_problem_is_sent_back(root):
    """數字對不上就帶著問題重問一次。"""
    bad = {**STORY, "bullets": [{"label": "最新進展", "text": "漲了 77%[#1]。"}, {"label": "為何重要", "text": "沒有出處"}]}
    prompts = []

    def story(payload, prompt):
        prompts.append(prompt)
        return STORY if "上一版的問題" in prompt else bad
    md, _ = compose.compose(root, STAMP, CURATED, {}, fake(write_story=story))
    assert "77%" not in md and any("77%" in p and "為何重要" in p for p in prompts)


def test_unsupported_sentences_are_left_out(root):
    """兩次都改不好：沒有真出處、數字單位錯的句子不寫，不會照登。"""
    bad = {**STORY, "bullets": [*STORY["bullets"], {"label": "影響", "text": "漲了 12 億[#1]。"}, {"label": "後續", "text": "編號不存在[#9]。"}]}
    md, complete = compose.compose(root, STAMP, CURATED, {}, fake(write_story=bad))
    assert complete and "漲了 12%" in md and "12 億" not in md and "編號不存在" not in md


def test_story_can_fix_title_headline_and_drop_link(root):
    """讀過全文的那一步可以改標題、逐句標頭條出處；有一邊說沒有具體關聯，兩邊都不寫。"""
    def story(payload, _):
        if payload["title"] == "專題二":
            return {**STORY, "relations": [{"id": 0, "text": ""}]}
        assert payload["headline"]
        return {**STORY, "title": "改過的標題", "headline": "甲漲了 12%[#1][#2]"}
    md, _ = compose.compose(root, STAMP, CURATED, {}, fake(write_story=story))
    assert "**[改過的標題](" in md and "同一筆資金" not in md
    assert f"今日頭條：** 甲漲了 12%（[BBC](https://{A[:3]}.example/x)、[Guardian](https://{D[:3]}.example/x)）。" in md


def test_check_fixes_need_a_quote(root):
    """查核：引句在原文裡的才改；改不了的句子拿掉；引句是編的不理。"""
    story = {**STORY, "bullets": [*STORY["bullets"], {"label": "各方說法", "text": "甲否認[#1]。"}]}
    quote = "甲的別家報導 原文，漲了 12%。"
    select = {**SELECT, "specials": SELECT["specials"][:1], "links": []}
    problems = [{"id": "b0", "quote": quote, "fixed": "- 最新進展：某人說漲了 12%[#1]。"}, {"id": "b2", "quote": quote, "fixed": ""},
                {"id": "b1", "quote": "this is not in the article", "fixed": "亂改[#1]。"}, {"id": "intro", "quote": quote, "fixed": "新導言[#1]"}]
    md, _ = compose.compose(root, STAMP, CURATED, {}, fake(write_select=select, write_story=story, write_check={"problems": problems}))
    assert "- 最新進展：某人說漲了 12%" in md and "甲否認" not in md and "亂改" not in md and "影響大" in md and "\n新導言\n" in md
    md, complete = compose.compose(root, STAMP, CURATED, {}, fake(write_check=ValueError("壞掉")))
    assert complete and "漲了 12%" in md


def test_all_stories_failed_is_incomplete(root):
    md, complete = compose.compose(root, STAMP, CURATED, {}, fake(write_story=ValueError("壞掉")))
    assert not complete and "專題報導" not in md and "4 則沒有讀完全文" in md


def test_background_keeps_each_event_and_date(root):
    """同一篇舊報導的兩個事件都給模型、共用編號；今天的短訊不算前情。"""
    (root / "data" / "stories").mkdir(parents=True)
    past = [{"date": d, "url": u, "summary": t, "source": "NPR", "kind": "same", "status": k}
            for d, u, t, k in (("2025-12-30", "https://old", "一", "active"), ("2025-12-30", "https://old", "二", "invalid"), (STAMP, "https://new", "三", "active"))]
    (root / "data" / "stories" / f"{STAMP}.json").write_text(json.dumps({"stories": [{"uids": [A], "past": past}]}), encoding="utf-8")
    seen = []
    compose.compose(root, STAMP, CURATED, {}, fake(write_story=lambda payload, _: seen.append(payload) or STORY))
    first = next(p for p in seen if p["title"] == "專題一")
    assert [(p["summary"], p["status"]) for p in first["past"]] == [("一", "active"), ("二", "invalid")]
    assert all(p["reported"] < STAMP for p in first["past"])
    assert len({p["n"] for p in first["past"]}) == 1 and [p["summary"] for p in first["also_today"]] == ["三"]


def test_fatal_errors_propagate(root):
    with pytest.raises(runner.LLMError):
        compose.compose(root, STAMP, CURATED, {}, fake(write_story=runner.LLMError(runner.EXIT_QUOTA, "x")))
    ask = fake(write_select={"headline": {"uid": "0" * 16, "text": "x", "subject": "x"}})
    with pytest.raises(ValueError):
        compose.compose(root, STAMP, CURATED, {}, ask)
    assert ask.calls == ["write_select", "write_select"]


def test_model_cannot_add_links_or_comments():
    refs = [{"source": "A", "url": "https://a"}]
    assert compose.clean("看 [這裡](https://evil) https://evil/x <!-- mark -->\n第二行") == "看 這裡 mark 第二行"
    assert compose.cite("事實（[#1]），另一句 [#9]。", refs) == "事實（[A](https://a)），另一句。"
    assert compose.cite("事實。[#1] 下一句。", refs) == "事實（[A](https://a)）。下一句。"


def test_to_hant():
    assert to_hant("关系、星系") == "關係、星系"
    assert to_hant("对关心的这波启动、什么机构，皇后在后里") == "對關心的這波啟動、什麼機構，皇后在后里"


def test_corrections(root):
    (root / "data" / "kg").mkdir(parents=True)
    (root / "data" / "kg" / f"{STAMP}.json").write_text(json.dumps({"corrections": [
        {"date": "2025-12-28", "summary": "Acme 收購 Beta。", "url": "https://old", "status": "invalid", "by_uid": B, "by_url": "https://new", "by_source": "NPR", "evidence": "Beta denied"},
        {"date": "2025-12-28", "summary": "看不出改了什麼", "url": "https://old2", "status": "disputed", "by_uid": B}]}), encoding="utf-8")
    select = {**SELECT, "corrections": [{"id": 0, "text": "Beta 否認"}, {"id": 1, "text": ""}]}
    md, _ = compose.compose(root, STAMP, CURATED, {}, fake(write_select=select))
    assert "看不出" not in md
    assert "- 12/28 報導的「Acme 收購 Beta」，已有更新：Beta 否認（[原報導](https://old)、[NPR](https://new)）；見今天的〈乙〉。" in md
