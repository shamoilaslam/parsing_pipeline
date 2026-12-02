"""Parse what the intake pipeline hands over: one folder per item, keyed to its item row.

    python -m docintel items <intake> --out <parsed>

The intake pipeline (unpacking, type sniffing, dedup, families, custody, malware scan, rendering) is not
done here.  Its output is the input, one folder per item:

    <intake>/<any folder>/item.json            the item row, carried into the output verbatim
                          render.pdf           required: every item rendered to pages
                          native.txt           optional: the item's own text, kept exactly as given
                          original/<file>      optional: the original (.xlsx/.csv/.eml/.msg/.pptx/.docx/chat .txt)

``item.json`` must hold ``item_id`` (letters, digits, ``._-``) and ``sha256``; it may name its files with
``render``, ``native_text`` and ``original`` (paths relative to the folder) instead of the defaults.

Each item is parsed from its render like any PDF.  From the original are read what a render loses:
spreadsheet cells, WhatsApp messages, slide notes, e-mail headers and Word properties.  The output is
``facts/<item_id>/<item_id>.json`` with ``item`` (the row), and ``items.json`` with every item's status;
an item that cannot be parsed fails alone, with its reason.  An item whose ``sha256`` is unchanged since
the last run is not parsed again.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path
from typing import Any

import fitz

from docintel import run
from docintel.ingest.chat import is_whatsapp, read_whatsapp
from docintel.ingest.email import read_headers, sidecar_path
from docintel.ingest.office import docx_properties, docx_sidecar
from docintel.ingest.sheets import READERS as SHEET_READERS, read_sheets
from docintel.ingest.slides import read_slides
from docintel.understand.doctype import intake_kind

SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_PAGES = 5000
STAGED = "_items"


def _file(folder: Path, row: dict[str, Any], key: str, default: str | None) -> Path | None:
    name = row.get(key) or default
    if name is None:
        return None
    path = (folder / name).resolve()
    return path if path.is_relative_to(folder.resolve()) else None  # never outside the item's own folder


def load_items(intake: Path) -> list[dict[str, Any]]:
    items = []
    for row_path in sorted(intake.rglob("item.json")):
        folder = row_path.parent
        row = json.loads(row_path.read_text(encoding="utf-8"))
        originals = sorted(p for p in (folder / "original").glob("*") if p.is_file()) if (folder / "original").is_dir() else []
        items.append({
            "id": str(row.get("item_id", "")),
            "row": row,
            "render": _file(folder, row, "render", "render.pdf"),
            "native": _file(folder, row, "native_text", "native.txt"),
            "original": _file(folder, row, "original", None) or (originals[0] if originals else None),
        })
    return items


def check_render(pdf: Path, max_pages: int) -> str | None:
    """Why this render cannot be parsed, or None."""
    try:
        with fitz.open(pdf) as doc:
            if doc.needs_pass:
                return "render_encrypted"
            if doc.page_count == 0:
                return "render_empty"
            if doc.page_count > max_pages:
                return "too_many_pages"
    except Exception:
        return "render_unreadable"
    return None


def _reason(item: dict[str, Any], max_pages: int) -> str | None:
    if not SAFE_ID.match(item["id"]):
        return "bad_item_id"
    if not item["row"].get("sha256"):
        return "sha256_missing"
    if item["render"] is None or not item["render"].is_file():
        return "render_missing"
    return check_render(item["render"], max_pages)


def _from_original(item: dict[str, Any], staged_pdf: Path) -> tuple[dict[str, Any], list[str]]:
    """What the render loses, read from the original.  A sidecar for what the facts layer already reads."""
    original, extras, warnings = item["original"], {}, []
    if original is None or not original.is_file():
        return extras, warnings
    suffix = original.suffix.lower()
    try:
        if suffix in SHEET_READERS:
            extras["spreadsheet"] = read_sheets(original)
        elif suffix == ".pptx":
            extras["slides"] = read_slides(original)
        elif suffix in {".eml", ".msg"}:
            headers = read_headers(original)
            sidecar_path(staged_pdf).write_text(json.dumps(headers, ensure_ascii=False, indent=2), encoding="utf-8")
        elif suffix == ".docx":
            if (properties := docx_properties(original)):
                docx_sidecar(staged_pdf).write_text(json.dumps(properties, ensure_ascii=False, indent=2), encoding="utf-8")
        elif suffix == ".txt":
            text = original.read_text(encoding="utf-8-sig")
            if is_whatsapp(text):
                extras["chat"] = read_whatsapp(text)
    except ImportError as error:
        warnings.append(f"original_reader_missing: {error.name}")
    except Exception as error:  # a broken original costs only what it would have added; the render is still parsed
        warnings.append(f"original_unreadable: {type(error).__name__}: {error}")
    return extras, warnings


def _native(item: dict[str, Any]) -> tuple[str | None, list[str]]:
    if item["native"] is None or not item["native"].is_file():
        return None, []
    try:
        return item["native"].read_text(encoding="utf-8"), []
    except UnicodeDecodeError:
        return None, ["native_text_not_utf8"]


def _unchanged(out: Path, item: dict[str, Any]) -> bool:
    previous = out / "facts" / item["id"] / f"{item['id']}.json"
    if not previous.exists() or not (out / f"{item['id']}.json").exists():
        return False
    return json.loads(previous.read_text(encoding="utf-8")).get("item", {}).get("sha256") == item["row"]["sha256"]


def _forget(out: Path, stem: str) -> None:
    """Drop an item's earlier output so the run parses it again."""
    for path in (out / f"{stem}.json", out / f"{stem}.md", out / "metadata" / f"{stem}.json"):
        path.unlink(missing_ok=True)
    shutil.rmtree(out / "facts" / stem, ignore_errors=True)


