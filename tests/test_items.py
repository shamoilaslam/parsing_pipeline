"""`docintel items <intake>`: parse what the intake pipeline hands over, keyed to its item rows."""

import json

import fitz
import pytest

from docintel.items import check_render, load_items, main

CHAT = "12/03/2021, 9:42 pm - Farid Nawaz: Payment received\n12/03/2021, 9:43 pm - Samira Jalal: Noted\n"
EML = b"From: Farid <f@example.pk>\r\nTo: s@example.pk\r\nDate: Fri, 12 Mar 2021 21:41:05 +0500\r\nSubject: Lease\r\n\r\nPlease see the lease.\r\n"


def render(path, lines, pages=1):
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page()
        for row, line in enumerate(lines):
            page.insert_text((72, 90 + 16 * row), line, fontsize=11)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    return path


def item(intake, item_id, *, lines=("A page of text.",), original=None, native=None, **row):
    folder = intake / item_id
    render(folder / "render.pdf", list(lines))
    if original:
        name, data = original
        (folder / "original").mkdir(parents=True)
        target = folder / "original" / name
        target.write_bytes(data) if isinstance(data, bytes) else target.write_text(data, encoding="utf-8")
    if native is not None:
        (folder / "native.txt").write_text(native, encoding="utf-8")
    full = {"item_id": item_id, "sha256": "a" * 64, "family_id": "F1", "parent_id": None, "original_name": f"{item_id}.bin", **row}
    (folder / "item.json").write_text(json.dumps(full), encoding="utf-8")
    return folder


def facts(out, item_id):
    return json.loads((out / "facts" / item_id / f"{item_id}.json").read_text(encoding="utf-8"))


def run_items(intake, out, *extra):
    return main([str(intake), "--out", str(out), "--urdu-policy", "local", "--engine", "digital", "--workers", "1", *extra])


@pytest.fixture
def intake(tmp_path):
    return tmp_path / "intake"


def test_each_item_is_parsed_under_its_own_id_and_carries_its_row_verbatim(intake, tmp_path):
    item(intake, "item-001", lines=["Lease dated 12 March 2021."], original_name="lease.docx", custody={"uploader": "u1"})
    out = tmp_path / "out"
    assert run_items(intake, out) == 0
    result = facts(out, "item-001")
    assert result["item"]["custody"] == {"uploader": "u1"} and result["item"]["family_id"] == "F1"
    assert result["file"]["name"] == "lease.docx" and result["file"]["sha256"] == "a" * 64
    assert result["file"]["render_sha256"] and result["file"]["render_sha256"] != "a" * 64
    assert "Lease dated 12 March 2021." in result["pages"][0]["text"]
    status = json.loads((out / "items.json").read_text(encoding="utf-8"))
    assert status == [{"item_id": "item-001", "status": "parsed", "reason": None}]


def test_a_spreadsheet_item_gets_its_cells_from_the_original(intake, tmp_path):
    rows = [["Date", "Amount"], ["12/03/2021", "2,50,000"]]
    text = "\n".join(",".join(f'"{cell}"' for cell in row) for row in rows) + "\n"
    item(intake, "sheet", lines=["Date Amount"], original=("ledger.csv", text), original_name="ledger.csv")
    out = tmp_path / "out"
    run_items(intake, out)
    [sheet] = facts(out, "sheet")["metadata"]["spreadsheet"]
    assert {"ref": "B2", "value": "2,50,000"} in sheet["cells"]


def test_a_whatsapp_export_becomes_messages(intake, tmp_path):
    item(intake, "chat", lines=CHAT.splitlines(), original=("WhatsApp Chat with Farid.txt", CHAT))
    out = tmp_path / "out"
    run_items(intake, out)
    messages = facts(out, "chat")["metadata"]["chat"]
    assert [m["sender"] for m in messages] == ["Farid Nawaz", "Samira Jalal"] and messages[0]["time_text"] == "9:42 pm"


def test_an_email_item_gets_its_headers_from_the_original(intake, tmp_path):
    item(intake, "mail", lines=["From: Farid", "Subject: Lease"], original=("m.eml", EML))
    out = tmp_path / "out"
    run_items(intake, out)
    email = facts(out, "mail")["metadata"]["email"]
    assert email["subject"] == "Lease" and email["to"] == ["s@example.pk"]


