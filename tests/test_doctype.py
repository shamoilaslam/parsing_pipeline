"""What a document is: the model picks from a closed list and must quote its proof; the rules are a second opinion."""

import json

from docintel.understand.classify import Classification, classify
from docintel.understand.doctype import court_document, decide, intake_kind

PLEADING = [{"page_number": 1, "blocks": [
    {"id": "b0", "text": "IN THE SUPREME COURT OF PAKISTAN", "bbox": [0, 0, 1, 1]},
    {"id": "b1", "text": "CIVIL PETITION FOR LEAVE TO APPEAL", "bbox": [0, 2, 1, 3]},
    {"id": "b2", "text": "Tethyan Copper Company versus Province of Balochistan. The judgment of the High Court is impugned.", "bbox": [0, 4, 1, 5]},
]}]
LETTER = [{"page_number": 1, "blocks": [{"id": "b0", "text": "Dear Sir, we refer to the lease. Yours faithfully, Director", "bbox": [0, 0, 1, 1]}]}]


class Brain:
    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def json(self, prompt):
        self.prompts.append(prompt)
        return self.answer


def text(pages):
    return "\n".join(block["text"] for page in pages for block in page["blocks"])


def test_a_verified_model_answer_wins_over_the_rules_and_the_disagreement_is_flagged():
    rules = classify(text(PLEADING))
    assert rules.kind == "judgment"  # what the keyword rules said about the casefile's X22
    result = decide(PLEADING, rules, Brain({"kind": "pleading", "kind_quote": "CIVIL PETITION FOR LEAVE TO APPEAL"}))
    assert result["kind"] == "pleading" and result["source"] == "model"
    assert result["rules_kind"] == "judgment" and result["needs_review"] is True
    assert result["evidence"]["text"] == "CIVIL PETITION FOR LEAVE TO APPEAL" and result["evidence"]["page"] == 1


def test_model_and_rules_agreeing_is_the_most_trusted_answer():
    result = decide(LETTER, classify(text(LETTER)), Brain({"kind": "letter", "kind_quote": "Dear Sir"}))
    assert (result["kind"], result["source"], result["needs_review"]) == ("letter", "model+rules", False)
    assert result["confidence"] > 0.9


def test_a_quote_that_is_not_in_the_document_is_rejected_and_the_rules_answer_stands_for_review():
    result = decide(PLEADING, classify(text(PLEADING)), Brain({"kind": "witness_statement", "kind_quote": "WITNESS STATEMENT OF JOHN"}))
    assert result["kind"] == "judgment" and result["source"] == "rules" and result["needs_review"] is True
    assert result["rejected"] == {"kind": "witness_statement", "quote": "WITNESS STATEMENT OF JOHN"}


def test_a_kind_outside_the_list_is_not_taken():
    result = decide(LETTER, classify(text(LETTER)), Brain({"kind": "love_letter", "kind_quote": "Dear Sir"}))
    assert result["source"] == "rules" and result["kind"] == "letter"


def test_the_model_saying_other_is_kept_as_other_not_overruled_by_a_keyword():
    result = decide(PLEADING, classify(text(PLEADING)), Brain({"kind": "other", "kind_quote": None}))
    assert result["kind"] == "other" and result["needs_review"] is True and result["rules_kind"] == "judgment"


def test_without_a_model_a_weak_rules_answer_is_marked_for_review():
    weak = Classification("judgment", 0.5, ("title:versus",))  # what the rules gave the casefile's X22
    result = decide(PLEADING, weak, None)
    assert result["source"] == "rules" and result["kind"] == "judgment" and result["needs_review"] is True
    sure = decide(LETTER, Classification("letter", 0.875, ("title:salutation",)), None)
    assert sure["needs_review"] is False


def test_an_unusable_model_answer_falls_back_to_the_rules():
    result = decide(LETTER, classify(text(LETTER)), Brain(None))
    assert result["source"] == "rules" and result["kind"] == "letter"


def test_the_prompt_offers_only_the_closed_list_and_asks_for_a_copied_quote():
    brain = Brain({"kind": "letter", "kind_quote": "Dear Sir"})
    decide(LETTER, classify(text(LETTER)), brain)
    assert "pleading" in brain.prompts[0] and "other" in brain.prompts[0] and "copied exactly" in brain.prompts[0]
    assert "Dear Sir, we refer to the lease." in brain.prompts[0]


def test_the_intake_type_of_the_original_decides_without_a_guess():
    assert intake_kind("chat.txt", is_chat=True) == "chat"
    assert intake_kind("m.msg") == "email" and intake_kind("Ledger.XLSX") == "spreadsheet" and intake_kind("d.pptx") == "presentation"
    assert intake_kind("brief.docx") is None and intake_kind(None) is None


def test_only_a_court_kind_nobody_doubts_gets_court_outputs():
    assert court_document({"kind": "judgment", "needs_review": False})
    assert not court_document({"kind": "judgment", "needs_review": True})
    assert not court_document({"kind": "pleading", "needs_review": False})


def test_classify_folder_uses_the_model_and_the_intake_hints(tmp_path):
    from docintel.understand.segment import classify_folder

    for stem, pages in (("x22", PLEADING), ("mail", LETTER)):
        (tmp_path / f"{stem}.json").write_text(json.dumps({"document": {"source_file": f"{stem}.pdf"}, "pages": pages}), encoding="utf-8")
    types = classify_folder(tmp_path, brain=Brain({"kind": "pleading", "kind_quote": "CIVIL PETITION FOR LEAVE TO APPEAL"}),
                            hints={"mail": "email"})
    assert types["x22"]["kind"] == "pleading" and types["x22"]["documents"][0]["source"] == "model"
    assert types["mail"]["kind"] == "email" and types["mail"]["source"] == "intake" and types["mail"]["needs_review"] is False


def test_the_gemini_brain_sends_the_key_in_a_header_and_reads_the_json_reply(monkeypatch):
    import docintel.engines.urdu_vision as urdu_vision
    from docintel.agent.brain import GeminiBrain

    sent = {}

    def fake(url, payload, headers):
        sent.update(url=url, payload=payload, headers=headers)
        return {"candidates": [{"content": {"parts": [{"text": '{"kind": "letter", "kind_quote": "Dear Sir"}'}]}}]}

    monkeypatch.setattr(urdu_vision, "_json_request", fake)
    answer = GeminiBrain(key="secret", model="gemini-test").json("What is this?")
    assert answer == {"kind": "letter", "kind_quote": "Dear Sir"}
    assert "secret" not in sent["url"] and sent["headers"] == {"x-goog-api-key": "secret"}
    assert sent["payload"]["generationConfig"]["temperature"] == 0


def test_a_failed_gemini_call_is_no_answer_not_a_guess(monkeypatch):
    import docintel.engines.urdu_vision as urdu_vision
    from docintel.agent.brain import GeminiBrain

    def down(url, payload, headers):
        raise urdu_vision.ProviderLimit("provider status 503")

    monkeypatch.setattr(urdu_vision, "_json_request", down)
    brain = GeminiBrain(key="k", model="m")
    assert brain.json("x") is None and "503" in brain.last_error
