---
name: document-summary
description: "Summarize an uploaded PDF or document into key points, decisions, numbers and open questions."
---

# Document summary

1. Find the document: `read_document(name)` (names are listed in the system prompt).
2. Output:
   - **TL;DR** — 2 sentences.
   - **Key points** — 5-8 bullets.
   - **Numbers & dates** — anything quantitative.
   - **Action items / open questions**.
3. Quote short passages when precision matters, citing `[doc #chunk]`.
