import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.ai import generate_listing
from app.ai_pricing import get_model_rates
from app.config import AVAILABLE_MODELS, DEFAULT_MODEL, get_env_api_key
from app.database import initialize_database
from app.models import ProductData


class FakeSecretStore:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value

    def clear(self):
        self.value = None


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PRIMEPICK_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    initialize_database()
    store = FakeSecretStore()
    monkeypatch.setattr(main_module, "secrets", store)
    return TestClient(main_module.app), store


def test_gpt_6_luna_is_the_default_and_gpt_4o_mini_is_offered():
    model_ids = [model_id for model_id, _label in AVAILABLE_MODELS]
    assert model_ids[0] == "gpt-6-luna"
    assert "gpt-4o-mini" in model_ids
    assert get_model_rates("gpt-6-luna") == (0.10, 0.50)


def test_settings_report_models_and_default(client):
    http, _store = client
    settings = http.get("/api/settings").json()
    assert settings["model"] == DEFAULT_MODEL
    assert settings["default_model"] == DEFAULT_MODEL
    assert [m["id"] for m in settings["available_models"]] == [m for m, _ in AVAILABLE_MODELS]
    assert settings["api_key_configured"] is False
    assert settings["api_key_source"] is None


def test_saved_model_choice_is_kept(client):
    http, _store = client
    assert http.put("/api/settings", json={"model": "gpt-4o-mini"}).json()["model"] == "gpt-4o-mini"
    assert http.get("/api/settings").json()["model"] == "gpt-4o-mini"


def test_env_api_key_takes_priority_over_saved_key(client, monkeypatch):
    http, store = client
    store.set("sk-saved")
    assert http.get("/api/settings").json()["api_key_source"] == "settings"

    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
    assert get_env_api_key() == "sk-from-env"
    settings = http.get("/api/settings").json()
    assert settings["api_key_source"] == "env"
    assert settings["api_key_configured"] is True
    assert settings["saved_api_key"] is True
    assert "sk-" not in str(settings)  # keys are never returned to the UI

    used = {}

    async def fake_generate(product, api_key, model, on_usage=None):
        used["key"] = api_key
        raise ValueError("stop here")

    monkeypatch.setattr(main_module, "generate_listing", fake_generate)
    product = {"source_url": "https://www.aliexpress.com/item/123.html", "title": "Lamp"}
    http.post("/api/generate", json={"product": product})
    assert used["key"] == "sk-from-env"


def test_blank_env_api_key_falls_back_to_settings(client, monkeypatch):
    http, store = client
    monkeypatch.setenv("OPENAI_API_KEY", "   ")
    assert get_env_api_key() is None
    store.set("sk-saved")
    assert http.get("/api/settings").json()["api_key_source"] == "settings"


@pytest.mark.parametrize("model, sends_temperature", [("gpt-6-luna", False), ("gpt-4o-mini", True)])
def test_temperature_is_only_sent_to_models_that_accept_it(monkeypatch, model, sends_temperature):
    captured = {}

    async def create_completion(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))])

    class FakeOpenAIClient:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=create_completion))

        async def close(self):
            return None

    monkeypatch.setattr("app.ai.AsyncOpenAI", FakeOpenAIClient)
    product = ProductData(source_url="https://www.aliexpress.com/item/123.html", title="Lamp")
    with pytest.raises(ValueError):
        asyncio.run(generate_listing(product, "sk-test", model))
    assert captured["model"] == model
    assert ("temperature" in captured) is sends_temperature
    assert "no hallucinated details" in captured["messages"][0]["content"].lower()
