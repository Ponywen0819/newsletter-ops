"""網頁正文抽取（DOM Readability + 高頻技術站專用解析器）。

collect（enrich.py）與 ask（web_fetch）共用，放在 shared 維持依賴方向單向。
純標準庫 html.parser 實作，零額外二元依賴：
  - 移除 script／style／nav／footer／aside／form／button／svg 與側欄／彈窗／相關推薦等雜訊節點
  - 依文字密度、標點密度與連結占比評分，過濾導覽列與連結農場
  - 針對 arXiv、GitHub、Hacker News 提供高資訊密度的結構化抽取
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlparse

SKIP_TAGS = frozenset({
    "script", "style", "noscript", "svg", "canvas", "iframe", "template",
    "nav", "header", "footer", "aside", "form", "button", "select", "textarea", "dialog",
    "annotation",  # 數學式的 LaTeX 副本，和前面的符號重複
})
BLOCK_TAGS = frozenset({
    "p", "div", "section", "article", "main", "li", "blockquote", "pre",
    "h1", "h2", "h3", "h4", "h5", "h6", "tr", "dt", "dd", "figcaption",
})
VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr",
})
NOISE_ATTR = re.compile(
    r"(?:^|[\s_-])(sidebar|cookie|consent|newsletter|subscribe|related|recommend|"
    r"share|social|comment|breadcrumb|promo|advert|ad-slot|ads|banner|popup|modal|"
    r"navbar|menu|toolbar|pagination|pager|copyright|bibliography)(?:$|[\s_-])",
    re.I,
)
CONTENT_ATTR = re.compile(
    r"(?:^|[\s_-])(article|content|main|post|story|entry|body|markdown-body|prose|abstract|ltx_)(?:$|[\s_-])",
    re.I,
)
MAIN_RE = re.compile(r"<(article|main)\b[^>]*>(.*?)</\1\s*>", re.S | re.I)
JUNK_RE = re.compile(r"(?:\s*'\s*,\s*'){2,}'?|(?:\s*-->){2,}")
SPACE_RE = re.compile(r"\s+")
PUNCT_RE = re.compile(r"[.,;:!?。，；：！？、]")
MIN_PARA = 25
MIN_PARAS_TEXT = 200
MAX_LINK_RATIO = 0.55


def _norm_ws(text: str) -> str:
    return SPACE_RE.sub(" ", html.unescape(text)).strip()


def _is_noisy(tag: str, attrs: dict[str, str]) -> bool:
    if tag in SKIP_TAGS:
        return True
    if attrs.get("hidden") is not None or attrs.get("aria-hidden") == "true":
        return True
    role = (attrs.get("role") or "").lower()
    if role in ("navigation", "banner", "contentinfo", "complementary", "dialog", "search"):
        return True
    ident = f"{attrs.get('class', '')} {attrs.get('id', '')}".strip()
    return bool(ident and NOISE_ATTR.search(ident) and not CONTENT_ATTR.search(ident))


class _DomExtractor(HTMLParser):
    """單趟掃描 HTML：丟棄雜訊子樹，收集段落（含連結文字占比）與全文。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_anchor = 0
        self.in_para = False
        self._p_text: list[str] = []
        self._p_link_chars = 0
        self.paragraphs: list[tuple[str, float]] = []
        self.all_parts: list[str] = []
        self._in_body = False
        self._has_body = False
        # 額外追蹤特定 class（如 arXiv abstract、GitHub markdown-body、HN commtext）
        self._capture_target: str | None = None
        self._capture_depth = 0
        self.captured: list[str] = []
        self._cur_cap: list[str] = []

    def _enter_capture(self, tag: str, attr_map: dict[str, str]) -> None:
        if not self._capture_target:
            return
        if self._capture_depth > 0:
            if tag not in VOID_TAGS:
                self._capture_depth += 1
        elif self._capture_target in attr_map.get("class", "").split():
            self._capture_depth = 1
            self._cur_cap = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "body":
            self._in_body = self._has_body = True
        if self.skip_depth > 0:
            if tag not in VOID_TAGS:
                self.skip_depth += 1
            return
        if _is_noisy(tag, attr_map):
            if tag not in VOID_TAGS:
                self.skip_depth = 1
            return
        if tag == "a":
            self.in_anchor += 1
        if tag == "p":
            self._flush_para()
            self.in_para = True
        elif tag in BLOCK_TAGS:
            self.all_parts.append(" ")
        self._enter_capture(tag, attr_map)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.skip_depth > 0:
            if tag not in VOID_TAGS:
                self.skip_depth -= 1
            return
        if tag == "a" and self.in_anchor > 0:
            self.in_anchor -= 1
        if tag == "p":
            self._flush_para()
        elif tag in BLOCK_TAGS:
            self.all_parts.append(" ")
        if self._capture_target and self._capture_depth > 0:
            if tag not in VOID_TAGS:
                self._capture_depth -= 1
            if self._capture_depth == 0:
                text = _norm_ws("".join(self._cur_cap))
                if text:
                    self.captured.append(text)
                self._cur_cap = []

    def handle_data(self, data: str) -> None:
        if self.skip_depth > 0:
            return
        if self._has_body and not self._in_body:
            return
        self.all_parts.append(data)
        if self.in_para:
            self._p_text.append(data)
            if self.in_anchor > 0:
                self._p_link_chars += len(data.strip())
        if self._capture_depth > 0:
            self._cur_cap.append(data)

    def _flush_para(self) -> None:
        if not self.in_para:
            return
        text = _norm_ws("".join(self._p_text))
        if text:
            ratio = self._p_link_chars / max(len(text), 1)
            self.paragraphs.append((text, ratio))
        self._p_text = []
        self._p_link_chars = 0
        self.in_para = False


