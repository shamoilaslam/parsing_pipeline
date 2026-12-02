"""Local first: Nemotron reads every scanned page, and only the pages it cannot be trusted on go out.

A page goes to the second reader (LlamaParse, with Gemini then OpenAI behind it) when:

* ``failed``: Nemotron gave nothing usable for it;
* ``urdu``: its text is mostly Arabic script.  Nemotron's own Urdu measured 17-42% character error on the
  casefile against 2-14% from LlamaParse, so an Urdu page is always read again, Urdu named first;
* ``unread_ink``: there is text-like ink on the page that none of Nemotron's blocks covers, which is what a
  dropped paragraph leaves (on the casefile: no false alarm on 107 good pages, 87% of dropped paragraphs found);
* ``repeated_line``: Nemotron has the same long line twice.  That is often real (a salutation in an e-mail
  chain, table rows), so it only asks for a second opinion.

Those checks only look for failures somebody has already seen.  ``audit`` covers the rest: a sample of the
pages nothing flagged is read by the second reader too, and the two readings are compared.  The audit never
replaces a reading; it records the agreement on the page's route and flags a page where the readers
disagree, so how far the first reader can be trusted is measured on the document in hand.

The two readings are compared, never merged.  A reading that repeats a line more often than the other one
has is not preferred: a duplicated line is the one thing a reader can add that is not on the page.  Each page
records its reader, why it was sent and any flag.  With no second reader (``--policy local``) nothing is
sent and the reasons are kept as flags for review.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, Callable

import cv2
import fitz
import numpy as np
from rapidfuzz import fuzz

from docintel.engines.base import Policy
from docintel.engines.nemotron_engine import assemble
from docintel.marks import find_handwriting, find_stamps, find_unaccounted

URDU_SHARE = 0.3  # of a page's letters in Arabic script: an Urdu page
MIN_REPEAT_CHARS = 25  # shorter lines (a heading, "Page 2", a table cell) repeat legitimately
CHECK_ZOOM = 2.0
AGREE = 90  # similarity (0-100) of two readings of a page below which the readers are said to disagree
_ARABIC = re.compile(r"[؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿]")

Missing = Callable[[np.ndarray, dict[str, Any]], bool]  # (page image in BGR, page) -> is something left unread


def _lines(page: dict[str, Any]) -> list[str]:
    return [line for block in page.get("blocks") or [] for line in block.get("text", "").split("\n")]


def _key(line: str) -> str:
    return re.sub(r"\s+", " ", line).strip().lower()


def repeated_lines(lines: list[str]) -> dict[str, int]:
    """Long lines that occur more than once, with their counts."""
    counts = Counter(_key(line) for line in lines if len(line.strip()) >= MIN_REPEAT_CHARS)
    return {line: count for line, count in counts.items() if count > 1}


def _repeats_more(reading: dict[str, Any], other: dict[str, Any]) -> bool:
    """``reading`` has some long line more often than ``other`` does."""
    theirs = Counter(_key(line) for line in _lines(other))
    return any(count > theirs.get(line, 0) for line, count in repeated_lines(_lines(reading)).items())


def is_urdu(page: dict[str, Any]) -> bool:
    text = " ".join(_lines(page))
    letters = sum(char.isalpha() for char in text)
    return bool(letters) and len(_ARABIC.findall(text)) >= URDU_SHARE * letters


def unread_ink(image: np.ndarray, page: dict[str, Any]) -> bool:
    """Ink no block covers, of the kind text leaves (rules, shadows and edge strips are not counted).

    Coloured stamps and pen notes are left out too: the marks pass finds and reads them on their own, so a
    page is not read again for its RECEIVED stamp.
    """
    sx, sy = image.shape[1] / page["width"], image.shape[0] / page["height"]
    covered = [(int(b["bbox"][0] * sx), int(b["bbox"][1] * sy), int(b["bbox"][2] * sx), int(b["bbox"][3] * sy))
               for b in page.get("blocks") or [] if b.get("bbox")]
    covered += find_stamps(image) + find_handwriting(image)
    return bool(find_unaccounted(image, covered))


def _words(page: dict[str, Any]) -> str:
    return re.sub(r"[\W_]+", " ", " ".join(_lines(page)).lower()).strip()


def agreement(first: dict[str, Any], second: dict[str, Any]) -> int:
    """How alike two readings of a page are, 0-100, ignoring case, punctuation and layout."""
    return round(fuzz.ratio(_words(first), _words(second)))


def _image(page: fitz.Page) -> np.ndarray:
    pix = page.get_pixmap(matrix=fitz.Matrix(CHECK_ZOOM, CHECK_ZOOM))
    rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, pix.n)[:, :, :3]
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def _route(reader: str, sent_because: list[str] | None = None, flags: list[str] | None = None) -> dict[str, Any]:
    return {"reader": reader, "sent_because": sent_because or [], "flags": flags or []}


class CascadeEngine:
    def __init__(self, local: Any, cloud: Any | None, *, missing: Missing = unread_ink, audit: float = 0.0) -> None:
        self._local, self._cloud, self._missing, self._audit = local, cloud, missing, audit
        self.policy: Policy = "third_party" if cloud is not None else "local"
        self._local_name = getattr(local, "name", "nemotron-parse")
        self.name = f"{self._local_name}+{getattr(cloud, 'name', 'none')}" if cloud is not None else self._local_name

    def _reasons(self, doc: fitz.Document, page: dict[str, Any]) -> list[str]:
        if page.get("extraction") == "failed":
            return ["failed"]
        why = ["urdu"] if is_urdu(page) else []
        if self._missing(_image(doc[page["page_number"] - 1]), page):
            why.append("unread_ink")
        if repeated_lines(_lines(page)):
            why.append("repeated_line")
        return why

    def _choose(self, first: dict[str, Any], second: dict[str, Any] | None, why: list[str]) -> dict[str, Any]:
        cloud_name = getattr(self._cloud, "name", "second-reader")
        if second is None or second.get("extraction") == "failed" or not second.get("blocks"):
            return {**first, "route": _route(self._local_name, why, ["second_reader_failed"])}
        if "failed" in why or "urdu" in why:
            return {**second, "route": _route(second["blocks"][0].get("source", cloud_name), why)}
        if _repeats_more(second, first):
            return {**first, "route": _route(self._local_name, why, ["second_reading_repeats_a_line"])}
        if why == ["repeated_line"] and not _repeats_more(first, second):
            return {**first, "route": _route(self._local_name, why)}  # the second reader sees the repeat too
        return {**second, "route": _route(second["blocks"][0].get("source", cloud_name), why)}

    def _read_again(self, pdf: Path, output_dir: Path | None, stem: str | None, reasons: dict[int, list[str]]) -> dict[int, dict[str, Any]]:
        urdu = [n for n, why in reasons.items() if "urdu" in why]
        rest = [n for n, why in reasons.items() if why and "urdu" not in why]
        second: dict[int, dict[str, Any]] = {}
        for group, languages in ((urdu, ["ur", "en"]), (rest, None)):
            if group:
                result = self._cloud.parse(pdf, output_dir, stem=stem, pages=group, languages=languages)
                second.update({p["page_number"]: p for p in result["pages"] if p["page_number"] in group})
        return second

    def _audit_pages(self, pdf: Path, output_dir: Path | None, stem: str | None, by_number: dict[int, dict[str, Any]],
                     reasons: dict[int, list[str]], warnings: list[str]) -> None:
        clean = [n for n in sorted(reasons) if not reasons[n] and by_number[n].get("blocks")]
        step = max(1, round(1 / self._audit))
        sample = clean[::step]  # evenly spread, always starting with the first clean page
        if not sample:
            return
        try:
            second = self._cloud.parse(pdf, output_dir, stem=stem, pages=sample)
        except Exception as error:  # a failed audit costs only the audit
            warnings.append(f"audit_failed: {type(error).__name__}: {error}")
            return
        for other in second["pages"]:
            n = other["page_number"]
            if n not in sample or not other.get("blocks"):
                continue
            score = agreement(by_number[n], other)
            route = by_number[n]["route"]
            route["audit"] = {"agreement": score, "reader": other["blocks"][0].get("source", getattr(self._cloud, "name", "second-reader"))}
            if score < AGREE:
                route["flags"] = [*route["flags"], "readers_disagree"]

    def parse(self, pdf: Path, output_dir: Path | None, *, stem: str | None = None, pages: list[int] | None = None) -> dict[str, Any]:
        try:
            first = self._local.parse(pdf, output_dir, stem=stem, pages=pages)
        except Exception as error:
            if self._cloud is None:
                raise
            result = self._cloud.parse(pdf, output_dir, stem=stem, pages=pages)
            result["document"]["warnings"].append(f"nemotron_failed: {type(error).__name__}: {error}")
            for page in result["pages"]:
                if page.get("blocks"):
                    page["route"] = _route(page["blocks"][0].get("source", self.name), ["first_reader_failed"])
            return result
        by_number = {page["page_number"]: page for page in first["pages"]}
        with fitz.open(pdf) as doc:
            wanted = pages if pages is not None else list(range(1, doc.page_count + 1))
            reasons = {n: self._reasons(doc, by_number[n]) for n in wanted}
            pdf_metadata = dict(doc.metadata or {})
        warnings = list(first["document"].get("warnings") or [])
        for n in wanted:
            by_number[n]["route"] = _route(self._local_name)
        if any(reasons.values()):
            if self._cloud is None:
                for n, why in reasons.items():
                    by_number[n]["route"]["flags"] = why
            else:
                try:
                    second = self._read_again(pdf, output_dir, stem, reasons)
                except Exception as error:  # the cloud being down costs only the second look
                    warnings.append(f"second_reader_failed: {type(error).__name__}: {error}")
                    for n, why in reasons.items():
                        if why:
                            by_number[n]["route"]["flags"] = [*why, "second_reader_failed"]
                else:
                    for n, why in reasons.items():
                        if why:
                            by_number[n] = self._choose(by_number[n], second.get(n), why)
        if self._cloud is not None and self._audit > 0:
            self._audit_pages(pdf, output_dir, stem, by_number, reasons, warnings)
        result = assemble(pdf, [by_number[n] for n in sorted(by_number)], pdf_metadata, self.name)
        result["document"]["warnings"] = warnings
        return result
