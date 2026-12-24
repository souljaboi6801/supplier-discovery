"""Supplier Discovery: sign in, then search parts (Search page) or a BOM with quotes (BOM page)."""

import streamlit as st
from sdui import api as apimod
from sdui import screens, view

st.set_page_config(page_title="Supplier Discovery", page_icon="🔎", layout="wide")
st.title("🔎 Supplier Discovery")
st.caption("Live offers from Mouser, Digi-Key and element14, ranked for your quantity and deadline. "
           "You approve before any order link is shown; nothing is ordered here.")

cfg = screens.cfg()
gaps = screens.config.missing(cfg)
if gaps:
    st.error(f"Missing settings: {', '.join(gaps)} (environment, .streamlit/secrets.toml or .env).")
    st.stop()

a = screens.current_api()
if a is None:
    sign_in, sign_up = st.tabs(["Sign in", "Create account"])
    with sign_in, st.form("signin"):
        email = st.text_input("Email")
        pw = st.text_input("Password", type="password")
        if st.form_submit_button("Sign in", type="primary"):
            try:
                st.session_state.session = apimod.sign_in(cfg, email.strip(), pw)
                st.rerun()
            except apimod.ApiError as e:
                st.error(e.detail)
    with sign_up, st.form("signup"):
        email2 = st.text_input("Email", key="su-email")
        pw2 = st.text_input("Password (8+ characters)", type="password", key="su-pw")
        if st.form_submit_button("Create account"):
            try:
                st.success(apimod.sign_up(cfg, email2.strip(), pw2))
            except apimod.ApiError as e:
                st.error(e.detail)
    st.stop()

s = st.session_state.session
top = st.columns([4, 1])
top[0].write(f"Signed in as **{s.email}**")
if top[1].button("Sign out"):
    st.session_state.clear()
    st.rerun()
if not a.health():
    st.error(f"The agent API at {cfg['FASTAPI_URL']} is not reachable. Start it: "
             "`uv run uvicorn supplier_agent.api.main:app --loop asyncio:SelectorEventLoop`")
    st.stop()

st.page_link("pages/1_Search.py", label="Search parts (type a request)", icon="🔎")
st.page_link("pages/2_BOM_and_quotes.py", label="Upload a BOM (and supplier quotes)", icon="📄")

st.subheader("Your recent searches")
try:
    rows = a.list_searches()
except apimod.ApiError as e:
    st.error(e.detail)
    rows = []
if not rows:
    st.write("No searches yet.")
else:
    # options are ids (stable); the label carries the status, which changes after you approve
    labels = {r["search_id"]: view.history_label(r) for r in rows}
    pick = st.selectbox("Open a search", list(labels), index=None, placeholder="Choose…",
                        format_func=lambda sid: labels.get(sid, sid), key="history-pick")
    if pick:
        screens.show_search(a, pick)
