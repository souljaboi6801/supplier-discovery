"""Type a request: parts, quantities and a deadline in plain words."""

import streamlit as st
from sdui import api as apimod
from sdui import screens

st.set_page_config(page_title="Search parts", page_icon="🔎", layout="wide")
st.title("🔎 Search parts")
a = screens.require_login()

with st.form("search"):
    q = st.text_area("What do you need?", placeholder="need 100 STM32F103C8T6 and 500 NE555P by 2027-01-31",
                     max_chars=4000)
    duty = st.number_input("Your import duty estimate % (optional, shown as an estimate only)", 0.0, 100.0, 0.0,
                           step=1.0)
    go = st.form_submit_button("Search", type="primary")
if go:
    if not q.strip():
        st.warning("Type the parts you need.")
    else:
        try:
            st.session_state.search_id = a.start_search(q.strip(), duty or None)
        except apimod.ApiError as e:
            st.error(e.detail)

if st.session_state.get("search_id"):
    screens.show_search(a, st.session_state.search_id)
