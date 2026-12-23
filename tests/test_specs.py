"""Spec extraction checks (P5 step 3): the LLM only points at values; code keeps a value only if it is printed
in the cited chunk. Fake LLM, no network."""

import pytest

from supplier_agent.rag.specs import (
    CATEGORIES,
    FoundValue,
    SpecExtraction,
    extract_spec,
    numbers_in,
    params_for,
    quote_in_chunk,
    unit_factor,
    validate,
)

TABLE = {"id": 11, "page": 2, "kind": "table", "content": (
    "Table (page 2):\nCharacteristic | Symbol | Value | Unit\n"
    "Peak Repetitive Reverse Voltage Working Peak Reverse Voltage | VRRM VRWM | 100 | V\n"
    "Forward Continuous Current | IFM | 300 | mA\n"
    "Reverse Recovery Time | tRR | ⎯ | 4.0 | ns\n"
    "Operating Temperature Range | TJ | −55 to +150 | °C")}
TEXT = {"id": 12, "page": 1, "kind": "text", "content": "• Package: SOD123\nDropout voltage 1.1 V at 800 mA"}
ORDER = {"id": 13, "page": 1, "kind": "table", "content": "Table (page 1):\nPart | Package | Qty\n1N4148W-7-F | SOD123 | 3,000"}
CHUNKS = [TABLE, TEXT, ORDER]


def fv(key, chunk_id, quote, value=None, unit=None, text=None, found=True):
    return FoundValue(key=key, found=found, chunk_id=chunk_id, quote=quote, value=value, unit=unit,
                      text_value=text, condition=None)


def run(*values):
    return validate("1N4148W-7-F", "diode", SpecExtraction(values=list(values)), CHUNKS)


def test_value_printed_in_cited_row_is_kept_with_page():
    s = run(fv("if_ma", 11, "Forward Continuous Current | IFM | 300 | mA", 300, "mA"))
    v = s.values["if_ma"]
    assert (v.value, v.unit, v.page, v.chunk_id) == (300, "mA", 2, 11)


def test_table_quote_may_skip_cells_but_stay_in_one_row():
    s = run(fv("vrrm_v", 11, "Peak Repetitive Reverse Voltage VRRM 100 V", 100, "V"))
    assert s.values["vrrm_v"].value == 100


def test_quote_mixing_two_rows_is_rejected():
    s = run(fv("vrrm_v", 11, "Peak Repetitive Reverse Voltage 300 mA", 300, "mA"))
    assert "not in the cited chunk" in s.rejected["vrrm_v"]


def test_text_chunk_needs_a_contiguous_quote():
    s = run(fv("package", 12, "Package SOD123 Dropout", text="SOD123"))
    assert "package" in s.rejected


def test_invented_number_is_rejected():
    s = run(fv("trr_ns", 11, "Reverse Recovery Time | tRR | ⎯ | 4.0 | ns", 3.5, "ns"))
    assert "3.5 is not printed" in s.rejected["trr_ns"]


def test_thousands_are_not_read_as_small_numbers():
    s = run(fv("pin_count", 13, "1N4148W-7-F | SOD123 | 3,000", 3, ""))
    assert "pin_count" in s.rejected


def test_chunk_that_was_not_given_is_rejected():
    s = run(fv("if_ma", 99, "Forward Continuous Current | IFM | 300 | mA", 300, "mA"))
    assert "not one of the excerpts" in s.rejected["if_ma"]


def test_unicode_minus_and_units_are_normalised():
    s = run(fv("temp_min_c", 11, "Operating Temperature Range | TJ | -55 to +150 | °C", -55, "°C"),
            fv("temp_max_c", 11, "Operating Temperature Range | TJ | −55 to +150 | °C", 150, "°C"))
    assert s.values["temp_min_c"].value == -55 and s.values["temp_max_c"].value == 150


def test_sign_must_match():
    s = run(fv("temp_min_c", 11, "Operating Temperature Range | TJ | −55 to +150 | °C", 55, "°C"))
    assert "temp_min_c" in s.rejected


def test_unit_is_converted_to_canonical():
    s = run(fv("if_ma", 11, "Forward Continuous Current | IFM | 300 | mA", 300, "mA"),
            fv("trr_ns", 11, "Reverse Recovery Time | tRR | ⎯ | 4.0 | ns", 4.0, "ns"))
    assert s.values["trr_ns"].value == 4.0
    assert unit_factor("mV", "V") == pytest.approx(1e-3)
    assert unit_factor("uA", "µA") == 1
    assert unit_factor("Kbytes", "KB") == 1
    assert unit_factor("Mb/s", "Mbps") == 1
    assert unit_factor("kV rms", "Vrms") == pytest.approx(1000)
    with pytest.raises(ValueError):
        unit_factor("mA", "V")


def test_wrong_unit_kind_is_rejected():
    s = run(fv("if_ma", 11, "Forward Continuous Current | IFM | 300 | mA", 300, "V"))
    assert "not a 'mA' quantity" in s.rejected["if_ma"]


