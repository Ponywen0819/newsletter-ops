"""追問的核心 answer()：驗證輸入、組 prompt、事件、紀錄、每日上限。agent 換成假的，不呼叫 Claude。"""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from newsletter_ask import ask
from newsletter_shared import asks

TPE = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 2, 9, 30, tzinfo=TPE)
DATE = "2026-12-02"
UID, OTHER = "0123456789abcdef", "fedcba9876543210"


@pytest.fixture
def root(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "config.json").write_text(
        json.dumps({"timezone": "Asia/Taipei", "ask": {"daily_limit": 3}}), encoding="utf-8")
    (tmp_path / "data" / "curated").mkdir(parents=True)
    curated = {"items": [
        {"uid": UID, "title": "某公司發表 HBM4", "url": "https://a.example/hbm4", "source": "A 報", "topic": "semiconductor",
         "published": "2026-12-01T10:00:00+00:00", "summary": "摘要一", "fulltext": "原文提到頻寬翻倍"},
        {"uid": OTHER, "title": "無關的新聞", "url": "https://b.example/x", "source": "B 報", "topic": "world",
         "summary": "摘要二", "fulltext": "不該出現"},
    ]}
    (tmp_path / "data" / "curated" / f"{DATE}.json").write_text(json.dumps(curated, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / f"{DATE}.md").write_text("# 晨報\n", encoding="utf-8")
    return tmp_path


class FakeAgent:
    def __init__(self, result: ask.AgentResult, events: list[dict] | None = None):
        self.result, self.events, self.prompts = result, events or [], []

    def __call__(self, prompt, emit):
        self.prompts.append(prompt)
        for e in self.events:
            emit(e)
        return self.result


def run(root, raw, agent, limit=None):
    events: list[dict] = []
    code = ask.answer(raw, events.append, root=root, agent=agent, now=NOW, limit=limit)
    return code, events


def test_ok_flow(root):
    agent = FakeAgent(ask.AgentResult("HBM 是高頻寬記憶體，見 [報導](https://a.example/hbm4)。", usd=0.01),
                      [{"type": "status", "text": "搜尋：HBM4"}, {"type": "text", "text": "草稿"}])
    code, events = run(root, {"question": " HBM 是什麼？ ", "quote": "HBM4", "uids": [UID], "date": DATE}, agent)
    assert code == 0
    assert [e["type"] for e in events] == ["start", "status", "text", "done"]
    done = events[-1]
    assert done["id"] == events[0]["id"] and done["answer"].startswith("HBM 是")
    assert done["blocks"][0]["type"] == "paragraph"
    assert done["sources"] == [{"title": "報導", "url": "https://a.example/hbm4"}]

    [rec] = asks.read(root)
    assert rec["id"] == done["id"] and rec["status"] == "ok" and rec["question"] == "HBM 是什麼？"
    assert rec["quote"] == "HBM4" and rec["uids"] == [UID] and rec["date"] == DATE
    assert rec["answer"] == done["answer"] and rec["usd"] == 0.01
    assert rec["topics"] == ["semiconductor"]
    assert datetime.fromisoformat(rec["at"]) == NOW


def test_prompt_has_question_quote_and_selected_items_only(root):
    agent = FakeAgent(ask.AgentResult("答"))
    run(root, {"question": "頻寬多少", "quote": "選到的句子", "uids": [UID], "date": DATE}, agent)
    [prompt] = agent.prompts
    for text in ("頻寬多少", "選到的句子", "某公司發表 HBM4", "原文提到頻寬翻倍", "https://a.example/hbm4", f"reports/{DATE}.md"):
        assert text in prompt
    assert "不該出現" not in prompt


def test_without_date_or_uids(root):
    agent = FakeAgent(ask.AgentResult("答"))
    code, _ = run(root, {"question": "今天有什麼大事"}, agent)
    assert code == 0 and "今天有什麼大事" in agent.prompts[0]
    [rec] = asks.read(root)
    assert rec["date"] is None and rec["uids"] == [] and rec["quote"] == "" and rec["topics"] == []


def test_missing_curated_is_fine(root):
    agent = FakeAgent(ask.AgentResult("答"))
    code, _ = run(root, {"question": "q", "uids": [UID], "date": "2026-11-01"}, agent)
    assert code == 0


@pytest.mark.parametrize("raw", [
    {},
    {"question": "   "},
    {"question": 1},
    {"question": "x" * 1001},
    {"question": "q", "quote": "x" * 2001},
    {"question": "q", "uids": ["not-a-uid"]},
    {"question": "q", "uids": [UID] * 11},
    {"question": "q", "date": "2026/12/02"},
    {"question": "q", "date": "../../etc"},
])
def test_invalid(root, raw):
    agent = FakeAgent(ask.AgentResult("答"))
    code, events = run(root, raw, agent)
    assert code == 2
    assert events[-1]["type"] == "error" and events[-1]["kind"] == "invalid" and events[-1]["message"]
    assert agent.prompts == [] and asks.read(root) == []


def test_validate_normalizes():
    assert ask.validate({"question": " q ", "date": DATE}) == {"question": "q", "quote": "", "uids": [], "date": DATE}
    with pytest.raises(ValueError):
        ask.validate({"question": ""})


@pytest.mark.parametrize("kind,code", [("auth", 5), ("quota", 6), ("failed", 1)])
def test_agent_failure_is_recorded(root, kind, code):
    agent = FakeAgent(ask.AgentResult(None, error=(kind, "出錯了")))
    got, events = run(root, {"question": "q", "date": DATE}, agent)
    assert got == code
    assert events[0]["type"] == "start"
    assert events[-1] == {"type": "error", "kind": kind, "message": "出錯了"}
    [rec] = asks.read(root)
    assert rec["status"] == "error" and rec["kind"] == kind and rec["answer"] == ""


def test_daily_limit(root):
    asks.append(root, {"id": "old", "at": "2026-12-01T23:59:00+08:00", "status": "ok"})  # 昨天的不算
    for i in range(3):
        asks.append(root, {"id": f"t{i}", "at": f"2026-12-02T0{i}:00:00+08:00", "status": "ok" if i else "error"})
    agent = FakeAgent(ask.AgentResult("答"))
    code, events = run(root, {"question": "q"}, agent)
    assert code == 3
    assert events[-1]["type"] == "error" and events[-1]["kind"] == "limit" and "3" in events[-1]["message"]
    assert agent.prompts == [] and len(asks.read(root)) == 4


def test_limit_argument_overrides_config(root):
    agent = FakeAgent(ask.AgentResult("答"))
    assert run(root, {"question": "q"}, agent, limit=1)[0] == 0
    assert run(root, {"question": "q"}, agent, limit=1)[0] == 3


def test_tool_event(root):
    assert ask.tool_event("WebSearch", {"query": "HBM4 規格"}, root) == {"type": "status", "text": "搜尋：HBM4 規格"}
    assert ask.tool_event("WebFetch", {"url": "https://a.example/x", "prompt": "p"}, root) == {"type": "status", "text": "讀取網頁：https://a.example/x"}
    got = ask.tool_event("Read", {"file_path": str(root / "data" / "curated" / f"{DATE}.json")}, root)
    assert got == {"type": "status", "text": f"查閱：data/curated/{DATE}.json"}
    assert ask.tool_event("Other", {}, root) is None


def test_read_file_sandbox_and_no_hermes_file_toolset(root):
    """ask 的 Read 走沙盒自訂工具，絕不開啟 Hermes file toolset（不暴露 write_file／patch），且擋 .env／state/。"""
    from newsletter_llm import hermes_backend as hb

    toolsets, unresolved = hb._toolsets_for(ask.TOOLS, frozenset({"web_fetch", "read_file"}), ask.SYSTEM_PROMPT)
    assert "file" not in toolsets and unresolved == []
    (root / ".env").write_text("API_KEY=secret", encoding="utf-8")
    rf = ask._read_file_tool(root)["handler"]
    assert "# 晨報" in rf({"file_path": f"reports/{DATE}.md"})
    assert "只允許讀取" in rf({"file_path": ".env"})
    assert "只允許讀取" in rf({"file_path": "config/config.json"})
    assert "只允許讀取" in rf({"file_path": "../.env"})
