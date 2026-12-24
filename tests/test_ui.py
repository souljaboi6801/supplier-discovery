"""Streamlit UI helpers: only public settings, calls go to FastAPI with the user's token, no numbers computed."""

import sys
from pathlib import Path

import httpx
import pytest

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

from sdui import api as apimod
from sdui import config, view


def test_config_reads_only_public_names(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("SUPABASE_URL=https://x.supabase.co\nSUPABASE_ANON_KEY=anon\nSUPABASE_SERVICE_KEY=secret\n"
                   "GROQ_API_KEY=g\nFASTAPI_URL=http://api:8000/\n", encoding="utf-8")
    for n in config.NAMES:
        monkeypatch.delenv(n, raising=False)
    cfg = config.load(env)
    assert cfg == {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_ANON_KEY": "anon", "FASTAPI_URL": "http://api:8000"}
    assert "secret" not in str(cfg)  # rule 6: the service key never enters the UI
    assert config.missing({"FASTAPI_URL": "x"}) == ["SUPABASE_URL", "SUPABASE_ANON_KEY"]


def test_sign_in_and_api_calls_carry_the_users_token():
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        if req.url.path == "/auth/v1/token":
            if b"bad" in req.content:
                return httpx.Response(400, json={"error_description": "Invalid login credentials"})
            return httpx.Response(200, json={"access_token": "jwt-1", "refresh_token": "r", "expires_in": 3600,
                                             "user": {"email": "a@example.com"}})
        if req.url.path == "/review/s1":
            return httpx.Response(422, json={"detail": ["Item 0: no offer 'x'"]})
        return httpx.Response(202, json={"search_id": "s1", "status": "queued"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = {"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_ANON_KEY": "anon", "FASTAPI_URL": "http://api"}
    s = apimod.sign_in(cfg, "a@example.com", "pw", http)
    assert s.access_token == "jwt-1" and s.email == "a@example.com" and not s.expired()
    assert seen[0].headers["apikey"] == "anon"
    with pytest.raises(apimod.ApiError, match="Invalid login credentials"):
        apimod.sign_in(cfg, "a@example.com", "bad", http)
    api = apimod.Api("http://api", s.access_token, http)
    assert api.start_search("need 10 NE555P", 10) == "s1"
    assert seen[-1].headers["Authorization"] == "Bearer jwt-1" and b'"import_duty_pct":10' in seen[-1].content
    with pytest.raises(apimod.ApiError, match="no offer"):
        api.review("s1", "approve", {0: "x"})
    assert b'"0":"x"' in seen[-1].content


def offer(oid, rank, total, eligible=True, supplier="Digi-Key"):
    return {"offer_id": oid, "rank": rank, "eligible": eligible, "order_qty": 10, "reasons": [],
            "price_basis": "excl. GST", "delivery_label": None, "latest_arrival": None, "earliest_arrival": None,
            "record": {"supplier_name": supplier, "distributor_type": "authorized", "total_inr_at_qty": total,
                       "unit_price_at_qty": "1.00", "price_breaks": [{"currency": "INR"}], "stock_qty": 5,
                       "source_name": "digikey", "source_tier": 1}}


def test_choices_default_is_best_and_alternatives_need_a_pick():
    res = {"offers": [offer("dk:1", 1, "100.00"), offer("e14:2", 2, "120.00", supplier="element14"),
                      offer("m:3", None, "90.00", eligible=False)]}
    alts = [{"item_index": 0, "candidate": {"mpn": "NE555N", "verdict": "drop_in"},
             "result": {"offers": [offer("alt:NE555N:dk:9", 1, "80.00")]}},
            {"item_index": 1, "candidate": {"mpn": "X", "verdict": "similar"}, "result": {"offers": []}}]
    opts = view.choices(0, res, alts)
    assert opts[0][1] is None and opts[0][0].startswith("Best offer: #1 Digi-Key — ₹100.00")
    assert [o[1] for o in opts] == [None, "e14:2", "alt:NE555N:dk:9"]  # ineligible offers are not choosable
    assert opts[-1][0].startswith("ALTERNATIVE NE555N (drop-in)")
    assert view.selections({0: None, 1: "e14:2"}) == {1: "e14:2"}
    empty = view.choices(1, {"offers": []}, alts)
    assert empty == [("No deliverable offer: leave this line unfilled", None)]


def test_rows_copy_numbers_as_given():
    row = view.offer_row(offer("dk:1", 1, "1234.5"))
    assert row["Total (INR)"] == "₹1,234.50" and row["Unit price"] == "1.00 INR" and row["Delivery"] == "not stated"
    links = view.link_rows([{"item_index": 0, "mpn": "NE555N", "alternative_for": "NE555P",
                             "alternative_verdict": "drop_in", "supplier": "Digi-Key", "order_qty": 10,
                             "total_inr": "80.00", "price_basis": "excl. GST", "delivery": None,
                             "url": "https://www.digikey.in/x"}])
    assert links[0]["MPN"] == "NE555N (alternative for NE555P, drop_in)" and links[0]["Order here"].startswith("https")


def test_pages_render_signed_out(monkeypatch):
    st_testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon")
    at = st_testing.AppTest.from_file(str(APP / "Home.py"), default_timeout=30).run()
    assert not at.exception
    assert [t.label for t in at.tabs] == ["Sign in", "Create account"]
    page = st_testing.AppTest.from_file(str(APP / "pages" / "1_Search.py"), default_timeout=30).run()
    assert not page.exception and "sign in" in page.info[0].value.lower()


def test_review_then_approve_keeps_the_search_open(monkeypatch):
    st_testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon")
    state = {"status": "awaiting_review", "sent": None}
    res = {"item": {"mpn": "NE555P", "qty": 10}, "offers": [offer("dk:1", 1, "100.00")], "errors": []}

    def get_search(self, sid):
        done = state["status"] == "approved"
        return {"status": state["status"], "awaiting_review": not done, "results": [res], "alternatives": [],
                "notes": [], "progress": [], "price_note": "excl. GST",
                "order_links": [{"item_index": 0, "mpn": "NE555P", "supplier": "Digi-Key", "order_qty": 10,
                                 "total_inr": "100.00", "price_basis": "excl. GST", "url": "https://www.digikey.in/x"}]
                if done else [],
                "order_summary": {"grand_total_inr": "100.00", "unfilled": []} if done else {}}

    def review(self, sid, action, selections=None):
        state.update(status="approved", sent=(action, selections))
        return {}

    monkeypatch.setattr(apimod.Api, "health", lambda self: True)
    monkeypatch.setattr(apimod.Api, "list_searches", lambda self: [
        {"search_id": "s1", "status": state["status"], "items": ["NE555P"], "created_at": "2026-12-24T10:00"}])
    monkeypatch.setattr(apimod.Api, "get_search", get_search)
    monkeypatch.setattr(apimod.Api, "review", review)
    monkeypatch.setattr(apimod.Api, "export", lambda self, sid, fmt: b"x")
    at = st_testing.AppTest.from_file(str(APP / "Home.py"), default_timeout=30)
    at.session_state["session"] = apimod.Session("jwt", "r", 9e12, "a@example.com")
    at.run()
    at.selectbox(key="history-pick").select_index(0).run()
    assert not at.exception and not at.get("download_button")  # no export before approval
    at.button(key="approve-s1").click().run()
    assert state["sent"] == ("approve", {})  # default pick = best offer, sent as no override
    assert not at.exception and at.success and len(at.get("download_button")) == 2
