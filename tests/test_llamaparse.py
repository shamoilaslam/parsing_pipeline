"""LlamaParse reads the pages we cannot read locally; nothing it is sent is kept, and nothing it says is invented here."""

import json

import fitz
import pytest

from docintel.engines.llamaparse import (
    EU_BASE_URL,
    VERSIONS,
    LlamaCloudClient,
    LlamaParseEngine,
    languages_for,
    pages_from_result,
    request_config,
)
from docintel.engines.nemotron_engine import Failure


def box(x, y, w, h):
    return {"x": x, "y": y, "w": w, "h": h}


def page_result(number, items, confidence=0.93, success=True, **meta):
    page = {"page_number": number, "page_width": 612.0, "page_height": 792.0, "success": success, "items": items}
    if not success:
        page = {"page_number": number, "success": False, "error": "could not parse page"}
    return page, {"page_number": number, "confidence": confidence, **meta}


def result(*pages, credits=10.0):
    return {
        "job": {"id": "job-1", "status": "COMPLETED", "usage": {"credits": credits}},
        "items": {"pages": [page for page, _ in pages]},
        "metadata": {"pages": [meta for _, meta in pages]},
    }


ITEMS = [
    {"type": "header", "md": "x", "bbox": [box(72, 20, 300, 10)], "items": [{"type": "text", "value": "Case No. 12/2024", "md": "Case No. 12/2024"}]},
    {"type": "heading", "level": 1, "value": "AGREEMENT", "md": "# AGREEMENT", "bbox": [box(72, 60, 200, 14)]},
    {"type": "text", "value": "The Parties agree.", "md": "**The Parties** agree.", "bbox": [box(72, 90, 300, 12), box(72, 102, 200, 12)]},
    {"type": "table", "md": "|a|b|", "csv": "a,b", "html": "", "rows": [["Party", "Share"], ["BDA", "50%"]], "bbox": [box(72, 130, 400, 40)]},
    {"type": "list", "md": "- a", "ordered": False, "bbox": [box(72, 180, 300, 30)],
     "items": [{"type": "text", "value": "first item", "md": "first item"}, {"type": "text", "value": "second item", "md": "second item"}]},
    {"type": "image", "md": "", "url": "u", "caption": "Received stamp", "bbox": [box(400, 20, 120, 60)]},
    {"type": "image", "md": "", "url": "u", "caption": "", "bbox": [box(10, 10, 20, 20)]},
    {"type": "text", "value": "یہ ایک جملہ ہے", "md": "یہ ایک جملہ ہے", "bbox": [box(72, 220, 300, 14)]},
    {"type": "footer", "md": "Page 3", "bbox": [box(250, 760, 100, 10)], "items": [{"type": "text", "value": "Page 3", "md": "Page 3"}]},
]


# --- what is asked of LlamaParse --------------------------------------------------------------------------


def test_the_request_names_the_pages_languages_tier_and_a_pinned_version_and_disables_caching():
    config = request_config([2, 5, 6], ["en", "ur"], "agentic")
    assert config["tier"] == "agentic" and config["version"] == VERSIONS["agentic"]
    assert config["page_ranges"] == {"target_pages": "2,5,6"}
    assert config["processing_options"]["ocr_parameters"] == {"languages": ["en", "ur"]}
    assert config["processing_options"]["cost_optimizer"] == {"enable": True}
    assert config["disable_cache"] is True
    assert {"items", "metadata"} <= set(config["expand"])
    assert config["output_options"]["extract_printed_page_number"] is True


def test_the_cost_optimizer_is_asked_for_only_where_it_exists():
    assert "cost_optimizer" not in request_config([1], ["en"], "cost_effective")["processing_options"]


def test_urdu_goes_first_when_the_text_layer_is_urdu_or_legacy_glyphs_and_second_otherwise():
    assert languages_for("یہ ایک جملہ ہے اور یہ بھی") == ["ur", "en"]
    assert languages_for(" abc") == ["ur", "en"]
    assert languages_for("The petition is allowed.") == ["en", "ur"]
    assert languages_for("") == ["en", "ur"]


# --- what comes back -----------------------------------------------------------------------------------------


