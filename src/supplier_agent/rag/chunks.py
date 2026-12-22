"""Datasheet ingestion, step 2 (P5): turn each stored PDF into searchable, page-cited chunks.

    private bucket pdf/<sha256>.pdf -> pdfplumber text per page -> ~800-char chunks (100 overlap, never across
    a page break, so every chunk has ONE page to cite) -> MiniLM embeddings (384 dims) -> `datasheet_chunks`

The PDF bytes stay in memory (rule 8: never written to disk). PDFs are untrusted input: pdfplumber only reads
text; nothing in them is executed, and their text is data, never instructions.
Scanned PDFs (no text layer) are marked failed rather than OCR'd: we never guess at numbers.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from supplier_agent.rag.ingest import BUCKET

log = logging.getLogger(__name__)

EMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
EMBED_DIM = 384
CHUNK_SIZE = 800
CHUNK_OVERLAP = 100
MIN_TEXT_CHARS = 200  # less than this in the whole PDF = no usable text layer
INSERT_BATCH = 200


@dataclass
class Chunk:
    page: int  # 1-based, as printed in a PDF viewer
    content: str


# ---------------------------------------------------------------- extract + split


def _clean(text: str) -> str:
    text = text.replace("\x00", "")  # Postgres text cannot hold NUL
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_pages(pdf: bytes) -> list[tuple[int, str]]:
    """(page number, text) for every page that has text. Tables come out as text lines, row by row."""
    import pdfplumber

    pages: list[tuple[int, str]] = []
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        for i, page in enumerate(doc.pages, start=1):
            # dedupe: some PDFs draw each glyph twice (fake bold), which reads as "I I F F = = 1 5 0 0"
            text = _clean(page.dedupe_chars().extract_text() or "")
            if text:
                pages.append((i, text))
            page.flush_cache()  # keep memory flat on 100+ page reference manuals
    return pages


def page_count(pdf: bytes) -> int:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        return len(doc.pages)


def chunk_pages(pages: Sequence[tuple[int, str]], size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[Chunk]:
    """Split each page on its own (paragraphs, then lines, then words), so a chunk never spans two pages."""
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    splitter = RecursiveCharacterTextSplitter(chunk_size=size, chunk_overlap=overlap,
                                              separators=["\n\n", "\n", " ", ""])
    return [Chunk(page, part) for page, text in pages for part in splitter.split_text(text) if part.strip()]


# ---------------------------------------------------------------- embed


class Embedder(Protocol):
    model: str

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class FastEmbedder:
    """all-MiniLM-L6-v2 on ONNX (fastembed): same model and vectors as sentence-transformers, no PyTorch.
    The ~90 MB model is downloaded once from Hugging Face into the user's cache folder."""

    model = EMBED_MODEL

    def __init__(self, cache_dir: str | None = None) -> None:
        self._cache_dir = cache_dir
        self._impl: Any = None

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self._impl is None:
            from fastembed import TextEmbedding

            self._impl = TextEmbedding(self.model, cache_dir=self._cache_dir)
        return [[float(x) for x in v] for v in self._impl.embed(list(texts))]


def to_pgvector(v: Sequence[float]) -> str:
    """pgvector's text form, e.g. "[0.1,0.2]" (PostgREST passes it through to the vector column)."""
    if len(v) != EMBED_DIM:
        raise ValueError(f"embedding has {len(v)} dims, expected {EMBED_DIM}")
    return "[" + ",".join(f"{x:.6g}" for x in v) + "]"


# ---------------------------------------------------------------- store


class ChunkStore(Protocol):
    async def rows_to_ingest(self, mpns: Sequence[str] | None, force: bool) -> list[dict[str, Any]]: ...
    async def get_pdf(self, storage_path: str) -> bytes: ...
    async def replace_chunks(self, datasheet_id: str, mpn: str, rows: list[dict[str, Any]]) -> None: ...
    async def update_row(self, datasheet_id: str, values: dict[str, Any]) -> None: ...
    async def match(self, embedding: str, mpn: str | None, k: int) -> list[dict[str, Any]]: ...


