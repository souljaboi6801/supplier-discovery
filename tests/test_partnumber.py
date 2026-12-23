from supplier_agent.rag.compare import compare_specs
from supplier_agent.rag.partnumber import (
    DECODED_NOTE,
    decode,
    merge_decoded,
    parse_scheme,
    split_part_number,
)
from supplier_agent.rag.specs import PartSpec, SpecValue, quote_in_chunk

MEDIUM = """Ordering information scheme STM32F103x8, STM32F103xB
7 Ordering information scheme
Table 63. Ordering information scheme
Example: STM32 F 103 C 8 T 7 xxx
Device family
STM32 = ARM-based 32-bit microcontroller
Product type
F = general-purpose
Device subfamily
103 = performance line
Pin count
T = 36 pins
C = 48 pins
R = 64 pins
V = 100 pins
Flash memory size
8 = 64 Kbytes of Flash memory
B = 128 Kbytes of Flash memory
Package
H = BGA
I = UFBGA
T = LQFP
U = VFQFPN or UFQFPN
Temperature range
6 = Industrial temperature range, \u201340 to 85 \u00b0C.
7 = Industrial temperature range, \u201340 to 105 \u00b0C.
Options
xxx = programmed parts
TR = tape and real
For a list of available options (speed, package, etc.) or for further information on any aspect"""

LOW = """STM32F103x4, STM32F103x6 Ordering information scheme
Example: STM32 F 103 C 4 T 7 A xxx
Device family
STM32 = ARM\u00ae-based 32-bit microcontroller
Product type
F = general-purpose
Device subfamily
103 = performance line
Pin count
T = 36 pins
C = 48 pins
R = 64 pins
Flash memory size
4 = 16 Kbytes of Flash memory
6 = 32 Kbytes of Flash memory
Package
H = BGA
T = LQFP
U = VFQFPN or UFQFPN
Temperature range
6 = Industrial temperature range, \u201340 to 85 \u00b0C.
7 = Industrial temperature range, \u201340 to 105 \u00b0C.
Internal code
\u201cA\u201d or blank
Options
xxx = programmed parts
TR = tape and real"""


def chunk(text: str, cid: int = 10, page: int = 104) -> dict:
    return {"id": cid, "page": page, "kind": "text", "content": text}


def scheme(text: str = MEDIUM):
    s = parse_scheme([chunk(text)])
    assert s is not None
    return s


def test_parse_scheme_fields():
    s = scheme()
    assert [f.heading for f in s.fields] == ["Device family", "Product type", "Device subfamily", "Pin count",
                                              "Flash memory size", "Package", "Temperature range", "Options"]
    assert s.page == 104


def test_decode_stm32f103c8t6():
    d = decode("STM32F103C8T6", scheme())
    assert d["pin_count"].value == 48
    assert d["flash_kb"].value == 64 and d["flash_kb"].unit == "KB"
    assert d["package"].text == "LQFP"
    assert (d["temp_min_c"].value, d["temp_max_c"].value) == (-40, 85)
    for v in d.values():
        assert v.variant_ok is True and v.page == 104 and v.condition == DECODED_NOTE
        assert quote_in_chunk(v.quote, chunk(MEDIUM))  # receipt: the line is printed in the cited chunk


def test_decode_other_variants():
    s = scheme()
    assert decode("STM32F103RBT6", s)["pin_count"].value == 64
    assert decode("STM32F103RBT6", s)["flash_kb"].value == 128
    t8 = decode("STM32F103T8U6", s)
    assert t8["flash_kb"].value == 64 and t8["package"].text == "VFQFPN or UFQFPN"
    assert decode("STM32F103C8T7", s)["temp_max_c"].value == 105
    assert decode("STM32F103C8T6TR", s)["pin_count"].value == 48  # tape-and-reel option


