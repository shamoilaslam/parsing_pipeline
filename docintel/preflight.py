"""Try every configured provider before any page is read.

A key that is set but refused (a US key against the EU region, a mistyped secret) must stop the run: the
alternative is a run that quietly never asks the second reader and still looks finished.  A key that is not
set is only reported as not configured.  A quota limit or an unreachable provider is reported as degraded
and does not stop the run, because the pipeline falls back and flags what it could not check.  Keys never
appear in the report.
"""

from __future__ import annotations

from typing import Any, Callable
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from docintel.engines.llamaparse import EU_BASE_URL, clean_key, pick_key

Get = Callable[[str, dict[str, str]], int]
REFUSED = {400, 401, 403}


def http_get(url: str, headers: dict[str, str]) -> int:
    try:
        with urlopen(Request(url, headers=headers), timeout=15) as response:
            return response.status
    except HTTPError as error:
        return error.code


def _providers(env: dict[str, str]) -> list[tuple[str, str | None, str, Callable[[str], dict[str, str]]]]:
    return [
        ("llamaparse", pick_key(env),
         f"{EU_BASE_URL}/api/v2/parse?page_size=1", lambda key: {"Authorization": f"Bearer {key}"}),
        ("gemini", clean_key(env.get("GEMINI_API_KEY")), "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
         lambda key: {"x-goog-api-key": key}),
        ("openai", clean_key(env.get("OPENAI_API_KEY")), "https://api.openai.com/v1/models", lambda key: {"Authorization": f"Bearer {key}"}),
    ]


def _shape(key: str) -> str:
    """What a refused key looks like, without showing it: a short or odd key is usually a bad paste."""
    return f"the key has {len(key)} characters" + (", starts llx-" if key.startswith("llx-") else ", does not start llx-")


def check(env: dict[str, str], get: Get | None = None) -> list[dict[str, Any]]:
    get = get or http_get
    rows = []
    for name, key, url, headers in _providers(env):
        if not key:
            rows.append({"provider": name, "status": "not_configured"})
            continue
        try:
            code = get(url, headers(key))
        except Exception as error:
            rows.append({"provider": name, "status": "unreachable", "detail": type(error).__name__})
            continue
        status = "ok" if code < 300 else "refused" if code in REFUSED else "quota" if code == 429 else "unreachable"
        detail = f"HTTP {code}" + (f"; {_shape(key)}" if status == "refused" else "")
        rows.append({"provider": name, "status": status, **({} if status == "ok" else {"detail": detail})})
    return rows


def failures(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row["status"] == "refused"]
