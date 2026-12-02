"""What a document is: a language model names it in its own words and must quote its proof.

The model is shown the opening of the document and answers with a kind, whether it is a court's decision,
and the words that show it.  The kind is free text, so a will, a lease or a sale deed needs no change here.
The answer stands only if the quote is found in the parsed text (``docintel.agent.ground``); otherwise it
is rejected and said so.  The keyword rules (``docintel.understand.classify``) only know the documents
someone has already looked at, so they are a second opinion and never a verdict: agreement is the most
trusted answer, a disagreement about whether it is a court decision is marked for review, and with no
model (``--policy local``, no key) the rules answer alone and are always marked for review.  A model that
says "other" is believed: it is better to say "other" than to call a pleading a judgment because it quotes one.

Only a verified court decision gets the court outputs (``court_document``).

Where the intake already knows the type from the original file (an e-mail, a spreadsheet, a chat, a
deck), that is the answer and no model is asked.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Protocol

from docintel.agent.ground import ground
from docintel.understand.classify import Classification

COURT_KINDS = {"judgment", "order"}
SHOWN_CHARS = 3000  # of the document's opening text the model sees
MAX_LABEL = 60
RULES_SURE = 0.6  # a court decision the rules alone find still gets the court outputs at this confidence (no model: --policy local)

INTAKE_KINDS = {".eml": "email", ".msg": "email", ".xlsx": "spreadsheet", ".xlsm": "spreadsheet", ".xls": "spreadsheet",
                ".csv": "spreadsheet", ".pptx": "presentation", ".ppt": "presentation"}

GUIDE = {
    "judgment": "a court's decision with its reasons",
    "order": "a court order or order sheet, or an authority's order granting or rejecting something",
    "pleading": "a party's filing: petition, plaint, written statement, memorial, claim, brief, appeal",
    "witness_statement": "a witness's own statement of what they know",
    "affidavit": "a sworn statement by a deponent",
    "report": "an expert, technical or audit report",
    "minutes": "minutes of a meeting",
    "ledger": "a list of payments, accounts or financial entries",
    "contract": "an agreement, addendum, deed or memorandum of understanding",
    "letter": "a letter",
    "email": "an e-mail or e-mail chain",
    "notice": "a notice or notification",
    "application": "an application or request to an authority",
}

PROMPT = """What kind of document is this?  Answer with JSON only:
{{"kind": <the kind of document, named as a lawyer would, in a few words>, "court_decision": <true if a court or tribunal issued it as its decision or order, else false>, "kind_quote": <words copied exactly from the document that show its kind>}}
For example: {guide}; or any other kind.
Judge by what the document is, not by what it mentions: a petition that quotes a judgment is a pleading.
The quote must be copied exactly from the text below, never reworded.  If you are not sure, answer "other" with no quote.

{text}
"""


class Brain(Protocol):
    def json(self, prompt: str) -> dict[str, Any] | None: ...


def intake_kind(original_name: str | None, *, is_chat: bool = False) -> str | None:
    """The kind the intake already knows from the original file, or None."""
    if is_chat:
        return "chat"
    return INTAKE_KINDS.get(Path(original_name).suffix.lower()) if original_name else None


def is_court(entry: dict[str, Any]) -> bool:
    """Whether the document is a court's decision; entries from before the flag are told by their kind."""
    return bool(entry.get("court_decision", entry.get("kind") in COURT_KINDS))


def court_document(entry: dict[str, Any]) -> bool:
    """A court decision nobody doubts: only these get the court outputs.

    With no model to ask (``--policy local``) a document the rules are sure is a court decision keeps them, as
    before: the research layer must not lose its judgments.  The entry stays marked for review.
    """
    alone = entry.get("source") == "rules" and entry.get("confidence", 0) >= RULES_SURE
    return is_court(entry) and (not entry.get("needs_review") or alone)


def _label(value: Any) -> str | None:
    """The model's kind as a short lower-case label, or None when it is not one."""
    if not isinstance(value, str):
        return None
    label = re.sub(r"[^\w\s/()-]", " ", value.lower()).replace("_", " ")
    label = re.sub(r"\s+", " ", label).strip()
    return label if label and len(label) <= MAX_LABEL else None


def _shown(pages: list[dict[str, Any]]) -> str:
    text = "\n".join(f"[PAGE {page['page_number']}]\n" + "\n".join(block["text"] for block in page["blocks"]) for page in pages)
    return text[:SHOWN_CHARS]


def _ask(pages: list[dict[str, Any]], brain: Brain) -> tuple[str | None, bool, dict[str, Any] | None, dict[str, Any] | None]:
    """(kind, court_decision, evidence, rejected) from the model; kind None when it gave no usable answer."""
    guide = ", ".join(GUIDE)
    answer = brain.json(PROMPT.format(guide=guide.replace("_", " "), text=_shown(pages)))
    if not isinstance(answer, dict):
        return None, False, None, None
    kind, quote = _label(answer.get("kind")), answer.get("kind_quote")
    if kind == "other":
        return "other", False, None, None
    found = ground(quote, pages) if kind and isinstance(quote, str) else None
    if not found:
        return None, False, None, {"kind": kind or answer.get("kind"), "quote": quote}
    evidence = {"text": quote, "page": found.page, "block_id": found.block_id, "bbox": found.bbox}
    return kind, answer.get("court_decision") is True, evidence, None


def decide(pages: list[dict[str, Any]], rules: Classification, brain: Brain | None) -> dict[str, Any]:
    kind, court, evidence, rejected = _ask(pages, brain) if brain is not None else (None, False, None, None)
    rules_court = rules.kind in COURT_KINDS
    result: dict[str, Any] = {"rules_kind": rules.kind, "reasons": list(rules.reasons), "evidence": evidence}
    if rejected:
        result["rejected"] = rejected
    if kind == "other":
        return {**result, "kind": "other", "court_decision": False, "confidence": 0.5, "source": "model", "needs_review": True}
    if kind is not None:
        agree = kind.replace(" ", "_") == rules.kind
        return {**result, "kind": kind, "court_decision": court, "confidence": 0.95 if agree else 0.8,
                "source": "model+rules" if agree else "model",
                "needs_review": rules.kind != "unknown" and court != rules_court}
    # keywords alone only fit documents someone has already seen: always for review, never a verdict
    return {**result, "kind": rules.kind, "court_decision": rules_court, "confidence": round(rules.confidence, 3),
            "source": "rules", "needs_review": True}
