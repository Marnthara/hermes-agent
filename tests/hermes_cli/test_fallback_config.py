"""Tests for hermes_cli/fallback_config.py — fallback entry API-key resolution."""

from hermes_cli.fallback_config import (
    get_fallback_chain_for_provider,
    resolve_entry_api_key,
)


class TestResolveEntryApiKey:
    def test_inline_api_key_wins(self, monkeypatch):
        monkeypatch.setenv("FB_KEY", "env-key")
        entry = {"provider": "custom", "api_key": "inline-key", "key_env": "FB_KEY"}
        assert resolve_entry_api_key(entry) == "inline-key"

    def test_key_env_resolves_from_environment(self, monkeypatch):
        monkeypatch.setenv("FB_KEY", "env-key")
        assert resolve_entry_api_key({"key_env": "FB_KEY"}) == "env-key"

    def test_api_key_env_alias(self, monkeypatch):
        monkeypatch.setenv("FB_ALIAS_KEY", "alias-key")
        assert resolve_entry_api_key({"api_key_env": "FB_ALIAS_KEY"}) == "alias-key"

    def test_unset_env_var_returns_none(self, monkeypatch):
        monkeypatch.delenv("FB_MISSING", raising=False)
        # None (not "") lets resolve_runtime_provider fall through to the
        # provider's standard credential resolution.
        assert resolve_entry_api_key({"key_env": "FB_MISSING"}) is None

    def test_empty_env_var_returns_none(self, monkeypatch):
        monkeypatch.setenv("FB_EMPTY", "   ")
        assert resolve_entry_api_key({"key_env": "FB_EMPTY"}) is None

    def test_no_key_fields_returns_none(self):
        assert resolve_entry_api_key({"provider": "openrouter", "model": "glm"}) is None

    def test_non_dict_returns_none(self):
        assert resolve_entry_api_key(None) is None
        assert resolve_entry_api_key("nope") is None  # type: ignore[arg-type]

    def test_whitespace_inline_key_falls_through_to_env(self, monkeypatch):
        monkeypatch.setenv("FB_KEY", "env-key")
        entry = {"api_key": "   ", "key_env": "FB_KEY"}
        assert resolve_entry_api_key(entry) == "env-key"


class TestFallbackChainForProvider:
    def test_global_primary_keeps_declared_fallback_order(self):
        config = {
            "model": {"provider": "openai-codex", "default": "primary-model"},
            "fallback_providers": [
                {"provider": "kimi-coding", "model": "fallback-model"},
            ],
        }

        assert get_fallback_chain_for_provider(config, "openai-codex") == [
            {"provider": "kimi-coding", "model": "fallback-model"},
        ]

    def test_session_override_rebases_around_configured_primary(self):
        config = {
            "model": {"provider": "openai-codex", "default": "primary-model"},
            "fallback_providers": [
                {"provider": "kimi-coding", "model": "fallback-model"},
            ],
        }

        assert get_fallback_chain_for_provider(config, "kimi-for-coding") == [
            {"provider": "openai-codex", "model": "primary-model"},
        ]

    def test_external_session_provider_gets_the_complete_configured_chain(self):
        config = {
            "model": {"provider": "anthropic", "default": "primary-model"},
            "fallback_providers": [
                {"provider": "openai-codex", "model": "second-model"},
                {"provider": "kimi-coding", "model": "third-model"},
            ],
        }

        assert get_fallback_chain_for_provider(config, "gemini") == [
            {"provider": "anthropic", "model": "primary-model"},
            {"provider": "openai-codex", "model": "second-model"},
            {"provider": "kimi-coding", "model": "third-model"},
        ]
