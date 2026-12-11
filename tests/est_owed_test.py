"""Submitted this month and Outstanding (11/12/2026): one working for the All projects dashboard, each project's
"Contracts with the client" and the dashboard export. From the bills only - the QS types nothing new.
    python3 tests/make_ipa_with_appab.py /tmp/claude-0/bills/ab-like.xlsx
    cd app && DATABASE_URL=sqlite:////tmp/claude-0/rt/ow.db INFINIA_NO_SCHED=1 INFINIA_NO_PUSH=1 python3 ../tests/est_owed_test.py
"""
import os, sys, warnings, io, re
from datetime import date, datetime, timedelta
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
from fastapi.testclient import TestClient
import main as M
import est_owed as O
c = TestClient(M.app); c.__enter__()
fails = []
def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {str(x)[:600]}"))
    if not ok: fails.append(n)

# ---- the small readers, with the shapes typed in the live tables
ck("dates: Excel number, text, 'a & b', dd.mm.yyyy", O._date(46360) == date(2026, 12, 4) and O._date("18-Jan-2025 & 5-Feb-2025") == date(2025, 1, 18)
   and O._date("27-Sep-2025 & 21-Oct-2025") == date(2025, 9, 27) and O._date("04.12.2026") == date(2026, 12, 4) and O._date("-") is None and O._date("Pending") is None)
ck("amounts: number, =formula of numbers; text or a cell reference -> none", O._num(1000) == 1000 and abs(O._num("=(989148-280)/1.05") - 941779.05) < .01
   and O._num("Paid against Bill IPA03") is None and O._num("='APP A'!C56") is None and O._num("__import__('os')") is None)
ck("bill numbers: IPA 08, Payment Certificate No.10, label 9-R1, not 'Advance Payment'", O.bill_no("IPA 08") == 8 and O.bill_no("Payment Certificate No.10") == 10
   and O.label_no("9-R1") == 9 and O.bill_no("Payment Application No 7") == 7 and O.bill_no("Advance Payment") is None and O.bill_no("Payment received for Mobilization") is None)
ck("no powers or names: 9**9**9 and calls are refused at once", O._num("9**9**9") is None and O._num("=9**9**9") is None and O._num("2//1") is None and O._num("abs(-1)") is None and O._num("-5+2") == -3)
ck("bill numbers the engine's way: IPC-05, IPA/07, IC/914/IPA/07, IPA 08-R1; not '10% Advance Payment'", O.bill_no("IPC-05") == 5 and O.bill_no("IPA/07") == 7
   and O.bill_no("IC/914/IPA/07") == 7 and O.bill_no("IPA 08-R1") == 8 and O.bill_no("10% Advance Payment") is None and O.label_no("9-R1") == 9 and O.label_no("10") == 10)
fake = [{"contract_id": 1, "ref": "IPA 3", "submitted": "2026-12-02", "status": "Pending", "due": 100.0, "owed": 100.0, "bill_id": 1, "latest_id": 1},
        {"contract_id": 2, "ref": "IPA 4", "submitted": "2026-12-05", "status": "Received", "due": 50.0, "owed": 0.0, "bill_id": 2, "latest_id": 2},
        {"contract_id": 2, "ref": "IPA 3", "submitted": "2026-11-05", "status": "Pending", "due": 70.0, "owed": 70.0, "bill_id": 3, "latest_id": 2}]
f, per = O.figures(fake, "2026-12"), O.by_contract(fake, "2026-12")
ck("project total = sum of its contracts (submitted 150 / outstanding 170)", f["submitted_month"] == 150 and f["outstanding"] == 170
   and per[1]["submitted_month"] + per[2]["submitted_month"] == 150 and per[1]["outstanding"] + per[2]["outstanding"] == 170, (f, per))
ck("two bills in the month -> '2 bills'; one -> 'IPA 3 · 02/12/2026'", f["submitted_note"] == "2 bills" and per[1]["submitted_note"] == "IPA 3 · 02/12/2026", (f["submitted_note"], per[1]["submitted_note"]))
ck("no bill that month: none (shown -)", per[2]["submitted_month"] == 50 and O.figures(fake, "2026-10")["submitted_month"] is None and O.figures([], "2026-12")["outstanding"] is None)

