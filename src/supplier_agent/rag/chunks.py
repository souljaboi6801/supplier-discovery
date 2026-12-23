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
    kind: str = "text"  # text | table


Table = list[list[str]]


@dataclass
class PdfText:
    page_count: int
    pages: list[tuple[int, str]]  # (page, text) for pages that have text
    tables: list[tuple[int, Table]]  # (page, rows of cells)


# ---------------------------------------------------------------- extract + split


def _clean(text: str) -> str:
    text = text.replace("\x00", "")  # Postgres text cannot hold NUL
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _cell(c: str | None) -> str:
    return " ".join(_clean(c or "").split())  # line breaks inside a cell -> spaces


def extract_pdf(pdf: bytes) -> PdfText:
    """Page text plus tables. Plain text reads a table line by line, which mixes values stacked in one cell
    ("0. 1 8 . 5 0 5 V"); the table reader keeps each cell intact, so spec tables are also kept as rows."""
    import pdfplumber

    out = PdfText(0, [], [])
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        out.page_count = len(doc.pages)
        for i, page in enumerate(doc.pages, start=1):
            # dedupe: some PDFs draw each glyph twice (fake bold)
            page = page.dedupe_chars()
            text = _clean(page.extract_text() or "")
            if text:
                out.pages.append((i, text))
            for t in page.extract_tables():
                rows = [[_cell(c) for c in r] for r in t]
                rows = [r for r in rows if any(r)]
                if len(rows) >= 2:
                    out.tables.append((i, rows))
            page.flush_cache()  # keep memory flat on 100+ page reference manuals
    return out


def extract_pages(pdf: bytes) -> list[tuple[int, str]]:
    return extract_pdf(pdf).pages


def chunk_pages(pages: Sequence[tuple[int, str]], size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[Chunk]:
    """Split each page on its own (paragraphs, then lines, then words), so a chunk never spans two pages."""
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    splitter = RecursiveCharacterTextSplitter(chunk_size=size, chunk_overlap=overlap,
                                              separators=["\n\n", "\n", " ", ""])
    return [Chunk(page, part) for page, text in pages for part in splitter.split_text(text) if part.strip()]


def chunk_tables(tables: Sequence[tuple[int, Table]], size: int = CHUNK_SIZE) -> list[Chunk]:
    """One row per line ("cell | cell | ..."), packed up to `size`. Every chunk repeats the table's first row
    (usually the column header), so a chunk from the middle of a table still says which column is Min/Max/Unit.
    A row is never split; a single row longer than `size` becomes its own chunk."""
    chunks: list[Chunk] = []
    for page, rows in tables:
        lines = [" | ".join(c for c in r) for r in rows]
        head = f"Table (page {page}):\n{lines[0]}"
        body: list[str] = []
        for line in lines[1:]:
            if body and len(head) + sum(len(x) + 1 for x in body) + len(line) + 1 > size:
                chunks.append(Chunk(page, "\n".join([head, *body]), "table"))
                body = []
            body.append(line)
        if body:
            chunks.append(Chunk(page, "\n".join([head, *body]), "table"))
    return chunks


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
    async def hybrid(self, tsquery: str, embedding: str, mpn: str | None, k: int) -> list[dict[str, Any]]: ...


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

    async def chunks_naming(self, mpn: str, text: str) -> list[dict[str, Any]]:
        """Chunks of this part's datasheet that contain `text` (e.g. the part number in an ordering table);
        table chunks first."""
        rows = await asyncio.to_thread(
            lambda: self.client.table("datasheet_chunks").select("id,mpn,page,kind,content")
            .eq("mpn", mpn).ilike("content", f"%{text}%").order("id").limit(20).execute().data
        )
        return sorted(rows, key=lambda r: (r["kind"] != "table", r["page"]))

    async def chunks_on_pages(self, mpn: str, pages: Sequence[int]) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            lambda: self.client.table("datasheet_chunks").select("id,mpn,page,kind,content")
            .eq("mpn", mpn).in_("page", list(pages)).order("id").execute().data
        )

    async def hybrid(self, tsquery: str, embedding: str, mpn: str | None, k: int) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            lambda: self.client.rpc("hybrid_datasheet_chunks", {
                "query_tsquery": tsquery, "query_embedding": embedding,
                "match_mpn": mpn, "match_count": k}).execute().data
        )


# ---------------------------------------------------------------- pipeline


@dataclass
class IngestOutcome:
    mpn: str
    status: str  # ingested | failed
    pages: int = 0
    text_pages: int = 0
    chunks: int = 0
    table_chunks: int = 0
    error: str | None = None
    notes: list[str] = field(default_factory=list)


async def ingest_row(row: dict[str, Any], store: ChunkStore, embedder: Embedder) -> IngestOutcome:
    """One `datasheets` row (status downloaded) -> chunks + vectors; row becomes `ingested` (or failed + why).
    Re-running replaces that datasheet's chunks, so it is safe to repeat."""
    mpn, ds_id = row["mpn"], row["id"]
    out = IngestOutcome(mpn, "failed")
    try:
        pdf = await store.get_pdf(row["storage_path"])
        doc = await asyncio.to_thread(extract_pdf, pdf)
        out.pages, out.text_pages = doc.page_count, len(doc.pages)
        if sum(len(t) for _, t in doc.pages) < MIN_TEXT_CHARS:
            raise ValueError("no text layer (scanned PDF?); not OCR'd")
        tables = chunk_tables(doc.tables)
        chunks = chunk_pages(doc.pages) + tables
        vectors = await asyncio.to_thread(embedder.embed, [c.content for c in chunks])
        rows = [{"datasheet_id": ds_id, "mpn": mpn, "page": c.page, "kind": c.kind, "content": c.content,
                 "embedding": to_pgvector(v)} for c, v in zip(chunks, vectors, strict=True)]
        await store.replace_chunks(ds_id, mpn, rows)
        out.status, out.chunks, out.table_chunks = "ingested", len(rows), len(tables)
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


_STOP = frozenset(["a", "an", "and", "are", "at", "by", "for", "from", "in", "is", "it", "of", "on", "or", "the", "to", "with", "what", "which", "how"])


def to_tsquery(text: str) -> str:
    """Plain words -> an OR tsquery ("dropout | voltage | 800 | ma"). Only [a-z0-9] tokens, so nothing the
    caller types can change the query syntax; the keyword list ranks chunks matching more words higher."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return " | ".join(dict.fromkeys(w for w in words if w not in _STOP))


async def search_chunks(question: str, store: ChunkStore, embedder: Embedder,
                        mpn: str | None = None, k: int = 5, hybrid: bool = True) -> list[dict[str, Any]]:
    """Top-k chunks for a question (optionally one part only), each with its page.
    hybrid (default): vector + keyword lists fused by rank; else vector only."""
    [vec] = await asyncio.to_thread(embedder.embed, [question])
    if hybrid:
        return await store.hybrid(to_tsquery(question), to_pgvector(vec), mpn, k)
    return await store.match(to_pgvector(vec), mpn, k)
