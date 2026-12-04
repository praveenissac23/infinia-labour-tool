"""A VO file shaped like 908's "908_-V03-_Additional_works_R5" (04/12/2026): a VOR cover sheet (VOR-03), the BOQ
sheet (VO-03: Sl. No | Item Description | Qty | Unit | Rate | Amount, then the QS's working columns H-J), and the
internal sheets SD and MS. 21 items, one "Absorbed" (item 9, rate 7,500), item 4 = 26.783 m2 x 156, a group "15 Staff"
with a / b / c under it, descriptions over two lines with "Location: ...", GRAND TOTAL 97,585.65.
    python3 tests/make_vo_908.py /tmp/claude-0/bills/908-V03-R5.xlsx [913]   (913: the reference says project 913)"""
import sys
import openpyxl
out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/claude-0/bills/908-V03-R5.xlsx"
proj = sys.argv[2] if len(sys.argv) > 2 else "908"
r6 = len(sys.argv) > 3 and sys.argv[3] == "r6"       # the next revision: item 2 re-priced, 18 dropped, 20 new
NO = sys.argv[3][2:].zfill(2) if len(sys.argv) > 3 and sys.argv[3].startswith("vo") else "03"   # vo5: the same items as VO-05
summ = len(sys.argv) > 3 and sys.argv[3] == "summary"  # with a Summary sheet of the BOQ beside it
wb = openpyxl.Workbook()
c = wb.active; c.title = f"VOR-{NO}"
c["B2"] = "VARIATION ORDER REQUEST"
c["B4"], c["D4"] = "Project", "Proposed (G+1+R) Residential Villa on Plot No. 3471008 (VE-223)"
c["B5"], c["D5"] = "VO No.", NO
c["B6"], c["D6"] = "Ref", f"IC/{proj}/VOR-{NO}/26"
c["B7"], c["D7"] = "Date", "21/10/2026"
c["B8"], c["D8"] = "Subject", "VARIATION FOR ADDITIONAL WORK"
c["B10"], c["D10"] = "Total cost (excl. VAT)", 97585.65
c["B11"], c["D11"] = "EOT", "90 days"
b = wb.create_sheet(f"VO-{NO}")
b["A1"] = "ADDITIONAL WORKS"
for col, t in zip("ABCDEFGHIJ", ["Sl. No.", "Item Description", "Qty", "Unit", "Rate (AED)", "Amount (AED)", "", "Cost", "Factor", "Analysis"]):
    b[f"{col}3"] = t
items = [  # sl, desc, qty, unit, rate, amount
    ("1", "Demolition of existing boundary wall coping\nLocation: Front boundary", 1, "LS", 3500, None),
    ("2", "Removal of debris off site", 1, "LS", 1800, None),
    ("3", "Additional 200mm blockwork to garden wall\nLocation: Rear garden", 42.5, "m2", 135, None),
    ("4", "Cement plaster to new blockwork both faces\nLocation: Rear garden", 26.783, "m2", 156, None),
    ("5", "Paint to external walls - 2 coats emulsion", 85, "m2", 28, None),
    ("6", "Additional stair nosing in granite", 14, "nos", 210, None),
    ("7", "Relocation of DB and associated wiring", 1, "LS", 4250, None),
    ("8", "Additional power points (13A twin)", 12, "nos", 340, None),
    ("9", "Bituminous waterproofing to planter boxes", 1, "LS", 7500, "Absorbed"),
    ("10", "Additional drainage gully with connection", 3, "nos", 1150, None),
    ("11", "Modification of irrigation line", 1, "LS", 2600, None),
    ("12", "Supply & fix of aluminium louvres\nLocation: Roof plant area", 18.4, "m2", 720, None),
    ("13", "Structural steel support for louvres", 640, "kg", 9.5, None),
    ("14", "Testing & commissioning of added works", 1, "LS", 1500, None),
]
if r6:
    items[1] = ("2", "Removal of debris off site", 1, "LS", 1950, None)
r = 4
for sl, d, q, u, rt, amt in items:
    first, *rest = d.split("\n")
    b[f"A{r}"], b[f"B{r}"], b[f"C{r}"], b[f"D{r}"], b[f"E{r}"] = int(sl), first, q, u, rt
    b[f"F{r}"] = amt if amt else round(q * rt, 6)
    b[f"H{r}"], b[f"I{r}"], b[f"J{r}"] = round(q * rt * 0.7, 2), 1.3, "internal"
    r += 1
    for t in rest:                                    # the description carries on, no number
        b[f"B{r}"] = t; r += 1
b[f"A{r}"], b[f"B{r}"] = 15, "Staff"; r += 1          # a group with a / b / c under it
for sl, d, q, u, rt in (("a.", "Project Engineer", 3, "month", 9500), ("b.", "MEP Engineer", 3, "month", 8500),
                        ("c.", "Foreman", 3, "month", 5200)):
    b[f"A{r}"], b[f"B{r}"], b[f"C{r}"], b[f"D{r}"], b[f"E{r}"], b[f"F{r}"] = sl, d, q, u, rt, q * rt; r += 1
for sl, d, q, u, rt in (("16", "Site office rent extension", 3, "month", 1450), ("17", "Temporary power & water", 3, "month", 980)) + ((("20", "Additional site signage", 1, "LS", 1250),) if r6 else (("18", "Insurance extension", 1, "LS", 2100.4),)):
    b[f"A{r}"], b[f"B{r}"], b[f"C{r}"], b[f"D{r}"], b[f"E{r}"], b[f"F{r}"] = int(sl), d, q, u, rt, q * rt; r += 1
tot = 0.0
for row in b.iter_rows(min_row=4, max_row=r - 1):
    v = row[5].value
    if isinstance(v, (int, float)):
        tot += v
# 21 items: 14 + a, b, c + 16-18 + 19 = 21; the grand total made to come to 97,585.65 with a last balancing item
need = round(97585.65 - tot, 6)
b[f"A{r}"], b[f"B{r}"], b[f"C{r}"], b[f"D{r}"], b[f"E{r}"], b[f"F{r}"] = 19, "Contractor's overheads on added works", 1, "LS", need, need; r += 1
b[f"B{r}"], b[f"F{r}"] = "GRAND TOTAL", 97585.65
if summ:
    sm = wb.create_sheet("Summary", 1)
    sm["A2"], sm["B2"], sm["C2"] = "Sl. No.", "Description", "Amount"
    sm["A3"], sm["B3"], sm["C3"] = 1, "Additional works", 97585.65
    sm["B4"], sm["C4"] = "GRAND TOTAL", 97585.65
sd = wb.create_sheet("SD"); sd["A1"], sd["B2"] = "LOAD SUMMARY", 123456
ms = wb.create_sheet("MS"); ms["A1"], ms["B2"] = "MEASUREMENT & RATE ANALYSIS", 999999
wb.save(out)
print("saved", out)
