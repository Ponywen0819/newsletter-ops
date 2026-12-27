#!/usr/bin/env python3
"""email 層：reports/<date>.md → reports/<date>.html（inline CSS，email client 會剝掉 <style>）。

用法：uv run --project packages/notify newsletter-render [YYYY-MM-DD]
stdout 印一行 JSON：{"subject", "headline", "html_path", "text_path"}，給 send_email 用。
text_path 是同內容的純文字版（reports/<date>.txt），當信件的 text/plain 部分。

有設 NEWSLETTER_BASE_URL 才在可投票的新聞底下放 👍／👎 連結（<base>/feedback/<uid>[,<uid>...]?v=…）；
連結只開確認頁，因為信箱的安全掃描會自動開連結。信尾另外放網頁版這一天的連結（<base>/reports/<date>）。
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

from newsletter_shared import ROOT, atomic, metrics, today
from newsletter_shared.report_data import parse_report

BASE_URL_ENV = "NEWSLETTER_BASE_URL"

FONT = ("-apple-system,BlinkMacSystemFont,'PingFang TC','Noto Sans TC',"
        "'Microsoft JhengHei','Helvetica Neue',Arial,sans-serif")
S = {
    "body": f"margin:0;padding:24px 12px;background:#f3f4f6;font-family:{FONT};color:#1f2937;",
    "card": "max-width:640px;margin:0 auto;background:#ffffff;border-radius:10px;padding:28px 28px 20px;",
    "h1": "margin:0;font-size:24px;line-height:1.3;color:#111827;",
    "date": "margin:4px 0 20px;font-size:13px;color:#6b7280;",
    "callout": ("margin:0 0 8px;padding:14px 16px;background:#fff7ed;border-left:4px solid #f97316;"
                "border-radius:6px;font-size:15px;line-height:1.6;"),
    "h2": ("margin:28px 0 12px;padding-bottom:6px;border-bottom:2px solid #e5e7eb;"
           "font-size:18px;color:#111827;"),
    "p": "margin:14px 0 6px;font-size:15px;line-height:1.6;",
    "ul": "margin:4px 0 10px;padding-left:22px;",
    "li": "margin:3px 0;font-size:14px;line-height:1.6;",
    "a": "color:#2563eb;text-decoration:none;",
    "code": "font-family:Menlo,Consolas,monospace;font-size:13px;background:#f3f4f6;padding:1px 4px;border-radius:3px;",
    "src_li": "margin:2px 0;font-size:12px;line-height:1.5;color:#6b7280;",
    "fb": "margin:8px 0 4px;",
    "fb_btn": ("display:inline-block;margin:0 8px 4px 0;padding:8px 14px;border:1px solid #d1d5db;"
               "border-radius:16px;background:#f9fafb;font-size:13px;line-height:1.4;color:#374151;"
               "text-decoration:none;"),
    "foot": "margin:24px 0 0;padding-top:12px;border-top:1px solid #e5e7eb;font-size:12px;color:#6b7280;",
}


def web_url(report: dict, base_url: str) -> str:
    """網頁版這一天的網址；沒設 base_url 或標題沒有日期就是空字串。"""
    date = next((b["date"] for b in report["blocks"] if b["type"] == "title" and b["date"]), "")
    return f"{base_url}/reports/{date}" if base_url and date else ""


def inline(nodes: list[dict]) -> str:
    """report_data 的 inline 節點 → HTML。文字 escape 一次；網址在 href 裡 escape（& → &amp;）。"""
    out: list[str] = []
    for node in nodes:
        kind = node["type"]
        if kind == "text":
            out.append(html.escape(node["text"], quote=False))
        elif kind == "code":
            out.append(f'<code style="{S["code"]}">{html.escape(node["text"], quote=False)}</code>')
        elif kind == "strong":
            out.append(f"<strong>{inline(node['children'])}</strong>")
        else:  # link
            out.append(f'<a href="{html.escape(node["href"])}" style="{S["a"]}">{inline(node["children"])}</a>')
    return "".join(out)


def feedback_buttons(uids: list[str], base_url: str) -> str:
    """👍／👎 連結。v 的 + 要寫成 %2B，否則 query 會把它當成空白。
    uids 有好幾個＝併了多篇文章的新聞：路徑用逗號接起來，確認頁對每個 uid 各投一票。"""
    path = quote(",".join(uids), safe=",")

    def link(vote: str, label: str) -> str:
        href = html.escape(f"{base_url}/feedback/{path}?v={quote(vote)}")
        return f'<a href="{href}" style="{S["fb_btn"]}">{label}</a>'
    return f'<div style="{S["fb"]}">{link("+", "👍 有用")}{link("-", "👎 沒用")}</div>'


def list_html(items: list[dict], votable: bool, base_url: str) -> str:
    """巢狀清單。按鈕放在項目的巢狀子清單之後、仍在這個 <li> 裡（與網頁一致）。
    base_url 空（本機測試）或這張清單不可投票（votable，見 report_data）就不放。"""
    out = [f'<ul style="{S["ul"]}">']
    for item in items:
        out.append(f'<li style="{S["li"]}">{inline(item["inline"])}')
        if item.get("children"):
            out.append(list_html(item["children"], votable, base_url))
        if votable and base_url and item.get("uids"):
            out.append(feedback_buttons(list(dict.fromkeys(item["uids"])), base_url))  # 重複的 uid 只算一次
        out.append("</li>")
    out.append("</ul>")
    return "".join(out)


def block_html(block: dict, base_url: str) -> str:
    kind = block["type"]
    if kind == "title":
        out = f'<h1 style="{S["h1"]}">{html.escape(block["title"])}</h1>'
        if block["date"]:
            out += f'<p style="{S["date"]}">{block["date"].replace("-", "/")}</p>'
        return out
    if kind == "heading":
        return f'<h2 style="{S["h2"]}">{inline(block["inline"])}</h2>'
    if kind == "callout":
        return f'<div style="{S["callout"]}">{inline(block["inline"])}</div>'
    if kind == "paragraph":
        return f'<p style="{S["p"]}">{inline(block["inline"])}</p>'
    if kind == "list":
        return list_html(block["items"], block["votable"], base_url)
    # mark：沒掛在任何清單項目底下的獨立 mark
    return feedback_buttons([block["uid"]], base_url) if block["votable"] and base_url else ""


def render_report(report: dict, base_url: str = "") -> tuple[str, str, str]:
    """report_data.parse_report 的結構 → (完整 email html, subject 短語, 今日頭條)。
    base_url 非空才加 👍／👎 連結（要是 http(s):// 開頭、結尾不帶斜線）。"""
    body = [block_html(block, base_url) for block in report["blocks"]]
    if report["sources"]:
        body.append(f'<h2 style="{S["h2"]}">資料來源</h2><ol style="{S["ul"]}">')
        body += [f'<li style="{S["src_li"]}"><a href="{html.escape(src["url"])}" style="{S["a"]}">'
                 f'{html.escape(src["title"])}</a></li>' for src in report["sources"]]
        body.append("</ol>")
    if url := web_url(report, base_url):
        body.append(f'<p style="{S["foot"]}"><a href="{html.escape(url)}" style="{S["a"]}">在網頁版閱讀</a>'
                    f'（可搜尋歷史晨報、看回饋統計）</p>')
    # 預覽文字（preheader）：收件匣列表在主旨後面顯示的那一行，放今日頭條；本身不顯示
    preheader = (f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;">'
                 f'{html.escape(report["headline"])}</div>')
    page = (f'<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{html.escape(report["subject"])}</title></head>'
            f'<body style="{S["body"]}">{preheader}<div style="{S["card"]}">{"".join(body)}</div></body></html>')
    return page, report["subject"], report["headline"]