def _finish(out: Path, item: dict[str, Any], extras: dict[str, Any], native: str | None, warnings: list[str]) -> bool:
    path = out / "facts" / item["id"] / f"{item['id']}.json"
    if not path.exists():
        return False
    result = json.loads(path.read_text(encoding="utf-8"))
    row = item["row"]
    result["item"] = row
    result["file"]["render_sha256"] = result["file"].get("sha256")
    result["file"]["sha256"] = row["sha256"]
    result["file"]["name"] = row.get("original_name") or (item["original"].name if item["original"] else result["file"]["name"])
    if row.get("mime"):
        result["file"]["mime"] = row["mime"]
    result["metadata"].update(extras)
    result["native_text"] = native
    result["ingest_warnings"] = warnings
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Parse the items an intake pipeline hands over.")
    parser.add_argument("intake", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-pages", type=int, default=MAX_PAGES, help="an item with more pages fails as too_many_pages")
    args, passthrough = parser.parse_known_args(argv)  # the rest goes to `docintel run` (engine, policy, workers ...)
    if not args.intake.is_dir():
        parser.error(f"{args.intake} is not a folder")

    staged = args.out / STAGED
    staged.mkdir(parents=True, exist_ok=True)
    status, ready, kinds = [], [], {}
    for item in load_items(args.intake):
        reason = _reason(item, args.max_pages)
        if reason:
            status.append({"item_id": item["id"], "status": "failed", "reason": reason})
            continue
        pdf = staged / f"{item['id']}.pdf"
        if not _unchanged(args.out, item):
            _forget(args.out, item["id"])
        shutil.copyfile(item["render"], pdf)
        extras, warnings = _from_original(item, pdf)
        native, native_warnings = _native(item)
        ready.append((item, extras, native, warnings + native_warnings))
        if (kind := intake_kind(item["original"].name if item["original"] else None, is_chat="chat" in extras)):
            kinds[item["id"]] = kind

    hints = staged / "kinds.json"
    hints.write_text(json.dumps(kinds), encoding="utf-8")
    code = run.main([str(staged), "--out", str(args.out), "--kinds", str(hints), *passthrough]) if ready else 0
    for item, extras, native, warnings in ready:
        parsed = _finish(args.out, item, extras, native, warnings)
        status.append({"item_id": item["id"], "status": "parsed" if parsed else "failed", "reason": None if parsed else "parse_failed"})
    status.sort(key=lambda row: row["item_id"])
    (args.out / "items.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    return 1 if code or any(row["status"] == "failed" for row in status) else 0


if __name__ == "__main__":
    raise SystemExit(main())
