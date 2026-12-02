"""Local first: Nemotron reads every scanned page; only Urdu, failed and suspect pages go to the cloud."""

import fitz
import pytest

from docintel.engines.cascade import CascadeEngine, repeated_lines
from docintel.engines.llamaparse import LlamaParseEngine
from docintel.engines.nemotron_engine import assemble
from test_llamaparse import FakeClient, box

URDU = "یہ معاہدہ فریقین کے درمیان طے پایا ہے"


def pdf_with(path, pages=3):
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page(width=612, height=792)
    doc.save(path)
    return path


def block(number, index, text, y=90):
    return {"id": f"p{number}_b{index}", "type": "text", "text": text, "markdown": text, "bbox": [72, y, 540, y + 14],
            "reading_order": index, "source": "nemotron-parse", "confidence": {"score": 0.9, "reasons": []}}


def page(number, *texts, failed=False):
    base = {"page_number": number, "width": 612.0, "height": 792.0, "rotation": 0, "confidence": 0.9}
    if failed:
        return {**base, "blocks": [], "markdown": "", "extraction": "failed", "failure": "model gave no output"}
    blocks = [block(number, i, text, 90 + 30 * i) for i, text in enumerate(texts)]
    return {**base, "blocks": blocks, "markdown": "\n\n".join(texts), "extraction": "scanned"}


class Local:
    """Stands in for Nemotron: a fixed reading per page."""

    name = "nemotron-parse"

    def __init__(self, pages, error=None):
        self.pages, self.error, self.asked = pages, error, []

    def parse(self, pdf, output_dir, *, stem=None, pages=None):
        self.asked.append(pages)
        if self.error:
            raise self.error
        return assemble(pdf, [self.pages[n] for n in sorted(self.pages)], {}, self.name)


def cloud(answers):
    client = FakeClient({n: ([{"type": "text", "value": text, "md": text, "bbox": [box(72, 90, 400, 14)]}], 0.9) if text else None
                         for n, text in answers.items()})
    return client, LlamaParseEngine(client)


def texts(result):
    return {p["page_number"]: [b["text"] for b in p["blocks"]] for p in result["pages"]}


def nothing_missing(image, page):
    return False


def test_pages_nemotron_reads_well_never_leave_the_machine(tmp_path):
    client, engine = cloud({})
    local = Local({1: page(1, "Clause one."), 2: page(2, "Clause two.")})
    out = CascadeEngine(local, engine, missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 2), tmp_path / "out")
    assert client.calls == [] and texts(out) == {1: ["Clause one."], 2: ["Clause two."]}
    assert out["pages"][0]["route"] == {"reader": "nemotron-parse", "sent_because": [], "flags": []}


def test_an_urdu_page_goes_to_llamaparse_with_urdu_named_first(tmp_path):
    client, engine = cloud({2: URDU})
    local = Local({1: page(1, "Clause one."), 2: page(2, "یہ معاہده فریقین")})
    out = CascadeEngine(local, engine, missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 2), tmp_path / "out")
    [call] = client.calls
    assert call["page_ranges"]["target_pages"] == "2" and call["processing_options"]["ocr_parameters"]["languages"][0] == "ur"
    assert texts(out)[2] == [URDU] and out["pages"][1]["route"]["sent_because"] == ["urdu"]
    assert out["pages"][1]["blocks"][0]["source"] == "llamaparse-agentic"