def test_items_become_blocks_with_point_boxes_plain_text_and_types():
    [page] = pages_from_result(result(page_result(3, ITEMS, printed_page_number="3", original_orientation_angle=90)), "agentic").values()
    blocks = {block["layout_class"]: block for block in page["blocks"]}
    assert blocks["heading"]["type"] == "heading" and blocks["heading"]["text"] == "AGREEMENT"
    text = [b for b in page["blocks"] if b["text"] == "The Parties agree."][0]
    assert text["bbox"] == [72, 90, 372, 114]  # the union of its boxes, as [x0, y0, x1, y1] in points
    assert text["source"] == "llamaparse-agentic"
    assert (page["width"], page["height"], page["rotation"], page["printed_page_number"]) == (612.0, 792.0, 90, "3")


def test_a_table_keeps_its_rows_and_a_list_its_items_and_header_and_footer_their_text():
    [page] = pages_from_result(result(page_result(1, ITEMS)), "agentic").values()
    by_type = {}
    for block in page["blocks"]:
        by_type.setdefault(block["type"], []).append(block)
    [table] = by_type["table"]
    assert table["rows"] == [["Party", "Share"], ["BDA", "50%"]] and "BDA" in table["text"]
    assert by_type["list"][0]["text"] == "first item\nsecond item"
    assert by_type["header"][0]["text"] == "Case No. 12/2024" and by_type["footer"][0]["text"] == "Page 3"


def test_an_image_is_kept_only_when_it_has_a_caption_to_read():
    [page] = pages_from_result(result(page_result(1, ITEMS)), "agentic").values()
    captions = [b for b in page["blocks"] if b["layout_class"] == "image"]
    assert [b["text"] for b in captions] == ["Received stamp"] and captions[0]["type"] == "text"


def test_confidence_is_the_pages_own_and_urdu_is_trusted_like_any_other_text():
    [page] = pages_from_result(result(page_result(1, ITEMS, confidence=0.81)), "agentic").values()
    urdu = [b for b in page["blocks"] if b["contains_rtl"]][0]
    assert page["confidence"] == 0.81 and urdu["confidence"]["score"] == 0.81
    assert "urdu_unreliable_for_engine" not in urdu["confidence"]["reasons"] and not urdu.get("needs_review")
    assert urdu["language"] == "ur"


def test_a_page_llamaparse_could_not_parse_is_a_failure_with_its_reason():
    pages = pages_from_result(result(page_result(1, ITEMS), page_result(2, [], success=False)), "agentic")
    assert isinstance(pages[2], Failure) and "could not parse page" in pages[2].reason


# --- the engine --------------------------------------------------------------------------------------------


def two_page_pdf(path):
    doc = fitz.open()
    for _ in range(2):
        doc.new_page(width=612, height=792)
    doc.save(path)
    return path


class FakeClient:
    """Answers every requested page from ``answers`` (page -> (items, confidence)), per tier."""

    def __init__(self, answers, plus_answers=None):
        self.answers, self.plus_answers, self.calls = answers, plus_answers or {}, []

    def parse_file(self, pdf, config):
        self.calls.append(config)
        wanted = [int(n) for n in config["page_ranges"]["target_pages"].split(",")]
        source = self.plus_answers if config["tier"] == "agentic_plus" else self.answers
        return result(*[page_result(n, *source[n]) if source[n] else page_result(n, [], success=False) for n in wanted])


def test_the_engine_sends_only_the_pages_it_is_asked_for_and_returns_a_valid_result(tmp_path):
    from docintel.schema.specter_v1 import SpecterV1

    client = FakeClient({2: (ITEMS, 0.9)})
    out = LlamaParseEngine(client).parse(two_page_pdf(tmp_path / "a.pdf"), tmp_path / "out", pages=[2])
    SpecterV1.model_validate(out)
    assert [c["page_ranges"]["target_pages"] for c in client.calls] == ["2"]
    assert out["pages"][1]["blocks"] and out["document"]["engine"] == "llamaparse-agentic"