def inline_text(nodes: list[dict]) -> str:
    return "".join(n["text"] if n["type"] in ("text", "code") else inline_text(n["children"]) for n in nodes)


def list_text(items: list[dict], depth: int = 0) -> list[str]:
    out = []
    for item in items:
        out.append(f"{'  ' * depth}- {inline_text(item['inline'])}")
        out += list_text(item.get("children", []), depth + 1)
    return out


def render_text(report: dict, base_url: str = "") -> str:
    """純文字版：連結只留標題，網址集中在最後的資料來源；沒有回饋按鈕。"""
    lines: list[str] = []
    for block in report["blocks"]:
        kind = block["type"]
        if kind == "title":
            lines += [block["title"] + (f" {block['date'].replace('-', '/')}" if block["date"] else ""), ""]
        elif kind == "heading":
            lines += ["", f"【{inline_text(block['inline'])}】", ""]
        elif kind == "callout":
            lines += [inline_text(block["inline"]), ""]
        elif kind == "paragraph":
            lines.append(inline_text(block["inline"]))
        elif kind == "list":
            lines += [*list_text(block["items"]), ""]
    if report["sources"]:
        lines += ["", "【資料來源】", ""]
        lines += [f"{n}. {src['title']}\n   {src['url']}" for n, src in enumerate(report["sources"], 1)]
    if url := web_url(report, base_url):
        lines += ["", f"網頁版：{url}"]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


def render(markdown: str, base_url: str = "") -> tuple[str, str, str]:
    """Markdown → (完整 email html, subject 短語, 今日頭條)。格式不符時 raise ValueError（parse_report）。"""
    return render_report(parse_report(markdown), base_url)


def _valid_base_url(url: str) -> bool:
    if not url or any(ch.isspace() for ch in url):
        return False
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc) and not parts.query and not parts.fragment


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    argv = sys.argv[1:] if argv is None else argv
    stamp = argv[0] if argv else today()
    reports_dir = (ROOT / "reports").resolve()
    src = (reports_dir / f"{stamp}.md").resolve()
    if Path(stamp).name != stamp or not src.is_relative_to(reports_dir):
        print(f"不合法的報告名稱：{stamp}", file=sys.stderr)
        return 1
    if not src.exists():
        print(f"找不到 {src}，先跑 news-digest 寫報告", file=sys.stderr)
        return 1
    base_url = os.environ.get(BASE_URL_ENV, "").strip().rstrip("/")
    if base_url and not _valid_base_url(base_url):
        print(f"{BASE_URL_ENV} 要是合法的 http(s) 網址（不可含空白或查詢字串），收到「{base_url}」；這次不加回饋按鈕", file=sys.stderr)
        base_url = ""
    try:
        with metrics.timed("render") as m:
            report = parse_report(src.read_text(encoding="utf-8"))
            page, subject, headline = render_report(report, base_url)
            plain_text = render_text(report, base_url)
            m.update(html_bytes=len(page.encode()))
    except ValueError as exc:
        print(f"{src.name} 格式不符：{exc}", file=sys.stderr)
        return 1
    out, text_out = src.with_suffix(".html"), src.with_suffix(".txt")
    atomic.write_text(out, page)
    atomic.write_text(text_out, plain_text)
    print(json.dumps({"subject": f"每日晨間簡報 {stamp.replace('-', '/')} — {subject}",
                      "headline": headline, "html_path": str(out), "text_path": str(text_out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
