# FastAPI agent API (Render / Railway). The Streamlit UI deploys separately (Streamlit Community Cloud).
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 HF_HOME=/app/.cache
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
# Secrets come from the host's environment settings, never from the image (.env is in .dockerignore).
EXPOSE 8000
CMD ["sh", "-c", "uv run --no-sync uvicorn supplier_agent.api.main:app --host 0.0.0.0 --port ${PORT:-8000} --loop asyncio"]
