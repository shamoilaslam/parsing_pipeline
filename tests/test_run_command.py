"""`docintel run <folder>`: point at a folder of PDFs, get a parsed folder back."""

import json
import shutil
import sys
from pathlib import Path

import pytest

from docintel.run import main

SAMPLE = Path(__file__).resolve().parents[1] / "data" / "pdfs" / "2021LHC9943.pdf"  # 2 pages, digital: fast


@pytest.fixture
def corpus(tmp_path):
    folder = tmp_path / "judgments"
    (folder / "2024").mkdir(parents=True)
    shutil.copy(SAMPLE, folder / "a.pdf")
    shutil.copy(SAMPLE, folder / "2024" / "b.pdf")
    return folder


def run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["docintel run", *map(str, argv)])
    return main()


def test_pointing_at_a_folder_writes_a_parsed_folder_beside_it(corpus, monkeypatch):
    assert run(monkeypatch, corpus) == 0
    parsed = corpus.parent / "judgments_parsed"
    expected = ["a.json", "b.json", "document_types.json", "manifest.json", "preflight.json", "report.json"]
    assert sorted(path.name for path in parsed.glob("*.json")) == expected
    assert sorted(path.name for path in (parsed / "metadata").glob("*.json")) == ["a.json", "b.json"]
    assert json.loads((parsed / "manifest.json").read_text(encoding="utf-8"))["parsed"] == 2


def test_a_second_run_resumes_instead_of_parsing_again(corpus, monkeypatch):
    run(monkeypatch, corpus)
    parsed = corpus.parent / "judgments_parsed"
    before = (parsed / "a.json").stat().st_mtime_ns
    assert run(monkeypatch, corpus) == 0
    assert (parsed / "a.json").stat().st_mtime_ns == before
    assert json.loads((parsed / "manifest.json").read_text(encoding="utf-8"))["parsed"] == 2


def test_a_corrupt_pdf_is_reported_and_the_rest_are_still_parsed(corpus, monkeypatch):
    (corpus / "bad.pdf").write_bytes(b"this is not a pdf")
    assert run(monkeypatch, corpus) == 1
    manifest = json.loads((corpus.parent / "judgments_parsed" / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["parsed"], manifest["failed"]) == (2, 1)


def test_a_path_that_is_not_a_folder_is_refused(tmp_path, monkeypatch):
    with pytest.raises(SystemExit) as refused:
        run(monkeypatch, tmp_path / "missing")
    assert refused.value.code == 2


def test_out_overrides_where_the_parsed_folder_goes(corpus, monkeypatch, tmp_path):
    run(monkeypatch, corpus, "--out", tmp_path / "elsewhere")
    assert (tmp_path / "elsewhere" / "manifest.json").exists()
    assert not (corpus.parent / "judgments_parsed").exists()


def test_the_docintel_command_dispatches_run(corpus, monkeypatch):
    from docintel.__main__ import main as docintel

    monkeypatch.setattr(sys, "argv", ["docintel", "run", str(corpus), "--workers", "1"])
    docintel()
    assert (corpus.parent / "judgments_parsed" / "report.json").exists()


def test_photos_are_parsed_and_an_unconvertible_word_file_is_reported_without_stopping_the_run(corpus, monkeypatch):
    from PIL import Image

    Image.new("L", (1200, 1600), 235).save(corpus / "photo.png")
    (corpus / "nda.docx").write_bytes(b"not a real docx")
    assert run(monkeypatch, corpus, "--workers", "1") == 1  # the Word file could not be read
    parsed = corpus.parent / "judgments_parsed"
    manifest = json.loads((parsed / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["parsed"] == 3  # a.pdf, 2024/b.pdf and photo.png
    assert (parsed / "photo.png.json").exists()
    failures = json.loads((parsed / "ingest_failures.json").read_text(encoding="utf-8"))
    assert [failure["file"] for failure in failures] == [str(corpus / "nda.docx")]


def test_run_records_what_kind_of_document_each_file_is(corpus, monkeypatch):
    run(monkeypatch, corpus, "--workers", "1")
    types = json.loads((corpus.parent / "judgments_parsed" / "document_types.json").read_text(encoding="utf-8"))
    assert sorted(types) == ["a", "b"]
    assert types["a"]["kind"] == "order"  # the sample (2021LHC9943) is a Lahore High Court order sheet
    assert 0 < types["a"]["confidence"] <= 1
    assert types["a"]["reasons"]


def test_run_writes_akoma_ntoso_json_for_every_court_document(corpus, monkeypatch):
    run(monkeypatch, corpus, "--workers", "1")
    akn = json.loads((corpus.parent / "judgments_parsed" / "akn" / "a.json").read_text(encoding="utf-8"))
    assert akn["type"] == "judgment"
    identification = akn["meta"]["identification"]
    assert identification["FRBRManifestation"]["sourceName"] == "a.pdf"
    assert identification["FRBRWork"]["this"].startswith("/akn/pk/judgment/")
    assert akn["judgment"]["judgmentBody"]  # paragraphs, each with its source block



def test_run_writes_the_fact_intelligence_layer_without_changing_the_research_files(corpus, monkeypatch):
    run(monkeypatch, corpus, "--workers", "1", "--urdu-policy", "local")
    parsed = corpus.parent / "judgments_parsed"
    written = json.loads((parsed / "facts" / "a" / "a.json").read_text(encoding="utf-8"))
    first = written["pages"][0]
    assert first["source"] == "text_layer" and first["text"] and first["blocks"][0]["bbox"][2] > 0
    assert (parsed / "facts" / "a" / first["image"]).exists()
    assert json.loads((parsed / "a.json").read_text(encoding="utf-8"))["pages"][0]["blocks"]  # research layer intact


def test_run_records_how_long_each_document_took_and_the_facts_file_reports_it(corpus, monkeypatch):
    run(monkeypatch, corpus, "--workers", "1", "--urdu-policy", "local")
    parsed = corpus.parent / "judgments_parsed"
    seconds = json.loads((parsed / "timings" / "a.json").read_text(encoding="utf-8"))["seconds"]
    assert seconds > 0
    assert json.loads((parsed / "facts" / "a" / "a.json").read_text(encoding="utf-8"))["file"]["seconds"] == seconds
    assert "seconds" not in json.loads((parsed / "manifest.json").read_text(encoding="utf-8"))["documents"][0]


def test_clean_removes_the_working_files_and_keeps_every_output_and_the_resume_cache(tmp_path):
    from docintel.run import clean_work

    out = tmp_path / "out"
    for name in ("images", "assets", "_normalized", "timings", "_nemotron", "facts/a/_urdu_work", "facts/a/pages"):
        (out / name).mkdir(parents=True)
        (out / name / "f.txt").write_text("x", encoding="utf-8")
    (out / "facts" / "a" / "a.json").write_text("{}", encoding="utf-8")
    clean_work(out)
    assert not any((out / name).exists() for name in ("images", "assets", "_normalized", "timings", "facts/a/_urdu_work"))
    assert (out / "_nemotron" / "f.txt").exists() and (out / "facts" / "a" / "pages" / "f.txt").exists()
    assert (out / "facts" / "a" / "a.json").exists()
