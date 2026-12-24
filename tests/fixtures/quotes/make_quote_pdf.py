"""Regenerates tests/fixtures/quotes/acme_quote.pdf: a made-up supplier quote with a table (no real company)."""

from pathlib import Path

from fpdf import FPDF

pdf = FPDF()
pdf.add_page()
pdf.set_font("Helvetica", size=11)
for line in ["QUOTATION Q-2026-1187", "Supplier: Acme Components Pvt Ltd", "Date: 2026-12-20",
             "Valid until: 2027-01-31", "All prices in INR, excl. GST"]:
    pdf.cell(0, 7, line, new_x="LMARGIN", new_y="NEXT")
pdf.ln(4)
rows = [["Part No", "Make", "Qty", "Unit Price", "MOQ", "Lead Time"],
        ["STM32F103C8T6", "STMicroelectronics", "1000", "182.50", "500", "6-8 weeks"],
        ["STM32F103C8T6", "STMicroelectronics", "5000", "171.00", "500", "6-8 weeks"],
        ["NE555P", "Texas Instruments", "500", "9.80", "100", "Ex-stock"]]
with pdf.table() as table:
    for r in rows:
        tr = table.row()
        for c in r:
            tr.cell(c)
out = Path(__file__).with_name("acme_quote.pdf")
pdf.output(str(out))
print(out)
