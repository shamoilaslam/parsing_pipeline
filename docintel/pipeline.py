"""Corpus entry point: route a folder of legal PDFs and write parsed output.

``python -m specter parse <folder> --out <dir>`` walks the folder, sends each
PDF to the engine that can read it, and writes, per document, ``<stem>.json``
(canonical), ``<stem>.md``, and ``metadata/<stem>.json``.  JSON and Markdown
stay at the output root because the Markdown references ``assets/`` relatively;
moving them into sub-folders would break those links.  A ``manifest.json``
indexes the run, including the documents that failed.

The router itself:

The canonical JSON contract stays unchanged.  Routing is decided per page, on
whether that page's own text layer is readable -- not on whether the document
as a whole looks scanned.  A page with no text, or with text that is almost
entirely private-use glyphs, is sent to OCR even when its neighbours are
perfectly good digital pages.  Documents that mix the two run both engines and
keep each page from the one that can read it.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import re
import time
from collections import Counter
from pathlib import Path

import fitz

from docintel.enrich import Enricher
from docintel.legal.enricher import LegalEnricher
from docintel.schema.v2 import upgrade
from docintel.engines.base import Engine
from docintel.engines.local import NativeEngine, OcrEngine
from docintel.engines.native import write_result
from docintel.engines.cascade import CascadeEngine
from docintel.engines.llamaparse import LlamaCloudClient, LlamaParseEngine
from docintel.engines.nemotron_engine import NemotronEngine, live_transport, log_transport
from docintel.engines.llamaparse import api_key as llamaparse_key
from docintel.engines.urdu_vision import load_dotenv
from docintel.engines.vlm_backup import backup_chain
from docintel.engines.nemotron_gpu import page_reader
from docintel.router import route
from docintel.triage import profile_page


# Run, in order, on every parsed document before it is written.
ENRICHERS: tuple[Enricher, ...] = (LegalEnricher(),)

def _page_needs_ocr(page: fitz.Page) -> bool:
    """True when a page's own text layer cannot be read (see ``docintel.router``)."""
    return route(profile_page(page)).route != "native"


def classify_pdf(pdf: Path) -> dict[str, object]:
    """Decide, per page, which engine can actually read it.

    Every page lands in exactly one of ``scan_pages`` or ``native_pages``.  An
    earlier version keyed on a page-sized image, which left pages with neither
    a dominant image nor text in neither list -- those were silently emitted
    empty.  Measured on the SC corpus that was 190 pages across 23 documents.
    """
    doc = fitz.open(pdf)
    try:
        scan_pages = []
        native_pages = []
        for index in range(doc.page_count):
            try:
                needs_ocr = _page_needs_ocr(doc[index])
            except Exception:
                # A damaged page tree still describes a page; rendering it is
                # the only remaining way to read it, and failing one page must
                # not discard the rest of the judgment.
                needs_ocr = True
            (scan_pages if needs_ocr else native_pages).append(index + 1)
        if not scan_pages:
            mode = "digital"
        elif not native_pages or len(scan_pages) >= doc.page_count * 0.5:
            mode = "scanned"
        else:
            mode = "mixed_scanned_first"
        return {"mode": mode, "page_count": doc.page_count, "scan_pages": scan_pages, "native_pages": native_pages}
    finally:
        doc.close()


def _merge_native_pages(scanned: dict[str, object], digital: dict[str, object], native_pages: list[int]) -> dict[str, object]:
    """Take the pages that have a real text layer from the digital parse.

    A mixed PDF is routed to OCR so no scanned page silently loses text, but
    OCR-ing a page whose native text is already exact throws away the better
    answer.  Each page is taken from the engine that can actually read it.
    """
    wanted = set(native_pages)
    by_number = {page["page_number"]: page for page in digital.get("pages", [])}
    pages = [by_number.get(page["page_number"], page) if page["page_number"] in wanted else page
             for page in scanned.get("pages", [])]
    order = 0
    for page in pages:
        for block in page.get("blocks", []):
            block["document_reading_order"] = order
            order += 1
    scanned["pages"] = pages
    scanned["markdown"] = "\n\n---\n\n".join(page["markdown"] for page in pages if page.get("markdown"))
    scanned["document"]["stats"]["native_pages_kept"] = len(wanted)
    scanned["document"]["extraction_mode"] = "mixed_native_and_ocr"
    return scanned


