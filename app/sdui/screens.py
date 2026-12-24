"""Streamlit pieces shared by the pages: login gate and the search result / review / order screen."""

from __future__ import annotations

import time
from typing import Any

import streamlit as st

from sdui import api as apimod
from sdui import config, view

POLL_S = 2.0


def cfg() -> dict[str, str]:
    if "cfg" not in st.session_state:
        st.session_state.cfg = config.load()
    return st.session_state.cfg


def current_api() -> apimod.Api | None:
    s: apimod.Session | None = st.session_state.get("session")
    if s is None:
        return None
    if s.expired():
        try:
            s = apimod.refresh(cfg(), s)
            st.session_state.session = s
        except apimod.ApiError:
            st.session_state.pop("session", None)
            return None
    return apimod.Api(cfg()["FASTAPI_URL"], s.access_token)


def require_login() -> apimod.Api:
    gaps = config.missing(cfg())
    if gaps:
        st.error(f"Missing settings: {', '.join(gaps)} (environment, .streamlit/secrets.toml or .env).")
        st.stop()
    a = current_api()
    if a is None:
        st.info("Please sign in on the Home page first (sidebar).")
        st.stop()
    return a


def _offers_table(result: dict[str, Any]) -> None:
    rows = view.offer_rows(result)
    if rows:
        st.dataframe(rows, hide_index=True, width="stretch")
    else:
        st.write("No offers found.")
    for e in result.get("errors", []):
        st.warning(e)


def _alternatives(alts: list[dict[str, Any]], index: int) -> None:
    mine = [a for a in alts if a["item_index"] == index]
    if not mine:
        return
    st.markdown("**Checked alternatives** (used only if you pick one below; pin functions not checked)")
    for a in mine:
        c = a["candidate"]
        with st.expander(f"{c['mpn']} — {a.get('verdict_label', c['verdict'])}"):
            st.write(c.get("headline", ""))
            for d in c.get("differences", []):
                st.markdown(f"- {d}")
            if c.get("explanation"):
                st.markdown("*Datasheet points (each checked against the cited page):*")
                for p in c["explanation"]:
                    st.markdown(f"- {p}")
            _offers_table(a["result"])


def show_search(a: apimod.Api, sid: str) -> None:
    try:
        data = a.get_search(sid)
    except apimod.ApiError as e:
        st.error(e.detail)
        return
    status = data["status"]
    st.subheader(f"Search {sid[:8]} — {view.STATUS.get(status, status)}")
    if status not in view.DONE:
        with st.status("Searching distributors…", expanded=True):
            for p in data.get("progress", [])[-8:]:
                st.write(p)
        time.sleep(POLL_S)
        st.rerun()

    for n in [*data.get("notes", []), *data.get("research_notes", []), *data.get("alt_notes", [])]:
        st.caption(n)
    for v in data.get("violations", []):
        st.warning(f"Removed by the number check: {v}")
    st.caption(data.get("price_note", ""))

    results, alts = data.get("results", []), data.get("alternatives", [])
    picked: dict[int, str | None] = {}
    for i, res in enumerate(results):
        item = res["item"]
        st.markdown(f"### Line {i + 1}: {item['mpn']} × {item['qty']}")
        _offers_table(res)
        _alternatives(alts, i)
        if data.get("awaiting_review"):
            opts = view.choices(i, res, alts)
            label = st.radio("Choose", [o[0] for o in opts], key=f"pick-{sid}-{i}", index=0)
            picked[i] = dict(opts)[label]

    if data.get("awaiting_review"):
        st.divider()
        st.markdown("**Your decision.** Order links and exports appear only after you approve.")
        c1, c2 = st.columns(2)
        if c1.button("Approve", type="primary", key=f"approve-{sid}"):
            _decide(a, sid, "approve", view.selections(picked))
        if c2.button("Reject", key=f"reject-{sid}"):
            _decide(a, sid, "reject", {})

    if status == "approved":
        st.success("Approved. Order on each distributor's own site; nothing has been ordered.")
        st.dataframe(view.link_rows(data.get("order_links", [])), hide_index=True, width="stretch",
                     column_config={"Order here": st.column_config.LinkColumn("Order here")})
        summary = data.get("order_summary") or {}
        if summary:
            st.metric("Grand total (INR)", view.inr(summary.get("grand_total_inr")),
                      help=summary.get("grand_total_label"))
            for u in summary.get("unfilled", []):
                st.warning(f"Not filled: line {u['item_index'] + 1} {u['mpn']} × {u['qty']} — {u['reason'][:200]}")
        d1, d2 = st.columns(2)
        for col, fmt, mime in ((d1, "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                               (d2, "csv", "text/csv")):
            try:
                col.download_button(f"Download {fmt.upper()}", a.export(sid, fmt), f"order-{sid[:8]}.{fmt}", mime,
                                    key=f"dl-{fmt}-{sid}")
            except apimod.ApiError as e:
                col.error(e.detail)


def _decide(a: apimod.Api, sid: str, action: str, sel: dict[int, str]) -> None:
    try:
        a.review(sid, action, sel)
    except apimod.ApiError as e:
        st.error(e.detail)
        return
    st.rerun()
