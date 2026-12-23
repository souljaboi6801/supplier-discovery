"""compare_specs (P6 step 1): target spec sheet vs candidate spec sheet, in code only (no LLM).

Like a fitting-room checklist: some things must be the same size (package, pin count, core), some must at least
cover the target (supply and temperature range), some should be no worse (flash, current, dropout).

Rules
- Only proven values count: a variant-specific value whose cited row does not name the part (variant_ok False)
  is "unknown", never a pass.
- verdict "drop_in" only when every must-match check passes with proven values on both sides and no check is
  proven worse (rule 9: "similar" is never called "drop-in"). Pin functions are not compared here, so every
  result says so in `not_checked`.
- verdict "not_compatible" when a SAME check is proven different (wrong package, pins, core, output voltage, ...).
- otherwise "similar", with every difference and unknown listed.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from supplier_agent.rag.specs import PartSpec, SpecValue

Kind = Literal["same", "covers", "at_least", "at_most"]
Status = Literal["pass", "fail", "worse", "unknown"]
Verdict = Literal["drop_in", "similar", "not_compatible"]

PINOUT_NOTE = "pin functions (pinout) not compared by code: check the pinout tables"


@dataclass(frozen=True)
class Rule:
    name: str
    kind: Kind
    keys: tuple[str, ...]  # one key, or (min_key, max_key) for "covers"
    must: bool  # must-match for "drop_in"
    label: str


def _same(name: str, key: str, label: str) -> Rule:
    return Rule(name, "same", (key,), True, label)


def _covers(name: str, lo: str, hi: str, label: str, must: bool = True) -> Rule:
    return Rule(name, "covers", (lo, hi), must, label)


def _ge(key: str, label: str, must: bool = False) -> Rule:
    return Rule(key, "at_least", (key,), must, label)


def _le(key: str, label: str, must: bool = False) -> Rule:
    return Rule(key, "at_most", (key,), must, label)


COMMON_RULES = [
    _same("package", "package", "package"),
    _same("pin_count", "pin_count", "pin count"),
    _covers("temperature", "temp_min_c", "temp_max_c", "operating temperature range"),
]

RULES: dict[str, list[Rule]] = {
    "mcu": [
        _same("core", "core", "CPU core"),
        _covers("supply", "vdd_min", "vdd_max", "supply voltage range"),
        _ge("max_freq_mhz", "max CPU frequency"),
        _ge("flash_kb", "flash size", must=True),
        _ge("ram_kb", "SRAM size", must=True),
    ],
    "ldo": [
        _same("vout", "vout", "output voltage"),
        _ge("vin_max", "max input voltage", must=True),
        _ge("iout_max", "max output current", must=True),
        _le("dropout_v", "dropout voltage"),
        _le("iq_ua", "quiescent current"),
        _le("vout_accuracy_pct", "output accuracy"),
    ],
    "diode": [
        _ge("vrrm_v", "reverse voltage", must=True),
        _ge("if_ma", "forward current", must=True),
        _le("vf_v", "forward voltage"),
        _le("trr_ns", "reverse recovery time"),
        _ge("pd_mw", "power dissipation"),
    ],
    "can_transceiver": [
        _covers("supply", "vdd_min", "vdd_max", "supply voltage range"),
        _ge("max_bitrate_mbps", "max bit rate", must=True),
        _le("standby_current_ua", "standby current"),
        _ge("bus_v_max", "bus pin voltage rating"),
    ],
    "instrumentation_amp": [
        _covers("supply", "vs_min", "vs_max", "supply voltage range"),
        _covers("gain", "gain_min", "gain_max", "gain range"),
        _ge("bandwidth_khz", "bandwidth"),
        _ge("cmrr_db", "CMRR"),
        _le("vos_uv", "input offset voltage"),
    ],
    "digital_isolator": [
        _same("channels", "channels", "channel count"),
        _ge("isolation_vrms", "isolation rating", must=True),
        _ge("max_data_rate_mbps", "max data rate", must=True),
        _covers("supply", "vdd_min", "vdd_max", "supply voltage range"),
    ],
    "rs232_transceiver": [
        _same("drivers", "drivers", "driver count"),
        _same("receivers", "receivers", "receiver count"),
        _covers("supply", "vcc_min", "vcc_max", "supply voltage range"),
        _ge("data_rate_kbps", "data rate", must=True),
        _le("cap_uf", "charge-pump capacitor needed", must=True),
    ],
}


def rules_for(category: str) -> list[Rule]:
    if category not in RULES:
        raise ValueError(f"unknown category {category!r}; known: {', '.join(RULES)}")
    return RULES[category] + COMMON_RULES


# ---------------------------------------------------------------- text normalising

_PACKAGES = [  # (regex on the upper-cased, de-spaced text, family)
    (r"LQFP", "LQFP"), (r"TQFP", "TQFP"), (r"UFQFPN|VFQFPN|VQFN|WQFN|UQFN|DFN|QFN", "QFN"),
    (r"TSSOP", "TSSOP"), (r"MSOP|VSSOP", "MSOP"), (r"SOT-?223", "SOT-223"), (r"SOT-?23", "SOT-23"),
    (r"SOD-?123", "SOD-123"), (r"SOD-?323", "SOD-323"), (r"SOIC|\bSO-?\d|\bSO\b|SOP", "SOIC"),
    (r"PDIP|\bDIP|PLASTICDIP", "DIP"), (r"BGA", "BGA"), (r"TO-?220", "TO-220"),
]


def _clean(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    return re.sub(r"[®™©]", "", s).upper()


def package_family(text: str) -> str | None:
    """'LQFP48' -> 'LQFP', 'SOT-223 (DCY)' -> 'SOT-223', '8-Lead SOIC_N' -> 'SOIC'. None if unknown or two
    different families are named ('VFQFPN or UFQFPN' are both QFN, so that one is fine)."""
    t = _clean(text)
    found = set()
    for pat, fam in _PACKAGES:
        if re.search(pat, t):
            found.add(fam)
            t = re.sub(pat, " ", t)  # 'SOT-223' must not also count as 'SOT-23'
    return found.pop() if len(found) == 1 else None


def core_name(text: str) -> str | None:
    m = re.search(r"CORTEX\s*-?\s*(M\d+\+?)", _clean(text))
    if m:
        return f"Cortex-{m.group(1)}"
    m = re.search(r"RISC-?V", _clean(text))
    return "RISC-V" if m else None


# ---------------------------------------------------------------- result models


class Cite(BaseModel):
    mpn: str
    page: int
    as_printed: str


class Check(BaseModel):
    rule: str
    kind: Kind
    must: bool
    status: Status
    target: str | None  # shown value(s), e.g. "2-3.6 V"
    candidate: str | None
    note: str
    cites: list[Cite] = []


class Comparison(BaseModel):
    target_mpn: str
    candidate_mpn: str
    category: str
    verdict: Verdict
    score: float  # 0..1, for ordering; weights: must 2, other 1; pass 1, unknown 0.5 (0.25 on same-checks), worse/fail 0 (non-must worse: 0.5 x closeness)
    checks: list[Check]
    downgraded: bool = False  # a "no worse" spec (flash, RAM, current, dropout, ...) is proven worse
    differences: list[str]  # proven differences, worst first
    not_checked: list[str]  # unknowns + the pinout note


# ---------------------------------------------------------------- comparing


def _proven(spec: PartSpec, key: str) -> SpecValue | None:
    v = spec.values.get(key)
    if v is None or v.variant_ok is False:
        return None
    return v


def _show(v: SpecValue | None) -> str | None:
    if v is None:
        return None
    return v.text if v.unit == "text" else f"{v.value:g} {v.unit}".strip()


def _cites(spec: PartSpec, *vals: SpecValue | None) -> list[Cite]:
    return [Cite(mpn=spec.mpn, page=v.page, as_printed=v.as_printed) for v in vals if v is not None]


def _base(rule: Rule, target: str | None, candidate: str | None, cites: list[Cite]) -> dict:
    return {"rule": rule.name, "kind": rule.kind, "must": rule.must, "target": target, "candidate": candidate,
            "cites": cites}


def _why_unknown(spec: PartSpec, key: str) -> str:
    v = spec.values.get(key)
    if v is not None and v.variant_ok is False:
        return f"{spec.mpn}: value not tied to this part number"
    return f"{spec.mpn}: not found in datasheet"


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 + 0.005 * max(abs(a), abs(b))


def _check_same(rule: Rule, t: PartSpec, c: PartSpec) -> Check:
    key = rule.keys[0]
    tv, cv = _proven(t, key), _proven(c, key)
    base = _base(rule, _show(tv), _show(cv),
                 _cites(t, tv) + _cites(c, cv))
    if tv is None or cv is None:
        why = "; ".join(_why_unknown(s, key) for s, v in ((t, tv), (c, cv)) if v is None)
        return Check(status="unknown", note=f"{rule.label}: {why}", **base)
    if tv.unit == "text":
        norm = package_family if key == "package" else core_name if key == "core" else (lambda s: _clean(s).strip())
        a, b = norm(tv.text or ""), norm(cv.text or "")
        if a is None or b is None:
            return Check(status="unknown", note=f"{rule.label}: cannot read {tv.text!r} / {cv.text!r}", **base)
        same = a == b
    else:
        same = _close(tv.value or 0.0, cv.value or 0.0)
    if same:
        return Check(status="pass", note=f"{rule.label}: same", **base)
    return Check(status="fail", note=f"{rule.label} differs: {_show(tv)} vs {_show(cv)}", **base)


def _check_order(rule: Rule, t: PartSpec, c: PartSpec) -> Check:
    key = rule.keys[0]
    tv, cv = _proven(t, key), _proven(c, key)
    base = _base(rule, _show(tv), _show(cv),
                 _cites(t, tv) + _cites(c, cv))
    if tv is None or cv is None or tv.value is None or cv.value is None:
        why = "; ".join(_why_unknown(s, key) for s, v in ((t, tv), (c, cv)) if v is None) or "no number"
        return Check(status="unknown", note=f"{rule.label}: {why}", **base)
    if rule.kind == "at_least":
        ok = cv.value >= tv.value or _close(cv.value, tv.value)
    else:
        ok = cv.value <= tv.value or _close(cv.value, tv.value)
    word = "lower" if rule.kind == "at_least" else "higher"
    if ok:
        return Check(status="pass", note=f"{rule.label}: {_show(cv)} vs {_show(tv)}", **base)
    return Check(status="worse", note=f"{rule.label} {word}: {_show(cv)} vs {_show(tv)}", **base)


def _check_covers(rule: Rule, t: PartSpec, c: PartSpec) -> Check:
    lo, hi = rule.keys
    tlo, thi, clo, chi = _proven(t, lo), _proven(t, hi), _proven(c, lo), _proven(c, hi)
    unit = next((v.unit for v in (tlo, thi, clo, chi) if v), "")

    def show(a: SpecValue | None, b: SpecValue | None) -> str | None:
        if a is None and b is None:
            return None
        return f"{(f'{a.value:g}' if a else '?')} to {(f'{b.value:g}' if b else '?')} {unit}".rstrip()

    base = _base(rule, show(tlo, thi), show(clo, chi),
                 _cites(t, tlo, thi) + _cites(c, clo, chi))
    problems, unknown = [], []
    for side, tv, cv, ok in (("min", tlo, clo, lambda a, b: b <= a or _close(a, b)),
                             ("max", thi, chi, lambda a, b: b >= a or _close(a, b))):
        if tv is None or cv is None or tv.value is None or cv.value is None:
            unknown.append(side)
        elif not ok(tv.value, cv.value):
            problems.append(side)
    if problems:
        return Check(status="worse", note=f"{rule.label} narrower: {base['candidate']} vs {base['target']}", **base)
    if unknown:
        keys = [lo if s == "min" else hi for s in unknown]
        reasons = [_why_unknown(s, k) for k in keys for s, vv in
                   ((t, _proven(t, k)), (c, _proven(c, k))) if vv is None]
        why = "; ".join(dict.fromkeys(reasons))  # min and max often fail for the same reason
        return Check(status="unknown", note=f"{rule.label}: {why}", **base)
    return Check(status="pass", note=f"{rule.label}: covers ({base['candidate']} vs {base['target']})", **base)


def compare_specs(target: PartSpec, candidate: PartSpec) -> Comparison:
    if target.category != candidate.category:
        raise ValueError(f"different categories: {target.category} vs {candidate.category}")
    checks: list[Check] = []
    for rule in rules_for(target.category):
        if rule.kind == "same":
            checks.append(_check_same(rule, target, candidate))
        elif rule.kind == "covers":
            checks.append(_check_covers(rule, target, candidate))
        else:
            checks.append(_check_order(rule, target, candidate))

    hard_fail = any(ch.status == "fail" for ch in checks)
    any_worse = any(ch.status == "worse" for ch in checks)
    musts_proven = all(ch.status == "pass" for ch in checks if ch.must)
    verdict: Verdict = "not_compatible" if hard_fail else "drop_in" if musts_proven and not any_worse else "similar"

    weight = {True: 2.0, False: 1.0}
    points = {"pass": 1.0, "unknown": 0.5, "worse": 0.0, "fail": 0.0}

    def pts(ch: Check) -> float:
        if ch.status == "unknown" and ch.kind == "same":
            return 0.25  # an unproven identity check (voltage, package, pins, core) could be a mismatch
        if ch.status == "worse" and not ch.must and ch.kind in ("at_least", "at_most"):
            return 0.5 * closeness(ch)  # 72 vs 108 MHz is closer than 48 vs 108 MHz
        return points[ch.status]

    def closeness(ch: Check) -> float:
        vals = [v.value for v in (target.values.get(ch.rule), candidate.values.get(ch.rule)) if v and v.value]
        if len(vals) != 2 or min(vals) <= 0:
            return 0.0
        return min(vals) / max(vals)

    total = sum(weight[ch.must] for ch in checks)
    score = sum(weight[ch.must] * pts(ch) for ch in checks) / total if total else 0.0
    if hard_fail:
        score = min(score, 0.25)

    order = {"fail": 0, "worse": 1}
    diffs = sorted((ch for ch in checks if ch.status in order), key=lambda ch: (order[ch.status], not ch.must))
    return Comparison(
        target_mpn=target.mpn, candidate_mpn=candidate.mpn, category=target.category, verdict=verdict,
        score=round(score, 3), checks=checks,
        downgraded=any(ch.status == "worse" and ch.kind in ("at_least", "at_most") for ch in checks),
        differences=[("must-match: " if ch.must else "") + ch.note for ch in diffs],
        not_checked=[ch.note for ch in checks if ch.status == "unknown"] + [PINOUT_NOTE],
    )
