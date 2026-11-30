"""Page 1 (IPA) shaped like the live 913 / 912 bills (30/11/2026): "Interim Bill No / Issue Date" on row 8, an empty
row, the boxed "Revised Contract Value" on row 10, an empty row, "Payment Summary" on row 12, the summary from 14.
A second sheet uses the contract value (it must still be worked out when the row is off page 1).
    python3 tests/make_ipa_rcv.py /tmp/claude-0/bills/rcv-913.xlsx [emkaan]
"emkaan": the other live shape - Original Contract Value / Approved Variation / Revised Contract Value, one under
the other, then an empty row and "Payment Summary"."""
import sys, subprocess, os
from openpyxl import load_workbook
from openpyxl.styles import Border, Side, Font
out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/claude-0/bills/rcv-913.xlsx"
emk = len(sys.argv) > 2 and sys.argv[2] == "emkaan"
subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "make_ipa_like_913.py"), out], check=True, capture_output=True)
wb = load_workbook(out); th = Side(style="thin"); box = Border(left=th, right=th, top=th, bottom=th)
old = wb["IPA"]; idx = wb.sheetnames.index("IPA"); wb.remove(old)
cv = wb.create_sheet("IPA", idx)
cv.column_dimensions["B"].width = 34; cv.column_dimensions["C"].width = 18; cv.column_dimensions["D"].width = 14; cv.column_dimensions["E"].width = 18
cv["A1"] = "PROJECT NAME: PROPOSED (B+G+1+R) RESIDENTIAL VILLA ON PLOT NO. 6827 AT SOBHA HARTLAND, DUBAI"
cv["A2"] = "PAYMENT APPLICATION"; cv["A2"].font = Font(bold=True)
cv["A3"] = "Client "; cv["E3"] = "Contractor"
cv["A4"] = "MR. ASIF AKBAR ALI DUNGERPURWALA"; cv["E4"] = "INFINIA CONTRACTING L.L.C"
cv["B8"] = "Interim Bill No: "; cv["C8"] = 10; cv["D8"] = "Issue Date: "; cv["E8"] = "06.11.2026"
if emk:
    cv["B10"] = "Original Contract Value"; cv["C10"] = 8100000
    cv["B11"] = "Appoved Variation"; cv["C11"] = 470654.57
    cv["B12"] = "Revised Contract Value"; cv["C12"] = "=SUM(C10:E11)"
    for r in (10, 11, 12):
        for col in "BCDE":
            cv[f"{col}{r}"].border = box
    rcv, ps = 12, 14
else:
    cv["B10"] = "Revised Contract Value"; cv["C10"] = 8570654.57; cv["C10"].number_format = '"AED" #,##0.00'
    for col in "BCDE":
        cv[f"{col}10"].border = box
    rcv, ps = 10, 12
cv[f"A{ps}"] = "Payment Summary"; cv[f"A{ps}"].font = Font(bold=True)
cv[f"B{ps + 2}"] = "Description"; cv[f"E{ps + 2}"] = "Amount (AED)"
cv[f"B{ps + 3}"] = "Work done to date"; cv[f"E{ps + 3}"] = "=Summary!H12"
cv[f"B{ps + 4}"] = "Less previous"; cv[f"E{ps + 4}"] = 100000
cv[f"B{ps + 5}"] = "Total amount due"; cv[f"E{ps + 5}"] = f"=E{ps + 3}-E{ps + 4}"
for r in range(ps + 2, ps + 6):
    for col in "BCDE":
        cv[f"{col}{r}"].border = box
for ws in wb.worksheets:                                          # other sheets pointed at the old cover cells
    if ws.title == "IPA":
        continue
    for row in ws.iter_rows():
        for c in row:
            if isinstance(c.value, str) and "IPA!" in c.value:
                c.value = None
ck = wb.create_sheet("Progress")
ck["A1"] = "Work done as % of the contract"; ck["B1"] = f"=ROUND(IPA!E{ps + 3}/IPA!C{rcv}*100,2)"
wb.save(out)
print("saved", out, "contract value row", rcv)