@functools.cache
def model_reader(model: str):
    """One loaded model per process, shared by every document it reads."""
    return page_reader(model)


def _scan_engine(engine: str, out: Path, nemotron_work: Path | None, nemotron_model: str | None,
                 ocr: dict[str, object], cloud: bool = False, tier: str = "agentic",
                 max_credits: float | None = None, audit: float = 0.0) -> Engine:
    """Local first: Nemotron when it can run, with LlamaParse for the pages it cannot be trusted on when the
    cloud is allowed.  Without a GPU model, LlamaParse when the cloud is allowed, else local OCR."""
    second = LlamaParseEngine(LlamaCloudClient(), tier=tier, backup=backup_chain(), max_credits=max_credits) if cloud else None
    if nemotron_model:
        reader = model_reader(nemotron_model)
        return CascadeEngine(NemotronEngine(live_transport(nemotron_work or out / "_nemotron", reader), mark_reader=reader), second, audit=audit)
    if second is not None:
        return second
    if engine == "nemotron":
        if nemotron_work is None:
            raise ValueError("engine 'nemotron' needs nemotron_work (the folder holding the GPU session's raw.jsonl) "
                             "or nemotron_model")
        return NemotronEngine(log_transport(nemotron_work))
    return OcrEngine(**ocr)


def parse_pdf(pdf: Path, out: Path, engine: str = "auto", rtl_mode: str = "image", render_scale: float = 2.0,
              preprocess_variant: str = "grayscale", retry_threshold: float = 0.45,
              stem: str | None = None, save_page_images: bool = False,
              nemotron_work: Path | None = None, nemotron_model: str | None = None, cloud: bool = False,
              tier: str = "agentic", max_credits: float | None = None, audit: float = 0.0) -> dict[str, object]:
    """Route one PDF to the engine that can read it, per page where they differ.

    Pages with a readable text layer are read natively.  The other pages go to
    LlamaParse when ``cloud`` is on.  Offline they go to Nemotron Parse (live with
    ``nemotron_model``, or from the output a GPU session left in ``nemotron_work``),
    and without either to local OCR, which also reads a document a model failed on.
    """
    route = classify_pdf(pdf)
    selected = engine if engine != "auto" else ("scanned" if route["mode"] != "digital" else "digital")
    if selected == "digital":
        result = NativeEngine(rtl_mode=rtl_mode).parse(pdf, out, stem=stem)
    else:
        ocr = dict(render_scale=render_scale, preprocess_variant=preprocess_variant,
                   retry_threshold=retry_threshold, save_page_images=save_page_images)
        scan_engine = _scan_engine(engine, out, nemotron_work, nemotron_model, ocr, cloud, tier, max_credits, audit)
        # Read only the pages that need it.  A mixed document's readable pages
        # are taken from the digital parse below, so OCR-ing them costs ~30s
        # each and the result is thrown away.
        try:
            result = scan_engine.parse(pdf, out, pages=route["scan_pages"], stem=stem)
        except Exception as error:  # a model or service failure must not lose the document
            if isinstance(scan_engine, OcrEngine) or engine in ("nemotron", "llamaparse"):
                raise
            label = "llamaparse" if isinstance(scan_engine, LlamaParseEngine) else "nemotron"
            reason = error if label == "nemotron" else f"{type(error).__name__}: {error}"
            result = OcrEngine(**ocr).parse(pdf, out, pages=route["scan_pages"], stem=stem)
            result["document"].setdefault("warnings", []).append(f"{label}_failed: {reason}")
            selected = "scanned"
        else:
            if isinstance(scan_engine, CascadeEngine):
                selected = "local_first" if scan_engine.policy == "third_party" else "nemotron"
            elif isinstance(scan_engine, LlamaParseEngine):
                selected = "llamaparse"
            elif isinstance(scan_engine, NemotronEngine):
                selected = "nemotron"
        if route["native_pages"]:
            result = _merge_native_pages(result, NativeEngine(rtl_mode=rtl_mode).parse(pdf, out, stem=stem),
                                         route["native_pages"])
    result["document"]["router"] = {"requested": engine, "selected": selected, **route}
    if stem:
        result["document"]["output_stem"] = stem
    return result


