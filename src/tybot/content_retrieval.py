"""Bounded source-context scoring for attachment lines (B-112).

Input must be an ACL-filtered, current attachment document. Context affects
retrieval only; evidence remains the original RawLine with its original hash.
No document body, query or generated text is retained here.
"""
from __future__ import annotations

import re

from . import search_index

HEADING = re.compile(r"^(#{1,6})\s+|^[■□◆◇]\s*")
TABLE_SEPARATOR = re.compile(r"^\s*\|[\s:|\-]+\|\s*$")
CONTEXT_CHARS = 512
MAX_DEPTH = 6

# These expressions expand retrieval vocabulary, never the answer's facts.
# Keep the user's wording; add only a small reviewed source-domain label.
_SOURCE_LABELS = (
    (re.compile(r"새로\s*개설|신규\s*(?:개설|개장).*현장"), "착공예정"),
    (re.compile(r"못\s*받은\s*(?:돈|대금)|받지\s*못한\s*(?:돈|대금)|미회수"), "미수금"),
    (re.compile(r"수금\s*완료|회수\s*완료"), "회수금액"),
    (re.compile(r"추정\s*이익|예상\s*이익|예상\s*수익"), "손익"),
)


def expand_query(query: str, *, question: str = "") -> str:
    text = f"{query} {question}"
    out = query
    for pattern, label in _SOURCE_LABELS:
        if pattern.search(text) and label not in out.replace(" ", ""):
            out = f"{out} {label}".strip()
    return out


def scored_lines(doc, query: str, tokens=None):
    """Yield (original line, body/context score) using constant context memory.

    A heading applies to its section; Markdown table headers apply only to that
    table. Matching a company in a row and a year/metric in its heading therefore
    works even when no single line contains the entire question. The filename
    never enters this score. Sibling sections reset their local context.
    """
    tokens = search_index.tokens_of(query) if tokens is None else tokens
    headings: dict[int, str] = {}
    header = ""
    in_table = False
    for line in doc.raw_lines:
        text = line.text or ""
        heading = HEADING.match(text.lstrip())
        if heading:
            level = len(heading.group(1)) if heading.group(1) else 2
            headings = {depth: value for depth, value in headings.items() if depth < level}
            headings[min(level, MAX_DEPTH)] = text[:CONTEXT_CHARS]
        table = text.lstrip().startswith("|")
        if table and not in_table:
            header = text[:CONTEXT_CHARS]
        if not table:
            header = ""
        in_table = table
        context = "\n".join([*headings.values(), header])
        score = search_index.score_line(tokens, query, "", text)
        # Context ranks an actual content match; it must not turn every numeric
        # row under a matching heading into an independent candidate. Structural
        # expansion reopens the table after selecting its header/matching rows.
        if score and context and not TABLE_SEPARATOR.match(text):
            score = max(score, search_index.score_line(tokens, query, "", f"{context}\n{text}"))
        yield line, score
