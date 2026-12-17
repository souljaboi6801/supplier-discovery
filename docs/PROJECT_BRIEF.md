# Project Brief — Supplier Discovery Agent

## Problem
Engineers buying electronic components check several distributor websites one part at a time, work out the price at their quantity, check stock against their deadline, and look for substitutes when parts are out of stock. For a BOM of 30–100 parts this takes hours.

## Solution
An agent that does this in one run:
1. Understands the request ("500 × STM32F103C8T6, needed in 3 weeks, India") or an uploaded BOM.
2. Fetches live offers from authorized distributors in parallel (Mouser, Digi-Key, element14).
3. Normalises currency and price breaks, then ranks by total cost at quantity, stock, lead time vs deadline, and authorized status.
4. If no supplier can deliver, suggests alternative parts using agentic RAG over datasheets, with page citations, and checks their stock too.
5. Pauses for the user's approval.
6. Exports the list and links to each distributor to order.

## Why two approaches
| Job | Approach | Reason |
|---|---|---|
| Price, stock, lead time | Live API search in a LangGraph workflow | Changes constantly; must be live |
| Alternative parts | Agentic RAG over datasheets | Static documents that need reading and comparing |

## Data sources
- **Tier 1 – Distributor APIs:** Mouser Search, Digi-Key Product Information v4, element14 Product Search. (Nexar optional.)
- **Tier 2 – Product pages:** JSON-LD → BeautifulSoup → LLM extraction fallback. Respect robots.txt.
- **Tier 3 – User files:** BOMs and supplier quotes (CSV, Excel, PDF).
- **Tier 4 – Tavily:** last resort, only to discover URLs for Tier 2.
- **Datasheets:** URLs from distributor API results or manufacturer sites (st.com, gigadevice.com). Start with STM32F1 + GD32F1, ~10 PDFs.

## Scope
**In:** single-part search, BOM search, ranking, alternatives, human review, CSV/Excel export, order links, evals.
**Out:** placing orders, payments, storing payment details, scraping sites that forbid it.

## Success criteria (measure, then put on the resume)
- Part-match accuracy on a 30-part test set
- 0 invented values across all eval runs
- Known alternative in top 3 for ≥ X of 15 test parts
- Time per BOM vs manual (estimate with a stopwatch)

## Resume line (fill in real numbers)
Built a LangGraph agent that compares live offers for electronic components across Mouser, Digi-Key and element14 APIs, with human approval and agentic RAG over datasheets to suggest alternatives; [X]% part-match accuracy on a 30-part test set and 0 invented values in [N] runs.