def write_metadata(result: dict[str, object], output_dir: Path) -> Path:
    """Write the citable fields on their own.

    The canonical JSON carries every block and bbox and is large; indexing a
    corpus only needs the case identity, its provenance, and how far the
    document can be trusted.  Written after ``write_result`` because that is
    what attaches ``diagnostics``.
    """
    document = result["document"]
    meta_dir = output_dir / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    stem = document.get("output_stem") or Path(document["source_name"]).stem
    path = meta_dir / f"{stem}.json"
    payload = {key: document.get(key) for key in (
        "source_name", "source_file", "page_count", "extraction_mode", "router",
        "id", "document_kind", "metadata", "metadata_provenance", "confidence", "diagnostics",
        "stats", "warnings", "label_check", "structure", "source_metadata", "citations",
        # The name this document's own JSON and Markdown were written under.
        # It is what links a metadata record back to its files, and the only
        # identifier that is distinct across a corpus reusing filenames.
        "output_stem",
    )}
    payload["template_key"] = (document.get("fingerprint") or {}).get("template_key")
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def expand_paths(requested: list[Path], recursive: bool = False) -> list[Path]:
    pattern = "**/*.pdf" if recursive else "*.pdf"
    paths = []
    for item in requested:
        if item.is_dir():
            paths.extend(sorted(item.glob(pattern)))
        elif any(char in str(item) for char in "*?["):
            paths.extend(sorted(item.parent.glob(item.name)))
        else:
            paths.append(item)
    return paths


SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_STEM = 110


def output_stems(pdfs: list[Path]) -> dict[Path, str]:
    """One output name per document, distinct across the whole run.

    A corpus whose filenames are already distinct keeps them, which is what
    makes an output folder browsable and keeps every existing LHC and SC path
    unchanged.  IHC's is not: it gives each case a folder and calls the file
    inside it ``judgment.pdf``, so 21,712 of its 60,529 PDFs share one name.
    Those are named after the case folder they came from, plus a digest of the
    path -- the same case number recurs under different judges and years, so
    the folder alone is not distinct either.
    """
    counts = Counter(pdf.stem for pdf in pdfs)
    stems: dict[Path, str] = {}
    for pdf in pdfs:
        if counts[pdf.stem] == 1:
            stems[pdf] = pdf.stem
            continue
        context = SAFE_NAME_RE.sub("_", pdf.parent.name).strip("_")
        digest = hashlib.sha1(str(pdf).encode("utf-8", "replace")).hexdigest()[:8]
        stems[pdf] = f"{context}_{pdf.stem}"[:MAX_STEM] + f"_{digest}"
    return stems


def _row(pdf: Path, result: dict[str, object], stem: str | None = None) -> dict[str, object]:
    document = result["document"]
    diagnostics = document.get("diagnostics") or {}
    return {
        "pdf": str(pdf),
        "stem": stem or document.get("output_stem") or pdf.stem,
        "pages": document.get("page_count"),
        "route": (document.get("router") or {}).get("selected"),
        "extraction_mode": document.get("extraction_mode"),
        "case_number": (document.get("metadata") or {}).get("case_number"),
        "confidence": document.get("confidence"),
        "status": diagnostics.get("status"),
        "quality_score": diagnostics.get("quality_score"),
        "label_findings": [f["field"] + ":" + f["state"] for f in ((document.get("label_check") or {}).get("findings") or [])],
    }


