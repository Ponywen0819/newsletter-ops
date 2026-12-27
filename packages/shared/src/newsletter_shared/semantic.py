"""輕量跨語言語意向量、預分群與動態回饋偏好學習（零重型 ML 依賴）。

collect（curate／cluster）與 web-server（回饋統計裡的興趣漂移建議）共用。
特點：
  - 內建多語系稀疏向量（英文詞彙＋CJK 二／三元字組＋entity_aliases.json 跨語言正名實體維度），
    讓「輝達發表新 GPU」與「NVIDIA launches new GPU」即使跨語言也有高餘弦相似度。
  - 若設定 NEWSLETTER_EMBEDDING_URL（OpenAI 相容 /v1/embeddings），自動使用外部 embedding 模型，
    不可達或未設定時無縫退回內建稀疏向量。
  - 依近 90 天 feedback.jsonl（半衰期 30 天時間衰減）建立 Rocchio 偏好向量，平滑調整 rank 並產出
    「建議新增 boost 關鍵字」與「高噪音關鍵字」清單。
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from newsletter_shared import feedback, kg_store

EN_WORD_RE = re.compile(r"[a-z][a-z0-9_+-]{1,30}")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "will", "have",
    "has", "had", "not", "but", "its", "can", "all", "new", "more", "about", "after", "into",
    "over", "out", "how", "why", "what", "who", "when", "where", "says", "said", "report",
    "reports", "news", "today", "now", "one", "two", "first", "next", "make", "using", "via",
    "use", "used", "also", "than", "their", "they", "you", "your", "our", "may", "most",
})
ENTITY_WEIGHT = 2.5


def load_aliases(root: Path) -> dict[str, tuple[str, str]]:
    """讀 config/entity_aliases.json，加上正名本身對映（讓「nvidia」與「輝達」都命中 ent:nvidia）。"""
    path = root / "config" / "entity_aliases.json"
    base = kg_store.load_alias_file(path)
    out = dict(base)
    for ckey, cname in base.values():
        out.setdefault(ckey, (ckey, cname))
    return out


def featurize(text: str, aliases: dict[str, tuple[str, str]] | None = None) -> dict[str, float]:
    """文字 → 加權特徵向量（英文詞彙＋CJK 2/3-gram＋跨語言正名實體）。"""
    lower = (text or "").lower()
    feats: dict[str, float] = {}
    for w in EN_WORD_RE.findall(lower):
        if w not in STOPWORDS:
            feats[f"w:{w}"] = feats.get(f"w:{w}", 0.0) + 1.0
    for run in CJK_RUN_RE.findall(text or ""):
        for n in (2, 3):
            for i in range(len(run) - n + 1):
                gram = run[i:i + n]
                feats[f"c:{gram}"] = feats.get(f"c:{gram}", 0.0) + 0.8
    if aliases:
        norm_text = kg_store.norm(text or "")
        matched_entities: set[str] = set()
        for akey, (ckey, _) in aliases.items():
            if len(akey) >= 2 and akey in norm_text:
                matched_entities.add(ckey)
        for ckey in matched_entities:
            feats[f"ent:{ckey}"] = ENTITY_WEIGHT
    return feats


def normalize(vec: dict[str, float]) -> dict[str, float]:
    norm = math.sqrt(sum(v * v for v in vec.values()))
    if norm <= 0.0:
        return {}
    return {k: v / norm for k, v in vec.items()}


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b[k] for k, v in a.items() if k in b)


def _external_embeddings(texts: list[str]) -> list[dict[str, float]] | None:
    """選用：若設 NEWSLETTER_EMBEDDING_URL（OpenAI /v1/embeddings 相容端點），改用外部向量。"""
    url = os.environ.get("NEWSLETTER_EMBEDDING_URL", "").strip()
    if not url or not texts:
        return None
    model = os.environ.get("NEWSLETTER_EMBEDDING_MODEL", "text-embedding-3-small").strip()
    api_key = os.environ.get("NEWSLETTER_EMBEDDING_API_KEY",
                             os.environ.get("NEWSLETTER_LLM_API_KEY", "")).strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = json.dumps({"model": model, "input": [t[:1000] for t in texts]}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        rows = sorted(data.get("data") or [], key=lambda r: r.get("index", 0))
        if len(rows) != len(texts):
            return None
        return [normalize({str(i): float(v) for i, v in enumerate(r["embedding"])}) for r in rows]
    except Exception:
        return None


def vectorize_texts(texts: list[str], aliases: dict[str, tuple[str, str]] | None = None) -> list[dict[str, float]]:
    """把一組文本轉成 L2 正規化向量（優先外部 embedding，否則 TF-IDF＋跨語言實體稀疏向量）。"""
    if not texts:
        return []
    if ext := _external_embeddings(texts):
        return ext
    raw = [featurize(t, aliases) for t in texts]
    n_docs = len(raw)
    df: Counter[str] = Counter()
    for feats in raw:
        df.update(feats.keys())
    idf = {k: math.log((n_docs + 1) / (cnt + 1)) + 1.0 for k, cnt in df.items()}
    return [normalize({k: v * idf[k] for k, v in feats.items()}) for feats in raw]


def _item_text(item: dict) -> str:
    return f"{item.get('title', '')} {item.get('summary', '')}".strip()


def match_pool_to_picked(
    picked: list[dict],
    pool: list[dict],
    *,
    threshold: float = 0.62,
    aliases: dict[str, tuple[str, str]] | None = None,
    min_title_overlap: int = 2,
) -> list[tuple[str, dict, float]]:
    """跨來源高相似度預配對：回傳 [(picked_uid, pool_item, score)]，同一篇 pool 最多配一則 picked。
    要求不同來源，且標題（含正名實體）至少共有 min_title_overlap 個特徵，避免各站套版摘要造成誤併。"""
    if not picked or not pool:
        return []
    all_items = [*picked, *pool]
    vecs = vectorize_texts([_item_text(i) for i in all_items], aliases)
    title_feats = [set(featurize(i.get("title", ""), aliases)) for i in all_items]
    p_vecs, c_vecs = vecs[:len(picked)], vecs[len(picked):]
    p_tfeats, c_tfeats = title_feats[:len(picked)], title_feats[len(picked):]
    matches: list[tuple[str, dict, float]] = []
    for c_item, c_vec, c_tf in zip(pool, c_vecs, c_tfeats, strict=True):
        best_uid, best_sim = None, threshold
        for p_item, p_vec, p_tf in zip(picked, p_vecs, p_tfeats, strict=True):
            if p_item.get("source") == c_item.get("source") or p_item.get("url") == c_item.get("url"):
                continue
            if len(p_tf & c_tf) < min_title_overlap:
                continue
            sim = cosine(p_vec, c_vec)
            if sim >= best_sim:
                best_sim = sim
                best_uid = p_item["uid"]
        if best_uid is not None:
            matches.append((best_uid, c_item, round(best_sim, 3)))
    return matches


def prioritize_pool(
    picked: list[dict],
    pool: list[dict],
    limit: int,
    *,
    aliases: dict[str, tuple[str, str]] | None = None,
) -> list[dict]:
    """挑出送給 cluster LLM 的前 limit 則 pool：前半留給與 picked 語意最相近的報導，
    後半保留原本 rank 最高的新候選（確保大事件新專題也能被發現）。"""
    if len(pool) <= limit or not picked:
        return pool[:limit]
    vecs = vectorize_texts([_item_text(i) for i in [*picked, *pool]], aliases)
    p_vecs = vecs[:len(picked)]
    c_vecs = vecs[len(picked):]
    sim_ranked = sorted(
        zip(pool, c_vecs, strict=True),
        key=lambda pair: max((cosine(pair[1], pv) for pv in p_vecs), default=0.0),
        reverse=True,
    )
    half = limit // 2
    chosen: list[dict] = []
    seen_uids: set[str] = set()
    for item, _ in sim_ranked[:half]:
        chosen.append(item)
        seen_uids.add(item["uid"])
    for item in pool:
        if len(chosen) >= limit:
            break
        if item["uid"] not in seen_uids:
            chosen.append(item)
            seen_uids.add(item["uid"])
    return chosen


@dataclass(frozen=True)
class UserProfile:
    centroid: dict[str, float]
    n_pos: int
    n_neg: int


def _row_decay(collected_at: str, now: datetime, half_life_days: float, max_age_days: float) -> float:
    if not collected_at:
        return 0.5
    try:
        dt = datetime.fromisoformat(collected_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = max(0.0, (now - dt).total_seconds() / 86400.0)
    except ValueError:
        return 0.5
    if age > max_age_days:
        return 0.0
    return 0.5 ** (age / half_life_days)


def build_profile(
    rows: dict[str, dict],
    *,
    half_life_days: float = 30.0,
    max_age_days: float = 90.0,
    aliases: dict[str, tuple[str, str]] | None = None,
    now: datetime | None = None,
) -> UserProfile:
    """依近期回饋建立 Rocchio 偏好向量（正樣本中心 − 負樣本中心，帶時間衰減）。"""
    ref = now or datetime.now(timezone.utc)
    pos_acc: dict[str, float] = {}
    neg_acc: dict[str, float] = {}
    n_pos = n_neg = 0
    for row in rows.values():
        mark = row.get("mark", "")
        if mark not in feedback.VALID_MARKS:
            continue
        decay = _row_decay(row.get("collected_at", ""), ref, half_life_days, max_age_days)
        if decay <= 0.0:
            continue
        mag = 1.5 if len(mark) == 2 else 1.0  # ++ / -- 權重略高
        text = " ".join([str(row.get("title") or ""), *(row.get("matched_keywords") or [])])
        vec = normalize(featurize(text, aliases))
        if not vec:
            continue
        target = pos_acc if mark.startswith("+") else neg_acc
        if mark.startswith("+"):
            n_pos += 1
        else:
            n_neg += 1
        w = decay * mag
        for k, v in vec.items():
            target[k] = target.get(k, 0.0) + v * w
    pos_unit = normalize(pos_acc)
    neg_unit = normalize(neg_acc)
    combined: dict[str, float] = {}
    for k in set(pos_unit) | set(neg_unit):
        val = pos_unit.get(k, 0.0) - neg_unit.get(k, 0.0)
        if abs(val) > 1e-6:
            combined[k] = val
    return UserProfile(normalize(combined), n_pos, n_neg)


def preference_boost(
    profile: UserProfile,
    item: dict,
    *,
    strength: float = 0.15,
    prior: float = 8.0,
    aliases: dict[str, tuple[str, str]] | None = None,
) -> float:
    """將項目與使用者偏好向量的相似度轉成平滑倍率，範圍 [1-strength, 1+strength]。"""
    total = profile.n_pos + profile.n_neg
    if not strength or total == 0 or not profile.centroid:
        return 1.0
    vec = normalize(featurize(_item_text(item), aliases))
    if not vec:
        return 1.0
    sim = max(-1.0, min(1.0, cosine(profile.centroid, vec)))
    confidence = total / (total + prior)
    return round(1.0 + strength * confidence * sim, 3)


def interest_drift(
    rows: dict[str, dict],
    config: dict,
    *,
    aliases: dict[str, tuple[str, str]] | None = None,
    min_hits: int = 3,
) -> dict[str, list[dict]]:
    """從回饋紀錄找出：
    - suggest_boost：常出現在正面回饋（>=min_hits 且 >=75% 正面）但尚未收進 boost 清單的詞／實體
    - noisy_keywords：目前在 boost 清單但正面比例 <=35%（>=min_hits）的噪音關鍵字。"""
    kw_cfg = config.get("keywords", {})
    existing_boost = {
        str(k).lower()
        for tier in ("boost_high", "boost_mid", "boost_low")
        for k in kw_cfg.get(tier, [])
    }
    term_counts: dict[str, list[int]] = {}
    display_name: dict[str, str] = {}
    canonical_display = {ck: cn for ck, cn in (aliases or {}).values()}
    for row in rows.values():
        mark = row.get("mark", "")
        if mark not in feedback.VALID_MARKS:
            continue
        side = 0 if mark.startswith("+") else 1
        feats = featurize(str(row.get("title") or ""), aliases)
        seen_terms: set[str] = set()
        for feat in feats:
            if feat.startswith("ent:"):
                key = feat[4:]
                label = canonical_display.get(key, key)
            elif feat.startswith("w:") and len(feat) >= 5:
                key = label = feat[2:]
            else:
                continue
            if key in seen_terms:
                continue
            seen_terms.add(key)
            term_counts.setdefault(key, [0, 0])[side] += 1
            display_name.setdefault(key, label)

    suggest_boost = [
        {"term": display_name[k], "pos": pos, "neg": neg, "rate": round(pos / (pos + neg), 2)}
        for k, (pos, neg) in term_counts.items()
        if (pos + neg) >= min_hits and (pos / (pos + neg)) >= 0.75
        and k not in existing_boost and display_name[k].lower() not in existing_boost
    ]
    suggest_boost.sort(key=lambda r: (-r["pos"], -r["rate"], r["term"]))

    kw_stats = feedback.stats(rows)["keyword"]
    noisy_keywords = [
        {"keyword": kw, "pos": pos, "neg": neg, "rate": round(pos / (pos + neg), 2)}
        for kw, (pos, neg) in kw_stats.items()
        if kw.lower() in existing_boost and (pos + neg) >= min_hits and (pos / (pos + neg)) <= 0.35
    ]
    noisy_keywords.sort(key=lambda r: (r["rate"], -r["neg"], r["keyword"]))
    return {"suggest_boost": suggest_boost[:10], "noisy_keywords": noisy_keywords[:10]}
