"""Split a run of pages into documents.

A case file often arrives as one PDF of many documents.  A page starts a new
document when its opening is a title the page before did not already show;
a page without one continues the document before it.  Each document's kind is then
read from all its pages, so a page-one title and the body cues vote together.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from docintel.parsed import documents

from docintel.understand.classify import CUES, Classification, classify
from docintel.understand.doctype import decide

# How much of a page counts as its opening line(s).
OPENING_CHARS = 90
# Cues that name a document at its top (a title or a form heading).  The weaker cues a
# classifier also uses -- "versus", "petition", "police station" -- turn up in the first
# line of any continuation page of a judgment, so they never open a document.
OPENERS = {
    "first_information_report", "order_sheet", "grant_of", "affidavit", "statement_of_witness",
    "medico_legal", "an_act_to", "agreement", "non_disclosure", "addendum", "salutation", "reference",
    "notification", "application_for", "minutes_of", "ledger", "report_extract", "from_to", "judgment",
}


@dataclass(frozen=True)
class Segment:
    first_page: int  # 1-based, inclusive
    last_page: int
    kind: str
    confidence: float
    reasons: tuple[str, ...]


def _opening_kinds(text: str) -> set[str]:
    opening = text.strip()[:OPENING_CHARS]
    return {
        kind
        for kind, cues in CUES.items()
        for name, pattern in cues.items()
        if name in OPENERS and pattern.search(opening)
    }


def _kind(page_texts: list[str], pages: list[int]) -> Classification:
    return classify(chr(10).join(page_texts[index] for index in pages))


def segment(page_texts: list[str]) -> list[Segment]:
    groups: list[list[int]] = []
    previous: set[str] = set()
    for index, text in enumerate(page_texts):
        opening = _opening_kinds(text)
        # A title starts a document only if the page before did not already show it (a running
        # header) and the document so far is not of that kind (a judgment quoting "judgment").
        starts = not groups or bool(opening - previous and _kind(page_texts, groups[-1]).kind not in opening)
        if starts:
            groups.append([index])
        else:
            groups[-1].append(index)
        previous = opening
    return [
        Segment(group[0] + 1, group[-1] + 1, (result := _kind(page_texts, group)).kind, result.confidence, result.reasons)
        for group in groups
    ]


def classify_folder(parsed: Path, brain: Any = None, hints: dict[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """What each parsed file is, and the documents inside it.

    A file is named by its first document; ``documents`` lists every document with its pages.  Each
    document's kind is decided by ``docintel.understand.doctype.decide``: the model (``brain``) when there
    is one, checked against its quote, with the keyword rules as a second opinion.  ``hints`` (stem ->
    kind) is what the intake already knows from the original file; it decides without a model.
    """
    types = {}
    for stem, document in documents(parsed):
        if hints and stem in hints:
            entry = {"kind": hints[stem], "confidence": 1.0, "reasons": ["intake:original_type"], "source": "intake",
                     "needs_review": False, "evidence": None, "court_decision": False}
            types[stem] = {**entry, "documents": [{"first_page": 1, "last_page": len(document["pages"]), **entry}]}
            continue
        texts = [chr(10).join(block["text"] for block in page["blocks"]) for page in document["pages"]]
        found = segment(texts) or [Segment(1, 0, "unknown", 0.0, ())]
        parts = []
        for part in found:
            pages = document["pages"][part.first_page - 1 : part.last_page]
            rules = Classification(part.kind, part.confidence, part.reasons)
            parts.append({"first_page": part.first_page, "last_page": part.last_page, **decide(pages, rules, brain)})
        first = parts[0]
        types[stem] = {key: first[key] for key in ("kind", "court_decision", "confidence", "reasons", "source", "needs_review", "evidence")}
        types[stem]["documents"] = parts
    return types
