"""No test reaches a paid service: keys from the developer's .env never enter a test run."""

import pytest

import docintel.engines.urdu_vision as urdu_vision
import docintel.pipeline as pipeline
import docintel.run as run

KEYS = ("GEMINI_API_KEY", "LLAMA_CLOUD_API_KEY", "LLAMA_CLOUD_API_KEY_EU", "LLAMAPARSE_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY")


@pytest.fixture(autouse=True)
def no_real_keys(monkeypatch):
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    for module in (urdu_vision, pipeline, run):
        monkeypatch.setattr(module, "load_dotenv", lambda *args, **kwargs: None)
