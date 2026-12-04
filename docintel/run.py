"""One command for the whole job: a folder of PDFs in, a parsed folder out.

    python -m docintel run /path/to/pdfs

Parsed output goes to ``/path/to/pdfs_parsed`` (override with ``--out``): per
document ``<stem>.json``, ``<stem>.md`` and ``metadata/<stem>.json``, plus
``manifest.json``, a ``report.json`` summary, ``document_types.json`` and, for each
judgment, order or act, Akoma Ntoso-style JSON in ``akn/<stem>.json``, and for the fact-intelligence
pipeline ``facts/<stem>/<stem>.json`` with the page images.  Images and
Word files are converted first.  Sub-folders are included and an interrupted run is
resumed, not restarted.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from docintel import pipeline, preflight, report
from docintel.agent.brain import GeminiBrain
from docintel.akn.build import write_akn
from docintel.facts import write_folder
from docintel.engines.nemotron_gpu import default_model
from docintel.engines.urdu_local import hf_reader
from docintel.engines.llamaparse import api_key as llamaparse_key
from docintel.engines.urdu_vision import load_dotenv
from docintel.ingest import normalize_folder
from docintel.understand.retract import retract_non_court
from docintel.understand.segment import classify_folder


WORK = ("images", "assets", "_normalized", "timings")


def clean_work(out: Path) -> None:
    """Delete the files a run makes on the way: page renders, conversions, timings and Urdu queues.

    Every output stays, and so does ``_nemotron``, the record of each page the model has read, which is what
    lets an interrupted or repeated run skip pages already done.
    """
    for name in WORK:
        shutil.rmtree(out / name, ignore_errors=True)
    for queue in (out / "facts").glob("*/_urdu_work"):
        shutil.rmtree(queue, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Parse every PDF under a folder into a parsed folder.")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--out", type=Path, help="default: <folder>_parsed, beside the input folder")
    parser.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1), help="documents parsed in parallel")
    parser.add_argument("--engine", choices=["auto", "digital", "scanned", "nemotron", "llamaparse"], default="auto")
    parser.add_argument("--policy", choices=["third_party", "local"], default="third_party",
                        help="third_party: Nemotron reads the scans where a GPU can run it, and Urdu, failed and suspect pages go to "
                        "LlamaParse (EU) when LLAMA_CLOUD_API_KEY is set (with no GPU, every scan does); "
                        "local: nothing leaves this machine (Nemotron, else local OCR; suspect pages are flagged)")
    parser.add_argument("--audit", type=float, default=0.1, help="share of pages nothing flagged that the second reader also reads, to measure how far the first can be trusted on this document set; 0 turns it off")
    parser.add_argument("--tier", choices=["cost_effective", "agentic", "agentic_plus"], default="agentic")
    parser.add_argument("--max-credits", type=float, help="stop sending to LlamaParse once this many credits are spent")
    parser.add_argument(
        "--nemotron-work", type=Path, help="folder holding the GPU session's raw.jsonl; for --engine nemotron"
    )
    parser.add_argument("--nemotron-model", help="Nemotron Parse hub id or folder; default: the hub model when a GPU is present")
    parser.add_argument(
        "--urdu-policy", choices=["local", "third_party"], default="third_party",
        help="how far Urdu crops may travel for the fact-intelligence layer: third_party sends them to Gemini, then "
        "LlamaParse (pages the sensitivity check flags stay local); local sends nothing and leaves Urdu illegible",
    )
    parser.add_argument(
        "--urdu-local-model", nargs="?", const="Qwen/Qwen3-VL-8B-Instruct",
        help="read Urdu with a vision model on this machine (a hub id or folder); it is loaded only when a crop needs it. "
        "A crop is kept only if two readings of it agree; with --urdu-policy local nothing leaves the machine",
    )
    parser.add_argument("--kinds", type=Path, help="JSON of stem -> kind the intake already knows (e-mail, spreadsheet, chat, deck); those are not guessed")
    parser.add_argument("--clean", action="store_true", help="when done, delete the working files (page renders, conversions, timings, Urdu queues); outputs stay")
    args = parser.parse_args(argv)
    load_dotenv()
    cloud = args.policy == "third_party" and bool(llamaparse_key())
    if not args.folder.is_dir():
        parser.error(f"{args.folder} is not a folder")
    out = args.out or args.folder.with_name(f"{args.folder.name}_parsed")

    if args.policy == "third_party":  # a refused key stops the run here, before any page is read
        checks = preflight.check(dict(os.environ), preflight.http_get)
        for row in checks:
            print(f"preflight {row['provider']}: {row['status']}" + (f" ({row['detail']})" if row.get("detail") else ""))
        if (refused := preflight.failures(checks)):
            print("stopped: " + ", ".join(row["provider"] for row in refused) + " refused its key; fix it or run with --policy local", file=sys.stderr)
            raise SystemExit(2)
        out.mkdir(parents=True, exist_ok=True)
        (out / "preflight.json").write_text(json.dumps(checks, indent=2), encoding="utf-8")

    normalized, ingest_failures = normalize_folder(args.folder, out / "_normalized")
    argv = [
        str(args.folder),
        *([str(normalized)] if normalized else []),
        "--out",
        str(out),
        "--recursive",
        "--skip-existing",
        "--quiet",
        "--workers",
        str(args.workers),
        "--engine",
        args.engine,
        "--policy",
        args.policy,
        "--tier",
        args.tier,
        *(["--max-credits", str(args.max_credits)] if args.max_credits is not None else []),
        "--audit",
        str(args.audit),
    ]
    if args.nemotron_work:
        argv += ["--nemotron-work", str(args.nemotron_work)]
    # Local first: Nemotron reads the scans wherever a GPU can run it; the cloud only gets the pages it cannot be trusted on.
    model = args.nemotron_model or default_model()
    if model:
        argv += ["--nemotron-model", model]
    saved = sys.argv
    sys.argv = ["docintel parse", *argv]
    try:
        pipeline.main()
    finally:
        sys.argv = saved

    if ingest_failures:
        (out / "ingest_failures.json").write_text(
            json.dumps(ingest_failures, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    # Document types: a model picks from a closed list and must quote its proof (Gemini, only when the policy
    # allows a third party); the keyword rules are the second opinion, and alone when there is no model.
    brain = GeminiBrain() if args.policy == "third_party" and os.environ.get("GEMINI_API_KEY") else None
    hints = json.loads(args.kinds.read_text(encoding="utf-8")) if args.kinds else None
    types = classify_folder(out, brain=brain, hints=hints)
    (out / "document_types.json").write_text(json.dumps(types, ensure_ascii=False, indent=2), encoding="utf-8")
    retract_non_court(out, types)
    write_akn(out, types)
    # LlamaParse reads Urdu itself; the Urdu crop stage is for what the offline readers could not read.
    urdu_ceiling = "local" if args.policy == "local" else args.urdu_policy
    write_folder(out, out / "facts", urdu_ceiling=urdu_ceiling, mark_reader=pipeline.model_reader(model) if model else None,
                 urdu_reader=hf_reader(args.urdu_local_model) if args.urdu_local_model else None)
    summary = report.summarise(report.load(out), manifest, routed=report.load_routed(out))
    (out / "report.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(report.render(summary))
    if args.clean:
        clean_work(out)
    print(f"\nparsed folder: {out}")
    return 1 if manifest["failed"] or ingest_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
