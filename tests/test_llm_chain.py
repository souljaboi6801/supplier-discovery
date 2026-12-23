"""LLM gateway chain: Gemini is a backup only, and only when its key is configured."""

from pydantic import SecretStr

from supplier_agent.config import Settings
from supplier_agent.llm import GEMINI_BACKUP, GROQ_CHAIN, default_chain


def test_gemini_is_last_and_only_with_a_key():
    with_key = Settings(_env_file=None, google_api_key=SecretStr("x"))
    without = Settings(_env_file=None, google_api_key=None)
    assert default_chain(with_key) == [*GROQ_CHAIN, GEMINI_BACKUP]
    assert default_chain(without) == GROQ_CHAIN