def test_not_found_and_unknown_keys():
    s = run(fv("vf_v", None, None, found=False), fv("made_up", 11, "IFM 300", 300, "mA"))
    assert "vf_v" in s.missing and "made_up" not in s.values and "made_up" not in s.rejected


def test_helpers():
    assert numbers_in("−0.4 +36 V; 1,000 pcs; STM32F103x8") == [-0.4, 36, 1000]
    assert numbers_in("Singlesupply:3Vto36V") == [3, 36]  # squashed PDF text
    assert numbers_in("V =4.75Vto5.25V;") == [4.75, 5.25]
    assert numbers_in("Two drivers and two receivers") == [2, 2]
    assert numbers_in("TLV1117-33 tonnes") == [33]  # 'to' inside words is not split
    assert quote_in_chunk("Package: SOD123", TEXT)
    assert all(params_for(c) for c in CATEGORIES)
    with pytest.raises(ValueError):
        params_for("toaster")


class FakeLLM:
    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    async def structured(self, schema, messages, max_tokens=0):
        self.prompts.append(messages[1][1])
        return self.answers.pop(0)


async def test_refused_values_get_one_retry_with_the_reason():
    first = SpecExtraction(values=[fv("vrrm_v", 12, "VRRM 100 V", 100, "V")])  # wrong chunk
    second = SpecExtraction(values=[fv("vrrm_v", 11, "Peak Repetitive Reverse Voltage VRRM 100 V", 100, "V")])
    llm = FakeLLM([first, second])
    s = await extract_spec("1N4148W-7-F", "diode", CHUNKS, llm)
    assert s.values["vrrm_v"].page == 2 and not s.rejected
    assert "refused by an exact-text check" in llm.prompts[1] and "- vrrm_v:" in llm.prompts[1]
    assert llm.prompts[0].index("<chunk id=11") < llm.prompts[0].index("<chunk id=12")  # tables first


async def test_no_retry_when_nothing_refused():
    llm = FakeLLM([SpecExtraction(values=[fv("if_ma", 11, "IFM | 300 | mA", 300, "mA")])])
    s = await extract_spec("1N4148W-7-F", "diode", CHUNKS, llm)
    assert len(llm.prompts) == 1 and s.extracted_at


# ---------------------------------------------------------------- variants, budget, grouping

FAMILY = {"id": 21, "page": 106, "kind": "table", "content": (
    "Table (page 106):\nOrdering code | Flash (KB) | Package\n"
    "GD32F103ZCT6 | 256 | LQFP144\nGD32F103C8T6 | 64 | LQFP48")}


def test_variant_value_from_another_parts_row_is_flagged():
    from supplier_agent.rag.specs import names_part
    assert names_part("GD32F103C8T6 | 64 | LQFP48", "GD32F103C8T6")
    assert names_part("GD32F103C8 xx", "GD32F103C8T6")  # packing/grade suffix may differ
    assert not names_part("GD32F103ZCT6 | 256 | LQFP144", "GD32F103C8T6")
    # fixed-voltage versions named in electrical tables
    assert names_part("TLV1117-33 | IOUT = 10 mA | 3.235 3.3 3.365 | V", "TLV1117-33IDCYR")
    assert names_part("LM1117-3.3 IOUT = 10 mA, VIN = 5 V | 3.267 3.3 3.333 | V", "LM1117MPX-3.3/NOPB")
    assert not names_part("TLV1117-33 | 3.235 3.3 3.365 | V", "TLV1117-50IDCYR")
    assert not names_part("TLV1117-33 | 3.235 3.3 3.365 | V", "TLV1117-331DCYR")  # added digit
    assert not names_part("STM32F103 | 64 Kbytes", "STM32F103C8T6")
    assert names_part("VIN = 5V, IOUT = 10mA | TLV1117C/I-33 | 3.267 3.3 3.333", "TLV1117-33IDCYR")  # grade letters
    assert not names_part("TLV1117C/I-50 | 4.950 5.0 5.050", "TLV1117-33IDCYR")
    ex = SpecExtraction(values=[fv("flash_kb", 21, "GD32F103ZCT6 | 256", 256, "KB"),
                                fv("package", 21, "GD32F103C8T6 | 64 | LQFP48", text="LQFP48"),
                                fv("core", 21, "Ordering code", text="Ordering code")])
    s = validate("GD32F103C8T6", "mcu", ex, [FAMILY])
    assert s.values["flash_kb"].variant_ok is False
    assert s.values["package"].variant_ok is True
    assert s.values["core"].variant_ok is None  # same for every variant: no check


class FakeSpecStore:
    def __init__(self, hits):
        self.hits, self.queries = hits, []

    async def hybrid(self, tsquery, embedding, mpn, k):
        self.queries.append(tsquery)
        return self.hits.get(tsquery.split(" | ")[0], [])[:k]

    async def chunks_on_pages(self, mpn, pages):
        return [{"id": 90, "page": 1, "kind": "text", "content": "p1 " * 10}]

    async def chunks_naming(self, mpn, text):
        return [FAMILY]


class FakeEmbedder:
    model = "fake"

    def embed(self, texts):
        return [[0.0] * 384 for _ in texts]


