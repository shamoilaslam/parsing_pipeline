"""Spreadsheet cells as the file holds them, with their references.

A rendered spreadsheet splits columns across pages and cuts cells off, so the cells are read from the
original: every non-empty cell with its reference (``B4``), its value as text, and where the file has
them its formula and number format.  A formula whose computed value the file does not store gets no
value: none is computed here.  A sheet larger than ``max_cells`` says it was cut short.
"""

from __future__ import annotations

import csv
import datetime
from pathlib import Path
from typing import Any

MAX_CELLS = 200_000


def column(index: int) -> str:
    """1 -> A, 27 -> AA."""
    name = ""
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def _text(value: Any) -> str:
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)


def _sheet(name: str, rows: Any, max_cells: int) -> dict[str, Any]:
    cells: list[dict[str, Any]] = []
    truncated = False
    for r, row in enumerate(rows, start=1):
        for c, cell in enumerate(row, start=1):
            if cell is None:
                continue
            if len(cells) >= max_cells:
                truncated = True
                break
            cells.append({"ref": f"{column(c)}{r}", **cell})
        if truncated:
            break
    sheet: dict[str, Any] = {"name": name, "cells": cells}
    if truncated:
        sheet["truncated"] = True
    return sheet


def _csv(path: Path, max_cells: int) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        text = path.read_text(encoding="cp1252")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = ([{"value": value} if value != "" else None for value in row] for row in csv.reader(text.splitlines(), dialect))
    return [_sheet(path.name, rows, max_cells)]


def _xlsx(path: Path, max_cells: int) -> list[dict[str, Any]]:
    import openpyxl

    formulas = openpyxl.load_workbook(path, read_only=True, data_only=False)
    values = openpyxl.load_workbook(path, read_only=True, data_only=True)
    sheets = []
    try:
        for name in formulas.sheetnames:
            def rows(name: str = name) -> Any:
                for formula_row, value_row in zip(formulas[name].iter_rows(), values[name].iter_rows()):
                    yield [_cell(f, v) for f, v in zip(formula_row, value_row)]
            sheets.append(_sheet(name, rows(), max_cells))
    finally:
        formulas.close()
        values.close()
    return sheets


def _cell(formula_cell: Any, value_cell: Any) -> dict[str, Any] | None:
    raw = getattr(formula_cell, "value", None)
    if raw is None:
        return None
    cell: dict[str, Any] = {}
    if isinstance(raw, str) and raw.startswith("="):
        cell["formula"] = raw
        if (computed := getattr(value_cell, "value", None)) is not None:
            cell["value"] = _text(computed)
    else:
        cell["value"] = _text(raw)
    if (fmt := getattr(formula_cell, "number_format", "General")) and fmt != "General":
        cell["number_format"] = fmt
    return {key: cell[key] for key in ("value", "formula", "number_format") if key in cell}


def _xls(path: Path, max_cells: int) -> list[dict[str, Any]]:
    import xlrd

    book = xlrd.open_workbook(path)
    return [
        _sheet(sheet.name, ([{"value": _text(v)} if v != "" else None for v in sheet.row_values(r)] for r in range(sheet.nrows)), max_cells)
        for sheet in book.sheets()
    ]


READERS = {".csv": _csv, ".xlsx": _xlsx, ".xlsm": _xlsx, ".xls": _xls}


def read_sheets(path: Path, max_cells: int = MAX_CELLS) -> list[dict[str, Any]]:
    return READERS[path.suffix.lower()](path, max_cells)
