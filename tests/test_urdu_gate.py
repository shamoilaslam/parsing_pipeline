"""What the Urdu vision stage is allowed to send out."""

import json

import fitz

from docintel.engines.urdu_vision import prepare_queue, run


def case(tmp_path, blocks):
    """A one-page PDF and a parse result whose RTL blocks are ``blocks``."""
    doc = fitz.open()
    doc.new_page()
    pdf = tmp_path / "case.pdf"
    doc.save(pdf)
    prediction = tmp_path / "case.json"
    page = {
        "blocks": [
            {
                "id": f"p1_b{index}",
                "bbox": [50, 50 + 60 * index, 300, 90 + 60 * index],
                "contains_rtl": True,
                "type": "text",
                "text": text,
                "markdown": text,
            }
            for index, text in enumerate(blocks)
        ]
    }
    prediction.write_text(json.dumps({"pages": [page]}, ensure_ascii=False), encoding="utf-8")
    return pdf, prediction


def queued(tmp_path, blocks, ceiling="third_party"):
    pdf, prediction = case(tmp_path, blocks)
    return json.loads(prepare_queue(pdf, prediction, tmp_path / "out", ceiling=ceiling).read_text(encoding="utf-8"))


def test_a_block_whose_own_text_is_sensitive_is_withheld_not_queued(tmp_path):
    manifest = queued(tmp_path, ["جو جائیداد", "شناختی کارڈ 35202-1234567-1"])
    assert [task["id"] for task in manifest["tasks"]] == ["p1_b0"]
    assert manifest["withheld"] == [{"id": "p1_b1", "reason": "sensitive_text"}]


def test_a_local_ceiling_queues_nothing_and_says_why(tmp_path):
    manifest = queued(tmp_path, ["جو جائیداد", "وصولی اپنے ہاتھ سے"], ceiling="local")
    assert manifest["tasks"] == []
    assert manifest["withheld"] == [
        {"id": "p1_b0", "reason": "policy_ceiling"},
        {"id": "p1_b1", "reason": "policy_ceiling"},
    ]


def test_a_third_party_ceiling_queues_clean_blocks(tmp_path):
    manifest = queued(tmp_path, ["جو جائیداد"], ceiling="third_party")
    assert [task["id"] for task in manifest["tasks"]] == ["p1_b0"]


def test_run_under_a_local_ceiling_sends_nothing_and_reports_the_withheld_blocks(tmp_path):
    pdf, prediction = case(tmp_path, ["جو جائیداد"])
    summary = run(pdf, prediction, tmp_path / "out", ceiling="local")
    assert summary["accepted"] == 0
    assert summary["withheld"] == [{"id": "p1_b0", "reason": "policy_ceiling"}]


def test_a_provider_that_cannot_read_a_crop_passes_it_on_and_the_run_finishes(tmp_path, monkeypatch):
    from docintel.engines import urdu_vision

    def unreadable(self, tasks):
        raise urdu_vision.ProviderError("no Urdu text for p1_b0")

    monkeypatch.setattr(urdu_vision.GeminiVision, "complete", unreadable)
    monkeypatch.setattr(urdu_vision.OpenRouterVision, "complete", lambda self, tasks: [])
    pdf, prediction = case(tmp_path, ["جو جائیداد"])
    summary = run(pdf, prediction, tmp_path / "out", ceiling="third_party")
    assert summary["accepted"] == 0 and summary["unresolved"] == ["p1_b0"]
    assert {"provider": "gemini", "error": "no Urdu text for p1_b0"} in summary["provider_errors"]


def test_urdu_already_read_by_llamaparse_or_a_backup_model_is_not_sent_again(tmp_path):
    pdf, prediction = case(tmp_path, ["جو جائیداد", "وصولی"])
    data = json.loads(prediction.read_text(encoding="utf-8"))
    data["pages"][0]["blocks"][0]["source"] = "llamaparse-agentic"
    data["pages"][0]["blocks"][1]["source"] = "vlm-gemini"
    prediction.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    manifest = json.loads(prepare_queue(pdf, prediction, tmp_path / "out", ceiling="third_party").read_text(encoding="utf-8"))
    assert manifest["tasks"] == []


def test_the_urdu_llamaparse_route_uses_the_eu_client_that_deletes_what_it_sends(tmp_path, monkeypatch):
    from docintel.engines import urdu_vision

    calls = []

    class Client:
        def parse_file(self, path, config):
            calls.append(config)
            return {"items": {"pages": [{"page_number": 1, "success": True, "page_width": 100, "page_height": 50,
                                         "items": [{"type": "text", "value": "جو جائیداد", "bbox": [{"x": 1, "y": 1, "w": 90, "h": 20}]}]}]},
                    "metadata": {"pages": [{"page_number": 1, "confidence": 0.9}]}}

    monkeypatch.setattr(urdu_vision, "LlamaCloudClient", lambda: Client())
    monkeypatch.setattr(urdu_vision, "llamaparse_key", lambda: "key")
    image = tmp_path / "crop.png"
    image.write_bytes(b"png")
    [result] = urdu_vision.LlamaParseVision(tmp_path).complete([{"id": "p1_b0", "image": str(image)}])
    assert result["text"] == "جو جائیداد" and result["provider"] == "llamaparse"
    assert calls[0]["disable_cache"] is True and calls[0]["version"] != "latest"
    assert calls[0]["processing_options"]["ocr_parameters"]["languages"][0] == "ur"
