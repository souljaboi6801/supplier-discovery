from supplier_agent.rag import explain as ex
from supplier_agent.rag.compare import compare_specs
from supplier_agent.rag.explain import Point, Step, check_point, explain, headline
from supplier_agent.rag.specs import PartSpec, SpecValue


def v(key, value, unit="", text=None, cid=1, quote=None):
    return SpecValue(key=key, value=value, text=text, unit="text" if text else unit, as_printed=str(value or text),
                     page=3, chunk_id=cid, quote=quote or str(value or text), variant_ok=True)


def ldo(mpn, vout, tmin, cid):
    return PartSpec(mpn=mpn, category="ldo", values={
        "vout": v("vout", vout, "V", cid=cid, quote=f"Output voltage {vout} V"),
        "temp_min_c": v("temp_min_c", tmin, "°C", cid=cid + 1, quote=f"Operating junction {tmin} to 125 °C"),
        "temp_max_c": v("temp_max_c", 125, "°C", cid=cid + 1, quote=f"Operating junction {tmin} to 125 °C")})


T, C = ldo("T33", 3.3, -40, 10), ldo("C33", 3.3, 0, 20)
CMP = compare_specs(T, C)  # similar: narrower temperature range

SHOWN = {
    20: {"id": 20, "mpn": "C33", "page": 3, "content": "Output voltage 3.3 V"},
    21: {"id": 21, "mpn": "C33", "page": 3, "content": "Operating junction 0 to 125 °C"},
    11: {"id": 11, "mpn": "T33", "page": 3, "content": "Operating junction -40 to 125 °C"},
}


def test_headline_is_from_code():
    assert CMP.verdict == "similar"
    assert headline(CMP).startswith("C33 is similar but NOT proven drop-in for T33: 1 proven difference")


def test_point_checks():
    ok = check_point(Point(text="C33 is rated from 0 to 125 °C; T33 from -40 °C.", cite=[21, 11]), SHOWN, "similar")
    assert not isinstance(ok, str) and {c.chunk_id for c in ok.citations} == {21, 11}
    assert check_point(Point(text="Rated to 150 °C.", cite=[21]), SHOWN, "similar").startswith("number 150")
    assert "cites no excerpt" in check_point(Point(text="Fine part.", cite=[99]), SHOWN, "similar")
    assert "compatibility word" in check_point(Point(text="C33 is a drop-in replacement.", cite=[20]), SHOWN, "similar")
    assert "compatibility word" in check_point(Point(text="It is pin-compatible.", cite=[20]), SHOWN, "similar")
    assert not isinstance(check_point(Point(text="Same 3.3 V output.", cite=[20]), SHOWN, "drop_in"), str)


class ScriptedLLM:
    def __init__(self, steps):
        self.steps, self.prompts = list(steps), []

    async def structured(self, schema, messages, max_tokens=2000):
        self.prompts.append(messages[-1][1])
        return self.steps.pop(0)


async def test_agent_searches_then_answers_and_bad_points_are_dropped(monkeypatch):
    async def fake_search(query, store, embedder, mpn=None, k=5, hybrid=True):
        assert mpn == "C33"
        return [{"id": 30, "mpn": "C33", "page": 7, "kind": "table", "content": "Pin 1 ADJ/GND, pin 2 OUTPUT, pin 3 INPUT"}]

    monkeypatch.setattr(ex, "search_chunks", fake_search)
    llm = ScriptedLLM([
        Step(action="search", mpn="C33", query="pinout", points=None),
        Step(action="answer", mpn=None, query=None, points=[
            Point(text="C33 pin 1 is ADJ/GND, pin 2 output, pin 3 input.", cite=[30]),
            Point(text="C33 only works down to 0 °C, T33 to -40 °C.", cite=[21, 11]),
            Point(text="C33 is a direct replacement.", cite=[30]),
            Point(text="C33 has 2 A output.", cite=[30]),
        ]),
    ])
    e = await explain(CMP, T, C, store=None, embedder=None, llm=llm)
    assert e.searches == ["C33: pinout"]
    assert [p.text for p in e.points] == ["C33 pin 1 is ADJ/GND, pin 2 output, pin 3 input.",
                                          "C33 only works down to 0 °C, T33 to -40 °C."]
    assert len(e.dropped) == 2
    assert any("compatibility word" in why for _, why in e.dropped)
    assert any("'2 A' is not printed with that unit" in why for _, why in e.dropped)
    assert "<excerpt id=\"30\"" in llm.prompts[1]  # search results shown on the next turn
    assert e.headline == headline(CMP)


async def test_search_for_other_part_is_ignored_and_last_turn_must_answer(monkeypatch):
    async def never(*a, **k):
        raise AssertionError("searched a part that is neither target nor candidate")

    monkeypatch.setattr(ex, "search_chunks", never)
    llm = ScriptedLLM([Step(action="search", mpn="OTHER", query="x", points=None)])
    e = await explain(CMP, T, C, store=None, embedder=None, llm=llm, max_searches=1)
    assert e.points == [] and e.searches == []


def test_quantities():
    from supplier_agent.rag.explain import quantities
    assert quantities("pin 2, 2 A, \u201340 \u00b0C, 64 Kbytes, 3.3V, 100 \u00b5A") == [
        (2, "A"), (-40, "°C"), (64, "KB"), (3.3, "V"), (100, "µA")]
    assert quantities("STM32F103C8T6 LQFP48") == []


def test_quantities_ranges_carry_the_unit():
    from supplier_agent.rag.explain import quantities
    assert quantities("Operating junction \u201340 to 125 \u00b0C") == [(-40, "°C"), (125, "°C")]
    assert quantities("2V ~ 3.6V") == [(2, "V"), (3.6, "V")]
    assert quantities("pins 1 to 3") == []


def test_unit_on_same_table_line_and_squashed_ranges():
    shown = {1: {"id": 1, "mpn": "X", "page": 9, "content": "Flash |  | 64 | 128\nSRAM - Kbytes |  | 20 |  | 20"},
             2: {"id": 2, "mpn": "X", "page": 6, "content": "V =4.75Vto5.25V;"},
             3: {"id": 3, "mpn": "X", "page": 7, "content": "Pin 1 ADJ/GND, pin 2 OUTPUT"}}
    assert not isinstance(check_point(Point(text="SRAM is 20 KB.", cite=[1]), shown, "similar"), str)
    assert "'64 KB'" in check_point(Point(text="Flash is 64 KB.", cite=[1]), shown, "similar")  # no unit on that line
    assert not isinstance(check_point(Point(text="Supply 4.75 V to 5.25 V.", cite=[2]), shown, "similar"), str)
    assert "'2 A'" in check_point(Point(text="Output 2 A.", cite=[3]), shown, "similar")


def test_absence_claims_refused():
    for t in ["The max bit rate of C33 was not found in the datasheet.", "Standby current is not specified.",
              "Package is unknown."]:
        assert "missing" in check_point(Point(text=t, cite=[20]), SHOWN, "similar")


def test_bit_rate_spellings_match():
    from supplier_agent.rag.explain import quantities
    assert quantities("Operates up to 120 kbit/s") == quantities("120 kbps") == [(120, "kbps")]
    assert quantities("Supports 1 Mb/s operation") == [(1, "Mbps")]