def test_wrong_scheme_decodes_nothing():
    s = scheme()
    assert decode("STM32F101C8T6", s) == {}  # 101 is not in this datasheet's subfamily list
    assert decode("STM32F103C6T6A", s) == {}  # flash code 6 is not in the medium-density scheme
    assert decode("STM32F103C8Q6", s) == {}  # unknown package letter
    assert decode("GD32F103C8T6", s) == {}


def test_low_density_internal_code_a_or_blank():
    s = scheme(LOW)
    d = decode("STM32F103C6T6A", s)
    assert d["flash_kb"].value == 32 and d["pin_count"].value == 48
    assert decode("STM32F103C6T6", s)["flash_kb"].value == 32
    assert decode("STM32F103C6T6AXXX", s)["flash_kb"].value == 32  # 'xxx = programmed parts' after the fields
    no_options = scheme(LOW.split("\nOptions")[0])
    assert split_part_number("STM32F103C6T6AX", no_options) is None  # leftover that no field explains


def test_scheme_split_across_chunks():
    lines = MEDIUM.splitlines()
    a, b = "\n".join(lines[:16]), "\n".join(lines[14:])  # overlapping chunks, like the chunker makes
    s = parse_scheme([chunk(b, cid=11), chunk(a, cid=10)])
    d = decode("STM32F103C8T6", s)
    assert d["flash_kb"].chunk_id == 11 and d["pin_count"].chunk_id == 10


def test_no_scheme():
    assert parse_scheme([chunk("Table 2. Device features\nFlash 64 Kbytes")]) is None


def sv(key, value, unit="", variant_ok=None, page=5, text=None):
    return SpecValue(key=key, value=value, text=text, unit=unit, as_printed=str(value or text), page=page,
                     chunk_id=1, quote="q", variant_ok=variant_ok)


def test_merge_fills_gaps_and_replaces_unproven():
    spec = PartSpec(mpn="STM32F103C8T6", category="mcu", missing=["flash_kb"], values={
        "pin_count": sv("pin_count", 48, variant_ok=False),
        "temp_max_c": sv("temp_max_c", 85, "°C", variant_ok=True),
    })
    m = merge_decoded(spec, decode("STM32F103C8T6", scheme()))
    assert set(m.added) == {"flash_kb", "package", "pin_count", "temp_min_c"}
    assert m.confirmed == ["temp_max_c"]
    assert m.spec.values["pin_count"].variant_ok is True
    assert "flash_kb" not in m.spec.missing
    assert spec.values["pin_count"].variant_ok is False  # original untouched


def test_merge_conflict_drops_both():
    spec = PartSpec(mpn="STM32F103T8U6", category="mcu",
                    values={"flash_kb": sv("flash_kb", 32, "KB", variant_ok=True)})
    m = merge_decoded(spec, decode("STM32F103T8U6", scheme()))
    assert m.conflicts == ["flash_kb"]
    assert "flash_kb" not in m.spec.values
    assert "conflict" in m.spec.rejected["flash_kb"]


def test_decoding_lets_compare_catch_pin_mismatch():
    s = scheme()
    base = {"core": sv("core", None, "text", text="Cortex-M3"), "vdd_min": sv("vdd_min", 2.0, "V"),
            "vdd_max": sv("vdd_max", 3.6, "V"), "ram_kb": sv("ram_kb", 20, "KB", variant_ok=True)}
    c8 = merge_decoded(PartSpec(mpn="STM32F103C8T6", category="mcu", values=dict(base)),
                       decode("STM32F103C8T6", s)).spec
    rb = merge_decoded(PartSpec(mpn="STM32F103RBT6", category="mcu", values=dict(base)),
                       decode("STM32F103RBT6", s)).spec
    cb = merge_decoded(PartSpec(mpn="STM32F103CBT6", category="mcu", values=dict(base)),
                       decode("STM32F103CBT6", s)).spec
    assert compare_specs(c8, rb).verdict == "not_compatible"  # 48 vs 64 pins
    assert compare_specs(c8, cb).verdict == "drop_in"  # same pins/package, more flash
