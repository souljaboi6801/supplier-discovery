"""Datasheet download (P5 step 1): link order, robots.txt, politeness, PDF check, de-duplication."""

import hashlib
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from supplier_agent.models import PriceBreak, SupplierRecord
from supplier_agent.rag.ingest import (
    Candidate,
    Fetcher,
    candidates_from_records,
    fetch_datasheet,
    storage_path,
)

PDF = b"%PDF-1.7\n" + b"x" * 2000
PDF2 = b"%PDF-1.4\n" + b"y" * 3000
NOW = datetime(2026, 12, 22, tzinfo=UTC)


def rec(source: str, url: str | None, confidence: float = 1.0) -> SupplierRecord:
    return SupplierRecord(
        supplier_name=source, distributor_type="authorized", mpn="P1", manufacturer="Acme",
        price_breaks=[PriceBreak(qty=1, unit_price=Decimal(1), currency="INR")], source_tier=1,
        source_name=source, fetched_at=NOW, datasheet_url=url, confidence=confidence,
    )


class FakeStore:
    def __init__(self) -> None:
        self.pdfs: dict[str, bytes] = {}
        self.rows: dict[str, dict] = {}

    async def has_pdf(self, sha256):
        return sha256 in self.pdfs

    async def put_pdf(self, sha256, data):
        assert sha256 not in self.pdfs, "uploaded twice"
        self.pdfs[sha256] = data

    async def get_row(self, mpn):
        return self.rows.get(mpn)

    async def save_row(self, row):
        self.rows[row["mpn"]] = row


class Web:
    """url -> (status, body, headers); robots.txt per host; records every request."""

    def __init__(self, pages: dict, robots: dict | None = None) -> None:
        self.pages, self.robots, self.requests = pages, robots or {}, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        assert request.headers["user-agent"].startswith("supplier-agent/")
        if request.url.path == "/robots.txt":
            body = self.robots.get(request.url.host)
            return httpx.Response(200, text=body) if body is not None else httpx.Response(404)
        status, body, headers = self.pages.get(url, (404, b"", {}))
        return httpx.Response(status, content=body, headers=headers)