# ---- the real thing: a format with the previous payments table, bills made from it
H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "admin", "password": "changeme123"}).json()["access_token"]}
meta = c.get("/store/est/meta", headers=H).json()
pid = meta["projects"][-1]["id"]
other = next((p["id"] for p in meta["projects"] if p["id"] != pid), None)
r = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid)}, files={"file": ("ab-like.xlsx", open("/tmp/claude-0/bills/ab-like.xlsx", "rb").read(), "application/octet-stream")})
fid = r.json()["id"]
G = lambda bid: c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()
P = lambda bid, body: c.put(f"/store/est/ipa/bill/{bid}", headers=H, json=body)
row = lambda B, n: next((x for x in B["payments"][0]["rows"] if re.search(rf"No 0*{n}\s*$", str(x["desc"]["value"] or "").strip())), None)
DASH = lambda m="": c.get("/store/est/dash" + (f"?month={m}" if m else ""), headers=H).json()
mine = lambda d: next(x for x in d["projects"] if x["id"] == pid)
now = (datetime.utcnow() + timedelta(hours=4)).date()
mon = now.strftime("%Y-%m")

d = DASH()
ck("month defaults to this month in Dubai", d["month"] == mon, d["month"])
if other:
    o = next(x for x in d["projects"] if x["id"] == other)
    ck("a project with no bills: both columns empty (-)", o["submitted_month"] is None and o["outstanding"] is None, o)

b1 = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid, "format_id": fid}).json()["id"]
B1 = G(b1)
x = mine(DASH())
ck("bill 9 still a Draft: not counted; old PA 7 received, PA 8 Pending with no amount -> outstanding 0.00", x["outstanding"] == 0 and x["submitted_month"] is None, x)
ck("...the breakdown lists PA 7 Received and PA 8 Pending", [(r_["ref"], r_["status"]) for r_ in x["owed_rows"]] == [("IPA 07", "Received"), ("IPA 08", "Pending")], x["owed_rows"])
ck("an earlier month: PA 7 submitted 01/09/2026 = its amount + 5% VAT", (lambda y: y["submitted_month"] == 31500 and y["submitted_note"] == "IPA 07 · 01/09/2026")(mine(DASH("2026-09"))), mine(DASH("2026-09")))
r8 = row(B1, 8)
B1 = P(b1, {"set": {"APP A": {r8["amount"]["key"]: 20000}}}).json()
ck("an old bill still Pending with an amount typed: amount + 5% VAT outstanding (21,000)", mine(DASH())["outstanding"] == 21000, mine(DASH())["outstanding"])
B1 = P(b1, {"set": {"APP A": {r8["received"]["key"]: 46330}}}).json()
ck("PA 8 Received: outstanding back to 0.00", mine(DASH())["outstanding"] == 0, mine(DASH()))

c.post(f"/store/est/ipa/bill/{b1}/status", headers=H, json={"status": "Approved"})
from database import SessionLocal
import est_bills as EB
db = SessionLocal(); bb = db.get(EB.EstBill, b1); bb.issue_date = now; db.commit(); due9 = round(bb.total_due, 2); lab = bb.label; db.close()
x = mine(DASH())
ck(f"bill {lab} Approved: submitted this month = its total due ({due9:,.2f}), 'IPA {lab} · {now:%d/%m/%Y}'",
   x["submitted_month"] == due9 and x["submitted_note"] == f"IPA {lab} · {now:%d/%m/%Y}", (x["submitted_month"], x["submitted_note"], due9))
ck("...and outstanding = its total due (Pending: no later bill has it Received)", x["outstanding"] == due9, x["outstanding"])
pb = c.get(f"/store/est/projects/{pid}", headers=H).json()
ck("the project's own dashboard: the same figures as its All projects row", pb["owed"]["outstanding"] == x["outstanding"] and pb["owed"]["submitted_month"] == x["submitted_month"], pb.get("owed"))

