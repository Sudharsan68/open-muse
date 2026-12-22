"""Make files the agent can attach: tailored resumes and cover letters as PDF (or DOCX).

PDFs are printed by a short-lived headless Chromium in its own thread, so it never touches the
agent's browser (which may be visible on screen). Files land in the knowledge folder, so
`browser_upload` and `email_send` can attach them by name and `search_knowledge` can read them.
"""
from __future__ import annotations

import html
import re
import threading
from concurrent.futures import Future

from . import knowledge

TAILORED_PREFIX = "Tailored - "

CSS = """
@page { size: A4; margin: 14mm 15mm; }
body { font-family: 'Segoe UI', Calibri, Arial, sans-serif; font-size: 10.5pt; line-height: 1.38; color: #111; }
h1 { font-size: 19pt; margin: 0 0 2px; } h2 { font-size: 11.5pt; text-transform: uppercase; letter-spacing: .04em;
  border-bottom: 1px solid #999; padding-bottom: 2px; margin: 12px 0 5px; }
h3 { font-size: 10.5pt; margin: 8px 0 2px; } p { margin: 2px 0 5px; } ul { margin: 2px 0 6px 0; padding-left: 16px; }
li { margin: 1px 0; } a { color: #111; text-decoration: none; }
"""


def _inline(text: str) -> str:
    t = html.escape(text)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", t)
    t = re.sub(r"\[(.+?)\]\((https?://[^)]+)\)", r'<a href="\2">\1</a>', t)
    return t


def markdown_to_html(md: str) -> str:
    out, in_list = [], False
    for raw in md.splitlines():
        line = raw.rstrip()
        bullet = re.match(r"^\s*[-*•]\s+(.*)", line)
        if bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(bullet.group(1))}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        head = re.match(r"^(#{1,3})\s+(.*)", line)
        if head:
            n = len(head.group(1))
            out.append(f"<h{n}>{_inline(head.group(2))}</h{n}>")
        elif line.strip():
            out.append(f"<p>{_inline(line)}</p>")
    if in_list:
        out.append("</ul>")
    return f"<html><head><meta charset='utf-8'><style>{CSS}</style></head><body>{''.join(out)}</body></html>"


def _pdf(doc_html: str) -> bytes:
    fut: Future = Future()

    def work():
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                b = p.chromium.launch(headless=True)
                page = b.new_page()
                page.set_content(doc_html, wait_until="load")
                fut.set_result(page.pdf(format="A4", print_background=True, prefer_css_page_size=True))
                b.close()
        except Exception as e:
            fut.set_exception(e)

    threading.Thread(target=work, name="pdf-print", daemon=True).start()
    return fut.result(timeout=90)


def _docx(md: str) -> bytes:
    import io

    from docx import Document

    d = Document()
    for raw in md.splitlines():
        line = raw.rstrip()
        head = re.match(r"^(#{1,3})\s+(.*)", line)
        bullet = re.match(r"^\s*[-*•]\s+(.*)", line)
        plain = lambda t: re.sub(r"\*\*?(.+?)\*\*?", r"\1", re.sub(r"\[(.+?)\]\((.+?)\)", r"\1 (\2)", t))  # noqa: E731
        if head:
            d.add_heading(plain(head.group(2)), level=len(head.group(1)) - 1 if len(head.group(1)) > 1 else 0)
        elif bullet:
            d.add_paragraph(plain(bullet.group(1)), style="List Bullet")
        elif line.strip():
            d.add_paragraph(plain(line))
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def create(name: str, markdown: str, fmt: str = "pdf") -> str:
    """Write a document from Markdown and file it with the user's documents. Returns the file name."""
    fmt = "docx" if str(fmt).lower() == "docx" else "pdf"
    stem = re.sub(r'[\\/:*?"<>|]+', " ", re.sub(r"\.(pdf|docx|md)$", "", name, flags=re.I)).strip()[:90] or "Document"
    if not stem.startswith(TAILORED_PREFIX):
        stem = TAILORED_PREFIX + stem
    filename = f"{stem}.{fmt}"
    data = _pdf(markdown_to_html(markdown)) if fmt == "pdf" else _docx(markdown)
    knowledge.add_document(filename, data, source="made by agent")
    return filename
