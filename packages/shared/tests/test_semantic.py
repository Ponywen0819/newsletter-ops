from datetime import datetime, timezone

from newsletter_shared import semantic


ALIASES = {
    "輝達": ("nvidia", "NVIDIA"),
    "nvidia": ("nvidia", "NVIDIA"),
    "nvda": ("nvidia", "NVIDIA"),
    "台積電": ("tsmc", "TSMC"),
    "tsmc": ("tsmc", "TSMC"),
}


def test_bilingual_entity_matching():
    picked = [{"uid": "p1", "source": "Reuters", "url": "https://r/1",
               "title": "NVIDIA unveils Blackwell Ultra GPU with TSMC 2nm", "summary": "New AI chips ship soon"}]
    pool = [
        {"uid": "c1", "source": "經濟日報", "url": "https://u/1",
         "title": "輝達發表 Blackwell Ultra GPU 採台積電 2nm 製程", "summary": "新款 AI 晶片亮相"},
        {"uid": "c2", "source": "BBC", "url": "https://b/1",
         "title": "European central bank holds interest rates steady", "summary": "Inflation slows"},
    ]
    matches = semantic.match_pool_to_picked(picked, pool, threshold=0.45, aliases=ALIASES)
    assert len(matches) == 1
    assert matches[0][0] == "p1" and matches[0][1]["uid"] == "c1"


def test_prioritize_pool_keeps_semantically_related_items():
    picked = [{"uid": "p1", "source": "A", "url": "https://a/1",
               "title": "NVIDIA CUDA compiler open sourced", "summary": "GPU compiler"}]
    unrelated = [{"uid": f"u{i}", "source": "B", "url": f"https://b/{i}",
                  "title": f"Unrelated finance news {i}", "summary": "markets"} for i in range(10)]
    related = {"uid": "rel", "source": "C", "url": "https://c/1",
               "title": "輝達釋出 CUDA compiler 工具鏈", "summary": "GPU 編譯器開源"}
    chosen = semantic.prioritize_pool(picked, [*unrelated, related], limit=4, aliases=ALIASES)
    assert any(i["uid"] == "rel" for i in chosen)
    assert len(chosen) == 4


def test_preference_profile_and_boost():
    now = datetime(2026, 12, 27, tzinfo=timezone.utc)
    rows = {
        f"p{i}": {"uid": f"p{i}", "mark": "+", "collected_at": now.isoformat(),
                  "title": "NVIDIA TensorRT quantization for edge inference", "matched_keywords": ["quantization"]}
        for i in range(6)
    }
    rows.update({
        f"n{i}": {"uid": f"n{i}", "mark": "-", "collected_at": now.isoformat(),
                  "title": "Celebrity gossip movie box office weekend", "matched_keywords": ["movie"]}
        for i in range(6)
    })
    profile = semantic.build_profile(rows, aliases=ALIASES, now=now)
    good = {"title": "輝達推出新款 TensorRT quantization 工具", "summary": "edge inference"}
    bad = {"title": "Hollywood movie box office celebrity gossip", "summary": ""}
    b_good = semantic.preference_boost(profile, good, strength=0.15, aliases=ALIASES)
    b_bad = semantic.preference_boost(profile, bad, strength=0.15, aliases=ALIASES)
    assert b_good > 1.02
    assert b_bad < 0.98


def test_interest_drift_suggests_and_flags_noise():
    rows = {
        f"p{i}": {"uid": f"p{i}", "mark": "+", "title": "vLLM tensor parallelism speedup", "matched_keywords": []}
        for i in range(4)
    }
    rows.update({
        f"n{i}": {"uid": f"n{i}", "mark": "-", "title": "Crypto token launch hype", "matched_keywords": ["crypto"]}
        for i in range(4)
    })
    cfg = {"keywords": {"boost_high": ["crypto"], "boost_mid": [], "boost_low": []}}
    drift = semantic.interest_drift(rows, cfg, aliases=ALIASES, min_hits=3)
    assert any(s["term"] == "vllm" for s in drift["suggest_boost"])
    assert any(n["keyword"] == "crypto" for n in drift["noisy_keywords"])
