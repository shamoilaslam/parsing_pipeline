"""The pipeline sends LlamaParse only the pages it cannot read itself, and nothing at all under a local policy."""

import json
import sys

import pytest

import docintel.pipeline as pipeline
from docintel.pipeline import main, parse_pdf
from test_llamaparse import ITEMS, FakeClient
from test_pipeline_nemotron import mixed_pdf


@pytest.fixture
def fake_cloud(monkeypatch):
    client = FakeClient({2: (ITEMS, 0.9)})
    monkeypatch.setattr(pipeline, "LlamaCloudClient", lambda: client)
    return client


def test_with_the_cloud_on_the_scan_page_goes_to_llamaparse_and_the_readable_page_stays_local(tmp_path, fake_cloud):
    result = parse_pdf(mixed_pdf(tmp_path / "mixed.pdf"), tmp_path / "out", cloud=True)
    first, second = result["pages"]
    assert "Digital page one." in first["blocks"][0]["text"]
    assert second["blocks"][0]["source"] == "llamaparse-agentic"
    assert [call["page_ranges"]["target_pages"] for call in fake_cloud.calls] == ["2"]
    assert result["document"]["router"]["selected"] == "llamaparse"


def test_if_llamaparse_fails_on_the_whole_document_local_ocr_reads_it_and_says_so(tmp_path, monkeypatch):
    class Broken:
        def parse_file(self, pdf, config):
            raise RuntimeError("service unavailable")

    monkeypatch.setattr(pipeline, "LlamaCloudClient", lambda: Broken())
    result = parse_pdf(mixed_pdf(tmp_path / "mixed.pdf"), tmp_path / "out", cloud=True)
    assert result["document"]["router"]["selected"] == "scanned"
    assert any("llamaparse_failed: RuntimeError: service unavailable" in w for w in result["document"]["warnings"])


def _run(monkeypatch, tmp_path, *extra):
    pdf = mixed_pdf(tmp_path / "mixed.pdf")
    monkeypatch.setattr(sys, "argv", ["parse", str(pdf), "--out", str(tmp_path / "out"), "--quiet", *extra])
    main()
    return json.loads((tmp_path / "out" / "mixed.json").read_text(encoding="utf-8"))


def test_the_command_uses_llamaparse_by_default_when_a_key_is_set(tmp_path, monkeypatch, fake_cloud):
    monkeypatch.setenv("LLAMA_CLOUD_API_KEY", "key")
    written = _run(monkeypatch, tmp_path)
    assert written["pages"][1]["blocks"][0]["source"] == "llamaparse-agentic"


def test_a_local_policy_sends_nothing_even_with_a_key(tmp_path, monkeypatch):
    def refuse():
        raise AssertionError("a local policy must not reach LlamaCloud")

    monkeypatch.setenv("LLAMA_CLOUD_API_KEY", "key")
    monkeypatch.setattr(pipeline, "LlamaCloudClient", refuse)
    written = _run(monkeypatch, tmp_path, "--policy", "local")
    assert not any(block["source"].startswith("llamaparse") for page in written["pages"] for block in page["blocks"])


def test_without_a_key_the_local_path_is_used(tmp_path, monkeypatch):
    monkeypatch.delenv("LLAMA_CLOUD_API_KEY", raising=False)
    monkeypatch.delenv("LLAMA_CLOUD_API_KEY_EU", raising=False)
    monkeypatch.setattr(pipeline, "load_dotenv", lambda *args, **kwargs: None)  # no .env on this machine either
    monkeypatch.setattr(pipeline, "LlamaCloudClient", lambda: (_ for _ in ()).throw(AssertionError("no key, no cloud")))
    written = _run(monkeypatch, tmp_path)
    assert written["document"]["router"]["selected"] == "scanned"
