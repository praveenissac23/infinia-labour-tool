"""A bill format uploaded as a template that is itself Interim Bill 01 (shaped like 925, 01/12/2026): bill no. 1,
nothing done before (every Previous % 0), no previous payments, the advance payment received on APP A (the cover's
advance recovery is worked out from it), one authority fee claimed in it (Change Contractor Fee WIFCT385232 520.00).
    python3 tests/make_ipa_925.py /tmp/claude-0/bills/ipa01-925.xlsx"""
import sys, subprocess, os
from openpyxl import load_workbook
out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/claude-0/bills/ipa01-925.xlsx"
subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "make_ipa_with_appab.py"), out], check=True, capture_output=True)
wb = load_workbook(out)
wb["IPA"]["B3"] = 1
cp = wb["Cost Proposal Log"]
for r in (7, 9, 11):
    cp[f"G{r}"] = 0                                   # nothing billed before: Previous % 0
a = wb["APP A"]
for r in range(6, 23):
    for col in "BCDE":
        a[f"{col}{r}"] = None                          # no previous payments yet
# the advance payment received stays on APP A (row 5) - it is not a bill: the cover's advance recovery is worked out
# from it, as on 925 (-'APP A'!E5 x the % done); "Less Previous Progressive Payments" counts the bill lines only
a["B6"] = "Previous Payments"
a["E23"] = "=SUM(E7:E22)"
wb["IPA"]["B10"] = "=ROUND(B6-B7+B8+B9-'APP A'!E5*0.1,2)"
b = wb["APP B"]
for r in range(5, 9):
    for col in "ABCD":
        b[f"{col}{r}"] = None
b["A5"], b["B5"], b["C5"], b["D5"] = 1, "Change Contractor Fee", "WIFCT385232", 520
b["D9"] = "=SUM(D5:D8)"
wb.save(out)
print("saved", out)