def _parse_one(job: tuple) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Parse and write one document. Returns (manifest row, failure).

    Module level and returning rather than raising, so it can run either in
    this process or in a worker pool without the two paths diverging.  One
    unreadable PDF must never end a 30,000-document run.
    """
    pdf, out, engine, rtl_mode, render_scale, preprocess_variant, retry_threshold, stem, page_images, scan = job
    scan = scan or {}
    started = time.perf_counter()
    try:
        result = parse_pdf(pdf, out, engine=engine, rtl_mode=rtl_mode, render_scale=render_scale,
                           preprocess_variant=preprocess_variant, retry_threshold=retry_threshold,
                           stem=stem, save_page_images=page_images, nemotron_work=scan.get("work"),
                           nemotron_model=scan.get("model"), cloud=scan.get("cloud", False),
                           tier=scan.get("tier", "agentic"), max_credits=scan.get("max_credits"), audit=scan.get("audit", 0.0))
        for enricher in ENRICHERS:
            enricher.enrich(result, pdf)
        upgrade(result, pdf)
        write_result(result, out)
        write_metadata(result, out)
        # Beside the manifest, not in it: a manifest must be identical however many workers made it.
        (out / "timings").mkdir(exist_ok=True)
        (out / "timings" / f"{stem}.json").write_text(
            json.dumps({"seconds": round(time.perf_counter() - started, 1)}), encoding="utf-8")
        return _row(pdf, result, stem), None
    except Exception as error:
        return None, {"pdf": str(pdf), "error": f"{type(error).__name__}: {error}"}


def main() -> None:
    parser = argparse.ArgumentParser(description="Parse a folder of legal PDFs into Specter JSON, Markdown, and metadata.")
    parser.add_argument("pdf", nargs="+", type=Path, help="PDF files, glob patterns, or folders")
    parser.add_argument("--out", type=Path, default=Path("artifacts/run"))
    parser.add_argument("--engine", choices=["auto", "digital", "scanned", "nemotron", "llamaparse"], default="auto")
    parser.add_argument("--policy", choices=["third_party", "local"], default="third_party",
                        help="third_party: pages we cannot read go to LlamaParse (EU), if LLAMA_CLOUD_API_KEY is set; local: nothing leaves this machine")
    parser.add_argument("--tier", choices=["cost_effective", "agentic", "agentic_plus"], default="agentic", help="LlamaParse tier")
    parser.add_argument("--max-credits", type=float, help="stop sending to LlamaParse once this many credits are spent")
    parser.add_argument("--audit", type=float, default=0.0, help="share of pages nothing flagged that LlamaParse also reads, to measure agreement (0.1 = every tenth page)")
    parser.add_argument("--nemotron-work", type=Path, help="folder holding the GPU session's raw.jsonl (for --engine nemotron), or where a live run keeps its model output")
    parser.add_argument("--nemotron-model", help="read scan pages with Nemotron Parse now, on this machine: a hub id or a local folder")
    parser.add_argument("--rtl-mode", choices=["raw", "image", "both"], default="image")
    parser.add_argument("--render-scale", type=float, default=2.0)
    parser.add_argument("--preprocess-variant", choices=["clahe", "grayscale", "otsu", "adaptive", "sauvola", "deskew_clahe"], default="grayscale")
    parser.add_argument("--retry-threshold", type=float, default=0.45)
    parser.add_argument("--recursive", action="store_true", help="descend into sub-folders")
    parser.add_argument("--skip-existing", action="store_true", help="resume a part-finished run: skip PDFs whose JSON already exists")
    parser.add_argument("--quiet", action="store_true", help="suppress the per-document line")
    parser.add_argument("--page-images", action="store_true", help="also keep the rendered page image of every scanned page; it is OCR input, nothing reads it back, and it was 63%% of a corpus run's bytes -- `specter inspect` re-renders from the source PDF instead")
    parser.add_argument("--workers", type=int, default=1, help="parse this many documents in parallel; documents are independent, so this scales close to linearly")
    args = parser.parse_args()
    load_dotenv()
    cloud = args.policy == "third_party" and args.engine in ("auto", "llamaparse") and bool(llamaparse_key())
    if args.engine == "llamaparse" and not cloud:
        parser.error("--engine llamaparse needs LLAMA_CLOUD_API_KEY and --policy third_party")
    if args.nemotron_model:
        args.workers = 1  # one model on one GPU: documents are read in turn
    pdfs = expand_paths(args.pdf, args.recursive)
    if not pdfs:
        parser.error("No PDF files found")

    args.out.mkdir(parents=True, exist_ok=True)
    documents: list[dict[str, object]] = []
    failures: list[dict[str, object]] = []
    # Outputs are keyed by stem, so a corpus that reuses a filename needs names
    # assigned before anything is written.  Every document is parsed; none is
    # skipped for sharing a name.
    stems = output_stems(pdfs)
    renamed = [{"pdf": str(pdf), "stem": stem} for pdf, stem in stems.items() if stem != pdf.stem]
    jobs: list[tuple] = []

    for pdf in pdfs:
        stem = stems[pdf]
        meta_path = args.out / "metadata" / f"{stem}.json"
        if args.skip_existing and (args.out / f"{stem}.json").exists():
            # Rebuild the manifest row from the metadata already on disk, so a
            # resumed run still produces a manifest covering the whole corpus.
            if meta_path.exists():
                documents.append(_row(pdf, {"document": json.loads(meta_path.read_text(encoding="utf-8"))}, stem))
            else:
                documents.append({"pdf": str(pdf), "stem": stem, "status": "SKIPPED_EXISTING"})
            continue
        jobs.append((pdf, args.out, args.engine, args.rtl_mode, args.render_scale,
                     args.preprocess_variant, args.retry_threshold, stem, args.page_images,
                     {"work": args.nemotron_work, "model": args.nemotron_model, "cloud": cloud, "tier": args.tier,
                      "max_credits": args.max_credits, "audit": args.audit}))

    # Documents are independent, so the only shared state is the output folder
    # and each job writes files named after its own stem.  Collision and
    # skip-existing decisions are made above, in one process, so workers never
    # race over them.  Results are consumed in submission order, keeping the
    # manifest identical whatever the worker count.
    if args.workers > 1 and jobs:
        from concurrent.futures import ProcessPoolExecutor

        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            outcomes = list(pool.map(_parse_one, jobs))
    else:
        outcomes = [_parse_one(job) for job in jobs]

    for index, (row, failure) in enumerate(outcomes, 1):
        if failure:
            failures.append(failure)
            if not args.quiet:
                print(json.dumps({"n": index, "pdf": failure["pdf"], "failed": failure["error"]}, ensure_ascii=False), flush=True)
            continue
        documents.append(row)
        if not args.quiet:
            print(json.dumps({"n": index, "of": len(jobs), **row}, ensure_ascii=False), flush=True)

    manifest = {
        "output_dir": str(args.out),
        "inputs": [str(item) for item in args.pdf],
        "pdfs_found": len(pdfs),
        "parsed": len(documents),
        "failed": len(failures),
        "settings": {"engine": args.engine, "rtl_mode": args.rtl_mode,
                     "preprocess_variant": args.preprocess_variant, "render_scale": args.render_scale,
                     "workers": args.workers},
        "documents": documents,
        "failures": failures,
        "renamed_for_uniqueness": renamed,
        "label_check": {
            "filled_from_labels": sum(1 for row in documents for finding in (row.get("label_findings") or []) if "filled_from_" in finding),
            "disagreements": sum(1 for row in documents for finding in (row.get("label_findings") or []) if finding.endswith("disagrees")),
            "documents_with_findings": sum(1 for row in documents if row.get("label_findings")),
        },
    }
    manifest_path = args.out / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"parsed": len(documents), "failed": len(failures),
                      "renamed_for_uniqueness": len(renamed), "manifest": str(manifest_path)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
