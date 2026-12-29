import pytest

from newsletter_shared.grounding import check_report, missing_numbers

GOOD_HDR = "> **今日頭條：** 測試\n<!-- subject: s -->\n\n## 焦點\n\n"


def test_grounding_passes_for_verified_numbers_and_unit_conversion():
    uid = "a" * 16
    curated = {
        "items": [{
            "uid": uid,
            "title": "NVIDIA raises $1.5B for 2nm chips",
            "url": "https://example.com/nv",
            "summary": "Performance grew 42% over previous generation.",
            "fulltext": "The company announced $1.5B investment and 42% throughput gain.",
        }],
    }
    md = (
        f"{GOOD_HDR}"
        f"- [NVIDIA 募資 15億美元並提升 42% 效能](https://example.com/nv)（Example）\n"
        f"<!-- mark:    uid={uid} -->\n"
    )
    res = check_report(md, curated)
    assert res["errors"] == []
    assert res["warnings"] == []


def test_grounding_catches_unknown_uid_bad_url_and_hallucinated_number():
    uid = "a" * 16
    bad_uid = "b" * 16
    curated = {
        "items": [{
            "uid": uid,
            "title": "Startup launches model",
            "url": "https://example.com/real",
            "summary": "Speed increased 15%.",
        }],
    }
    md = (
        f"{GOOD_HDR}"
        f"- [新創模型速度提升 99%，募資 $8.7B](https://hallucinated.invalid/fake)（Example）\n"
        f"<!-- mark:    uid={uid} -->\n"
        f"- 幽靈項目\n"
        f"<!-- mark:    uid={bad_uid} -->\n"
    )
    res = check_report(md, curated)
    assert res["unknown_uids"] == [bad_uid]
    assert len(res["url_mismatches"]) == 1
    assert any("99%" in u["phrase"] for u in res["ungrounded_numbers"])
    assert any("$8.7B" in u["phrase"] for u in res["ungrounded_numbers"])
    assert len(res["errors"]) == 2
    assert len(res["warnings"]) == 1


@pytest.mark.parametrize("report, source, ok", [
    ("396億盧比", "about 396 billion rupees", False), ("3,960億盧比", "about 396 billion rupees", True),
    ("1億6,180萬美元", "$161.8 million", True), ("1.62億美元", "$161.8 million", True), ("16.2億美元", "$161.8 million", False),
    ("2.5萬美元", "$25,000 per week", True), ("30億美元", "$3 to 4 billion", True), ("兩成", "x", True), ("30%", "占三成", True),
    ("4倍", "roughly four times", True), ("5,000萬畫素", "50-megapixel", True), ("12.8T、8%", "速率 12.8T", False),
    ("近400億元", "396億元", True), ("3.3%", "3.4%", False), ("120萬", "$1.2m", True), ("510萬美元", "$510 million", False)])
def test_numbers_keep_their_unit(report, source, ok):
    assert (missing_numbers(report, [{"fulltext": source}]) == []) is ok


def test_every_bullet_of_a_story_is_checked():
    uid = "a" * 16
    curated = {"items": [{"uid": uid, "url": "https://a.example/1", "fulltext": "up 12%"}]}
    md = (f"{GOOD_HDR}- 漲了 77%（[A](https://a.example/1)）\n- 前因 5%（[舊](https://old.example/1)）\n- 漲了 12%\n<!-- mark:    uid={uid} -->\n")
    past = {"events": [{"url": "https://old.example/1", "summary": "5%"}]}
    assert [n["phrase"] for n in check_report(md, curated, past)["ungrounded_numbers"]] == ["77%"]