class FakeTime:
    def __init__(self) -> None:
        self.t, self.slept = 0.0, []

    def clock(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.slept.append(round(s, 3))
        self.t += s


def fetcher(web: Web, ft: FakeTime | None = None, max_bytes: int = 10_000) -> Fetcher:
    ft = ft or FakeTime()
    http = httpx.AsyncClient(transport=httpx.MockTransport(web.handler), follow_redirects=True,
                             headers={"User-Agent": "supplier-agent/0.1 (test)"})
    return Fetcher(http=http, max_bytes=max_bytes, sleep=ft.sleep, clock=ft.clock)


def test_manufacturer_links_first_mirrors_last_and_query_stripped():
    records = [
        rec("mouser", "https://www.mouser.com/datasheet/3/1/x.pdf"),
        rec("digikey", "https://www.ti.com/lit/ds/symlink/tlv1117.pdf?ts=1&ref_url=x"),
        rec("element14", "http://www.farnell.com/datasheets/1.pdf"),
        rec("digikey", "https://www.ti.com/lit/ds/symlink/tlv1117.pdf?ts=1&ref_url=x"),  # duplicate
        rec("digikey", "https://other.example/variant.pdf", confidence=0.5),  # not an exact match: ignored
        rec("mouser", None),
        rec("mouser", "javascript:alert(1)"),
    ]
    assert [(c.url, c.source) for c in candidates_from_records(records)] == [
        ("https://www.ti.com/lit/ds/symlink/tlv1117.pdf?ts=1&ref_url=x", "digikey"),
        ("https://www.ti.com/lit/ds/symlink/tlv1117.pdf", "digikey"),
        ("https://www.mouser.com/datasheet/3/1/x.pdf", "mouser"),
        ("http://www.farnell.com/datasheets/1.pdf", "element14"),
    ]


async def test_falls_back_past_html_and_errors_then_stores_pdf():
    web = Web({
        "https://maker.example/a.pdf": (200, b"<html>Please log in</html>", {}),
        "https://maker.example/b.pdf": (500, b"", {}),
        "https://www.mouser.com/c.pdf": (200, PDF, {}),
    })
    store = FakeStore()
    cands = [Candidate("https://maker.example/a.pdf", "digikey"), Candidate("https://maker.example/b.pdf", "digikey"),
             Candidate("https://www.mouser.com/c.pdf", "mouser")]
    out = await fetch_datasheet("P1", "Acme", cands, fetcher(web), store)
    sha = hashlib.sha256(PDF).hexdigest()
    assert out.status == "downloaded" and out.sha256 == sha and out.url_source == "mouser"
    assert [t.split(": ", 1)[1] for t in out.tried] == ["not a PDF (no %PDF- header)", "HTTP 500"]
    assert store.pdfs == {sha: PDF}
    row = store.rows["P1"]
    assert row["storage_path"] == storage_path(sha) == f"pdf/{sha}.pdf"
    assert row["status"] == "downloaded" and row["error"] is None and row["byte_size"] == len(PDF)


async def test_robots_txt_is_respected():
    web = Web({"https://strict.example/ds/a.pdf": (200, PDF, {}), "https://ok.example/a.pdf": (200, PDF2, {})},
              robots={"strict.example": "User-agent: *\nDisallow: /ds/\n"})
    store = FakeStore()
    cands = [Candidate("https://strict.example/ds/a.pdf", "digikey"), Candidate("https://ok.example/a.pdf", "mouser")]
    out = await fetch_datasheet("P1", None, cands, fetcher(web), store)
    assert out.tried == ["https://strict.example/ds/a.pdf: disallowed by robots.txt"]
    assert "https://strict.example/ds/a.pdf" not in web.requests  # never requested
    assert out.url_source == "mouser"


async def test_waits_between_requests_to_the_same_host():
    web = Web({"https://maker.example/a.pdf": (200, PDF, {}), "https://maker.example/b.pdf": (200, PDF2, {})})
    ft = FakeTime()
    f, store = fetcher(web, ft), FakeStore()
    await fetch_datasheet("P1", None, [Candidate("https://maker.example/a.pdf", "x")], f, store)
    await fetch_datasheet("P2", None, [Candidate("https://maker.example/b.pdf", "x")], f, store)
    # robots.txt, a.pdf, b.pdf on one host: two 2-second waits, no wait before the first request
    assert ft.slept == [2.0, 2.0]


async def test_size_cap_and_missing_links_fail_with_reasons():
    web = Web({"https://maker.example/big.pdf": (200, b"%PDF-1.7\n" + b"z" * 20_000, {})})
    store = FakeStore()
    out = await fetch_datasheet("P1", None, [Candidate("https://maker.example/big.pdf", "x")], fetcher(web), store)
    assert out.status == "failed" and "too large" in out.tried[0] and store.pdfs == {}
    assert store.rows["P1"]["status"] == "failed" and "too large" in store.rows["P1"]["error"]
    none = await fetch_datasheet("P2", None, [], fetcher(web), store)
    assert none.status == "failed" and store.rows["P2"]["error"] == "no datasheet link from any source"


async def test_shared_pdf_stored_once_and_rerun_skips():
    web = Web({"https://maker.example/max220-max249.pdf": (200, PDF, {})})
    store, f = FakeStore(), fetcher(web)
    c = [Candidate("https://maker.example/max220-max249.pdf", "digikey")]
    a = await fetch_datasheet("MAX232CPE", "ADI", c, f, store)
    b = await fetch_datasheet("MAX202CPE", "ADI", c, f, store)
    assert not a.reused_pdf and b.reused_pdf and len(store.pdfs) == 1  # put_pdf asserts no double upload
    assert store.rows["MAX232CPE"]["sha256"] == store.rows["MAX202CPE"]["sha256"]
    n = len(web.requests)
    again = await fetch_datasheet("MAX232CPE", "ADI", c, f, store)
    assert again.status == "skipped" and len(web.requests) == n  # nothing downloaded again


async def test_dropped_connection_retried_once_then_reported():
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        calls["n"] += 1
        if calls["n"] == 1 or request.url.path == "/dead.pdf":
            raise httpx.ReadError("connection reset", request=request)
        return httpx.Response(200, content=PDF)

    http = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    ft = FakeTime()
    f = Fetcher(http=http, sleep=ft.sleep, clock=ft.clock)
    store = FakeStore()
    ok = await fetch_datasheet("P1", None, [Candidate("https://maker.example/a.pdf", "x")], f, store)
    assert ok.status == "downloaded" and calls["n"] == 2
    dead = await fetch_datasheet("P2", None, [Candidate("https://maker.example/dead.pdf", "x")], f, store)
    assert dead.status == "failed" and dead.tried == ["https://maker.example/dead.pdf: network error (ReadError), twice"]


async def test_local_pdf_saved_in_a_browser_is_checked_and_marked_manual():
    web = Web({})
    store = FakeStore()
    page = "https://www.analog.com/media/en/technical-documentation/data-sheets/AD8226.pdf"
    out = await fetch_datasheet("AD8226ARZ", "Analog Devices", [], fetcher(web), store, local_pdf=(PDF, page))
    assert out.status == "downloaded" and out.url_source == "manual" and out.source_url == page
    assert web.requests == []  # nothing fetched
    bad = await fetch_datasheet("X1", None, [], fetcher(web), store, local_pdf=(b"<html>login</html>", None))
    assert bad.status == "failed" and store.rows["X1"]["error"].endswith("not a PDF (no %PDF- header)")


def test_direct_links_for_ti_redirects():
    from supplier_agent.rag.ingest import direct_links
    redirect = ("https://www.ti.com/general/docs/suppproductinfo.tsp?distId=10&gotoUrl="
                "https%3A%2F%2Fwww.ti.com%2Flit%2Fgpn%2Fsn65hvd230")
    assert direct_links(redirect) == ["https://www.ti.com/lit/ds/symlink/sn65hvd230.pdf", redirect]
    assert direct_links("https://www.ti.com/lit/gpn/INA826")[0] == "https://www.ti.com/lit/ds/symlink/ina826.pdf"
    assert direct_links("https://www.st.com/resource/en/datasheet/stm32f103c8.pdf") == [
        "https://www.st.com/resource/en/datasheet/stm32f103c8.pdf"]
    assert direct_links("") == []
