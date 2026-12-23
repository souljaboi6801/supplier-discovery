import pytest

from supplier_agent.rag.compare import (
    PINOUT_NOTE,
    compare_specs,
    core_name,
    package_family,
)
from supplier_agent.rag.specs import PartSpec, SpecValue


def v(key: str, value: float | str, unit: str = "", variant_ok: bool | None = None, page: int = 1) -> SpecValue:
    text = value if isinstance(value, str) else None
    num = None if isinstance(value, str) else float(value)
    return SpecValue(key=key, value=num, text=text, unit="text" if text else unit, as_printed=str(value),
                     page=page, chunk_id=1, quote=str(value), variant_ok=variant_ok)


def mcu(mpn: str, **over: SpecValue | None) -> PartSpec:
    vals = {
        "core": v("core", "Arm® 32-bit Cortex®-M3"),
        "package": v("package", "LQFP48", variant_ok=True),
        "pin_count": v("pin_count", 48, variant_ok=True),
        "temp_min_c": v("temp_min_c", -40, "°C", True),
        "temp_max_c": v("temp_max_c", 85, "°C", True),
        "vdd_min": v("vdd_min", 2.0, "V"),
        "vdd_max": v("vdd_max", 3.6, "V"),
        "max_freq_mhz": v("max_freq_mhz", 72, "MHz"),
        "flash_kb": v("flash_kb", 64, "KB", True),
        "ram_kb": v("ram_kb", 20, "KB", True),
    }
    for k, val in over.items():
        if val is None:
            vals.pop(k, None)
        else:
            vals[k] = val
    return PartSpec(mpn=mpn, category="mcu", values=vals)


def test_identical_proven_specs_are_drop_in():
    c = compare_specs(mcu("A"), mcu("B"))
    assert c.verdict == "drop_in"
    assert c.score == 1.0
    assert c.differences == []
    assert c.not_checked == [PINOUT_NOTE]  # pinout is never claimed as checked


def test_more_flash_and_wider_range_is_still_drop_in():
    cand = mcu("B", flash_kb=v("flash_kb", 128, "KB", True), vdd_min=v("vdd_min", 1.8, "V"),
               temp_max_c=v("temp_max_c", 105, "°C", True))
    assert compare_specs(mcu("A"), cand).verdict == "drop_in"


def test_narrower_supply_is_similar_not_drop_in():
    # GD32F103 (2.6-3.6 V) vs STM32F103 (2.0-3.6 V): a real difference
    c = compare_specs(mcu("STM"), mcu("GD", vdd_min=v("vdd_min", 2.6, "V"), max_freq_mhz=v("max_freq_mhz", 108, "MHz")))
    assert c.verdict == "similar"
    assert any("supply voltage range narrower" in d for d in c.differences)
    assert c.differences[0].startswith("must-match:")


def test_less_flash_is_similar_with_difference():
    c = compare_specs(mcu("A"), mcu("B", flash_kb=v("flash_kb", 32, "KB", True)))
    assert c.verdict == "similar"
    assert "flash size lower: 32 KB vs 64 KB" in c.differences[0]


def test_different_pin_count_is_not_compatible():
    c = compare_specs(mcu("A"), mcu("B", pin_count=v("pin_count", 64, variant_ok=True),
                                    package=v("package", "LQFP64", variant_ok=True)))
    assert c.verdict == "not_compatible"
    assert c.score <= 0.25
    assert "pin count differs: 48 vs 64" in c.differences[0]


def test_variant_flagged_value_is_unknown_never_pass():
    # value printed for another variant: must not make a drop-in claim
    c = compare_specs(mcu("A"), mcu("B", pin_count=v("pin_count", 48, variant_ok=False)))
    assert c.verdict == "similar"
    pin = next(ch for ch in c.checks if ch.rule == "pin_count")
    assert pin.status == "unknown"
    assert "B: value not tied to this part number" in pin.note


def test_variant_flagged_mismatch_is_not_a_hard_fail():
    c = compare_specs(mcu("A"), mcu("B", pin_count=v("pin_count", 64, variant_ok=False)))
    assert c.verdict == "similar"


def test_missing_value_is_unknown_and_listed():
    c = compare_specs(mcu("A"), mcu("B", ram_kb=None))
    assert c.verdict == "similar"
    assert any("SRAM size: B: not found in datasheet" in n for n in c.not_checked)
    assert 0.5 < c.score < 1.0


def test_core_text_normalised():
    c = compare_specs(mcu("A"), mcu("B", core=v("core", "Arm® Cortex® -M3 32-bit MCU")))
    assert next(ch for ch in c.checks if ch.rule == "core").status == "pass"
    c = compare_specs(mcu("A"), mcu("B", core=v("core", "Arm Cortex-M4F")))
    assert c.verdict == "not_compatible"


def test_cites_both_parts():
    c = compare_specs(mcu("A"), mcu("B"))
    flash = next(ch for ch in c.checks if ch.rule == "flash_kb")
    assert {ci.mpn for ci in flash.cites} == {"A", "B"}


def test_category_mismatch_raises():
    with pytest.raises(ValueError):
        compare_specs(mcu("A"), PartSpec(mpn="X", category="ldo"))


def test_ldo_vout_must_match_and_dropout_lower_is_better():
    t = PartSpec(mpn="T", category="ldo", values={"vout": v("vout", 3.3, "V", True), "dropout_v": v("dropout_v", 1.2, "V")})
    good = PartSpec(mpn="C", category="ldo", values={"vout": v("vout", 3.3, "V", True), "dropout_v": v("dropout_v", 0.3, "V")})
    bad = PartSpec(mpn="D", category="ldo", values={"vout": v("vout", 5.0, "V", True)})
    assert next(ch for ch in compare_specs(t, good).checks if ch.rule == "dropout_v").status == "pass"
    assert compare_specs(t, bad).verdict == "not_compatible"


@pytest.mark.parametrize("text,family", [
    ("LQFP48", "LQFP"), ("LQFP", "LQFP"), ("SOT-223 (DCY)", "SOT-223"), ("SOT23", "SOT-23"),
    ("8-Lead SOIC_N", "SOIC"), ("SOIC", "SOIC"), ("Plastic DIP", "DIP"), ("SOD123", "SOD-123"),
    ("VQFN (RGW)", "QFN"), ("VFQFPN or UFQFPN", "QFN"), ("LQFP or TQFP", None), ("mystery", None),
])
def test_package_family(text, family):
    assert package_family(text) == family


def test_core_name():
    assert core_name("Arm® 32-bit Cortex®-M3 CPU") == "Cortex-M3"
    assert core_name("RISC-V core") == "RISC-V"
    assert core_name("8051") is None


def test_range_unknown_reason_not_repeated():
    t = mcu("A", temp_min_c=None, temp_max_c=None)
    c = compare_specs(t, mcu("B"))
    temp = next(ch for ch in c.checks if ch.rule == "temperature")
    assert temp.note.count("A: not found in datasheet") == 1


def test_closer_worse_value_scores_higher():
    t = mcu("T", max_freq_mhz=v("max_freq_mhz", 108, "MHz"))
    near = compare_specs(t, mcu("NEAR", max_freq_mhz=v("max_freq_mhz", 72, "MHz")))
    far = compare_specs(t, mcu("FAR", max_freq_mhz=v("max_freq_mhz", 48, "MHz")))
    assert near.verdict == far.verdict == "similar"
    assert near.score > far.score
