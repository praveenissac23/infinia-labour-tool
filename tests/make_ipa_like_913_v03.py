"""913-like bill with a V03 sheet as the live one has it (19/12/2026): title rows, SL. NO. / ITEM DESCRIPTION / QTY /
UNIT / UNIT RATE / AMOUNT IN AED / Percentage of Work Done (Previous / Current / Total %) / Total Work Done, a heading
row, sub-headings, lines (amount = qty x rate), Total / Discount / GRAND TOTAL rows; the Summary links each Cost
Proposal Log line and V03's GRAND TOTAL, REVISED CONTRACT VALUE sums them; the cover's total due works from it.
    python3 tests/make_ipa_like_913_v03.py /tmp/claude-0/bills/913-v03.xlsx"""
import sys
from openpyxl import Workbook
from openpyxl.styles import Font, Border, Side
out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/claude-0/bills/913-v03.xlsx"
wb = Workbook(); th = Side(style="thin"); box = Border(left=th, right=th, top=th, bottom=th); B = Font(bold=True, name="Times New Roman", size=12)
BU = Font(bold=True, underline="single", name="Times New Roman", size=12); N = Font(name="Times New Roman", size=12)
cv = wb.active; cv.title = "IPA"
cv["A1"] = "INTERIM PAYMENT APPLICATION"; cv["A3"] = "Interim Bill No"; cv["B3"] = 12; cv["A4"] = "Issue Date"; cv["B4"] = "19.12.2026"
cv["A6"] = "Total Value of Work done"; cv["B6"] = "=Summary!I40"
cv["A7"] = "Less Previous Progressive Payments"; cv["B7"] = -100000
cv["A8"] = "Add. 5% Tax Payment"; cv["B8"] = "=SUM(B6:B7)*0.05"
cv["A10"] = "Total Amount due for Payment"; cv["B10"] = "=ROUND(SUM(B6:B9),0)"
cp = wb.create_sheet("Cost Proposal Log")
cp["A3"] = "COST PRPOSAL LOG"
heads = ["SL. NO.", "ITEM DESCRIPTION", "QTY", "UNIT", "UNIT RATE", "AMOUNT IN AED", "Percentage of Work Done", "", "", "Total Work Done"]
for i, t in enumerate(heads):
    if t:
        cp.cell(4, i + 1, t)
for col, t in zip("GHIJKL", ["Previous %", "Current %", "Total %", "Previous", "Current", "Total"]):
    cp[f"{col}5"] = t
items = [(6, "I", "COST PROPOSAL - 01", 7, "Redesign fees", 85000, 1, 1), (8, "II", "COST PROPOSAL - 02", 9, "Soil Re-investigation", 4000, 1, 1),
         (10, "III", "COST PROPOSAL - 03", 11, "Interior design Works", 50000, 0.5, 0.5)]
for hr, rn, hd, lr, desc, amt, pv, tv in items:
    cp[f"A{hr}"], cp[f"B{hr}"] = rn, hd; cp[f"B{hr}"].font = B
    cp[f"A{lr}"], cp[f"B{lr}"], cp[f"C{lr}"], cp[f"D{lr}"], cp[f"E{lr}"], cp[f"F{lr}"] = 1, desc, 1, "Item", "LS", amt
    cp[f"G{lr}"], cp[f"H{lr}"], cp[f"I{lr}"] = pv, f"=I{lr}-G{lr}", tv
    cp[f"J{lr}"], cp[f"K{lr}"], cp[f"L{lr}"] = f"=F{lr}*G{lr}", f"=F{lr}*H{lr}", f"=J{lr}+K{lr}"
for r in range(4, 13):
    for col in "ABCDEFGHIJKL":
        cp[f"{col}{r}"].border = box
# ---- V03 as live: rows 6-44 content, 45 Total, 46 Discount, 47 GRAND TOTAL
v = wb.create_sheet("V03")
v["A2"] = "PROJECT NAME: PROPOSED (B+G+1+R) RESIDENTIAL VILLA ON PLOT NO. 347-3106 (WS-25) AT SOBHA HARTLAND, DUBAI, UAE."
v["A3"] = "V03: Variation for Price increase in Concrete & Block Work"
for i, t in enumerate(["SL. NO.", "ITEM DESCRIPTION", "QTY", "UNIT", "UNIT RATE", "AMOUNT IN AED", "Percentage of Work Done", "", "", "Total Work Done"]):
    if t:
        v.cell(4, i + 1, t)
for col, t in zip("GHIJKL", ["Previous\n%", "Current\n%", "Total\n%", "Previous", "Current", "Total"]):
    v[f"{col}5"] = t