class SupabaseChunkStore:
    """Service key only (agent side): `datasheet_chunks` has RLS on with no policies."""

    def __init__(self, client: Any | None = None) -> None:
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            from supplier_agent.db import get_service_client

            self._client = get_service_client()
        return self._client

    async def rows_to_ingest(self, mpns: Sequence[str] | None, force: bool) -> list[dict[str, Any]]:
        states = ["downloaded", "ingested"] if force else ["downloaded"]

        def _q() -> list[dict[str, Any]]:
            q = self.client.table("datasheets").select("*").in_("status", states).not_.is_("sha256", "null")
            if mpns:
                q = q.in_("mpn", list(mpns))
            return q.order("mpn").execute().data

        return await asyncio.to_thread(_q)

    async def get_pdf(self, storage_path: str) -> bytes:
        return await asyncio.to_thread(lambda: self.client.storage.from_(BUCKET).download(storage_path))

    async def replace_chunks(self, datasheet_id: str, mpn: str, rows: list[dict[str, Any]]) -> None:
        def _go() -> None:
            self.client.table("datasheet_chunks").delete().eq("datasheet_id", datasheet_id).execute()
            for i in range(0, len(rows), INSERT_BATCH):
                self.client.table("datasheet_chunks").insert(rows[i:i + INSERT_BATCH]).execute()

        await asyncio.to_thread(_go)

    async def update_row(self, datasheet_id: str, values: dict[str, Any]) -> None:
        await asyncio.to_thread(
            lambda: self.client.table("datasheets").update(values).eq("id", datasheet_id).execute()
        )

    async def match(self, embedding: str, mpn: str | None, k: int) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            lambda: self.client.rpc("match_datasheet_chunks", {
                "query_embedding": embedding, "match_mpn": mpn, "match_count": k}).execute().data
        )


# ---------------------------------------------------------------- pipeline


@dataclass
class IngestOutcome:
    mpn: str
    status: str  # ingested | failed
    pages: int = 0
    text_pages: int = 0
    chunks: int = 0
    error: str | None = None
    notes: list[str] = field(default_factory=list)


async def ingest_row(row: dict[str, Any], store: ChunkStore, embedder: Embedder) -> IngestOutcome:
    """One `datasheets` row (status downloaded) -> chunks + vectors; row becomes `ingested` (or failed + why).
    Re-running replaces that datasheet's chunks, so it is safe to repeat."""
    mpn, ds_id = row["mpn"], row["id"]
    out = IngestOutcome(mpn, "failed")
    try:
        pdf = await store.get_pdf(row["storage_path"])
        out.pages = await asyncio.to_thread(page_count, pdf)
        pages = await asyncio.to_thread(extract_pages, pdf)
        out.text_pages = len(pages)
        if sum(len(t) for _, t in pages) < MIN_TEXT_CHARS:
            raise ValueError("no text layer (scanned PDF?); not OCR'd")
        chunks = chunk_pages(pages)
        vectors = await asyncio.to_thread(embedder.embed, [c.content for c in chunks])
        rows = [{"datasheet_id": ds_id, "mpn": mpn, "page": c.page, "content": c.content,
                 "embedding": to_pgvector(v)} for c, v in zip(chunks, vectors, strict=True)]
        await store.replace_chunks(ds_id, mpn, rows)
        out.status, out.chunks = "ingested", len(rows)
        if out.text_pages < out.pages:
            out.notes.append(f"{out.pages - out.text_pages} page(s) without text (figures or scans)")
    except Exception as e:  # noqa: BLE001 - recorded on the row; one bad PDF must not stop the batch
        out.error = f"{type(e).__name__}: {e}"[:2000]
        log.warning("ingest %s failed: %s", mpn, out.error)

    now = datetime.now(UTC).isoformat()
    values: dict[str, Any] = {"updated_at": now, "page_count": out.pages or None}
    if out.status == "ingested":
        values |= {"status": "ingested", "chunk_count": out.chunks, "embed_model": embedder.model,
                   "ingested_at": now, "error": None}
    else:  # keep status "downloaded" (the PDF is fine to retry); say why chunking failed
        values |= {"error": f"chunking failed: {out.error}"}
    await store.update_row(ds_id, values)
    return out


async def search_chunks(question: str, store: ChunkStore, embedder: Embedder,
                        mpn: str | None = None, k: int = 5) -> list[dict[str, Any]]:
    """Top-k chunks for a question (optionally one part only), each with its page and similarity."""
    [vec] = await asyncio.to_thread(embedder.embed, [question])
    return await store.match(to_pgvector(vec), mpn, k)
