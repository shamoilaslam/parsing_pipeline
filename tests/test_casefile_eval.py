"""Scoring a parsed folder against a casefile's key, and saying whether the casefile is evidence or was tuned on."""

import json

from eval.casefile import held_out, mark_tuned, score


def casefile(root):
    (root / "key").mkdir(parents=True)
    (root / "key" / "X01.json").write_text(json.dumps({"type": "letter", "facts": [
        {"quote": "The vendor sells the plot to the vendee.", "page": 1, "date": "29.03.1995", "amount": None},
        {"quote": "Possession was delivered on the same day.", "page": 2, "date": None, "amount": "Rs. 500,000"}]}), encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps([{"file": "documents/X01.pdf", "kind": "document", "pages": [
        {"doc": "X01", "doc_page": 1, "ops": [], "source": "digital"}, {"doc": "X01", "doc_page": 2, "ops": [], "source": "digital"}]}]), encoding="utf-8")


def facts(root, first, second):
    folder = root / "facts" / "X01"
    folder.mkdir(parents=True)
    (folder / "X01.json").write_text(json.dumps({"pages": [{"text": first}, {"text": second}]}), encoding="utf-8")
    return root / "facts"


def test_quotes_dates_and_amounts_are_scored_per_page_and_per_document(tmp_path):
    casefile(tmp_path / "case")
    good = facts(tmp_path / "good", "The vendor sells the plot to the vendee. Dated 29.03.1995", "Possession was delivered on the same day. Rs. 500,000")
    scores = score(good, tmp_path / "case")
    assert scores["quote"] == {"page": [2, 2], "document": [2, 2]}
    assert scores["date"] == {"page": [1, 1], "document": [1, 1]} and scores["amount"] == {"page": [1, 1], "document": [1, 1]}


def test_a_fact_on_the_wrong_page_counts_for_the_document_but_not_the_page(tmp_path):
    casefile(tmp_path / "case")
    swapped = facts(tmp_path / "swapped", "Possession was delivered on the same day. Rs. 500,000", "The vendor sells the plot to the vendee. 29.03.1995")
    scores = score(swapped, tmp_path / "case")
    assert scores["quote"]["page"] == [0, 2] and scores["quote"]["document"] == [2, 2]


def test_a_casefile_is_held_out_only_until_a_change_was_made_after_looking_at_its_errors(tmp_path):
    registry = tmp_path / "casefiles.json"
    registry.write_text(json.dumps({"rekodiq": {"tuned_on": True}}), encoding="utf-8")
    assert held_out("rekodiq", registry) is False
    assert held_out("landsale", registry) is True  # never looked at
    mark_tuned("landsale", "header fix found from its errors", registry)
    assert held_out("landsale", registry) is False
    assert json.loads(registry.read_text(encoding="utf-8"))["landsale"]["note"].startswith("header fix")
