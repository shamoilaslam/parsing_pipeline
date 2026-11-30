"""The last reader for a page LlamaParse could not read: Gemini, then OpenAI.

Text only: a page read this way gets the whole page as its box and is flagged for review.  An answer is kept
only if it is real text (not ILLEGIBLE, not a loop, not symbol soup); otherwise the page stays unread.

Use a billing-enabled Gemini project: Google's free tier may use inputs to improve its products.  OpenAI's API
does not train on inputs by default.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Callable

from docintel.engines.urdu_vision import DEFAULT_GEMINI_MODEL, _json_request, _response_text
from docintel.quality import text_quality

OPENAI_MODEL = "gpt-4.1-mini"  # override with OPENAI_PAGE_MODEL
PROMPT = (
    "Transcribe all the text on this document page exactly as written, in reading order. Do not translate, "
    "summarise, correct or add anything. Keep Urdu in Unicode, and keep digits, dates and names exactly. "
    "If the page cannot be read, answer only: ILLEGIBLE."
)

Reader = Callable[[bytes], str]


def acceptable(text: str) -> bool:
    text = text.strip()
    if not text or text.upper() == "ILLEGIBLE":
        return False
    return not {"repeated_tokens", "mostly_symbols"} & set(text_quality(text)[1])


def _gemini(key: str) -> Reader:
    model = os.getenv("GEMINI_PAGE_MODEL", os.getenv("GEMINI_URDU_MODEL", DEFAULT_GEMINI_MODEL))

    def read(png: bytes) -> str:
        image = {"inline_data": {"mime_type": "image/png", "data": base64.b64encode(png).decode("ascii")}}
        payload = {"contents": [{"role": "user", "parts": [{"text": PROMPT}, image]}], "generationConfig": {"temperature": 0}}
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        return _response_text(_json_request(url, payload, {"x-goog-api-key": key}))

    return read


def _openai(key: str) -> Reader:
    model = os.getenv("OPENAI_PAGE_MODEL", OPENAI_MODEL)

    def read(png: bytes) -> str:
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}}
        payload = {"model": model, "temperature": 0, "messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT}, image]}]}
        return _response_text(_json_request("https://api.openai.com/v1/chat/completions", payload, {"Authorization": f"Bearer {key}"}))

    return read


def backup_chain() -> Callable[[bytes], "tuple[str, str] | None"] | None:
    """Gemini, then OpenAI, for whichever has a key.  None when neither does."""
    providers = [(name, make(key)) for name, make, key in (("gemini", _gemini, os.getenv("GEMINI_API_KEY")),
                                                           ("openai", _openai, os.getenv("OPENAI_API_KEY"))) if key]
    if not providers:
        return None

    def read(png: bytes) -> tuple[str, str] | None:
        for name, provider in providers:
            try:
                text = provider(png).strip()
            except Exception:  # a provider down or out of quota: the next one tries
                continue
            if acceptable(text):
                return text, name
        return None

    return read
