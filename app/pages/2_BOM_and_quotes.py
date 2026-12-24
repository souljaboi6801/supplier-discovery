"""Upload a BOM (CSV/Excel) and, optionally, supplier quotes (CSV/Excel/PDF) to compare with distributor offers."""

from datetime import date

import streamlit as st
from sdui import api as apimod
from sdui import screens

st.set_page_config(page_title="BOM and quotes", page_icon="📄", layout="wide")
st.title("📄 BOM and supplier quotes")
a = screens.require_login()

with st.form("bom"):
    bom = st.file_uploader("BOM (.csv or .xlsx) with MPN and Qty columns", type=["csv", "xlsx"])
    quotes = st.file_uploader("Supplier quotes (optional: .csv, .xlsx, .pdf with a table)", type=["csv", "xlsx", "pdf"],
                              accept_multiple_files=True)
    c1, c2, c3 = st.columns(3)
    deadline = c1.date_input("Deadline (optional)", value=None, min_value=date.today())
    currency = c2.selectbox("Quote currency if a quote does not state it", ["", "INR", "USD", "EUR", "GBP"])
    duty = c3.number_input("Import duty estimate % (optional)", 0.0, 100.0, 0.0, step=1.0)
    authorized = st.checkbox("The quoting sellers are authorized distributors (your own statement)")
    go = st.form_submit_button("Search", type="primary")
if go:
    if bom is None:
        st.warning("Choose a BOM file.")
    else:
        try:
            out = a.start_bom((bom.name, bom.getvalue()), [(q.name, q.getvalue()) for q in quotes or []],
                              deadline.isoformat() if deadline else None, duty or None, currency or None, authorized)
            st.session_state.bom_search_id = out["search_id"]
            st.success(f"{out['lines']} BOM lines, {out.get('quote_lines', 0)} quote lines read.")
            for p in [*out.get("skipped_rows", []), *out.get("quote_skipped_rows", [])]:
                st.caption(f"skipped {p}")
        except apimod.ApiError as e:
            st.error(e.detail)

if st.session_state.get("bom_search_id"):
    screens.show_search(a, st.session_state.bom_search_id)
