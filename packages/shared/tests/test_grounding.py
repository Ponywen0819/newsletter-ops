from newsletter_shared.grounding import check_report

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