b2 = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid, "format_id": fid}).json()["id"]
B2 = G(b2)
x = mine(DASH())
ck("bill 10 made (Draft): bill 9 Pending on it -> outstanding unchanged", x["outstanding"] == due9 and row(B2, 9) and row(B2, 9)["pending"], (x["outstanding"], row(B2, 9)))
r9 = row(B2, 9)
P(b2, {"set": {"APP A": {r9["submitted"]["key"]: 46360}}})
y = mine(DASH("2026-12"))
ck("Submitted on typed in Payments received (04/12/2026) decides the month", y["submitted_note"] == f"IPA {lab} · 04/12/2026" and y["submitted_month"] == due9, y["submitted_note"])
P(b2, {"set": {"APP A": {r9["received"]["key"]: 46365, r9["amount"]["key"]: 1000}}})
x = mine(DASH())
ck("bill 9 marked Received: outstanding drops by its amount, straight away (0.00)", x["outstanding"] == 0, x)
ck("...the breakdown shows it Received 0.00", any(r_["ref"] == f"IPA {lab}" and r_["status"] == "Received" and r_["amount"] == 0 for r_ in x["owed_rows"]), x["owed_rows"])
P(b2, {"set": {"APP A": {r9["received"]["key"]: "Pending"}}})
ck("marked back to Pending: outstanding back up", mine(DASH())["outstanding"] == due9, mine(DASH())["outstanding"])

# a bill not approved yet is not submitted, even once the next bill lists it; Paid in the app is received
db = SessionLocal(); bb = db.get(EB.EstBill, b1); bb.status = "Awaiting approval"; db.commit(); db.close()
ck("bill 9 back to Awaiting approval: not counted though bill 10 lists it", mine(DASH())["outstanding"] == 0 and mine(DASH("2026-12"))["submitted_month"] is None, mine(DASH()))
db = SessionLocal(); bb = db.get(EB.EstBill, b1); bb.status = "Paid"; db.commit(); db.close()
ck("bill 9 Paid in the app: received, though its line still reads Pending", mine(DASH())["outstanding"] == 0, mine(DASH()))
db = SessionLocal(); bb = db.get(EB.EstBill, b1); bb.status = "Approved"; db.commit(); db.close()
ck("...Approved again: outstanding back", mine(DASH())["outstanding"] == due9)
d = DASH()
ck("totals row carries both columns", abs(d["totals"]["outstanding"] - sum(p["outstanding"] or 0 for p in d["projects"])) < .01
   and "submitted_month" in d["totals"], d["totals"])
c.patch(f"/store/est/projects/{pid}", headers=H, json={"status": "Closed"})
ck("a closed project with money outstanding is still listed", mine(DASH())["outstanding"] == due9)

tok = c.post("/auth/download-token", headers=H).json()["token"]
xr = c.get(f"/export/est/dash?format=excel&month=2026-12&token={tok}")
ck("Excel export", xr.status_code == 200, xr.text[:300])
if xr.status_code == 200:
    import openpyxl
    ws = openpyxl.load_workbook(io.BytesIO(xr.content)).active
    cells = {str(cl.value).strip(): cl for rw in ws.iter_rows() for cl in rw if isinstance(cl.value, str)}
    ck("...has Submitted this month and Outstanding, and the month", "Submitted this month" in cells and "Outstanding" in cells
       and any("12/2026" in str(cl.value) for rw in ws.iter_rows() for cl in rw), list(cells)[:30])
    h = cells.get("Outstanding")
    if h:
        vals = [ws.cell(rr, h.column) for rr in range(h.row + 1, ws.max_row + 1) if isinstance(ws.cell(rr, h.column).value, (int, float))]
        ck("...as numbers in #,##0.00", vals and all("#,##0.00" in v.number_format for v in vals), [(v.value, v.number_format) for v in vals[:3]])
pv = c.get(f"/export/est/dash?format=preview&month=2026-12&token={tok}")
ck("Preview shows the columns", pv.status_code == 200 and "Outstanding" in pv.text and "month=2026-12" in pv.text, pv.text[:200])
ck("PDF", c.get(f"/export/est/dash?format=pdf&month=2026-12&token={tok}").content[:4] == b"%PDF")

print("\n" + ("ALL PASSED" if not fails else f"{len(fails)} FAILED: {fails}"))
sys.exit(1 if fails else 0)