def _extract_by_class(page: str, cls: str) -> list[str]:
    parser = _DomExtractor()
    parser._capture_target = cls
    parser.feed(page)
    parser._flush_para()
    return parser.captured


def extract_article(page: str, *, max_chars: int = 100_000, paragraphs: bool = True) -> str:
    """從一般網頁抽乾淨正文：優先取 <article>／<main>，過濾連結農場段落與雜訊區塊。"""
    m = MAIN_RE.search(page)
    fragment = m.group(2) if m else re.split(r"<body\b[^>]*>", page, maxsplit=1, flags=re.I)[-1]
    parser = _DomExtractor()
    parser.feed(fragment)
    parser._flush_para()

    if paragraphs:
        good_paras = [
            JUNK_RE.sub(" ", t).strip()
            for t, link_ratio in parser.paragraphs
            if len(t) >= MIN_PARA and link_ratio <= MAX_LINK_RATIO
        ]
        joined = _norm_ws(" ".join(good_paras))
        if len(joined) >= MIN_PARAS_TEXT:
            return joined[:max_chars]

    raw = _norm_ws(JUNK_RE.sub(" ", "".join(parser.all_parts)))
    return raw[:max_chars]


def _extract_arxiv(page: str, max_chars: int) -> str | None:
    """arXiv 摘要頁（abs）：結構化抽出標題、作者、摘要與註記（會議／機構）。"""
    parts: list[str] = []
    for label, cls in (("Title", "title"), ("Authors", "authors"), ("Authors", "ltx_authors"),
                       ("Abstract", "abstract"), ("Abstract", "ltx_abstract"),
                       ("Comments", "comments"), ("Subjects", "subjects")):
        hits = _extract_by_class(page, cls)
        if hits:
            cleaned = re.sub(rf"^{label}\s*:\s*", "", hits[0], flags=re.I).strip()
            if cleaned and not any(cleaned in p for p in parts):
                parts.append(f"{label}: {cleaned}")
    if len(parts) >= 2:
        return _norm_ws("\n".join(parts))[:max_chars]
    return None


def _extract_github(page: str, max_chars: int) -> str | None:
    """GitHub 專案／Release 頁：只取 markdown-body（README 或 Release Notes），略過導覽列。"""
    bodies = _extract_by_class(page, "markdown-body")
    if bodies:
        best = max(bodies, key=len)
        if len(best) >= 60:
            return best[:max_chars]
    return None


def _extract_hn(page: str, max_chars: int) -> str | None:
    """Hacker News 討論頁：抽取主文與前幾則高訊號留言。"""
    parts = _extract_by_class(page, "toptext")
    comments = _extract_by_class(page, "commtext")[:5]
    if parts or comments:
        lines = [*parts, *[f"[comment] {c}" for c in comments]]
        return _norm_ws("\n".join(lines))[:max_chars]
    return None


def extract_for_url(url: str, page: str, *, max_chars: int = 100_000, paragraphs: bool = True) -> str:
    """依網址套用專用解析器（arXiv／GitHub／HN），否則走通用 DOM Readability。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    specialized: str | None = None
    if host.endswith("arxiv.org") and not parsed.path.startswith("/html/"):  # html 是論文全文，走通用抽取
        specialized = _extract_arxiv(page, max_chars)
    elif host in ("github.com", "www.github.com"):
        specialized = _extract_github(page, max_chars)
    elif host == "news.ycombinator.com":
        specialized = _extract_hn(page, max_chars)
    if specialized:
        return specialized
    return extract_article(page, max_chars=max_chars, paragraphs=paragraphs)
