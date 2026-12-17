from datetime import date

from supplier_agent.graph.nodes.parse import (
    ParsedItem,
    ParsedRequest,
    quantities_in,
    validate_parsed,
)

TODAY = date(2026, 12, 17)


def parsed(*items, deadline=None) -> ParsedRequest:
    return ParsedRequest(items=[ParsedItem(mpn=m, qty=q, manufacturer=mf) for m, q, mf in items], deadline=deadline)


def test_quantities_in():
    assert quantities_in("need 1,000 of X and 2.5k of Y, 3K of Z, 10 pcs, 25x") >= {1000, 2500, 3000, 10, 25}
    assert 103 not in quantities_in("STM32F103C8T6")  # digits inside an MPN are not quantities


def test_valid_request_passes():
    text = "Need 100 STM32F103C8T6 from STMicroelectronics and 2k NE555P by 2027-01-31"
    req, notes = validate_parsed(
        text,
        parsed(("STM32F103C8T6", 100, "STMicroelectronics"), ("NE555P", 2000, None), deadline="2027-01-31"),
        TODAY,
    )
    assert notes == []
    assert [(i.mpn, i.qty, i.manufacturer) for i in req.items] == [
        ("STM32F103C8T6", 100, "STMicroelectronics"),
        ("NE555P", 2000, None),
    ]
    assert req.deadline == date(2027, 1, 31)


def test_invented_values_are_dropped():
    text = "Need 100 NE555P"
    req, notes = validate_parsed(
        text,
        parsed(("NE555P", 100, "Texas Instruments"), ("LM358DR", 100, None), ("NE555P", 500, None)),
        TODAY,
    )
    assert [(i.mpn, i.qty, i.manufacturer) for i in req.items] == [("NE555P", 100, None)]
    joined = " | ".join(notes)
    assert "Ignored manufacturer 'Texas Instruments'" in joined
    assert "Dropped part 'LM358DR'" in joined
    assert "quantity 500 is not in your message" in joined


def test_mpn_match_ignores_case_and_spaces():
    req, _ = validate_parsed("need 5 of stm32f103 c8t6", parsed(("STM32F103C8T6", 5, None)), TODAY)
    assert req.items[0].mpn == "STM32F103C8T6"


def test_bad_deadlines_ignored():
    for d in ("2020-01-01", "2035-01-01", "next week"):
        req, notes = validate_parsed("10 NE555P", parsed(("NE555P", 10, None), deadline=d), TODAY)
        assert req.deadline is None and notes


def test_nothing_valid_returns_none():
    req, notes = validate_parsed("hello", parsed(("NE555P", 10, None)), TODAY)
    assert req is None and "No valid part number" in notes[-1]
