#!/usr/bin/env python3
"""寄信層：用 Gmail SMTP 寄出 render_email.py 產的 HTML。

用法：uv run --project packages/notify newsletter-render | uv run --project packages/notify newsletter-send [--dry-run]
      echo '{"subject": "…", "text": "…"}' | uv run --project packages/notify newsletter-send --notice   # 純文字通知（worker 的失敗通知）
      notice 可加 "attachments": [{"path": "…", "filename": "…"}]（worker 的回饋備份）

環境變數：GMAIL_USER、GMAIL_APP_PASSWORD（應用程式密碼）、NEWSLETTER_MAIL_TO（逗號分隔，預設寄給自己）
         NEWSLETTER_MAIL_OUTBOX：設了就不寄，把整封信寫成這個目錄（相對資料根目錄）下的 .eml（測試區預設 logs/outbox）
"""
from __future__ import annotations

import json
import os
import smtplib
import sys
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from newsletter_shared import ROOT, tz


def _clean_header(value: str) -> str:
    return " ".join(str(value).replace("\r", " ").replace("\n", " ").split())


DATA_DIRS = ("reports", "data", "state", "logs")  # 映像裡是指到 volume 的 symlink


def _within_root(raw: str, root: Path) -> Path:
    resolved_root = root.resolve()
    allowed = (resolved_root, *((resolved_root / d).resolve() for d in DATA_DIRS))
    p = Path(raw)
    target = (p if p.is_absolute() else resolved_root / p).resolve()
    if not any(target.is_relative_to(d) for d in allowed):
        raise ValueError(f"路徑超出資料根目錄：{raw}")
    return target


def build(meta: dict, sender: str, to: list[str]) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = _clean_header(meta["subject"])
    msg["From"] = _clean_header(sender)
    msg["To"] = ", ".join(_clean_header(a) for a in to)
    text = Path(meta["text_path"]).read_text(encoding="utf-8") if meta.get("text_path") else \
        f"{meta['headline']}\n\n這封信是 HTML 格式，請用支援 HTML 的信箱開啟。"
    msg.set_content(text)
    msg.add_alternative(Path(meta["html_path"]).read_text(encoding="utf-8"), subtype="html")
    return msg


def build_notice(meta: dict, sender: str, to: list[str]) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = _clean_header(meta["subject"])
    msg["From"] = _clean_header(sender)
    msg["To"] = ", ".join(_clean_header(a) for a in to)
    msg.set_content(meta["text"])
    for a in meta.get("attachments", []):
        msg.add_attachment(Path(a["path"]).read_bytes(), maintype="application", subtype="octet-stream",
                           filename=_clean_header(a["filename"]))
    return msg


OUTBOX_ENV = "NEWSLETTER_MAIL_OUTBOX"
OUTBOX_SENDER = "newsletter@localhost"  # 寫進 outbox 又沒設 GMAIL_USER 時的寄件人


def write_outbox(msg: EmailMessage, outbox: Path, kind: str, now: datetime | None = None) -> Path:
    """整封信寫成 outbox/<時間>-<kind>.eml；以獨占建檔避免同秒併發互蓋。"""
    outbox.mkdir(parents=True, exist_ok=True)
    stem = f"{(now or datetime.now(tz(ROOT))):%Y%m%d-%H%M%S}-{kind}"
    payload = msg.as_bytes()
    n = 1
    while True:
        path = outbox / (f"{stem}.eml" if n == 1 else f"{stem}-{n}.eml")
        try:
            with path.open("xb") as fh:
                fh.write(payload)
            return path
        except FileExistsError:
            n += 1


def _validate_paths(meta: dict, *, is_notice: bool, outbox: str) -> Path | None:
    if is_notice:
        for a in meta.get("attachments", []):
            _within_root(a["path"], ROOT)
    else:
        _within_root(meta["html_path"], ROOT)
        if meta.get("text_path"):
            _within_root(meta["text_path"], ROOT)
    return _within_root(outbox, ROOT) if outbox else None


def _deliver(msg: EmailMessage, sender: str, *, outbox_dir: Path | None, is_notice: bool, dry_run: bool) -> int:
    if dry_run:
        print(f"From: {msg['From']}\nTo: {msg['To']}\nSubject: {msg['Subject']}")
        return 0
    if outbox_dir is not None:
        path = write_outbox(msg, outbox_dir, "notice" if is_notice else "report")
        print(f"[send] {OUTBOX_ENV} 有設，不寄，寫到 {path}", file=sys.stderr)
        return 0
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not password:
        print("缺 GMAIL_APP_PASSWORD，不寄", file=sys.stderr)
        return 2
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(sender, password)
        refused = smtp.send_message(msg)
        if refused:
            print(f"[send] 部分收件人被拒收：{refused}", file=sys.stderr)
            return 1
    print(f"[send] 已寄出 → {msg['To']}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    argv = sys.argv[1:] if argv is None else argv
    try:
        meta = json.loads(sys.stdin.read())
    except ValueError as exc:
        print(f"輸入不是合法 JSON：{exc}", file=sys.stderr)
        return 2
    if not isinstance(meta, dict):
        print("輸入必須是 JSON 物件", file=sys.stderr)
        return 2
    outbox = os.environ.get(OUTBOX_ENV, "").strip()
    sender = os.environ.get("GMAIL_USER", "") or (OUTBOX_SENDER if outbox else "")
    to = [a.strip() for a in (os.environ.get("NEWSLETTER_MAIL_TO") or sender).split(",") if a.strip()]  # 空字串也算沒設
    if not sender or not to:
        print("缺 GMAIL_USER（或 NEWSLETTER_MAIL_TO），不寄", file=sys.stderr)
        return 2
    is_notice = "--notice" in argv
    try:
        outbox_dir = _validate_paths(meta, is_notice=is_notice, outbox=outbox)
    except (KeyError, TypeError, ValueError) as exc:
        print(f"路徑驗證失敗：{exc}", file=sys.stderr)
        return 2
    msg = build_notice(meta, sender, to) if is_notice else build(meta, sender, to)
    return _deliver(msg, sender, outbox_dir=outbox_dir, is_notice=is_notice, dry_run="--dry-run" in argv)


if __name__ == "__main__":
    raise SystemExit(main())
