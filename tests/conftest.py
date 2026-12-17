import asyncio
import json
from pathlib import Path

from supplier_agent.sources.http import RateLimiter

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(provider: str, name: str) -> dict:
    """Recorded response. Digi-Key/element14 fixtures are wrapped as {status, body}."""
    data = json.loads((FIXTURES / provider / f"{name}.json").read_text(encoding="utf-8"))
    return data["body"] if set(data) == {"status", "body"} else data


async def no_sleep(_: float) -> None:
    return None


def fast_limiter(name: str = "test") -> RateLimiter:
    return RateLimiter(name, max_calls=1000, period=1, sleep=no_sleep)


def pytest_asyncio_loop_factories(config, item):
    """psycopg's async mode (Postgres checkpointer) needs a selector loop on Windows."""
    return {"selector": asyncio.SelectorEventLoop}
