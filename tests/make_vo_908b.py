"""A VO file laid out exactly like the real 908_-V03-_Additional_works_R5 (04/12/2026), with made-up wording: cover
"VOR-03" (PROJECT / Reference / V.O: / SUBJECT / Cost: / EOT: labels), sheet "VO-03" with the title rows, Project and
Client label rows, headings Sl. No. (A) | Item Description (C, the text in B - B:C merged) | Qty | Unit | Rate | Amount,
21 items with the QS's working figures in H-J, item 9 Absorbed, "GRAND TOTAL AMOUNT (excluding VAT)" in A (A:F merged)
= 97,585.648, and the hidden sheets Extended Prelimins, SD and MS.
    python3 tests/make_vo_908b.py /tmp/claude-0/bills/908-V03-R5-real-layout.xlsx"""
import sys, datetime
import openpyxl
out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/claude-0/bills/908-V03-R5-real-layout.xlsx"
wb = openpyxl.Workbook()
c = wb.active; c.title = "VOR-03"
c["A2"] = "VARIATION ORDER REQUEST  "
c["A4"], c["C4"], c["E4"], c["F4"] = "PROJECT: ", "Proposed (G+1+R) Residential Villa on Plot No.  3471008 (VE223) at Sobha Hartland, Dubai, UAE", "DATE:", datetime.datetime(2026, 10, 21)
c["A5"], c["C5"], c["E5"], c["F5"] = "Reference:", "IC/908/VOR-03/26", "V.O:", "03"
c["A6"], c["C6"] = "CLIENT:", "The client"
c["A8"], c["C8"] = "SUBJECT:", "VARIATION FOR ADDITIONAL WORK"
c["A11"], c["B11"], c["C11"] = "A", "Narrative:", "Scope of Work: \nAdditional works.\n"
c["A12"], c["B12"], c["C12"], c["E12"] = "B", "Cost:", 97585.648, "(excluding VAT)"
c["A13"], c["B13"], c["C13"] = "C", "EOT:", "90 days"
b = wb.create_sheet("VO-03")
b["A1"], b["A2"] = "VARIATION ORDER REQUEST  — VOR-03", "VARIATION FOR ADDITIONAL WORK & EXTENDED PRELIMINARIES"
b["A4"], b["C4"] = "Project:", "Proposed (G+1+R) Residential Villa on Plot No.  3471008 (VE223) at Sobha Hartland, Dubai, UAE"
b["A5"], b["C5"] = "Client:", "The client"
for col, t in zip("ACDEFG", ["Sl. No.", "Item Description", "Qty", "Unit", "Rate (AED)", "Amount (AED)"]):
    b[f"{col}6"] = t
amts = [(1, "Lump Sum", 5092), (1, "Lump Sum", 3386.75), (1, "Lump Sum", 1338.75), (26.783, "m²", 156), (1, "Lump Sum", 4425), (1, "Lump Sum", 2700),
        (1, "Lump Sum", 3250), (515, "m²", 75), (1, "Lump Sum", 7500), (1, "Lump Sum", 1350), (1, "Lump Sum", 5400), (1, "Lump Sum", 2880),
        (1, "Lump Sum", 5400), (1, "Lump Sum", 1440), (1, "Lump Sum", 1200), (1, "Lump Sum", 4200), (1, "Lump Sum", 1200), (1, "Lump Sum", 4200),
        (1, "Lump Sum", 3000), (1, "Lump Sum", 1680), (1, "Lump Sum", 2640)]
for i, (q, u, rt) in enumerate(amts):
    r = 7 + i
    b.merge_cells(f"B{r}:C{r}")
    b[f"A{r}"], b[f"B{r}"], b[f"D{r}"], b[f"E{r}"], b[f"F{r}"] = i + 1, f"Item {i + 1} of the additional works, as described.\nLocation : GF - Room {i + 1}", q, u, rt
    b[f"G{r}"] = "Absorbed" if i == 8 else q * rt
    b[f"H{r}"], b[f"I{r}"], b[f"J{r}"] = round(q * rt * 0.8, 2), 1.2, 4556
b.merge_cells("A28:F28")
b["A28"], b["G28"] = "GRAND TOTAL AMOUNT (excluding VAT)", 97585.648
for name, rows in (("Extended Prelimins", [("SR.NO", "DESCRIPTION", "QTY"), (1, "Security/watchman", 1555)]), ("SD", [(1, "Sockets", 8.2)]), ("MS", [(1, "Demolition", 26.845)])):
    s = wb.create_sheet(name); s.sheet_state = "hidden"
    for rr in rows:
        s.append(list(rr))
wb.save(out)
print("saved", out)
