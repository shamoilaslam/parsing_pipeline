"""LlamaParse reads the pages we cannot read locally: scans, photos, Urdu, broken text layers.

Triage keeps every page with a readable text layer local.  The rest of a document goes to LlamaParse in
one job, at the ``agentic`` tier with its cost optimiser (simple pages are read by a cheaper tier).
Then, page by page:

* a page read with low confidence, or not read, is sent again at ``agentic_plus``, and the better reading kept;
* a page still not read goes to a backup vision model (Gemini, then OpenAI), text only, flagged for review;
* a page nobody could read fails alone, with its reason.

What reaches LlamaParse is not kept there: caching is off, and the job and the uploaded file are deleted as
soon as the result is saved here (``<out>/_llamaparse``), which is also what makes a rerun free.  The region
is the EU.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import fitz

from docintel.engines.base import Policy
from docintel.engines.native import _is_rtl, _script
from docintel.engines.nemotron_engine import Failure, _failed_page, _unread_page, assemble
from docintel.quality import text_quality

EU_BASE_URL = "https://api.cloud.eu.llamaindex.ai"
# Pinned per tier (the same request gives the same parser).  Each tier offers its own versions, and a version a
# tier does not offer is rejected with a 422: agentic_plus has no 2026-07-24.
VERSIONS = {"fast": "2026-07-24", "cost_effective": "2026-07-24", "agentic": "2026-07-24", "agentic_plus": "2026-11-27"}
AGENTIC_TIERS = {"agentic", "agentic_plus"}
STRONGEST = "agentic_plus"
CONFIDENCE_BAR = 0.6  # below this a page is read again by the strongest tier
BACKUP_ZOOM = 2.0

# What each LlamaParse item becomes, in the research schema's types.  An image is kept only for its caption.
BLOCK_TYPE = {
    "text": "text", "heading": "heading", "code": "text", "link": "text", "list": "list", "table": "table",
    "header": "header", "footer": "footer", "image": "text",  # the facts layer calls it a caption (layout_class "image")
}

Backup = Callable[[bytes], "tuple[str, str] | None"]  # page image (PNG) -> (text, provider) or None


# Published credits per page (docs, 2026-12).  Used only when a job does not report its own usage.
CREDITS_PER_PAGE = {"fast": 1.0, "cost_effective": 3.0, "agentic": 10.0, "agentic_plus": 25.0}


def credits_used(result: dict[str, Any], tier: str) -> float:
    """What a job cost: its own report, else the published rate per page (a cost-optimised page at cost_effective)."""
    reported = ((result.get("job") or {}).get("usage") or {}).get("credits")
    if reported is not None:
        return float(reported)
    pages = (result.get("metadata") or {}).get("pages") or []
    return sum(CREDITS_PER_PAGE["cost_effective"] if page.get("cost_optimized") else CREDITS_PER_PAGE[tier] for page in pages)


def clean_key(value: str | None) -> str | None:
    """A key as it was meant: a pasted one often carries a newline, quotes, ``Bearer`` or ``NAME=`` around it."""
    if not value:
        return None
    key = value.strip().strip("\"'").strip()
    key = re.sub(r"^[Bb][Ee][Aa][Rr][Ee][Rr]\s+|^[A-Z][A-Z0-9_]*\s*=\s*", "", key).strip().strip("\"'").strip()  # NAME= is upper-case: a key is not
    return key or None


def pick_key(env: Mapping[str, str]) -> str | None:
    """The EU key when there is one: a key only works in the region it was created in (EU_BASE_URL is EU)."""
    return clean_key(env.get("LLAMA_CLOUD_API_KEY_EU")) or clean_key(env.get("LLAMA_CLOUD_API_KEY"))


def api_key() -> str | None:
    return pick_key(os.environ)


def request_config(pages: list[int], languages: list[str], tier: str) -> dict[str, Any]:
    processing: dict[str, Any] = {"ocr_parameters": {"languages": languages}}
    if tier in AGENTIC_TIERS:
        processing["cost_optimizer"] = {"enable": True}
    return {
        "tier": tier,
        "version": VERSIONS[tier],
        "page_ranges": {"target_pages": ",".join(str(page) for page in pages)},
        "processing_options": processing,
        "output_options": {"extract_printed_page_number": True},
        "disable_cache": True,
        "expand": ["items", "metadata"],
    }


def languages_for(text: str) -> list[str]:
    """Urdu first when the document's own text is mostly Urdu or legacy Urdu glyphs; English first otherwise."""
    urdu = sum(1 for char in text if _is_rtl(char) or 0xE000 <= ord(char) <= 0xF8FF)
    latin = sum(1 for char in text if char.isascii() and char.isalpha())
    return ["ur", "en"] if urdu > latin else ["en", "ur"]