def c(i, n=100):
    return {"id": i, "page": 2, "kind": "table", "content": "x" * n}


async def test_gather_is_round_robin_within_budget():
    from supplier_agent.rag.specs import Param, gather_chunks
    params = [Param("a", "a", "V", "alpha"), Param("b", "b", "V", "beta")]
    store = FakeSpecStore({"alpha": [c(1), c(2), c(3)], "beta": [c(4), c(5)]})
    got = await gather_chunks("P", params, store, FakeEmbedder(), [FAMILY], [],
                              max_chars=len(FAMILY["content"]) + 250)
    assert [int(x["id"]) for x in got] == [21, 1, 4]  # named first, then each param's best; 2 would exceed


async def test_extract_part_asks_in_groups_and_merges():
    from supplier_agent.rag.specs import GROUP_SIZE, extract_part

    class GroupLLM:
        calls = 0

        async def structured(self, schema, messages, max_tokens=0):
            GroupLLM.calls += 1
            keys = [ln[2:].split(":")[0].rstrip("*") for ln in messages[1][1].splitlines() if ln.startswith("- ")]
            assert len(keys) <= GROUP_SIZE
            vals = [fv("package", 21, "GD32F103C8T6 | 64 | LQFP48", text="LQFP48")] if "package" in keys else []
            return SpecExtraction(values=vals)

    s = await extract_part("GD32F103C8T6", "mcu", FakeSpecStore({}), FakeEmbedder(), GroupLLM(),
                           check_meaning=False)
    n = len(params_for("mcu"))
    assert GroupLLM.calls == -(-n // GROUP_SIZE)
    assert s.values["package"].text == "LQFP48" and len(s.missing) == n - 1


def test_marker_in_key_and_pin_count_in_package_name():
    ex = SpecExtraction(values=[fv("package*", 21, "GD32F103C8T6 | 64 | LQFP48", text="LQFP48"),
                                fv("pin_count*", 21, "GD32F103C8T6 | 64 | LQFP48", 48, "count"),
                                fv("flash_kb", 21, "GD32F103C8T6 | 64 | LQFP48", 48, "KB")])
    s = validate("GD32F103C8T6", "mcu", ex, [FAMILY])
    assert s.values["package"].text == "LQFP48" and s.values["pin_count"].value == 48
    assert "flash_kb" in s.rejected  # the LQFP48 exception is for pin_count only


async def test_meaning_check_only_removes_values():
    from supplier_agent.rag.specs import Verdict, Verdicts, judge
    s = run(fv("if_ma", 11, "Forward Continuous Current | IFM | 300 | mA", 300, "mA"),
            fv("pd_mw", 11, "Reverse Recovery Time | tRR | ⎯ | 4.0 | ns", 4.0, "ns"))
    assert "pd_mw" in s.rejected  # unit check already refuses this one

    class Judge:
        async def structured(self, schema, messages, max_tokens=0):
            return Verdicts(verdicts=[Verdict(key="if_ma", states_it=False, why="that is surge current"),
                                      Verdict(key="vf_v", states_it=True, why="invented key")])

    s = await judge(s, Judge())
    assert "if_ma" not in s.values and "meaning check: that is surge current" in s.rejected["if_ma"]
    assert "vf_v" not in s.values


def test_private_use_glyphs_are_ignored_when_matching():
    chunk = {"id": 1, "page": 4, "kind": "table", "content": "Table (page 4):\nVDD | x\n4.5V \uf0a3 VDD \uf0a3 5.5V | y"}
    assert quote_in_chunk("4.5V \uf0a3 VDD \uf0a3 5.5V", chunk)
    assert quote_in_chunk("4.5V VDD 5.5V", chunk)


def test_trademark_signs_do_not_block_text_values():
    chunk = {"id": 5, "page": 1, "kind": "text", "content": "• Arm® Cortex®-M3 CPU core"}
    ex = SpecExtraction(values=[fv("core", 5, "Arm® Cortex®-M3 CPU core", text="Arm Cortex-M3")])
    s = validate("STM32F103C8T6", "mcu", ex, [chunk])
    assert s.values["core"].text == "Arm Cortex-M3"


def test_values_from_application_examples_are_refused():
    chunk = {"id": 7, "page": 15, "kind": "table",
             "content": "Table (page 15):\nPARAMETER | DESIGN REQUIREMENT\nOutput Current | 500 mA"}
    ex = SpecExtraction(values=[fv("iout_max", 7, "Output Current | 500 mA", 500, "mA")])
    s = validate("TPS7A4700RGWR", "ldo", ex, [chunk])
    assert "application example" in s.rejected["iout_max"]


def test_version_tag():
    from supplier_agent.rag.specs import version_tag
    assert version_tag("TLV1117-33IDCYR") == "-33"
    assert version_tag("LM1117MPX-3.3/NOPB") == "-3.3"
    assert version_tag("AZ1117CH-3.3TRG1") == "-3.3"
    assert version_tag("STM32F103C8T6") is None
    assert version_tag("1N4148W-7-F") is None
