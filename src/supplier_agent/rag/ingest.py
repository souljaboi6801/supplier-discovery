"""Datasheet ingestion, step 1 (P5): find each part's datasheet, download it politely, check it is a PDF,
store it once in the PRIVATE `datasheets` bucket and record where it came from.

    links (Tier 1 API records, or a manual URL) -> order (manufacturer first) -> robots.txt + per-host delay
    -> download (size cap) -> %PDF check -> sha256 -> Storage pdf/<sha256>.pdf -> `datasheets` row (per MPN)

Rule 8: datasheet PDFs are copyrighted. Bytes go from memory to the private bucket only, never to disk or Git.
A downloaded file is untrusted data: here it is only hashed and stored, not opened or parsed.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx

from supplier_agent.models import SupplierRecord

USER_AGENT = "supplier-agent/0.1 (datasheet fetch for a procurement research project)"
MAX_BYTES = 40 * 1024 * 1024
HOST_DELAY_S = 2.0
BUCKET = "datasheets"
# hosts that re-serve other companies' datasheets; the manufacturer's own copy is tried first
MIRROR_HOSTS = ("mouser.com", "farnell.com", "element14.com", "digikey.com", "ihs.com", "octopart.com")

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Candidate:
    url: str
    source: str  # mouser | digikey | element14 | manual


@dataclass
class FetchOutcome:
    mpn: str
    manufacturer: str | None
    status: str  # downloaded | failed | skipped (already stored)
    source_url: str | None = None
    url_source: str | None = None
    sha256: str | None = None
    byte_size: int | None = None
    reused_pdf: bool = False  # same PDF already stored for another MPN
    tried: list[str] = field(default_factory=list)  # "url: reason" per failed candidate
    error: str | None = None


# ---------------------------------------------------------------- links


def _is_mirror(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == m or host.endswith("." + m) for m in MIRROR_HOSTS)


def _without_query(url: str) -> str:
    s = urlsplit(url)
    return urlunsplit((s.scheme, s.netloc, s.path, "", ""))


_TI_GPN = re.compile(r"ti\.com(?:%2F|/)lit(?:%2F|/)gpn(?:%2F|/)([A-Za-z0-9_\-]+)", re.IGNORECASE)


def direct_links(url: str) -> list[str]:
    """The link as given, plus a direct PDF link when the given one is a known redirect page: TI's distributor
    links ('.../suppproductinfo.tsp?...gotoUrl=...ti.com/lit/gpn/sn65hvd230') are HTML, while
    'https://www.ti.com/lit/ds/symlink/sn65hvd230.pdf' is the datasheet. Direct link first."""
    m = _TI_GPN.search(url or "")
    if m:
        direct = f"https://www.ti.com/lit/ds/symlink/{m.group(1).lower()}.pdf"
        return [direct, url] if direct != url else [url]
    return [url] if url else []


def candidates_from_records(records: Iterable[SupplierRecord]) -> list[Candidate]:
    """Datasheet links from exact-match Tier 1 records: manufacturer hosts first, then mirrors.
    A link with a query string (tracking parameters) is also tried without it."""
    seen: set[str] = set()
    own: list[Candidate] = []
    mirrors: list[Candidate] = []
    for r in records:
        url = (r.datasheet_url or "").strip()
        if not url or r.confidence < 1 or not url.lower().startswith(("http://", "https://")):
            continue
        for u in (url, _without_query(url)):
            if u not in seen:
                seen.add(u)
                (mirrors if _is_mirror(u) else own).append(Candidate(u, r.source_name))
    return own + mirrors


# ---------------------------------------------------------------- storage


class DatasheetStore(Protocol):
    async def has_pdf(self, sha256: str) -> bool: ...
    async def put_pdf(self, sha256: str, data: bytes) -> None: ...
    async def get_row(self, mpn: str) -> dict[str, Any] | None: ...
    async def save_row(self, row: dict[str, Any]) -> None: ...


def storage_path(sha256: str) -> str:
    return f"pdf/{sha256}.pdf"


class SupabaseDatasheetStore:
    """Private bucket + `datasheets` table, with the service key (agent side only)."""

    def __init__(self, client: Any | None = None) -> None:
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            from supplier_agent.db import get_service_client

            self._client = get_service_client()
        return self._client

    async def has_pdf(self, sha256: str) -> bool:
        def _list() -> list[dict[str, Any]]:
            return self.client.storage.from_(BUCKET).list("pdf", {"search": sha256})

        return any(o.get("name") == f"{sha256}.pdf" for o in await asyncio.to_thread(_list))

    async def put_pdf(self, sha256: str, data: bytes) -> None:
        await asyncio.to_thread(
            lambda: self.client.storage.from_(BUCKET).upload(
                storage_path(sha256), data, {"content-type": "application/pdf", "upsert": "false"}
            )
        )

    async def get_row(self, mpn: str) -> dict[str, Any] | None:
        rows = await asyncio.to_thread(
            lambda: self.client.table("datasheets").select("*").eq("mpn", mpn).limit(1).execute().data
        )
        return rows[0] if rows else None

    async def save_row(self, row: dict[str, Any]) -> None:
        await asyncio.to_thread(lambda: self.client.table("datasheets").upsert(row, on_conflict="mpn").execute())


# ---------------------------------------------------------------- download


class _Transient(Exception):
    """Connection-level failure (reset, timeout): worth one retry."""


def check_pdf(data: bytes) -> bytes:
    if b"%PDF-" not in data[:1024]:
        raise ValueError("not a PDF (no %PDF- header)")
    return data


class Fetcher:
    """Polite HTTP: robots.txt per host, a delay between requests to the same host, a size cap, honest UA."""

    def __init__(
        self,
        http: httpx.AsyncClient | None = None,
        delay_s: float = HOST_DELAY_S,
        max_bytes: int = MAX_BYTES,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http or httpx.AsyncClient(
            timeout=60, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        self._delay, self._max = delay_s, max_bytes
        self._sleep, self._clock = sleep, clock
        self._last: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _wait_turn(self, host: str) -> None:
        last = self._last.get(host)
        if last is not None:
            gap = self._delay - (self._clock() - last)
            if gap > 0:
                await self._sleep(gap)
        self._last[host] = self._clock()

    async def allowed(self, url: str) -> bool:
        s = urlsplit(url)
        host = s.netloc.lower()
        if host not in self._robots:
            parser: RobotFileParser | None = None
            try:
                await self._wait_turn(host)
                r = await self._http.get(f"{s.scheme}://{host}/robots.txt")
                if r.status_code == 200:
                    parser = RobotFileParser()
                    parser.parse(r.text.splitlines())
                elif r.status_code in (401, 403):  # robots.txt itself refused: treat the site as off limits
                    parser = RobotFileParser()
                    parser.parse(["User-agent: *", "Disallow: /"])
            except httpx.HTTPError:
                parser = None  # no robots.txt reachable: allowed (standard behaviour)
            self._robots[host] = parser
        p = self._robots[host]
        return True if p is None else p.can_fetch(USER_AGENT, url)

    async def get_pdf(self, url: str) -> bytes:
        """The PDF bytes, or ValueError with a short reason (never the response body).
        A dropped connection is retried once (after the per-host delay); refusals (HTTP 4xx) are not."""
        if not await self.allowed(url):
            raise ValueError("disallowed by robots.txt")
        try:
            return await self._get_pdf_once(url)
        except _Transient:
            pass
        try:
            return await self._get_pdf_once(url)
        except _Transient as e:
            raise ValueError(f"network error ({e}), twice") from None

    async def get_html(self, url: str, max_bytes: int = 3 * 1024 * 1024) -> tuple[str, str]:
        """(final URL, HTML text) of a web page, or ValueError with a short reason (never the body).
        Same manners as PDFs: robots.txt, per-host delay, size cap, honest user agent; HTML only."""
        if not await self.allowed(url):
            raise ValueError("disallowed by robots.txt")
        await self._wait_turn(urlsplit(url).netloc.lower())
        try:
            async with self._http.stream("GET", url) as r:
                if r.status_code != 200:
                    raise ValueError(f"HTTP {r.status_code}")
                ctype = r.headers.get("content-type", "").lower()
                if "html" not in ctype:
                    raise ValueError(f"not a web page ({ctype.split(';')[0] or 'no content type'})")
                if not await self.allowed(str(r.url)):  # a redirect may land on a disallowed path
                    raise ValueError("redirect target disallowed by robots.txt")
                chunks, total = [], 0
                async for chunk in r.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"page too large (> {max_bytes} bytes)")
                    chunks.append(chunk)
                final = str(r.url)
                encoding = r.encoding or "utf-8"
        except httpx.HTTPError as e:
            raise ValueError(f"network error ({type(e).__name__})") from None
        return final, b"".join(chunks).decode(encoding, errors="replace")

    async def _get_pdf_once(self, url: str) -> bytes:
        await self._wait_turn(urlsplit(url).netloc.lower())
        try:
            async with self._http.stream("GET", url) as r:
                if r.status_code != 200:
                    raise ValueError(f"HTTP {r.status_code}")
                size = int(r.headers.get("content-length") or 0)
                if size > self._max:
                    raise ValueError(f"too large ({size} bytes)")
                chunks, total = [], 0
                async for chunk in r.aiter_bytes():
                    total += len(chunk)
                    if total > self._max:
                        raise ValueError(f"too large (> {self._max} bytes)")
                    chunks.append(chunk)
        except httpx.HTTPError as e:
            raise _Transient(type(e).__name__) from None
        return check_pdf(b"".join(chunks))


async def fetch_datasheet(
    mpn: str,
    manufacturer: str | None,
    candidates: list[Candidate],
    fetcher: Fetcher,
    store: DatasheetStore,
    force: bool = False,
    local_pdf: tuple[bytes, str | None] | None = None,
) -> FetchOutcome:
    """Try candidates in order until one is a real PDF; store it once; record the outcome for this MPN.

    `local_pdf` = (bytes, page it was downloaded from): a PDF the user saved in a browser for a site that
    refuses automated downloads. It is checked and stored the same way, with url_source "manual"."""
    if not force:
        row = await store.get_row(mpn)
        if row and row.get("status") in ("downloaded", "ingested") and row.get("sha256"):
            return FetchOutcome(mpn, manufacturer, "skipped", row.get("source_url"), row.get("url_source"),
                                row["sha256"], row.get("byte_size"))

    out = FetchOutcome(mpn, manufacturer, "failed")
    if local_pdf is not None:
        data, page = local_pdf
        candidates = [Candidate(page or "local file", "manual")]
    if not candidates:
        out.error = "no datasheet link from any source"
    for c in candidates:
        try:
            data = check_pdf(local_pdf[0]) if local_pdf is not None else await fetcher.get_pdf(c.url)
        except ValueError as e:
            out.tried.append(f"{c.url}: {e}")
            continue
        sha = hashlib.sha256(data).hexdigest()
        out.reused_pdf = await store.has_pdf(sha)
        if not out.reused_pdf:
            await store.put_pdf(sha, data)
        out.status, out.source_url, out.url_source = "downloaded", c.url, c.source
        out.sha256, out.byte_size = sha, len(data)
        break
    else:
        if candidates:
            out.error = f"all {len(candidates)} links failed"

    now = datetime.now(UTC).isoformat()
    await store.save_row({
        "mpn": mpn,
        "manufacturer": manufacturer,
        "source_url": out.source_url or (candidates[0].url if candidates else None),
        "url_source": out.url_source or (candidates[0].source if candidates else None),
        "storage_path": storage_path(out.sha256) if out.sha256 else None,
        "sha256": out.sha256,
        "byte_size": out.byte_size,
        "status": out.status,
        "fetched_at": now if out.status == "downloaded" else None,
        "error": None if out.status == "downloaded" else "; ".join(filter(None, [out.error, *out.tried]))[:2000],
        "updated_at": now,
    })
    return out
