import pytest

from supplier_agent.config import MissingSettingError, Settings


def make(**env) -> Settings:
    # _env_file=None: tests never read the real .env
    return Settings(_env_file=None, **env)


def test_defaults_load_without_env():
    s = make()
    assert s.element14_store == "in.element14.com"
    assert s.digikey_env == "production"
    assert s.mouser_api_key is None


def test_reads_environment(monkeypatch):
    monkeypatch.setenv("MOUSER_API_KEY", "abc-123")
    monkeypatch.setenv("DAILY_LLM_BUDGET_USD", "2.5")
    s = make()
    assert s.mouser_api_key.get_secret_value() == "abc-123"
    assert s.daily_llm_budget_usd == 2.5


def test_secrets_are_hidden_in_repr():
    s = make(mouser_api_key="super-secret-key")
    assert "super-secret-key" not in repr(s)
    assert "super-secret-key" not in str(s.model_dump())


def test_require_names_missing_settings():
    s = make(mouser_api_key="x")
    s.require("mouser_api_key")
    with pytest.raises(MissingSettingError, match="GROQ_API_KEY"):
        s.require("mouser_api_key", "groq_api_key")


def test_db_url_fills_password_placeholder():
    s = make(
        supabase_db_url="postgresql://postgres.ref:{password}@host:5432/postgres",
        supabase_db_password="pw",
    )
    assert s.db_url == "postgresql://postgres.ref:pw@host:5432/postgres"


def test_real_env_file_loads():
    """The real .env parses (values are not printed)."""
    from supplier_agent.config import PROJECT_ROOT

    if not (PROJECT_ROOT / ".env").exists():
        pytest.skip("no .env")
    Settings()  # raises if .env is malformed
