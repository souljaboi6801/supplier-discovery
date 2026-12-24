from types import SimpleNamespace

from supplier_agent.rag import finder as fm
from supplier_agent.rag.compare import compare_specs
from supplier_agent.rag.explain import CheckedPoint, Citation, Explanation
from supplier_agent.rag.finder import RagAlternativeFinder, category_from_digikey
from supplier_agent.rag.pipeline import AlternativesResult, Prepared
from supplier_agent.rag.specs import PartSpec, SpecValue


def product(leaf, **ps):
    return {"Category": {"Name": "ICs", "CategoryId": 1, "ChildCategories": [{"Name": leaf, "CategoryId": 2}]},
            "Parameters": [{"ParameterText": k.replace("_", " "), "ValueText": v, "ParameterId": 1, "ValueId": "x"}
                           for k, v in ps.items()]}


def test_category_from_digikey():
    assert category_from_digikey(product("Microcontrollers")) == "mcu"
    assert category_from_digikey(product("Drivers, Receivers, Transceivers", Protocol="CANbus")) == "can_transceiver"
    assert category_from_digikey(product("Drivers, Receivers, Transceivers", Protocol="RS232")) == "rs232_transceiver"
    assert category_from_digikey(product("Drivers, Receivers, Transceivers", Protocol="RS485")) is None
    assert category_from_digikey(product("Instrumentation, Op Amps, Buffer Amps", Amplifier_Type="Instrumentation")) \
        == "instrumentation_amp"
    assert category_from_digikey(product("Instrumentation, Op Amps, Buffer Amps", Amplifier_Type="General Purpose")) \
        is None
    assert category_from_digikey(product("Programmable Timers and Oscillators")) is None


def v(key, value, unit):
    return SpecValue(key=key, value=value, unit=unit, as_printed=str(value), page=1, chunk_id=1, quote=str(value),
                     variant_ok=True)


def ldo(mpn, vout):
    return PartSpec(mpn=mpn, category="ldo", values={"vout": v("vout", vout, "V"), "iout_max": v("iout_max", 0.8, "A")})


class Source:
    def __init__(self, exact):
        self.exact = exact

    async def exact_products(self, mpn):
        return self.exact


def make(monkeypatch, specs, exact=None, explain_fails=False):
    monkeypatch.setattr(fm, "stored_spec", lambda client, mpn: specs.get(mpn))
    target = specs.get("T33")

    async def fake_find(mpn, category, deps, n=5):
        pool = [s for m, s in specs.items() if m != mpn]
        disc = SimpleNamespace(candidates=[SimpleNamespace(mpn=s.mpn, manufacturer="TI") for s in pool], note="")
        return AlternativesResult(target_mpn=mpn, category=category, discovery=disc,
                                  prepared=[Prepared(s.mpn, "stored", spec=s) for s in pool],
                                  ranked=sorted((compare_specs(target, s) for s in pool), key=lambda c: -c.score))

    async def fake_explain(c, t, s, store, emb, llm):
        if explain_fails:
            raise RuntimeError("llm down")
        return Explanation(c.target_mpn, c.candidate_mpn, c.verdict, "h",
                           points=[CheckedPoint("Same 3.3 V output.", [Citation(s.mpn, 7, 1)])])

    monkeypatch.setattr(fm, "find_alternatives", fake_find)
    monkeypatch.setattr(fm, "explain", fake_explain)
    deps = SimpleNamespace(client=None, source=Source(exact or []), chunks=None, embedder=None, llm=None)
    return RagAlternativeFinder(deps)


async def test_find_offers_checked_candidates_with_cited_explanation(monkeypatch):
    f = make(monkeypatch, {"T33": ldo("T33", 3.3), "C33": ldo("C33", 3.3), "C50": ldo("C50", 5.0)})
    out = await f.find("T33", None)
    assert [c.mpn for c in out.candidates] == ["C33"]  # C50 has a different output voltage: never offered
    c = out.candidates[0]
    assert c.manufacturer == "TI" and c.headline.startswith("C33 ")
    assert c.explanation == ["Same 3.3 V output. [C33 p.7]"]
    assert any(n.startswith("pin functions") for n in c.not_proven)


async def test_explainer_failure_keeps_candidate(monkeypatch):
    f = make(monkeypatch, {"T33": ldo("T33", 3.3), "C33": ldo("C33", 3.3)}, explain_fails=True)
    out = await f.find("T33", None)
    assert [c.mpn for c in out.candidates] == ["C33"] and out.candidates[0].explanation == []


async def test_unknown_part_and_unsupported_category_give_notes(monkeypatch):
    f = make(monkeypatch, {})
    assert "not found on Digi-Key" in (await f.find("X1", None)).note
    f = make(monkeypatch, {}, exact=[product("Programmable Timers and Oscillators")])
    assert "'Programmable Timers and Oscillators' not supported" in (await f.find("NE555P", None)).note