def _text(item: dict[str, Any]) -> str:
    kind = item.get("type")
    if kind == "table":
        return "\n".join("\t".join("" if cell is None else str(cell) for cell in row) for row in item.get("rows") or [])
    if kind in ("list", "header", "footer"):
        joiner = "\n" if kind == "list" else " "
        return joiner.join(text for sub in item.get("items") or [] if (text := _text(sub)))
    if kind == "image":
        return (item.get("caption") or "").strip()
    return (item.get("value") or "").strip()


def _bbox(boxes: list[dict[str, float]] | None, width: float, height: float) -> list[float] | None:
    if not boxes:
        return None
    return [min(b["x"] for b in boxes), min(b["y"] for b in boxes),
            max(b["x"] + b["w"] for b in boxes), max(b["y"] + b["h"] for b in boxes)]


def _page(page: dict[str, Any], meta: dict[str, Any], tier: str) -> dict[str, Any]:
    number, width, height = page["page_number"], page["page_width"], page["page_height"]
    confidence = meta.get("confidence")
    blocks = []
    for item in page.get("items") or []:
        text = _text(item)
        if not text:
            continue
        has_rtl = any(_is_rtl(char) for char in text)
        bbox = _bbox(item.get("bbox"), width, height)
        score, reasons = (confidence, ["llamaparse_page_confidence"]) if confidence is not None else text_quality(text)
        block = {
            "id": f"p{number}_b{len(blocks)}", "type": BLOCK_TYPE.get(item.get("type"), "text"), "layout_class": item.get("type"),
            "text": text, "markdown": text, "bbox": bbox or [0.0, 0.0, width, height], "reading_order": len(blocks),
            "language": _script(text), "source": f"llamaparse-{tier}", "contains_rtl": has_rtl,
            "confidence": {"score": score, "reasons": reasons + ([] if bbox else ["no_box_from_engine"])},
            "rtl": {"contains_rtl": has_rtl, "text_status": "logical_model"},
        }
        if item.get("type") == "table":
            block["rows"] = [["" if cell is None else str(cell) for cell in row] for row in item.get("rows") or []]
        blocks.append(block)
    return {
        "page_number": number, "width": width, "height": height, "rotation": meta.get("original_orientation_angle") or 0,
        "printed_page_number": meta.get("printed_page_number"), "blocks": blocks,
        "markdown": "\n\n".join(block["text"] for block in blocks),
        "confidence": confidence if confidence is not None else 0.0, "extraction": "scanned",
    }


def pages_from_result(result: dict[str, Any], tier: str) -> dict[int, dict[str, Any] | Failure]:
    meta = {entry["page_number"]: entry for entry in (result.get("metadata") or {}).get("pages") or []}
    pages: dict[int, dict[str, Any] | Failure] = {}
    for page in (result.get("items") or {}).get("pages") or []:
        if page.get("success") is False:
            pages[page["page_number"]] = Failure(f"LlamaParse: {page.get('error') or 'page not parsed'}")
        else:
            pages[page["page_number"]] = _page(page, meta.get(page["page_number"], {}), tier)
    return pages


class LlamaCloudClient:
    """Upload, parse, then delete both the job and the file.  Nothing is left behind on LlamaCloud."""

    def __init__(self, sdk: Any = None, base_url: str = EU_BASE_URL, key: str | None = None) -> None:
        if sdk is None:
            from llama_cloud import LlamaCloud

            sdk = LlamaCloud(api_key=key or api_key(), base_url=base_url)
        self._sdk = sdk

    def parse_file(self, pdf: Path, config: dict[str, Any]) -> dict[str, Any]:
        with open(pdf, "rb") as handle:
            uploaded = self._sdk.files.create(file=handle, purpose="parse")
        response = None
        try:
            response = self._sdk.parsing.parse(file_id=uploaded.id, **config)
            return response.model_dump(mode="json")
        finally:
            for delete, ident in ((self._sdk.parsing.delete, response.job.id if response else None),
                                  (self._sdk.files.delete, uploaded.id)):
                if ident:
                    try:
                        delete(ident)
                    except Exception:  # deletion is best effort; LlamaCloud also deletes within 48 hours
                        pass