v["B6"] = "Variation attributable to increased material costs"; v["B6"].font = B
plan = [(7, "h", "Blinding Works : C20")] + [(8, "l", "PCC/ Blinding Works")] + [(9, "h", "Reinforced Concrete Works - Substructure")] + \
       [(r, "l", f"Sub item {r}") for r in range(10, 17)] + [(17, "h", "Substructure Waterproofing Works"), (18, "l", "2 layers of 4mm SBS membrane"),
        (19, "h", "Reinforced Concrete Works - Superstructure")] + [(r, "l", f"Super item {r}") for r in range(20, 31)] + \
       [(31, "h", "PT Works"), (32, "l", "Post Tensioning work"), (33, "h", "Block Works")] + [(r, "l", f"Block {r}") for r in range(34, 40)] + \
       [(40, "h", "Plastering Works"), (41, "l", "Internal Plastering"), (42, "l", "External Plastering"), (43, "h", "Thermal & Moisture Protection"), (44, "l", "Roof Combo System")]
n = 0
for r, k, d in plan:
    v[f"B{r}"] = d
    if k == "h":
        v[f"B{r}"].font = BU
        continue
    n += 1
    v[f"A{r}"], v[f"C{r}"], v[f"D{r}"], v[f"E{r}"] = n, 10, "m3", 298 + r
    v[f"F{r}"] = f"=C{r}*E{r}"
    v[f"G{r}"], v[f"H{r}"], v[f"I{r}"] = (1 if r < 20 else 0), f"=I{r}-G{r}", (1 if r < 20 else 0.3)
    v[f"J{r}"], v[f"K{r}"], v[f"L{r}"] = f"=F{r}*G{r}", f"=F{r}*H{r}", f"=J{r}+K{r}"
v["B45"] = "Total"; v["B45"].font = B
v["F45"], v["G45"], v["H45"], v["I45"] = "=SUM(F6:F44)", "=J45/F45", "=K45/F45", "=L45/F45"
v["J45"], v["K45"], v["L45"] = "=SUM(J6:J44)", "=SUM(K6:K44)", "=SUM(L6:L44)"
v["B46"] = "Discount"; v["F46"] = -2000; v["G46"], v["H46"], v["I46"] = "=G45", "=H45", "=I45"
v["J46"], v["K46"], v["L46"] = "=F46*G46", "=F46*H46", "=F46*I46"
v["B47"] = "GRAND TOTAL "; v["B47"].font = B
v["F47"], v["G47"], v["H47"], v["I47"] = "=SUM(F45:F46)", "=J47/F47", "=K47/F47", "=L47/F47"
v["J47"], v["K47"], v["L47"] = "=SUM(J45:J46)", "=SUM(K45:K46)", "=SUM(L45:L46)"
for r in range(4, 48):
    for col in "ABCDEFGHIJKL":
        v[f"{col}{r}"].border = box
        if not v[f"{col}{r}"].font.b:
            v[f"{col}{r}"].font = N
for r in range(6, 48):
    for col in "FJKL":
        v[f"{col}{r}"].number_format = "#,##0.00"
    for col in "GHI":
        v[f"{col}{r}"].number_format = "0.00%"
# ---- Summary: cost proposals line by line, V03 by its GRAND TOTAL, REVISED CONTRACT VALUE over them
sm = wb.create_sheet("Summary")
sm["A2"] = "SUMMARY"
for col, t in zip("ABCDEFGHI", ["SL. NO.", "DESCRIPTION", "AMOUNT", "Previous %", "Current %", "Total %", "Previous", "Current", "Total"]):
    sm[f"{col}3"] = t
sm["A4"], sm["B4"], sm["C4"], sm["G4"], sm["I4"] = "I", "MC SCOPE", 500000, 250000, 250000
row = 5
for k, (hr, rn, hd, lr, desc, amt, pv, tv) in enumerate(items):
    sm[f"A{row}"] = ["II", "III", "IV"][k]; sm[f"B{row}"] = f"='Cost Proposal Log'!B{hr}"; sm[f"B{row}"].font = B
    row += 1
    sm[f"A{row}"] = "A"; sm[f"B{row}"] = f"='Cost Proposal Log'!B{lr}"; sm[f"C{row}"] = f"='Cost Proposal Log'!F{lr}"
    for a, b in zip("DEFGHI", "GHIJKL"):
        sm[f"{a}{row}"] = f"='Cost Proposal Log'!{b}{lr}"
    row += 1
sm["A11"], sm["B11"] = "V", "VARIATION ORDER - 03"; sm["B11"].font = B
sm["A12"], sm["B12"] = "A", "Variation attributable to increased material costs"
for a, b in zip("CDEFGHI", "FGHIJKL"):
    sm[f"{a}12"] = f"='V03'!{b}47"
sm["B40"] = "REVISED CONTRACT VALUE"
for a in "CGHI":
    sm[f"{a}40"] = f"=SUM({a}4:{a}12)"
for r in range(3, 13):
    for col in "ABCDEFGHI":
        sm[f"{col}{r}"].border = box
wb.move_sheet("Summary", offset=-2)                   # IPA, Summary, Cost Proposal Log, V03 - as live
hid = wb.create_sheet("Dewatering works log"); hid["A1"] = "log"; hid.sheet_state = "hidden"   # a hidden sheet after V03, as live
wb.save(out)
