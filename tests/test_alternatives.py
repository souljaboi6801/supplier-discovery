from supplier_agent.rag.alternatives import offered, rank_candidates
from supplier_agent.rag.specs import PartSpec, SpecValue


def v(key, value, unit="", text=None):
    return SpecValue(key=key, value=value, text=text, unit="text" if text else unit, as_printed=str(value or text),
                     page=1, chunk_id=1, quote="q", variant_ok=True)


def ldo(mpn, vout, pkg="SOT-223", iout=0.8):
    return PartSpec(mpn=mpn, category="ldo", values={
        "vout": v("vout", vout, "V"), "package": v("package", None, text=pkg), "pin_count": v("pin_count", 4),
        "iout_max": v("iout_max", iout, "A"), "vin_max": v("vin_max", 15, "V"),
        "temp_min_c": v("temp_min_c", -40, "°C"), "temp_max_c": v("temp_max_c", 125, "°C")})


def test_rank_order_and_offered():
    target = ldo("T33", 3.3)
    pool = [target, ldo("FIVE", 5.0), ldo("WEAK", 3.3, iout=0.5), ldo("SAME", 3.3, iout=1.0),
            PartSpec(mpn="DIODE", category="diode")]
    ranked = rank_candidates(target, pool)
    assert [c.candidate_mpn for c in ranked] == ["SAME", "WEAK", "FIVE"]  # itself and other categories left out
    assert [c.verdict for c in ranked] == ["drop_in", "similar", "not_compatible"]
    assert [c.candidate_mpn for c in offered(ranked)] == ["SAME", "WEAK"]  # ruled-out parts never offered


def test_proven_downgrade_ranks_below_unproven_and_narrower_range():
    target = ldo("T33", 3.3, iout=1.0)
    less_current = ldo("LESS", 3.3, iout=0.5)  # proven downgrade, otherwise fully proven (high score)
    unknown = ldo("UNK", 3.3)
    del unknown.values["iout_max"]  # no proven downgrade, lower score
    narrow = ldo("NARROW", 3.3, iout=1.0)
    narrow.values["temp_min_c"] = v("temp_min_c", 0, "°C")  # narrower range: not a "no worse" downgrade
    ranked = rank_candidates(target, [less_current, unknown, narrow])
    assert ranked[-1].candidate_mpn == "LESS" and ranked[-1].downgraded
    assert ranked[-1].score >= min(c.score for c in ranked[:-1])  # score (then name) alone would not put it last
    assert not any(c.downgraded for c in ranked[:-1])
