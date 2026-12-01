"""Slide text and speaker notes from a .pptx, in the deck's own slide order.

The render shows each slide as a page, but speaker notes are not on it: they are read from the file.
Only the notes' body is taken (not the slide-number or thumbnail placeholders).
"""

from __future__ import annotations

import posixpath
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}
NOTES = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide"


def _relationships(archive: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """rId -> (type, part path) for a part."""
    folder, name = posixpath.split(part)
    rels = posixpath.join(folder, "_rels", f"{name}.rels")
    if rels not in archive.namelist():
        return {}
    root = ElementTree.fromstring(archive.read(rels))
    return {
        rel.get("Id"): (rel.get("Type"), posixpath.normpath(posixpath.join(folder, rel.get("Target"))))
        for rel in root.findall("rel:Relationship", NS)
    }


def _paragraphs(shapes: list[ElementTree.Element]) -> str:
    lines = []
    for shape in shapes:
        for paragraph in shape.iter(f"{{{NS['a']}}}p"):
            lines.append("".join(run.text or "" for run in paragraph.iter(f"{{{NS['a']}}}t")))
    return "\n".join(line for line in lines if line.strip())


def _notes(archive: zipfile.ZipFile, part: str) -> str:
    root = ElementTree.fromstring(archive.read(part))
    body = [
        shape for shape in root.iter(f"{{{NS['p']}}}sp")
        if (ph := shape.find(".//p:nvPr/p:ph", NS)) is not None and ph.get("type") == "body"
    ]
    return _paragraphs(body)


def read_slides(path: Path) -> list[dict[str, Any]]:
    with zipfile.ZipFile(path) as archive:
        presentation = "ppt/presentation.xml"
        links = _relationships(archive, presentation)
        order = ElementTree.fromstring(archive.read(presentation)).findall("p:sldIdLst/p:sldId", NS)
        slides = []
        for number, entry in enumerate(order, start=1):
            part = links[entry.get(f"{{{NS['r']}}}id")][1]
            root = ElementTree.fromstring(archive.read(part))
            notes = next((target for kind, target in _relationships(archive, part).values() if kind == NOTES), None)
            slides.append({"slide": number, "text": _paragraphs(list(root.iter(f"{{{NS['p']}}}sp"))),
                           "notes": _notes(archive, notes) if notes else ""})
        return slides
