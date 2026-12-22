"""Datasheet chunking (P5 step 2): page text, page-bounded chunks, vectors, row status. No network, no model."""

from supplier_agent.config import PROJECT_ROOT
from supplier_agent.rag.chunks import (
    EMBED_DIM,
    chunk_pages,
    chunk_tables,
    extract_pages,
    ingest_row,
    search_chunks,
    to_pgvector,
    to_tsquery,
)


def make_pdf(pages: list[list[str]]) -> bytes:
    """A small valid PDF with one text line per entry, built by hand (no PDF library, nothing on disk)."""
    objs: list[bytes] = []
    n = len(pages)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for lines in pages:
        ops = ["BT", "/F1 10 Tf", "12 TL", "40 800 Td"]
        ops += [f"({line}) Tj T*" for line in lines]
        stream = "\n".join([*ops, "ET"]).encode()
        page_no = len(objs) + 1
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {page_no + 1} 0 R >>".encode())
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


P1 = [f"Dropout voltage 1.1 V typ at 800 mA, line {i}" for i in range(30)]
P2 = [f"Output voltage 3.3 V, accuracy 1.5 percent, line {i}" for i in range(30)]


class FakeEmbedder:
    model = "fake-minilm"

    def __init__(self):
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return [[0.001 * (i + 1)] * EMBED_DIM for i, _ in enumerate(texts)]


class FakeChunkStore:
    def __init__(self, pdfs):
        self.pdfs = pdfs
        self.chunks: dict[str, list[dict]] = {}
        self.updates: dict[str, dict] = {}
        self.matched = None

    async def rows_to_ingest(self, mpns, force):
        return []

    async def get_pdf(self, path):
        return self.pdfs[path]

    async def replace_chunks(self, datasheet_id, mpn, rows):
        self.chunks[datasheet_id] = rows  # replace, not append

    async def update_row(self, datasheet_id, values):
        self.updates[datasheet_id] = values

    async def match(self, embedding, mpn, k):
        self.matched = (embedding, mpn, k)
        return [{"mpn": mpn, "page": 1, "content": "x", "similarity": 0.9}]

    async def hybrid(self, tsquery, embedding, mpn, k):
        self.matched = (embedding, mpn, k, tsquery)
        return [{"mpn": mpn, "page": 1, "kind": "table", "content": "x", "similarity": 0.9}]


ROW = {"id": "ds-1", "mpn": "TLV1117-33IDCYR", "storage_path": "pdf/abc.pdf", "status": "downloaded"}


def test_extract_keeps_page_numbers():
    pages = extract_pages(make_pdf([P1, P2]))
    assert [p for p, _ in pages] == [1, 2]
    assert "Dropout voltage 1.1 V" in pages[0][1]
    assert "Output voltage 3.3 V" in pages[1][1]


def test_chunks_are_about_800_chars_and_never_span_pages():
    pages = [(1, "\n".join(P1)), (2, "\n".join(P2))]
    chunks = chunk_pages(pages)
    assert len(chunks) > 2
    assert all(len(c.content) <= 800 for c in chunks)
    assert {c.page for c in chunks} == {1, 2}
    assert not any("Dropout" in c.content and "Output voltage" in c.content for c in chunks)


def test_chunks_overlap_so_no_line_is_lost_at_a_cut():
    chunks = chunk_pages([(1, "\n".join(P1))])
    first_tail = chunks[0].content.splitlines()[-1]
    assert first_tail in chunks[1].content


def test_vector_text_form_and_dimension_check():
    assert to_pgvector([0.5] * EMBED_DIM).startswith("[0.5,0.5")
    try:
        to_pgvector([0.5] * 10)
    except ValueError as e:
        assert "384" in str(e)
    else:
        raise AssertionError("wrong dimension accepted")


async def test_ingest_row_stores_page_cited_chunks_and_marks_ingested():
    store, emb = FakeChunkStore({"pdf/abc.pdf": make_pdf([P1, P2])}), FakeEmbedder()
    out = await ingest_row(ROW, store, emb)
    assert out.status == "ingested" and out.pages == 2 and out.chunks == len(store.chunks["ds-1"])
    first = store.chunks["ds-1"][0]
    assert first["mpn"] == "TLV1117-33IDCYR" and first["page"] == 1 and first["datasheet_id"] == "ds-1"
    assert first["embedding"].count(",") == EMBED_DIM - 1
    u = store.updates["ds-1"]
    assert u["status"] == "ingested" and u["chunk_count"] == out.chunks and u["embed_model"] == "fake-minilm"
    assert u["error"] is None


