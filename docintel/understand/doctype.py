"""What a document is: a language model picks from a closed list and must quote its proof.

The model is shown the opening of the document and answers with a kind and the words that show it.  The
answer stands only if the kind is on the list and the quote is found in the parsed text
(``docintel.agent.ground``); otherwise it is rejected and said so.  The keyword rules
(``docintel.understand.classify``) are a second opinion: agreement is the most trusted answer, and a
disagreement is kept but marked for review.  With no model (``--policy local``, no key) the rules answer
alone, marked for review when they are unsure.  A model that says "other" is believed: it is better to
say "other" than to call a pleading a judgment because it quotes one.

Where the intake already knows the type from the original file (an e-mail, a spreadsheet, a chat, a
deck), that is the answer and no model is asked.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from docintel.agent.ground import ground
from docintel.understand.classify import CUES, Classification

KINDS = (*CUES, "other")
COURT_KINDS = {"judgment", "order"}
SHOWN_CHARS = 3000  # of the document's opening text the model sees
RULES_SURE = 0.6  # rules confidence below this, alone, is marked for review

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
{{"kind": <one of: {kinds}>, "kind_quote": <words copied exactly from the document that show its kind>}}
Kinds: {guide}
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


def court_document(entry: dict[str, Any]) -> bool:
    """A judgment or order nobody doubts: only these get the court outputs."""
    return entry.get("kind") in COURT_KINDS and not entry.get("needs_review")


def _shown(pages: list[dict[str, Any]]) -> str:
    text = "\n".join(f"[PAGE {page['page_number']}]\n" + "\n".join(block["text"] for block in page["blocks"]) for page in pages)
    return text[:SHOWN_CHARS]


def _ask(pages: list[dict[str, Any]], brain: Brain) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    """(kind, evidence, rejected) from the model; kind None when it gave no usable answer."""
    guide = "; ".join(f"{kind}: {meaning}" for kind, meaning in GUIDE.items())
    answer = brain.json(PROMPT.format(kinds=", ".join(KINDS), guide=guide, text=_shown(pages)))
    if not isinstance(answer, dict):
        return None, None, None
    kind, quote = answer.get("kind"), answer.get("kind_quote")
    if kind == "other":
        return "other", None, None
    if kind not in KINDS:
        return None, None, {"kind": kind, "quote": quote}
    found = ground(quote, pages) if isinstance(quote, str) else None
    if not found:
        return None, None, {"kind": kind, "quote": quote}
    return kind, {"text": quote, "page": found.page, "block_id": found.block_id, "bbox": found.bbox}, None


def decide(pages: list[dict[str, Any]], rules: Classification, brain: Brain | None) -> dict[str, Any]:
    kind, evidence, rejected = _ask(pages, brain) if brain is not None else (None, None, None)
    result: dict[str, Any] = {"rules_kind": rules.kind, "reasons": list(rules.reasons), "evidence": evidence}
    if rejected:
        result["rejected"] = rejected
    if kind == "other":
        return {**result, "kind": "other", "confidence": 0.5, "source": "model", "needs_review": True}
    if kind is not None:
        agree = kind == rules.kind
        return {**result, "kind": kind, "confidence": 0.95 if agree else 0.8, "source": "model+rules" if agree else "model",
                "needs_review": not agree and rules.kind != "unknown"}
    unsure = rules.kind == "unknown" or rules.confidence < RULES_SURE or bool(rejected)
    return {**result, "kind": rules.kind, "confidence": round(rules.confidence, 3), "source": "rules", "needs_review": unsure}
