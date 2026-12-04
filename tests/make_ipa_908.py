"""A bill laid out like 908's (04/12/2026): an "Amendment Log" sheet - each variation a block (heading in A, lines
with Sl. No | Item Description | Qty | Unit | Unit Rate | Amount | Previous % | Current % | Total % | Previous |
Current | Total, then a TOTAL row) - and an "APP A-Summary" with one lettered line per block reading its TOTAL, and a
GRAND TOTAL that goes on the cover. Built on the 913-like workbook (its cover, APP A, APP B).
    python3 tests/make_ipa_908.py /tmp/claude-0/bills/ipa-908.xlsx"""
import sys, subprocess, os
from openpyxl import load_workbook
from openpyxl.styles import Border, Side, Font
out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/claude-0/bills/ipa-908.xlsx"
subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "make_ipa_with_appab.py"), out], check=True, capture_output=True)
wb = load_workbook(out); th = Side(style="thin"); box = Border(left=th, right=th, top=th, bottom=th); bold = Font(bold=True)
am = wb.create_sheet("Amendment Log")
am["A2"] = "CONSTRUCTION AND COMPLETION OF PROPOSED G+1+R VILLA ON SOBHA HARTLAND"
am["A3"] = "VARIATION LOG"
for col, t in zip("ABCDEFGJ", ["SL. NO.", "ITEM DESCRIPTION", "QTY", "UNIT", "UNIT RATE", "AMOUNT IN AED", "Percentage of Work Done", "Total Work Done"]):
    am[f"{col}4"] = t
for col, t in zip("GHIJKL", ["Previous %", "Current %", "Total %", "Previous", "Current", "Total"]):
    am[f"{col}5"] = t


def line(r, sl, desc, qty, unit, rate, amount, prev, tot):
    am[f"A{r}"], am[f"B{r}"], am[f"C{r}"], am[f"D{r}"], am[f"E{r}"], am[f"F{r}"] = sl, desc, qty, unit, rate, amount
    am[f"G{r}"], am[f"H{r}"], am[f"I{r}"] = prev, f"=I{r}-G{r}", tot
    am[f"J{r}"], am[f"K{r}"], am[f"L{r}"] = f"=G{r}*F{r}", f"=H{r}*F{r}", f"=I{r}*F{r}"


def total(r, a, b):
    am[f"B{r}"] = "TOTAL"; am[f"B{r}"].font = bold
    am[f"F{r}"] = f"=SUM(F{a}:F{b})"
    for c in "JKL":
        am[f"{c}{r}"] = f"=SUM({c}{a}:{c}{b})"
    am[f"G{r}"], am[f"H{r}"], am[f"I{r}"] = f"=J{r}/$F${r}", f"=K{r}/$F${r}", f"=L{r}/$F${r}"


am["A6"] = "AMENDMENT 01 -LIFT"; am["A6"].font = bold
line(7, None, "Construction & completion of lift for three stops\nBrand: Shanghai Mitsubishi, China", 1, "LS", 125000, 125000, 0.9, 0.9)
line(8, None, "Main contractor's attendance, builder's work, coordination & OHP", None, None, None, "=F7*10%", 0.9, 0.9)
total(9, 7, 8)
am["A10"] = "VARIATION 02 - VARIATION FOR REWORKS & DEMOLITION WORKS"; am["A10"].font = bold
line(11, 1, "Demolition of existing masonry walls at GF & FF levels", 1, "LS", 6960, 6960, 1, 1)
line(12, 2, "Saw cutting of blockwork and concrete interfaces", 68, "m", 55, 3740, 1, 1)
line(13, 3, "Removal of demolished material from site", 1, "LS", 3600, 3600, 0.5, 0.5)
total(14, 11, 13)
am["A15"] = "MISCELLANEOUS WORKS"; am["A15"].font = bold
line(16, 1, "Shifting of temporary site office", 1, "LS", 4800, 4800, 0, 0)
total(17, 16, 16)
for r in range(4, 18):
    for c in "ABCDEFGHIJKL":
        am[f"{c}{r}"].border = box
        if c in "FJKL":
            am[f"{c}{r}"].number_format = "#,##0.00"
        if c in "GHI":
            am[f"{c}{r}"].number_format = "0%"
sm = wb.create_sheet("APP A-Summary")
sm["A2"] = "APPENDIX A - SUMMARY"
for col, t in zip("ABCDEFGHI", ["", "DESCRIPTION", "AMOUNT", "PREV.", "THIS", "TO DATE", "PREVIOUS AMOUNT", "THIS BILL", "TO DATE AMOUNT"]):
    sm[f"{col}4"] = t
sm["A5"], sm["B5"] = "III", "AMENDMENT TO CONTRACT"


def sline(r, letter, desc, tr):
    sm[f"A{r}"], sm[f"B{r}"] = letter, desc
    sm[f"C{r}"], sm[f"D{r}"], sm[f"E{r}"] = f"='Amendment Log'!F{tr}", f"='Amendment Log'!G{tr}", f"='Amendment Log'!H{tr}"
    sm[f"F{r}"], sm[f"G{r}"], sm[f"H{r}"], sm[f"I{r}"] = f"=SUM(D{r}:E{r})", f"=D{r}*C{r}", f"=E{r}*C{r}", f"=G{r}+H{r}"


sline(7, "A", "FOR LIFT", 9)
sline(9, "B", "VARIATION 02 - VARIATION FOR REWORKS & DEMOLITION WORKS", 14)
sline(11, "C", "MISCELLANEOUS WORKS", 16)                 # live 908: reads the block's one line (F38), not its TOTAL
sm["B13"] = "GRAND TOTAL"
sm["C13"], sm["G13"], sm["H13"], sm["I13"] = "=SUM(C6:C12)", "=SUM(G6:G12)", "=SUM(H6:H12)", "=SUM(I6:I12)"
for r in range(4, 14):
    for c in "ABCDEFGHI":
        sm[f"{c}{r}"].border = box
cv = wb["IPA"]
cv["B6"] = "=Summary!H12+'APP A-Summary'!I13"            # work done to date with the variations
wb.save(out)
print("saved", out)