def test_a_document_already_parsed_is_read_from_its_saved_result_and_not_paid_for_twice(tmp_path):
    pdf = two_page_pdf(tmp_path / "a.pdf")
    client = FakeClient({1: (ITEMS, 0.9), 2: (ITEMS, 0.9)})
    LlamaParseEngine(client).parse(pdf, tmp_path / "out")
    LlamaParseEngine(client).parse(pdf, tmp_path / "out")
    assert len(client.calls) == 1
    assert list((tmp_path / "out" / "_llamaparse").glob("a_*.json"))


def test_a_low_confidence_page_is_read_again_by_the_strongest_tier_and_the_better_reading_kept(tmp_path):
    better = [{"type": "text", "value": "Clear text.", "md": "Clear text.", "bbox": [box(72, 90, 300, 12)]}]
    client = FakeClient({1: (ITEMS, 0.95), 2: (ITEMS, 0.3)}, plus_answers={2: (better, 0.88)})
    out = LlamaParseEngine(client).parse(two_page_pdf(tmp_path / "a.pdf"), tmp_path / "out")
    assert [c["tier"] for c in client.calls] == ["agentic", "agentic_plus"]
    assert client.calls[1]["page_ranges"]["target_pages"] == "2"
    assert out["pages"][1]["blocks"][0]["text"] == "Clear text." and out["pages"][1]["blocks"][0]["source"] == "llamaparse-agentic_plus"


def test_each_tier_is_pinned_to_a_version_that_tier_accepts():
    # LlamaParse rejects a version a tier does not offer (422); agentic_plus does not offer 2026-07-24.
    assert request_config([1], ["en"], "agentic")["version"] == VERSIONS["agentic"]
    assert request_config([1], ["en"], "agentic_plus")["version"] == VERSIONS["agentic_plus"]
    assert "latest" not in VERSIONS.values()


def test_if_the_second_reading_fails_the_first_is_kept_and_the_document_still_parses(tmp_path):
    class PlusRejected(FakeClient):
        def parse_file(self, pdf, config):
            if config["tier"] == "agentic_plus":
                self.calls.append(config)
                raise RuntimeError("422 invalid tier/version")
            return super().parse_file(pdf, config)

    client = PlusRejected({1: (ITEMS, 0.95), 2: (ITEMS, 0.3)})
    out = LlamaParseEngine(client).parse(two_page_pdf(tmp_path / "a.pdf"), tmp_path / "out")
    assert out["pages"][1]["blocks"][0]["source"] == "llamaparse-agentic"
    assert any("llamaparse_escalation_failed: RuntimeError: 422 invalid tier/version" in w for w in out["document"]["warnings"])


def test_a_failed_page_goes_to_the_backup_vision_model_and_is_marked_as_such(tmp_path):
    client = FakeClient({1: (ITEMS, 0.95), 2: None}, plus_answers={2: None})
    backup = lambda image_png: ("Text the backup model read.", "gemini")
    out = LlamaParseEngine(client, backup=backup).parse(two_page_pdf(tmp_path / "a.pdf"), tmp_path / "out")
    [block] = out["pages"][1]["blocks"]
    assert block["text"] == "Text the backup model read." and block["source"] == "vlm-gemini"
    assert block["bbox"] == [0.0, 0.0, 612.0, 792.0] and block["needs_review"] is True
    assert "fallback_vlm" in block["confidence"]["reasons"]


def test_a_page_nobody_could_read_fails_alone_with_its_reason(tmp_path):
    client = FakeClient({1: (ITEMS, 0.95), 2: None}, plus_answers={2: None})
    out = LlamaParseEngine(client, backup=lambda image_png: None).parse(two_page_pdf(tmp_path / "a.pdf"), tmp_path / "out")
    assert out["pages"][0]["blocks"] and out["pages"][1]["extraction"] == "failed"
    assert "could not parse page" in out["pages"][1]["failure"]


def test_the_credit_budget_stops_new_work_before_it_is_spent(tmp_path):
    client = FakeClient({1: (ITEMS, 0.95), 2: (ITEMS, 0.95)})
    engine = LlamaParseEngine(client, max_credits=5.0)
    engine.parse(two_page_pdf(tmp_path / "a.pdf"), tmp_path / "out")  # this job reports 10 credits
    with pytest.raises(RuntimeError, match="credit budget"):
        engine.parse(two_page_pdf(tmp_path / "b.pdf"), tmp_path / "out")


# --- the client: what reaches LlamaCloud, and what is deleted afterwards -----------------------------------------