async def test_rerun_replaces_chunks_instead_of_duplicating():
    store, emb = FakeChunkStore({"pdf/abc.pdf": make_pdf([P1, P2])}), FakeEmbedder()
    first = await ingest_row(ROW, store, emb)
    again = await ingest_row(ROW, store, emb)
    assert len(store.chunks["ds-1"]) == first.chunks == again.chunks


async def test_pdf_without_text_is_failed_not_guessed():
    store, emb = FakeChunkStore({"pdf/abc.pdf": make_pdf([[], []])}), FakeEmbedder()
    out = await ingest_row(ROW, store, emb)
    assert out.status == "failed" and "no text layer" in out.error
    assert "ds-1" not in store.chunks and emb.calls == []
    u = store.updates["ds-1"]
    assert "status" not in u  # stays "downloaded" so it can be retried
    assert u["error"].startswith("chunking failed")


async def test_broken_pdf_is_recorded_and_does_not_raise():
    store, emb = FakeChunkStore({"pdf/abc.pdf": b"%PDF-1.7\ngarbage"}), FakeEmbedder()
    out = await ingest_row(ROW, store, emb)
    assert out.status == "failed" and out.error


async def test_search_embeds_the_question_and_filters_by_part():
    store, emb = FakeChunkStore({}), FakeEmbedder()
    hits = await search_chunks("dropout voltage", store, emb, mpn="TLV1117-33IDCYR", k=3)
    assert emb.calls == [["dropout voltage"]]
    assert store.matched[1:] == ("TLV1117-33IDCYR", 3, "dropout | voltage")
    assert hits[0]["page"] == 1


async def test_vector_only_search_skips_keywords():
    store, emb = FakeChunkStore({}), FakeEmbedder()
    await search_chunks("dropout voltage", store, emb, k=2, hybrid=False)
    assert store.matched[1:] == (None, 2)


def test_tsquery_is_plain_words_only():
    assert to_tsquery("What is the dropout voltage at 800 mA?") == "dropout | voltage | 800 | ma"
    assert to_tsquery("V_IN') | !(x & y:*") == "v | x | y"  # no tsquery syntax gets through
    assert to_tsquery("the of") == ""


TABLE = [["Characteristic", "Symbol", "Value", "Unit"],
         ["Forward Continuous Current", "IFM", "300", "mA"]] + [[f"Param {i}", f"S{i}", str(i), "V"] for i in range(60)]


def test_table_chunks_keep_rows_whole_and_repeat_the_header():
    chunks = chunk_tables([(2, TABLE)])
    assert len(chunks) > 1 and all(c.kind == "table" and c.page == 2 for c in chunks)
    assert all(c.content.startswith("Table (page 2):\nCharacteristic | Symbol | Value | Unit") for c in chunks)
    assert "Forward Continuous Current | IFM | 300 | mA" in chunks[0].content
    rows = [ln for c in chunks for ln in c.content.splitlines()[2:]]
    assert rows == [" | ".join(r) for r in TABLE[1:]]  # every row once, none cut


async def test_ingest_adds_table_chunks():
    pdf = make_pdf([P1, P2])
    store, emb = FakeChunkStore({"pdf/abc.pdf": pdf}), FakeEmbedder()
    out = await ingest_row(ROW, store, emb)
    assert all(r["kind"] in ("text", "table") for r in store.chunks["ds-1"])
    assert out.table_chunks == sum(r["kind"] == "table" for r in store.chunks["ds-1"])


def test_hybrid_migration_is_service_only():
    sql = (PROJECT_ROOT / "supabase" / "migrations" / "0005_hybrid_chunk_search.sql").read_text(encoding="utf-8")
    assert "to_tsvector('simple', content)" in sql and "using gin (fts)" in sql
    assert "from public, anon, authenticated" in sql


def test_chunk_meta_migration():
    sql = (PROJECT_ROOT / "supabase" / "migrations" / "0004_datasheet_chunks_meta.sql").read_text(encoding="utf-8")
    for col in ("page_count", "chunk_count", "embed_model", "ingested_at"):
        assert f"add column if not exists {col} " in sql, col