def test_native_text_is_kept_exactly_as_given(intake, tmp_path):
    item(intake, "note", native="Line one\n  indented  \nلائن\n")
    out = tmp_path / "out"
    run_items(intake, out)
    assert facts(out, "note")["native_text"] == "Line one\n  indented  \nلائن\n"


def test_a_broken_original_is_a_warning_and_the_render_is_still_parsed(intake, tmp_path):
    item(intake, "badsheet", original=("broken.xlsx", b"not a workbook"))
    out = tmp_path / "out"
    assert run_items(intake, out) == 0
    result = facts(out, "badsheet")
    assert result["pages"] and any(w.startswith("original_unreadable") for w in result["ingest_warnings"])


def test_items_that_cannot_be_parsed_fail_alone_with_a_reason(intake, tmp_path):
    item(intake, "good")
    (intake / "norender").mkdir(parents=True)
    (intake / "norender" / "item.json").write_text(json.dumps({"item_id": "norender", "sha256": "b" * 64}), encoding="utf-8")
    bad = item(intake, "x")
    (bad / "item.json").write_text(json.dumps({"item_id": "../escape", "sha256": "c" * 64}), encoding="utf-8")
    out = tmp_path / "out"
    assert run_items(intake, out) == 1
    status = {row["item_id"]: row for row in json.loads((out / "items.json").read_text(encoding="utf-8"))}
    assert status["good"]["status"] == "parsed"
    assert status["norender"] == {"item_id": "norender", "status": "failed", "reason": "render_missing"}
    assert status["../escape"]["reason"] == "bad_item_id"


def test_render_checks_name_what_is_wrong(tmp_path):
    good = render(tmp_path / "ok.pdf", ["text"])
    assert check_render(good, max_pages=10) is None
    assert check_render(render(tmp_path / "long.pdf", ["text"], pages=3), max_pages=2) == "too_many_pages"
    (tmp_path / "junk.pdf").write_bytes(b"not a pdf")
    assert check_render(tmp_path / "junk.pdf", max_pages=10) == "render_unreadable"
    locked = tmp_path / "locked.pdf"
    with fitz.open(good) as doc:
        doc.save(locked, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="secret")
    assert check_render(locked, max_pages=10) == "render_encrypted"


def test_an_unchanged_item_is_not_parsed_again_and_a_changed_one_is(intake, tmp_path):
    item(intake, "same")
    folder = item(intake, "changes", lines=["First version."])
    out = tmp_path / "out"
    run_items(intake, out)
    before = (out / "same.json").stat().st_mtime_ns
    render(folder / "render.pdf", ["Second version."])
    row = json.loads((folder / "item.json").read_text(encoding="utf-8"))
    (folder / "item.json").write_text(json.dumps({**row, "sha256": "d" * 64}), encoding="utf-8")
    run_items(intake, out)
    assert (out / "same.json").stat().st_mtime_ns == before
    assert "Second version." in facts(out, "changes")["pages"][0]["text"]


def test_the_contract_lets_the_item_row_name_its_own_files(intake):
    folder = intake / "named"
    render(folder / "pages.pdf", ["text"])
    (folder / "item.json").write_text(json.dumps({"item_id": "named", "sha256": "e" * 64, "render": "pages.pdf"}), encoding="utf-8")
    [loaded] = load_items(intake)
    assert loaded["render"] == folder / "pages.pdf"


def test_the_type_of_the_original_is_the_document_type_not_a_guess(intake, tmp_path):
    item(intake, "chat", lines=CHAT.splitlines(), original=("WhatsApp Chat with Farid.txt", CHAT))
    item(intake, "mail", lines=["From: Farid", "Subject: Lease"], original=("m.eml", EML))
    item(intake, "letter", lines=["Dear Sir, we refer to the lease.", "Yours faithfully"])
    out = tmp_path / "out"
    run_items(intake, out)
    types = json.loads((out / "document_types.json").read_text(encoding="utf-8"))
    assert (types["chat"]["kind"], types["chat"]["source"]) == ("chat", "intake")
    assert types["mail"]["kind"] == "email" and types["letter"]["source"] != "intake"
