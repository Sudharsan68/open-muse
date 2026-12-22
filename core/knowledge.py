"""Uploaded documents: text extraction, chunking and keyword (BM25) search."""
from __future__ import annotations

import io
import re

from . import db
from .config import DATA_DIR

KB_DIR = DATA_DIR / "knowledge"
CHUNK_CHARS = 1200
OVERLAP = 200
SUPPORTED = ["pdf", "docx", "txt", "md", "csv", "json", "html"]

_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def extract_text(filename: str, data: bytes) -> str:
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext == "pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        return "\n\n".join((p.extract_text() or "") for p in reader.pages)
    if ext == "docx":
        import docx

        d = docx.Document(io.BytesIO(data))
        paras = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                paras.append(" | ".join(c.text for c in row.cells))
        return "\n".join(paras)
    if ext == "html":
        from bs4 import BeautifulSoup

        return BeautifulSoup(data, "html.parser").get_text("\n")
    return data.decode("utf-8", errors="replace")


def _chunk(text: str) -> list[str]:
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    chunks, i = [], 0
    while i < len(text):
        chunks.append(text[i : i + CHUNK_CHARS])
        i += CHUNK_CHARS - OVERLAP
    return chunks


def add_document(filename: str, data: bytes, source: str = "upload") -> int:
    """Keep the original file on disk and index its text in Postgres. Returns the chunk count."""
    (KB_DIR / "files").mkdir(parents=True, exist_ok=True)
    (KB_DIR / "files" / filename).write_bytes(data)
    text = extract_text(filename, data)
    chunks = _chunk(text)
    with db.transaction() as c:
        c.execute("DELETE FROM documents WHERE name=%s", (filename,))
        c.execute("INSERT INTO documents (name,source,chars) VALUES (%s,%s,%s)", (filename, source, len(text)))
        for i, ch in enumerate(chunks):
            c.execute("INSERT INTO chunks (doc_name,idx,text) VALUES (%s,%s,%s)", (filename, i, ch.replace("\x00", "")))
    return len(chunks)


def add_text(name: str, text: str, source: str) -> int:
    return add_document(name if "." in name else f"{name}.md", text.encode("utf-8"), source)


def list_documents() -> list[dict]:
    return db.rows("""SELECT d.name, d.source, d.chars, count(c.idx) AS chunks FROM documents d
                      LEFT JOIN chunks c ON c.doc_name = d.name GROUP BY d.name ORDER BY d.created DESC""")


def delete_document(name: str) -> None:
    db.run("DELETE FROM documents WHERE name=%s", (name,))
    f = KB_DIR / "files" / name
    if f.exists():
        f.unlink()


def get_document_text(name: str, max_chars: int = 15000) -> str:
    chunks = [r["text"] for r in db.rows("SELECT text FROM chunks WHERE doc_name=%s ORDER BY idx", (name,))]
    if not chunks and not db.one("SELECT 1 AS x FROM documents WHERE name=%s", (name,)):
        return f"No document named {name!r}."
    text = "".join(c if i == 0 else c[OVERLAP:] for i, c in enumerate(chunks))
    return text[:max_chars] + ("\n…[truncated]" if len(text) > max_chars else "")


def search(query: str, k: int = 4) -> list[dict]:
    """Ranked full-text search (any of the query words; documents with more of them rank higher)."""
    words = [w for w in _tokens(query) if len(w) > 1]
    if not words:
        return []
    tsq = " | ".join(words)
    hits = db.rows("""SELECT doc_name AS doc, idx AS chunk, text,
                             round(ts_rank_cd(tsv, to_tsquery('english', %s))::numeric, 3)::float AS score
                      FROM chunks WHERE tsv @@ to_tsquery('english', %s)
                      ORDER BY score DESC LIMIT %s""", (tsq, tsq, k))
    return hits