class FakeSDK:
    def __init__(self):
        self.log = []
        sdk = self

        class Files:
            def create(self, file, purpose):
                sdk.log.append(("upload", purpose))
                return type("F", (), {"id": "file-9"})()

            def delete(self, file_id):
                sdk.log.append(("delete_file", file_id))

        class Parsing:
            def parse(self, file_id, **config):
                sdk.log.append(("parse", file_id, config["disable_cache"]))
                dump = result(page_result(1, ITEMS))
                return type("R", (), {"model_dump": lambda self, mode="json": dump, "job": type("J", (), {"id": "job-1"})()})()

            def delete(self, job_id):
                sdk.log.append(("delete_job", job_id))

        self.files, self.parsing = Files(), Parsing()


def test_the_client_uploads_parses_and_then_deletes_both_the_job_and_the_file(tmp_path):
    pdf = two_page_pdf(tmp_path / "a.pdf")
    sdk = FakeSDK()
    answer = LlamaCloudClient(sdk=sdk).parse_file(pdf, request_config([1], ["en"], "agentic"))
    assert answer["items"]["pages"][0]["page_number"] == 1
    assert sdk.log == [("upload", "parse"), ("parse", "file-9", True), ("delete_job", "job-1"), ("delete_file", "file-9")]


def test_the_default_client_talks_to_the_eu_region():
    assert EU_BASE_URL == "https://api.cloud.eu.llamaindex.ai"


def test_the_eu_key_is_preferred_and_either_name_turns_the_cloud_on(monkeypatch):
    from docintel.engines.llamaparse import api_key

    monkeypatch.setenv("LLAMA_CLOUD_API_KEY", "na-key")
    monkeypatch.setenv("LLAMA_CLOUD_API_KEY_EU", "eu-key")
    assert api_key() == "eu-key"
    monkeypatch.delenv("LLAMA_CLOUD_API_KEY_EU")
    assert api_key() == "na-key"
    monkeypatch.delenv("LLAMA_CLOUD_API_KEY")
    assert api_key() is None


def test_a_pasted_key_loses_the_newline_quotes_and_prefix_that_came_with_it():
    from docintel.engines.llamaparse import clean_key

    assert clean_key("llx-abc123\n") == "llx-abc123" and clean_key('  "llx-abc123" ') == "llx-abc123"
    assert clean_key("Bearer llx-abc123") == "llx-abc123" and clean_key("LLAMA_CLOUD_API_KEY_EU=llx-abc123") == "llx-abc123"
    assert clean_key("abcdef==") == "abcdef==" and clean_key("   ") is None and clean_key(None) is None


# --- a real LlamaParse response (synthetic casefile X01, page 2, EU, agentic, 2026-12) ---------------------------


def real_result():
    from pathlib import Path

    return json.loads((Path(__file__).parent / "fixtures" / "llamaparse_x01_p2.json").read_text(encoding="utf-8"))


def test_a_real_response_maps_to_blocks_with_its_table_rows_heading_and_footer():
    [page] = pages_from_result(real_result(), "agentic").values()
    types = [block["type"] for block in page["blocks"]]
    assert types.count("heading") == 2 and types.count("table") == 1 and types[-1] == "footer"
    [table] = [b for b in page["blocks"] if b["type"] == "table"]
    assert table["rows"][1] == ["Balochistan Development Authority", "50%"]
    assert any(b["text"].startswith("4.3 The Manager shall maintain separate and proper books") for b in page["blocks"])
    assert page["printed_page_number"] == "2" and page["confidence"] == 0.8
    x0, y0, x1, y1 = page["blocks"][0]["bbox"]
    assert 0 < x0 < x1 <= page["width"] and 0 < y0 < y1 <= page["height"]


def test_when_llamaparse_reports_no_credits_they_are_estimated_from_the_published_rates():
    from docintel.engines.llamaparse import credits_used

    real = real_result()
    assert real["job"]["usage"] is None
    assert credits_used(real, "agentic") == 3.0  # the page was cost-optimised down to cost_effective
    reported = {**real, "job": {**real["job"], "usage": {"credits": 12.5}}}
    assert credits_used(reported, "agentic") == 12.5
