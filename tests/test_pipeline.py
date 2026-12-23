import fnmatch
from types import SimpleNamespace

from supplier_agent.rag import pipeline
from supplier_agent.rag.pipeline import Deps, find_alternatives, prepare_part
from supplier_agent.rag.specs import PartSpec, SpecValue
from tests.conftest import load_fixture

TARGET = load_fixture("digikey", "kw_stm32f103c8t6")["ExactMatches"][0]
PARAM = load_fixture("digikey", "param_mcu_48lqfp_m3")


class Query:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.payload = db, table, [], None

    def select(self, *_):
        return self

    def eq(self, k, v):
        self.filters.append(lambda r: r.get(k) == v)
        return self

    def in_(self, k, vals):
        self.filters.append(lambda r: r.get(k) in vals)
        return self

    def ilike(self, k, pat):
        self.filters.append(lambda r: fnmatch.fnmatch((r.get(k) or "").lower(), pat.lower().replace("%", "*")))
        return self

    def upsert(self, row, on_conflict=None):
        self.payload = row
        return self

    def execute(self):
        rows = self.db.setdefault(self.table, [])
        if self.payload is not None:
            rows[:] = [r for r in rows if r.get("mpn") != self.payload["mpn"]] + [self.payload]
            return SimpleNamespace(data=[self.payload])
        return SimpleNamespace(data=[r for r in rows if all(f(r) for f in self.filters)])


class FakeClient:
    def __init__(self):
        self.db = {}

    def table(self, name):
        return Query(self.db, name)


def v(key, value, unit="", text=None):
    return SpecValue(key=key, value=value, text=text, unit="text" if text else unit, as_printed=str(value or text),
                     page=1, chunk_id=1, quote="q", variant_ok=True)


def mcu(mpn, flash=64):
    return PartSpec(mpn=mpn, category="mcu", values={
        "core": v("core", None, text="Cortex-M3"), "package": v("package", None, text="LQFP48"),
        "pin_count": v("pin_count", 48), "flash_kb": v("flash_kb", flash, "KB"), "ram_kb": v("ram_kb", 20, "KB"),
        "vdd_min": v("vdd_min", 2.0, "V"), "vdd_max": v("vdd_max", 3.6, "V"), "max_freq_mhz": v("max_freq_mhz", 72, "MHz"),
        "temp_min_c": v("temp_min_c", -40, "°C"), "temp_max_c": v("temp_max_c", 85, "°C")})


class Source:
    async def exact_products(self, mpn):
        return [TARGET] if mpn == "STM32F103C8T6" else []

    async def search_parametric(self, *a, **k):
        return PARAM


class NoChunks:
    async def rows_to_ingest(self, mpns, force):
        return []


def deps(client):
    return Deps(client=client, source=Source(), fetcher=None, datasheets=None, chunks=NoChunks(), embedder=None,
                llm=None)


def store(client, spec):
    client.db.setdefault("part_specs", []).append({"mpn": spec.mpn, "spec": spec.model_dump(mode="json")})


async def test_prepare_uses_stored_spec_and_checks_category():
    c = FakeClient()
    store(c, mcu("STM32F103CBT7", 128))
    p = await prepare_part("STM32F103CBT7", "ST", "mcu", None, deps(c))
    assert p.status == "stored" and p.spec.mpn == "STM32F103CBT7"
    p = await prepare_part("STM32F103CBT7", "ST", "ldo", None, deps(c))
    assert p.status == "failed" and "category mcu" in p.detail


async def test_prepare_reports_datasheet_failure(monkeypatch):
    seen = {}

    async def fake_fetch(mpn, mfr, links, fetcher, store, **kw):
        seen["links"] = [link.url for link in links]
        return SimpleNamespace(status="failed", error="all 2 links failed")

    monkeypatch.setattr(pipeline, "fetch_datasheet", fake_fetch)
    redirect = "https://www.ti.com/general/docs/suppproductinfo.tsp?gotoUrl=https%3A%2F%2Fwww.ti.com%2Flit%2Fgpn%2Fmax232"
    p = await prepare_part("MAX232N", "TI", "rs232_transceiver", redirect, deps(FakeClient()))
    assert p.status == "failed" and p.detail == "datasheet: all 2 links failed"
    assert seen["links"][0] == "https://www.ti.com/lit/ds/symlink/max232.pdf"  # direct TI link tried first


async def test_find_alternatives_ranks_prepared_and_keeps_failures(monkeypatch):
    async def fake_fetch(mpn, *a, **k):
        return SimpleNamespace(status="failed", error="site refused")

    monkeypatch.setattr(pipeline, "fetch_datasheet", fake_fetch)
    c = FakeClient()
    store(c, mcu("STM32F103C8T6", 64))
    store(c, mcu("STM32F103CBT7", 128))
    store(c, mcu("STM32F103C8T7TR", 64))
    res = await find_alternatives("STM32F103C8T6", "mcu", deps(c), n=5)
    assert [p.status for p in res.prepared].count("stored") == 2
    failed = [p for p in res.prepared if p.status == "failed"]
    assert failed and all(p.detail == "datasheet: site refused" for p in failed)  # said, not dropped silently
    assert {r.candidate_mpn for r in res.ranked} == {"STM32F103CBT7", "STM32F103C8T7TR"}
    assert all(r.verdict == "drop_in" for r in res.ranked)


async def test_target_without_listing_or_spec():
    res = await find_alternatives("GD32F999XX", "mcu", deps(FakeClient()))
    assert res.ranked == [] and "not available" in res.note


def test_share_family_values_only_non_variant_and_same_pdf():
    from supplier_agent.rag.pipeline import share_family_values
    c = FakeClient()
    c.db["datasheets"] = [{"mpn": "A", "sha256": "x"}, {"mpn": "B", "sha256": "x"}, {"mpn": "C", "sha256": "y"}]
    store(c, mcu("A", 64))
    store(c, PartSpec(mpn="C", category="mcu", values={"vdd_max": v("vdd_max", 5.5, "V")}))
    b = PartSpec(mpn="B", category="mcu", values={"flash_kb": v("flash_kb", 128, "KB")})
    added = share_family_values(c, b)
    assert set(added) == {"core", "vdd_min", "vdd_max", "max_freq_mhz"}  # family-wide only
    assert b.values["vdd_max"].value == 3.6  # from A (same PDF), not C
    assert "same datasheet PDF as A" in b.values["core"].condition
    assert b.values["flash_kb"].value == 128 and "pin_count" not in b.values  # variant params never shared
