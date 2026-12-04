"""A key that is set but refused must stop the run before any page is read, not quietly degrade it."""

import pytest

from docintel import run
from docintel.preflight import check, failures


def getter(statuses):
    """A fake HTTP GET: url fragment -> status code (or an exception to raise)."""
    seen = []

    def get(url, headers):
        seen.append((url, headers))
        for fragment, status in statuses.items():
            if fragment in url:
                if isinstance(status, Exception):
                    raise status
                return status
        raise AssertionError(f"unexpected {url}")

    get.seen = seen
    return get


ENV = {"LLAMA_CLOUD_API_KEY": "llx-secret", "GEMINI_API_KEY": "gem-secret", "OPENAI_API_KEY": "oa-secret"}


def test_every_configured_provider_is_tried_and_a_good_key_is_ok():
    get = getter({"llamaindex.ai": 200, "googleapis": 200, "openai.com": 200})
    result = check(ENV, get)
    assert {row["provider"]: row["status"] for row in result} == {"llamaparse": "ok", "gemini": "ok", "openai": "ok"}
    assert failures(result) == []
    assert any("api.cloud.eu.llamaindex.ai" in url for url, _ in get.seen)  # EU only


def test_a_refused_key_is_a_failure_and_the_key_is_never_in_the_report():
    result = check(ENV, getter({"llamaindex.ai": 401, "googleapis": 200, "openai.com": 200}))
    assert [row["provider"] for row in failures(result)] == ["llamaparse"]
    assert "llx-secret" not in str(result)


def test_a_refused_key_says_what_shape_it_has_and_a_pasted_newline_is_not_the_cause():
    get = getter({"llamaindex.ai": 401, "googleapis": 200, "openai.com": 200})
    result = check({**ENV, "LLAMA_CLOUD_API_KEY": "llx-secret\n"}, get)
    [row] = failures(result)
    assert row["detail"] == "HTTP 401; the key has 10 characters, starts llx-" and "llx-secret" not in str(result)
    assert get.seen[0][1] == {"Authorization": "Bearer llx-secret"}  # the newline was cleaned before it was sent


def test_gemini_answers_400_to_a_bad_key():
    result = check(ENV, getter({"llamaindex.ai": 200, "googleapis": 400, "openai.com": 200}))
    assert [row["provider"] for row in failures(result)] == ["gemini"]


def test_a_key_that_is_not_set_is_not_configured_not_a_failure():
    result = check({"LLAMA_CLOUD_API_KEY": "k"}, getter({"llamaindex.ai": 200}))
    assert {row["provider"]: row["status"] for row in result} == {"llamaparse": "ok", "gemini": "not_configured", "openai": "not_configured"}
    assert failures(result) == []


def test_a_quota_limit_or_an_unreachable_provider_is_reported_as_degraded_but_does_not_stop_the_run():
    result = check(ENV, getter({"llamaindex.ai": 429, "googleapis": OSError("offline"), "openai.com": 200}))
    assert {row["provider"]: row["status"] for row in result} == {"llamaparse": "quota", "gemini": "unreachable", "openai": "ok"}
    assert failures(result) == []


def test_the_run_stops_before_reading_a_page_when_a_key_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LLAMA_CLOUD_API_KEY", "llx-secret")
    monkeypatch.setattr("docintel.preflight.http_get", getter({"llamaindex.ai": 401}))
    (tmp_path / "in").mkdir()
    with pytest.raises(SystemExit) as stop:
        run.main([str(tmp_path / "in"), "--out", str(tmp_path / "out")])
    assert stop.value.code == 2
    assert "llamaparse" in capsys.readouterr().err
    assert not (tmp_path / "out" / "manifest.json").exists()


def test_local_policy_tries_no_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("LLAMA_CLOUD_API_KEY", "llx-secret")
    monkeypatch.setattr("docintel.preflight.http_get", getter({}))  # any call fails the test
    import fitz

    (tmp_path / "in").mkdir()
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), "Dear Sir, a letter.")
        doc.save(tmp_path / "in" / "a.pdf")
    run.main([str(tmp_path / "in"), "--out", str(tmp_path / "out"), "--policy", "local"])
    assert not (tmp_path / "out" / "preflight.json").exists()