def test_a_page_nemotron_failed_goes_to_llamaparse(tmp_path):
    client, engine = cloud({1: "Recovered text."})
    out = CascadeEngine(Local({1: page(1, failed=True)}), engine, missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert texts(out)[1] == ["Recovered text."] and out["pages"][0]["route"]["sent_because"] == ["failed"]


def test_a_page_with_ink_nemotron_did_not_read_goes_to_llamaparse(tmp_path):
    client, engine = cloud({1: "Article 4. The parties agree."})
    local = Local({1: page(1, "Article 3.")})
    out = CascadeEngine(local, engine, missing=lambda image, page: True).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert texts(out)[1] == ["Article 4. The parties agree."]
    assert out["pages"][0]["route"]["sent_because"] == ["unread_ink"]


def test_a_second_reading_that_repeats_a_line_the_first_has_once_is_not_taken(tmp_path):
    line = "For and on behalf of the Petitioners: Samira Jalal"
    client = FakeClient({1: ([{"type": "text", "value": f"{line}\n{line}", "md": "", "bbox": [box(72, 90, 400, 30)]}], 0.9)})
    local = Local({1: page(1, "For and on behalf of the Petitioners", "Samira Jalal Authorised Representative")})
    out = CascadeEngine(local, LlamaParseEngine(client), missing=lambda image, page: True).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert out["pages"][0]["route"]["reader"] == "nemotron-parse"
    assert "second_reading_repeats_a_line" in out["pages"][0]["route"]["flags"]


def test_a_repeated_line_gets_a_second_opinion_and_stands_if_it_is_confirmed(tmp_path):
    line = "Dear Members of the Tribunal and Counsel,"
    client, engine = cloud({1: f"{line}\n{line}"})
    local = Local({1: page(1, line, line)})
    out = CascadeEngine(local, engine, missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert out["pages"][0]["route"] == {"reader": "nemotron-parse", "sent_because": ["repeated_line"], "flags": []}


def test_a_repeated_line_the_second_reader_does_not_see_twice_is_replaced(tmp_path):
    line = "The Authority rejects the application in full."
    client, engine = cloud({1: line})
    local = Local({1: page(1, line, line)})
    out = CascadeEngine(local, engine, missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert texts(out)[1] == [line] and out["pages"][0]["route"]["reader"] == "llamaparse-agentic"


def test_without_the_cloud_nothing_is_sent_and_the_suspect_pages_say_why(tmp_path):
    local = Local({1: page(1, "یہ معاہده فریقین"), 2: page(2, failed=True)})
    out = CascadeEngine(local, None, missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 2), tmp_path / "out")
    assert out["pages"][0]["route"] == {"reader": "nemotron-parse", "sent_because": [], "flags": ["urdu"]}
    assert out["pages"][1]["route"]["flags"] == ["failed"]


def test_if_the_cloud_fails_nemotrons_readings_stand_and_the_document_says_so(tmp_path):
    class Down:
        name = "llamaparse-agentic"

        def parse(self, *args, **kwargs):
            raise RuntimeError("service unavailable")

    local = Local({1: page(1, "یہ معاہده فریقین")})
    out = CascadeEngine(local, Down(), missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert texts(out)[1] == ["یہ معاہده فریقین"] and out["pages"][0]["route"]["flags"] == ["urdu", "second_reader_failed"]
    assert any("second_reader_failed: RuntimeError: service unavailable" in w for w in out["document"]["warnings"])


def test_if_nemotron_fails_on_the_whole_document_llamaparse_reads_it(tmp_path):
    client, engine = cloud({1: "Whole page."})
    out = CascadeEngine(Local({}, error=RuntimeError("CUDA out of memory")), engine, missing=nothing_missing).parse(
        pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert texts(out)[1] == ["Whole page."]
    assert any("nemotron_failed: RuntimeError: CUDA out of memory" in w for w in out["document"]["warnings"])


def test_only_the_pages_asked_for_are_read(tmp_path):
    client, engine = cloud({})
    local = Local({2: page(2, "Clause two.")})
    CascadeEngine(local, engine, missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 3), tmp_path / "out", pages=[2])
    assert local.asked == [[2]] and client.calls == []


def test_repeated_lines_counts_only_long_lines_beyond_what_the_other_reading_has():
    assert repeated_lines(["A long line of text that repeats", "A long line of text that repeats", "ok", "ok"]) == {
        "a long line of text that repeats": 2}
    assert repeated_lines(["Short", "Short"]) == {}


def test_the_default_check_finds_a_paragraph_nemotron_left_out(tmp_path):
    path = tmp_path / "two_paragraphs.pdf"
    doc = fitz.open()
    sheet = doc.new_page(width=612, height=792)
    for row in range(6):
        sheet.insert_text((72, 100 + 16 * row), "Article 3. The parties shall cooperate in good faith at all times.", fontsize=11)
    for row in range(6):
        sheet.insert_text((72, 300 + 16 * row), "Article 4. The operator shall keep full records of all expenditure.", fontsize=11)
    doc.save(path)
    read_first_only = page(1, "Article 3 ...")
    read_first_only["blocks"][0]["bbox"] = [70, 88, 545, 190]
    read_both = page(1, "Article 3 ...", "Article 4 ...")
    read_both["blocks"][0]["bbox"], read_both["blocks"][1]["bbox"] = [70, 88, 545, 190], [70, 288, 545, 390]
    no_cloud = CascadeEngine(Local({1: read_first_only}), None)
    assert no_cloud.parse(path, tmp_path / "o1")["pages"][0]["route"]["flags"] == ["unread_ink"]
    assert CascadeEngine(Local({1: read_both}), None).parse(path, tmp_path / "o2")["pages"][0]["route"]["flags"] == []


def test_the_pipeline_puts_nemotron_first_and_the_cloud_second_only_when_both_are_there(tmp_path, monkeypatch):
    import docintel.pipeline as pipeline

    monkeypatch.setattr(pipeline, "model_reader", lambda model: object())
    monkeypatch.setattr(pipeline, "LlamaCloudClient", lambda: object())
    both = pipeline._scan_engine("auto", tmp_path, None, "nvidia/Nemotron", {}, cloud=True)
    assert isinstance(both, CascadeEngine) and both.policy == "third_party"
    offline = pipeline._scan_engine("auto", tmp_path, None, "nvidia/Nemotron", {}, cloud=False)
    assert isinstance(offline, CascadeEngine) and offline.policy == "local"
    assert isinstance(pipeline._scan_engine("auto", tmp_path, None, None, {}, cloud=True), LlamaParseEngine)


def test_a_coloured_stamp_is_not_unread_text_the_marks_pass_reads_it(tmp_path):
    path = tmp_path / "stamped.pdf"
    doc = fitz.open()
    sheet = doc.new_page(width=612, height=792)
    for row in range(6):
        sheet.insert_text((72, 100 + 16 * row), "Article 3. The parties shall cooperate in good faith at all times.", fontsize=11)
    red = (0.85, 0.1, 0.1)
    sheet.draw_rect(fitz.Rect(380, 420, 540, 500), color=red, width=3)
    sheet.insert_text((395, 450), "RECEIVED", fontsize=16, color=red)
    sheet.insert_text((395, 480), "06 OCT 1993", fontsize=14, color=red)
    doc.save(path)
    read = page(1, "Article 3 ...")
    read["blocks"][0]["bbox"] = [70, 88, 545, 190]
    assert CascadeEngine(Local({1: read}), None).parse(path, tmp_path / "o")["pages"][0]["route"]["flags"] == []


# The audit: a sample of pages nothing flagged is read by the second reader too, so how far the first reader can be
# trusted is measured on this document, not assumed from the documents it was tuned on.

TEXT = "The vendor agrees to sell and the vendee agrees to purchase the plot described in the schedule."


def test_audit_is_off_unless_asked_for(tmp_path):
    client, engine = cloud({})
    CascadeEngine(Local({1: page(1, TEXT)}), engine, missing=nothing_missing).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert client.calls == []


def test_a_sample_of_clean_pages_is_read_again_and_agreement_is_recorded(tmp_path):
    client, engine = cloud({1: TEXT, 3: TEXT})
    local = Local({n: page(n, TEXT) for n in (1, 2, 3)})
    out = CascadeEngine(local, engine, missing=nothing_missing, audit=0.5).parse(pdf_with(tmp_path / "a.pdf", 3), tmp_path / "out")
    [call] = client.calls
    assert call["page_ranges"]["target_pages"] == "1,3"  # every second page, starting at the first
    assert out["pages"][0]["route"]["audit"]["agreement"] == 100 and out["pages"][0]["route"]["flags"] == []
    assert "audit" not in out["pages"][1]["route"]
    assert texts(out)[1] == [TEXT] and out["pages"][0]["route"]["reader"] == "nemotron-parse"  # the audit never replaces the reading


def test_pages_that_disagree_are_flagged_and_keep_the_first_reading(tmp_path):
    client, engine = cloud({1: "Entirely different words appear in this second reading of the page."})
    out = CascadeEngine(Local({1: page(1, TEXT)}), engine, missing=nothing_missing, audit=1.0).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    route = out["pages"][0]["route"]
    assert route["flags"] == ["readers_disagree"] and route["audit"]["agreement"] < 90
    assert texts(out)[1] == [TEXT]


def test_an_audit_that_cannot_run_costs_only_the_audit(tmp_path):
    client, engine = cloud({})

    def down(pdf, config):
        raise RuntimeError("down")

    client.parse_file = down
    out = CascadeEngine(Local({1: page(1, TEXT)}), engine, missing=nothing_missing, audit=1.0).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert texts(out)[1] == [TEXT] and out["pages"][0]["route"]["flags"] == []
    assert any(w.startswith("audit_failed") for w in out["document"]["warnings"])


def test_a_page_already_sent_for_a_reason_is_not_audited_as_well(tmp_path):
    client, engine = cloud({1: "Recovered text."})
    CascadeEngine(Local({1: page(1, failed=True)}), engine, missing=nothing_missing, audit=1.0).parse(pdf_with(tmp_path / "a.pdf", 1), tmp_path / "out")
    assert len(client.calls) == 1