def _backup_page(page: fitz.Page, text: str, provider: str) -> dict[str, Any]:
    number, width, height = page.number + 1, float(page.rect.width), float(page.rect.height)
    has_rtl = any(_is_rtl(char) for char in text)
    block = {
        "id": f"p{number}_v0", "type": "text", "layout_class": "backup", "text": text, "markdown": text,
        "bbox": [0.0, 0.0, width, height], "reading_order": 0, "language": _script(text), "source": f"vlm-{provider}",
        "contains_rtl": has_rtl, "needs_review": True,
        "confidence": {"score": text_quality(text)[0], "reasons": ["fallback_vlm", "page_box_only"]},
        "rtl": {"contains_rtl": has_rtl, "text_status": "logical_model"},
    }
    return {"page_number": number, "width": width, "height": height, "rotation": 0, "blocks": [block],
            "markdown": text, "confidence": block["confidence"]["score"], "extraction": "scanned"}


class LlamaParseEngine:
    policy: Policy = "third_party"

    def __init__(self, client: Any, *, tier: str = "agentic", backup: Backup | None = None,
                 max_credits: float | None = None, bar: float = CONFIDENCE_BAR) -> None:
        self._client, self._tier, self._backup, self._max_credits, self._bar = client, tier, backup, max_credits, bar
        self.name = f"llamaparse-{tier}"

    def _spend(self, cache: Path, credits: float | None = None) -> float:
        ledger = cache / "usage.json"
        spent = json.loads(ledger.read_text(encoding="utf-8"))["credits"] if ledger.exists() else 0.0
        if credits is not None:
            spent += credits
            ledger.write_text(json.dumps({"credits": spent}), encoding="utf-8")
        return spent

    def _run(self, pdf: Path, pages: list[int], languages: list[str], tier: str, cache: Path) -> dict[int, Any]:
        config = request_config(pages, languages, tier)
        key = hashlib.sha1((str(Path(pdf).resolve()) + json.dumps(config, sort_keys=True)).encode()).hexdigest()[:10]
        saved = cache / f"{Path(pdf).stem}_{key}.json"
        if saved.exists():
            result = json.loads(saved.read_text(encoding="utf-8"))
        else:
            if self._max_credits is not None and self._spend(cache) >= self._max_credits:
                raise RuntimeError(f"LlamaParse credit budget of {self._max_credits} reached; nothing more was sent")
            result = self._client.parse_file(pdf, config)
            saved.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            self._spend(cache, credits_used(result, tier))
        read = pages_from_result(result, tier)
        return {page: read.get(page, Failure("LlamaParse returned nothing for this page")) for page in pages}

    def parse(self, pdf: Path, output_dir: Path | None, *, stem: str | None = None, pages: list[int] | None = None,
              languages: list[str] | None = None) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as scratch, fitz.open(pdf) as doc:
            cache = (output_dir or Path(scratch)) / "_llamaparse"
            cache.mkdir(parents=True, exist_ok=True)
            wanted = pages if pages is not None else list(range(1, doc.page_count + 1))
            languages = languages or languages_for("".join(page.get_text() for page in doc))
            read = self._run(pdf, wanted, languages, self._tier, cache)
            warnings = []
            low = [n for n, page in read.items() if isinstance(page, Failure) or page["confidence"] < self._bar]
            if low and self._tier != STRONGEST:
                try:
                    again = self._run(pdf, low, languages, STRONGEST, cache)
                except Exception as error:  # a second look that fails must not cost the first reading
                    warnings.append(f"llamaparse_escalation_failed: {type(error).__name__}: {error}")
                    again = {n: Failure("escalation failed") for n in low}
                for n in low:
                    first, second = read[n], again[n]
                    if not isinstance(second, Failure) and (isinstance(first, Failure) or second["confidence"] > first["confidence"]):
                        read[n] = second
            for n in [n for n, page in read.items() if isinstance(page, Failure)]:
                answer = self._backup(doc[n - 1].get_pixmap(matrix=fitz.Matrix(BACKUP_ZOOM, BACKUP_ZOOM)).tobytes("png")) if self._backup else None
                if answer:
                    read[n] = _backup_page(doc[n - 1], *answer)
            if all(isinstance(page, Failure) for page in read.values()):
                raise RuntimeError(next(iter(read.values())).reason)  # nothing read: let the pipeline fall back
            document_pages = []
            for page in doc:
                number = page.number + 1
                item = read.get(number)
                document_pages.append(
                    _unread_page(page) if item is None else _failed_page(page, item.reason) if isinstance(item, Failure) else item
                )
            pdf_metadata = dict(doc.metadata or {})
        result = assemble(pdf, document_pages, pdf_metadata, self.name)
        result["document"]["warnings"].extend(warnings)
        return result
