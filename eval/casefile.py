"""Score a parsed folder against a casefile's answer key, and say whether the casefile is evidence.

    python -m eval.casefile <casefile> <facts folder>
    python -m eval.casefile <casefile> --mark-tuned "what was changed after looking at its errors"

A score on a casefile the pipeline was built or fixed against says nothing about the next document, so every
score is printed as HELD-OUT or TUNED-ON.  ``eval/casefiles.json`` lists the casefiles that were looked at;
anything not listed is held out.  The moment a change is made because of a casefile's errors, mark it tuned
and take the next unseen casefile as the test.

The casefile is the synthetic layout: ``key/<doc>.json`` (facts with page, quote, date, amount) and
``manifest.json`` (which clean page each rendered page is).  Facts are looked for in the page text of
``<facts>/<doc>/<doc>.json``; page numbers are those of the clean document.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
from pathlib import Path
from typing import Any

from rapidfuzz import fuzz

REGISTRY = Path(__file__).with_name("casefiles.json")
QUOTE_BAR, VALUE_BAR = 90, 88


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^0-9a-z%$']+", " ", text.replace("’", "'").lower())).strip()


def score(facts: Path, casefile: Path) -> dict[str, dict[str, list[int]]]:
    """For quotes, dates and amounts: [found, total] on the right page, and anywhere in the document."""
    manifest = {m["file"]: m for m in json.loads((casefile / "manifest.json").read_text(encoding="utf-8")) if m["kind"] == "document"}
    totals: dict[str, dict[str, list[int]]] = collections.defaultdict(lambda: {"page": [0, 0], "document": [0, 0]})
    for path in sorted(facts.glob("*/*.json")):
        stem, key_path = path.stem, casefile / "key" / f"{path.stem}.json"
        if not key_path.exists() or f"documents/{stem}.pdf" not in manifest:
            continue
        parsed = json.loads(path.read_text(encoding="utf-8"))
        key = json.loads(key_path.read_text(encoding="utf-8"))
        whole = _norm(" ".join(page["text"] for page in parsed["pages"]))
        for page, info in zip(parsed["pages"], manifest[f"documents/{stem}.pdf"]["pages"]):
            text = _norm(page["text"])
            for fact in (f for f in key["facts"] if f.get("page") == info.get("doc_page")):
                for kind, value in [("quote", fact["quote"])] + [(k, fact[k]) for k in ("amount", "date") if fact.get(k)]:
                    if not _norm(value):
                        continue
                    bar = QUOTE_BAR if kind == "quote" else VALUE_BAR
                    for where, haystack in (("page", text), ("document", whole)):
                        totals[kind][where][1] += 1
                        totals[kind][where][0] += fuzz.partial_ratio(_norm(value), haystack) >= bar
    return {kind: dict(where) for kind, where in totals.items()}


def _registry(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def held_out(name: str, registry: Path = REGISTRY) -> bool:
    return not _registry(registry).get(name, {}).get("tuned_on", False)


def mark_tuned(name: str, note: str, registry: Path = REGISTRY) -> None:
    entries = _registry(registry)
    entries[name] = {"tuned_on": True, "note": note}
    registry.write_text(json.dumps(entries, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("casefile", type=Path)
    parser.add_argument("facts", type=Path, nargs="?")
    parser.add_argument("--mark-tuned", metavar="NOTE")
    args = parser.parse_args(argv)
    name = args.casefile.resolve().parent.name  # .../<name>/final_casefile
    if args.mark_tuned:
        mark_tuned(name, args.mark_tuned)
        print(f"{name}: marked TUNED-ON")
        return 0
    if args.facts is None:
        parser.error("give the facts folder to score")
    print(f"{name}: {'HELD-OUT' if held_out(name) else 'TUNED-ON (not evidence of how it handles documents it has not seen)'}")
    for kind, where in score(args.facts, args.casefile).items():
        print(f"  {kind:<7}" + "  ".join(f"{label} {found}/{total} ({found / total:.1%})" for label, (found, total) in where.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
