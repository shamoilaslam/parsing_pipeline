"""What is read from an item's original file: exactly what it holds, nothing normalised or guessed."""

import csv

import pytest

from docintel.ingest.chat import is_whatsapp, read_whatsapp
from docintel.ingest.email import read_headers
from docintel.ingest.sheets import read_sheets
from docintel.ingest.slides import read_slides

ANDROID = """12/03/2021, 9:41 pm - Messages and calls are end-to-end encrypted.
12/03/2021, 9:42 pm - Farid Nawaz: Payment of Rs. 2,50,000 received
on account of the lease.
12/03/2021, 9:43 pm - +92 300 1234567: IMG-20210312-WA0004.jpg (file attached)
13/03/2021, 10:05 am - Farid Nawaz: <Media omitted>
"""

IOS = "‎[12/03/2021, 21:41:05] Samira Jalal: ٹھیک ہے\n[12/03/2021, 21:42:10] Samira Jalal: ‎<attached: 00000012-PHOTO-2021-03-12-21-42-10.jpg>\n"


def test_a_whatsapp_android_export_becomes_one_record_per_message_with_its_time_as_written():
    messages = read_whatsapp(ANDROID)
    assert [m["sender"] for m in messages] == [None, "Farid Nawaz", "+92 300 1234567", "Farid Nawaz"]
    assert messages[0]["kind"] == "system"
    assert messages[1]["date_text"] == "12/03/2021" and messages[1]["time_text"] == "9:42 pm"
    assert messages[1]["text"] == "Payment of Rs. 2,50,000 received\non account of the lease."
    assert messages[1]["line"] == 2 and messages[2]["line"] == 4
    assert messages[2]["attachment"] == "IMG-20210312-WA0004.jpg"
    assert messages[3]["kind"] == "media_omitted"


def test_a_whatsapp_ios_export_with_urdu_and_an_attachment():
    messages = read_whatsapp(IOS)
    assert messages[0] == {"line": 1, "date_text": "12/03/2021", "time_text": "21:41:05", "sender": "Samira Jalal",
                           "text": "ٹھیک ہے", "kind": "message", "attachment": None}
    assert messages[1]["attachment"] == "00000012-PHOTO-2021-03-12-21-42-10.jpg"


def test_only_text_that_is_mostly_chat_lines_is_taken_for_a_chat():
    assert is_whatsapp(ANDROID) and is_whatsapp(IOS)
    assert not is_whatsapp("Dear Sir,\n\nPlease find enclosed the lease dated 12/03/2021.\n")


def test_a_csv_keeps_every_cell_as_written_with_its_reference(tmp_path):
    path = tmp_path / "ledger.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows([["Date", "Amount"], ["12/03/2021", "2,50,000"], ["", "007"]])
    [sheet] = read_sheets(path)
    assert sheet["name"] == "ledger.csv"
    assert sheet["cells"] == [
        {"ref": "A1", "value": "Date"}, {"ref": "B1", "value": "Amount"},
        {"ref": "A2", "value": "12/03/2021"}, {"ref": "B2", "value": "2,50,000"},
        {"ref": "B3", "value": "007"},
    ]


def test_an_xlsx_gives_each_sheet_its_cells_formulas_and_number_formats(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    first = book.active
    first.title = "Royalty"
    first["A1"], first["B1"], first["B2"] = "Year", 2006, "=B1+1"
    first["C1"] = 0.15
    first["C1"].number_format = "0%"
    book.create_sheet("Notes")["A1"] = "دستخط"
    path = tmp_path / "book.xlsx"
    book.save(path)
    royalty, notes = read_sheets(path)
    assert royalty["name"] == "Royalty" and notes["cells"] == [{"ref": "A1", "value": "دستخط"}]
    cells = {cell["ref"]: cell for cell in royalty["cells"]}
    assert cells["B1"]["value"] == "2006"
    assert cells["B2"]["formula"] == "=B1+1"  # the file holds no computed value here, so none is claimed
    assert cells["C1"] == {"ref": "C1", "value": "0.15", "number_format": "0%"}


def test_a_spreadsheet_too_big_to_list_says_so_instead_of_dropping_cells_silently(tmp_path):
    path = tmp_path / "big.csv"
    path.write_text("\n".join(f"{n},x" for n in range(30)), encoding="utf-8")
    [sheet] = read_sheets(path, max_cells=10)
    assert len(sheet["cells"]) == 10 and sheet["truncated"] is True


def test_slides_keep_their_text_and_speaker_notes_in_slide_order(tmp_path):
    pptx = pytest.importorskip("pptx")
    deck = pptx.Presentation()
    for title, note in (("Opening", "Mention the 1993 agreement"), ("Quantum", "")):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = title
        if note:
            slide.notes_slide.notes_text_frame.text = note
    path = tmp_path / "deck.pptx"
    deck.save(path)
    assert read_slides(path) == [
        {"slide": 1, "text": "Opening", "notes": "Mention the 1993 agreement"},
        {"slide": 2, "text": "Quantum", "notes": ""},
    ]


def test_an_eml_gives_its_headers_exactly_as_the_message_has_them(tmp_path):
    path = tmp_path / "m.eml"
    path.write_bytes(b"From: Farid Nawaz <farid@example.pk>\r\nTo: a@example.pk, b@example.pk\r\n"
                     b"Date: Fri, 12 Mar 2021 21:41:05 +0500\r\nSubject: Lease\r\n\r\nBody text.\r\n")
    meta = read_headers(path)
    assert meta["from"] == "Farid Nawaz <farid@example.pk>" and meta["to"] == ["a@example.pk", "b@example.pk"]
    assert meta["date"] == "Fri, 12 Mar 2021 21:41:05 +0500" and meta["subject"] == "Lease"
    assert meta["body_text"].strip() == "Body text."


def test_an_msg_is_read_through_extract_msg(tmp_path, monkeypatch):
    from docintel.ingest import email as email_module

    class Message:
        sender, to, cc, date, subject, body = "Farid <f@example.pk>", "a@example.pk; b@example.pk", None, "Fri, 12 Mar 2021 21:41:05 +0500", "Lease", "Body."

        def close(self):
            pass

    monkeypatch.setattr(email_module, "_open_msg", lambda path: Message())
    meta = read_headers(tmp_path / "m.msg")
    assert meta["to"] == ["a@example.pk", "b@example.pk"] and meta["subject"] == "Lease" and meta["body_text"] == "Body."
