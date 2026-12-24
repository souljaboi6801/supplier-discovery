"""UI settings: ONLY the three public values the Streamlit app needs.

Rule 6: the Supabase service key is used by FastAPI only, never in Streamlit. So this module never loads the
project's Settings (which hold every key); it reads just these names from the environment, Streamlit secrets, or,
for local runs, the project's .env (other lines are skipped without being kept).
"""

from __future__ import annotations

import os
from pathlib import Path

NAMES = ("SUPABASE_URL", "SUPABASE_ANON_KEY", "FASTAPI_URL")
DEFAULTS = {"FASTAPI_URL": "http://localhost:8000"}
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


def _from_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        name = name.strip()
        if sep and name in NAMES:  # nothing else from .env is read into memory
            out[name] = value.strip().strip('"').strip("'")
    return out


def _from_secrets() -> dict[str, str]:
    try:
        import streamlit as st

        return {n: str(st.secrets[n]) for n in NAMES if n in st.secrets}
    except Exception:  # noqa: BLE001  no secrets.toml locally
        return {}


def load(env_file: Path = ENV_FILE) -> dict[str, str]:
    cfg = {**DEFAULTS, **_from_env_file(env_file), **_from_secrets()}
    cfg.update({n: os.environ[n] for n in NAMES if os.environ.get(n)})
    cfg["FASTAPI_URL"] = cfg["FASTAPI_URL"].rstrip("/")
    return cfg


def missing(cfg: dict[str, str]) -> list[str]:
    return [n for n in NAMES if not cfg.get(n)]
