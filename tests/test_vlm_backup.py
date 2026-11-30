"""The backup reader for a page LlamaParse could not read: Gemini first, then OpenAI, text only, never a guess."""

from docintel.engines import vlm_backup
from docintel.engines.vlm_backup import acceptable, backup_chain

PNG = b"\x89PNG fake"


def answering(text):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}]}


def openai_answering(text):
    return {"choices": [{"message": {"content": text}}]}


def test_gemini_is_asked_first_and_its_reading_returned_with_its_name(monkeypatch):
    calls = []
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    monkeypatch.setattr(vlm_backup, "_json_request", lambda url, payload, headers, timeout=120: calls.append(url) or answering("Clear page text here."))
    assert backup_chain()(PNG) == ("Clear page text here.", "gemini")
    assert len(calls) == 1 and "generativelanguage" in calls[0]


def test_when_gemini_fails_openai_reads_the_page(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("OPENAI_API_KEY", "o")

    def request(url, payload, headers, timeout=120):
        if "generativelanguage" in url:
            raise RuntimeError("quota")
        return openai_answering("Text OpenAI read from the page.")

    monkeypatch.setattr(vlm_backup, "_json_request", request)
    assert backup_chain()(PNG) == ("Text OpenAI read from the page.", "openai")


def test_a_provider_without_a_key_is_skipped(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    monkeypatch.setattr(vlm_backup, "_json_request", lambda url, payload, headers, timeout=120: openai_answering("Read by OpenAI alone."))
    assert backup_chain()(PNG) == ("Read by OpenAI alone.", "openai")


def test_illegible_or_looping_answers_are_not_kept_and_the_page_stays_unread(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(vlm_backup, "_json_request", lambda url, payload, headers, timeout=120: answering("ILLEGIBLE"))
    assert backup_chain()(PNG) is None
    assert not acceptable("the the the the the the the the")
    assert not acceptable("   ")
    assert acceptable("یہ ایک جملہ ہے جو صاف پڑھا گیا")


def test_with_no_keys_there_is_no_backup(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert backup_chain() is None
