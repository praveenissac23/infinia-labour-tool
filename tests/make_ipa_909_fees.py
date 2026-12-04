"""A bill laid out like 909's IPA 09 (04/12/2026): the authorities sheet is "APP C " (name with a space at the end),
title PAYMENT TO AUTHORITIES, SN | Description | Invoice Reference | Amount; a "From Previous Bill" part and its
"Sub-Total claimed in Previous Bills" (row 10, =SUM(D6:D9)); the earlier bills' lines under "From Current Bill (IPA No
01)" / "(IPA No 07)" - all hidden (rows 5-27); one line of this bill on row 28 (Telecom fee 260.00); row 29
"Sub - Total from Current Bill" =SUM(D28). The cover's "Add: Payment paid to Authorities in Current Bill" reads D29.
    python3 tests/make_ipa_909_fees.py /tmp/claude-0/bills/ipa-909.xlsx"""
import sys, subprocess, os
from openpyxl import load_workbook
from openpyxl.styles import Border, Side, Font
out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/claude-0/bills/ipa-909.xlsx"
shown = len(sys.argv) > 2 and sys.argv[2] == "shown"      # "From Previous Bill" (6) and its sub-total (10) not hidden
subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "make_ipa_with_appab.py"), out], check=True, capture_output=True)
wb = load_workbook(out); th = Side(style="thin"); box = Border(left=th, right=th, top=th, bottom=th)
del wb["APP B"]
cv = wb["IPA"]
cv["A8"] = "Add: Payment paid to Authorities in Current Bill "; cv["B8"] = "='APP C '!D29"
b = wb.create_sheet("APP C ")
b["A2"], b["A3"] = "APPENDIX - C", "PAYMENT TO AUTHORITIES"
for col, t in zip("ABCD", ["SN", "Description", "Invoice Reference", "Amount"]):
    b[f"{col}4"] = t
b["B6"] = "From Previous Bill"
b["B10"], b["D10"] = "Sub-Total claimed in Previous Bills", "=SUM(D6:D9)"
b["B11"] = "From Current Bill (IPA No 01)"
for i, (d, ref, amt) in enumerate([("DM charges for Pool drawings", "202400727464 -Dated 30.12.2024", 146),
                                   ("DM Sand Transfer Permit fee", "202500049062 -Dated 23.01.2025", 230),
                                   ("DM Mobilization fee", "202400438397 -Dated 22.08.2024", 545)]):
    r = 12 + i
    b[f"A{r}"], b[f"B{r}"], b[f"C{r}"], b[f"D{r}"] = f"=MAX($A$10:A{r - 1})+1", d, ref, amt
b["B23"] = "From Current Bill (IPA No 07)"
b["A24"], b["B24"], b["C24"], b["D24"] = 1, "DM fees for Drawings revision for Lift", "202500615105 dtd 10.10.2025", 146
b["A25"], b["B25"], b["C25"], b["D25"] = 2, "DM fees for Drawings revision for Lift", "202500624328 dtd 14.10.2025", 146
# row 28: the empty line for this bill (the Telecom fee is typed on the bill)
b["B29"], b["D29"] = "Sub - Total from Current Bill", "=SUM(D28)"
b["B29"].font = Font(bold=True)
for r in range(4, 30):
    for col in "ABCD":
        b[f"{col}{r}"].border = box
    b[f"D{r}"].number_format = "#,##0.00"
for r in range(5, 28):
    b.row_dimensions[r].hidden = not (shown and r in (6, 10))
b.print_area = "A1:D29"
wb.save(out)
print("saved", out)
