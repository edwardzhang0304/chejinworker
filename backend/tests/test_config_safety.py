from __future__ import annotations

import json
from pathlib import Path
import pytest
from pydantic import ValidationError
from types import SimpleNamespace

from app.core.config import Settings
from app.errors import AppError
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def production_settings(**overrides):
    values = {
        "environment": "production",
        "auto_create_tables": False,
        "phone_hash_secret": "production-phone-hash-secret",
        "contact_encryption_secret": "production-contact-encryption-secret",
        "internal_service_token": "production-internal-service-token-at-least-32-chars",
        "admin_cookie_secure": True,
        "cors_origins": ["https://ops.example.com"],
    }
    values.update(overrides)
    return Settings(**values)


def test_production_rejects_mock_brain_adapter():
    with pytest.raises(ValidationError, match="C3_AI_ADAPTER_MODE=real"):
        production_settings(c3_ai_adapter_mode="mock")


def test_production_accepts_real_brain_adapter():
    settings = production_settings(c3_ai_adapter_mode="real")

    assert settings.is_production is True
    assert settings.c3_ai_adapter_mode == "real"


def test_production_requires_secure_admin_cookie_and_explicit_origin():
    with pytest.raises(ValidationError, match="ADMIN_COOKIE_SECURE=true"):
        production_settings(admin_cookie_secure=False)
    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        production_settings(cors_origins=["*"])


def test_production_requires_strong_internal_service_token():
    with pytest.raises(ValidationError, match="INTERNAL_SERVICE_TOKEN"):
        production_settings(internal_service_token="short")


def test_batch_stale_window_must_exceed_provider_timeout():
    with pytest.raises(ValidationError, match="批次失效时间"):
        Settings(
            c3_brain_provider_timeout_seconds=180,
            c3_batch_stale_after_seconds=180,
        )


def test_real_brain_readiness_rejects_missing_api_key(monkeypatch):
    monkeypatch.setattr(
        "app.services.ai_adapter.importlib.import_module",
        lambda _name: SimpleNamespace(resolve_llm_api_key=lambda **_kwargs: ""),
    )

    with pytest.raises(AppError) as exc:
        RealOmniAutoAIEngineAdapter._require_api_key(
            {"customer_service_brain": {"provider": "openai", "model": "test"}}
        )

    assert exc.value.code == "AI_ENGINE_API_KEY_MISSING"


def test_real_brain_readiness_accepts_explicit_runtime_key_without_exposing_it():
    RealOmniAutoAIEngineAdapter._require_api_key(
        {
            "customer_service_brain": {
                "provider": "openai",
                "model": "test",
                "api_key": "test-only-not-a-real-secret",
            }
        }
    )


@pytest.mark.parametrize(
    ("provider", "model", "base_url"),
    [
        ("unknown_protocol", "model", "https://gateway.example/v1"),
        ("deepseek", "gpt-5.5", "https://api.deepseek.com"),
        ("openai_compatible", "model", "http://gateway.example/v1"),
        ("deepseek", "deepseek-v4-flash", "https://third-party.invalid/v1"),
    ],
)
def test_formal_brain_rejects_invalid_runtime_route(
    tmp_path,
    monkeypatch,
    provider,
    model,
    base_url,
):
    config_path = tmp_path / "brain.json"
    config_path.write_text(
        json.dumps(
            {
                "customer_service_brain": {
                    "provider": "deepseek",
                    "model": "deepseek-v4-flash",
                    "base_url": "https://api.deepseek.com",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "app.services.ai_adapter.get_settings",
        lambda: SimpleNamespace(
            c3_omniauto_config_path=str(config_path),
            c3_omniauto_provider=provider,
            c3_omniauto_model=model,
            c3_omniauto_base_url=base_url,
        ),
    )

    with pytest.raises(AppError) as exc:
        RealOmniAutoAIEngineAdapter._load_config()

    assert exc.value.code == "AI_ENGINE_CONFIG_INVALID"


def test_packaged_brain_config_uses_runtime_secret_only():
    config = json.loads(
        (PROJECT_ROOT / "backend" / "configs" / "chejin_c3_brain.json").read_text(
            encoding="utf-8"
        )
    )
    brain = config["customer_service_brain"]

    assert brain["enabled"] is True
    assert brain["mode"] == "brain_first"
    assert brain["provider"] == "deepseek"
    assert brain["model"] == "deepseek-v4-flash"
    assert brain["base_url"] == "https://api.deepseek.com"
    assert brain["total_time_budget_seconds"] == 175
    assert brain["primary_attempt_timeout_seconds"] == 90
    assert brain["same_capture_brain_unavailable_retry_timeout_seconds"] == 60
    assert brain["semantic_reviewer_timeout_seconds"] == 60
    assert brain["semantic_reviewer_fallback_timeout_seconds"] == 60
    # Stage limits are maxima within the shared turn deadline. A recovery
    # attempt consumes that same budget, not an additional guaranteed minute.
    assert (
        brain["primary_attempt_timeout_seconds"]
        + brain["semantic_reviewer_timeout_seconds"]
        <= brain["total_time_budget_seconds"]
    )
    assert brain["low_authority_fast_timeout_seconds"] >= 30
    assert brain["quality_repair_timeout_seconds"] >= 30
    assert brain["semantic_reviewer_timeout_seconds"] >= 20
    assert (
        brain["same_capture_brain_unavailable_retry_timeout_seconds"]
        >= brain["low_authority_fast_timeout_seconds"]
    )
    assert "api_key" not in brain
    assert "doubao" not in json.dumps(brain).lower()


def test_settings_env_file_allows_provider_owned_variables(tmp_path, monkeypatch):
    monkeypatch.delenv("C3_AI_ADAPTER_MODE", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "C3_AI_ADAPTER_MODE=real",
                "DEEPSEEK_API_KEY=test-only-token",
                "DEEPSEEK_BASE_URL=https://api.deepseek.com",
                "DEEPSEEK_MODEL=deepseek-v4-flash",
            ]
        ),
        encoding="utf-8",
    )

    settings = Settings(_env_file=env_file)

    assert settings.c3_ai_adapter_mode == "real"


def test_env_example_declares_one_formal_brain_route_and_compose_injects_env_file():
    lines = (PROJECT_ROOT / "backend" / ".env.example").read_text(encoding="utf-8").splitlines()
    assignments = [
        line.strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#") and "=" in line
    ]
    keys = [line.split("=", 1)[0] for line in assignments]
    values = dict(line.split("=", 1) for line in assignments)

    assert len(keys) == len(set(keys))
    assert "LLM_PROVIDER" in keys
    assert "LLM_FALLBACK_ENABLED" in keys
    assert "DEEPSEEK_API_KEY" in keys
    assert "DEEPSEEK_MODEL" in keys
    assert "DEEPSEEK_FLASH_REASONING_EFFORT" in keys
    assert "OPENAI_API_KEY" not in keys
    assert "OPENAI_MODEL" not in keys
    assert values["LLM_PROVIDER"] == "deepseek"
    assert values["LLM_FALLBACK_ENABLED"] == "false"
    assert values["DEEPSEEK_MODEL"] == "deepseek-v4-flash"
    assert values["DEEPSEEK_BASE_URL"] == "https://api.deepseek.com"
    assert "ANTHROPIC_AUTH_TOKEN" not in keys
    assert "ADMIN_API_TOKEN" not in keys
    assert "OPERATOR_API_CREDENTIALS" not in keys
    assert "AUTH_ENFORCEMENT" not in keys
    compose = (PROJECT_ROOT / "backend" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "env_file:" in compose
    assert "path: .env" in compose
