"""Authority fees in three places, one figure (04/12/2026): step 4 (Authority fees), the authorities sheet itself
(909: "APP C " - PAYMENT TO AUTHORITIES, with "Sub-Total claimed in Previous Bills" above the earlier bills' hidden
lines and "Sub - Total from Current Bill" under this bill's) and the cover's "Add: Payment paid to Authorities in
Current Bill". A fee typed on the sheet shows in step 4; a line added in step 4 goes on the sheet with SN 1, 2 and the
sub-total takes it in; the cover follows; the next bill shows them as claimed in earlier bills.
    python3 tests/run_all.py bill_fees_link
"""
import os, sys, json, subprocess, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs("/tmp/claude-0/bills", exist_ok=True)
F = "/tmp/claude-0/bills/ipa-909.xlsx"
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_909_fees.py"), F], check=True, capture_output=True)
import database, models, auth
models.Base.metadata.create_all(database.engine)
from fastapi.testclient import TestClient
import main as M
import estimation as E, est_bills as EB, est_bills_engine as BE
db = database.SessionLocal()
if not db.query(models.User).filter_by(username="admin").first():
    db.add(models.User(username="admin", hashed_password=auth.hash_password("changeme123"), full_name="Administrator", role="admin")); db.commit()
c = TestClient(M.app); c.__enter__()
FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {str(x)[:700]}"))
    if not ok:
        FAIL.append(n)


H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "admin", "password": "changeme123"}).json()["access_token"]}
c.post("/store/est/projects", headers=H, json={"code": "909", "name": "Villa 909", "client": "Test client"})
pid = next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p["code"] == "909")
r = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid), "role": "previous"},
           files={"file": ("909-IPA09.xlsx", open(F, "rb").read(), "application/octet-stream")})
ck("IPA 09 uploaded as the previous bill", r.status_code == 200, r.text[:300])
bid = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid}).json()["id"]
SH = "APP C "
bj = c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()
fe = bj["fees"][0]
ck("step 4 finds the authorities sheet by its table, named as the workbook has it ('APP C ')", fe["sheet"] == SH, fe["sheet"])
ck("the sub-total is 'Sub - Total from Current Bill' (not 'claimed in Previous Bills')", fe["total_row"] >= 29, fe["total_row"])
earl = [(e.get("desc"), e.get("amount"), e.get("head")) for e in fe["earlier"]]
ck("claimed in earlier bills: the IPA 01 / IPA 07 lines (1,213.00), read only; no 'From Previous Bill' row, no sub-total row",
   abs(fe["earlier_total"] - 1213) < 0.005 and not any("From Previous Bill" == d for d, a, h in earl) and not any("Sub-Total" in str(d) for d, a, h in earl), earl)
ck("no empty placeholder in this bill's lines", not any((x["desc"]["value"] or "") == "From Previous Bill" for x in fe["rows"]), [x["desc"]["value"] for x in fe["rows"]])
due0 = bj["total_due"]
this_rows = [x for x in fe["rows"] if not x["head"]]
r28 = this_rows[-1]["r"]

# ---- typed on the sheet itself -> in step 4, the cover follows ----------------------------------------------------
r = c.put(f"/store/est/ipa/bill/{bid}", headers=H, json={"set": {SH: {f"{r28},2": "Telecom fee", f"{r28},3": "WIFBP2034577", f"{r28},4": 260}}})
bj = r.json(); fe = bj["fees"][0]
line = next((x for x in fe["rows"] if x["desc"]["value"] == "Telecom fee"), None)
ck("a fee typed on the sheet shows in step 4 as this bill's line", line and line["amount"]["value"] == 260, [x["desc"]["value"] for x in fe["rows"]])
ck("sub-total this bill 260.00 = the cover's 'Add: Payment paid to Authorities in Current Bill' 260.00, no warning",
   fe["total"] == 260 and fe["cover"] and fe["cover"]["value"] == 260 and "Authorities" in fe["cover"]["label"] and not fe["differs"], (fe["total"], fe["cover"], fe["differs"]))
ck("TOTAL DUE up by 260.00", abs(bj["total_due"] - due0 - 260) < 0.01, (bj["total_due"], due0))

# ---- + Add a line in step 4 -> a row on the sheet, SN 2, the sub-total takes it in ---------------------------------
r = c.post(f"/store/est/ipa/bill/{bid}/rows", headers=H, json={"sheet": SH, "at": r28 + 1, "n": 1, "like": r28})
ck("+ Add a line: a row put in on the sheet under the last line", r.status_code == 200, r.text[:300])
r = c.put(f"/store/est/ipa/bill/{bid}", headers=H, json={"set": {SH: {f"{r28 + 1},2": "DEWA connection", f"{r28 + 1},3": "DW-1", f"{r28 + 1},4": 100}}})
bj = r.json(); fe = bj["fees"][0]
b = db.get(EB.EstBill, bid); db.refresh(b)
fmt = db.get(EB.EstBillFormat, b.format_id); inputs = EB._inputs(b); model = EB._bill_model(fmt, inputs); vals = BE.calculate(model, inputs)
tr = fe["total_row"]
ck("SN 1, 2 on the sheet", vals[SH].get(f"{r28},1") == 1 and vals[SH].get(f"{r28 + 1},1") == 2, (vals[SH].get(f"{r28},1"), vals[SH].get(f"{r28 + 1},1")))
ck("Sub - Total from Current Bill = SUM over both lines = 360.00", vals[SH].get(f"{tr},4") == 360 and str(inputs[SH].get(f"{tr},4", "")).upper().startswith("=SUM(D"), (vals[SH].get(f"{tr},4"), inputs[SH].get(f"{tr},4")))
ck("the cover follows: 360.00; step 4 the same; TOTAL DUE up by 360.00", fe["cover"]["value"] == 360 and fe["total"] == 360 and not fe["differs"] and abs(bj["total_due"] - due0 - 360) < 0.01, (fe["cover"], fe["total"], bj["total_due"]))
ck("the earlier bills' lines stay out of the sub-total", vals[SH].get(f"{tr},4") == 360)
log = db.query(models.AuditLog).filter_by(action="est_bill_fee").order_by(models.AuditLog.id.desc()).first()
ck("activity log: the fee line and the sub-total", log and "DEWA connection" in log.details and "360.00" in log.details, log and log.details)
r = c.post(f"/store/est/ipa/bill/{bid}/fee/remove", headers=H, json={"sheet": SH, "r": r28 + 1})
fe = r.json()["fees"][0]
ck("x on the line: off the sheet, back to 260.00 everywhere", fe["total"] == 260 and fe["cover"]["value"] == 260 and not fe["differs"], (fe["total"], fe["cover"]))
r = c.post(f"/store/est/ipa/bill/{bid}/undo", headers=H, json={})
fe = c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()["fees"][0]
ck("Undo brings it back: 360.00", fe["total"] == 360 and fe["cover"]["value"] == 360, fe["total"])

# ---- not the same figure: said in red on step 4 -----------------------------------------------------------------
b = db.get(EB.EstBill, bid); db.refresh(b)
inp = json.loads(b.inputs); keep = json.dumps(inp)
inp[SH][f"{tr},4"] = f"=SUM(D{r28}:D{tr - 1})+5"; b.inputs = json.dumps(inp); db.commit()
fe = EB._fees(*(lambda m, i: (m, BE.calculate(m, i), i))(EB._bill_model(fmt, inp), inp))[0]
ck("sheet's sub-total not the lines: a warning naming the difference", fe["differs"] and "360.00" in fe["differs"][0] and "365.00" in fe["differs"][0], fe["differs"])
b.inputs = keep; db.commit()

# ---- the next bill: these lines claimed in earlier bills, its own list empty ------------------------------------
b.status = "Approved"; db.commit()
nb = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid}).json()
fe2 = c.get(f"/store/est/ipa/bill/{nb['id']}", headers=H).json()["fees"][0]
own = [x for x in fe2["rows"] if not x["head"] and not x["carry"] and x["amount"]["value"]]
ck("next bill: Telecom fee and DEWA connection under 'Claimed in earlier bills' (grey), no line of its own typed yet",
   any(e.get("desc") == "Telecom fee" for e in fe2["earlier"]) and any(e.get("desc") == "DEWA connection" for e in fe2["earlier"]) and not own,
   ([e.get("desc") for e in fe2["earlier"]], [x["desc"]["value"] for x in own]))
ck("(bill 9 not paid yet: its 360.00 carried - one read-only line per fee entered in it, 21/12/2026)",
   round(sum(x["amount"]["value"] or 0 for x in fe2["rows"] if x["carry"]), 2) == 360 and len([x for x in fe2["rows"] if x["carry"]]) == 2 and fe2["total"] == 360 and not fe2["differs"],
   [(x["desc"]["value"], x["amount"]["value"]) for x in fe2["rows"] if x["carry"]])

# ---- 909 Interim Bill 10 as it is on live (made before this change: Telecom fee typed on row 28 of APP C) ---------
db.delete(db.get(EB.EstBill, bid)); db.commit()        # live has no earlier bill made in the app (IPA 09 was uploaded)
b2 = db.get(EB.EstBill, nb["id"]); db.refresh(b2)
inp = json.loads(b2.inputs)
inp[SH] = {"5,2": "", "5,1": "", "5,4": "", "28,2": "Telecom fee", "28,4": 260, "28,1": 1, "28,3": "WIFBP2034577", "5,3": "", "_hide": [5],
           "_fmt": {"28,2": {"u": False, "b": False}, "28,4": {"ha": "center", "nf": "0.00"}}, "_rows": [[29, 1, [28]]]}
b2.inputs = json.dumps(inp); db.commit()
bj = c.get(f"/store/est/ipa/bill/{nb['id']}", headers=H).json(); fe = bj["fees"][0]
ck("909 bill 10 as on live: step 4 shows 'Telecom fee | WIFBP2034577 | 260.00' as this bill's line, sub-total 260.00 = cover 260.00",
   [(x["desc"]["value"], x["ref"]["value"], x["amount"]["value"]) for x in fe["rows"] if x["amount"]["value"]] == [("Telecom fee", "WIFBP2034577", 260)]
   and fe["total"] == 260 and fe["cover"]["value"] == 260 and not fe["differs"], ([(x["desc"]["value"], x["amount"]["value"]) for x in fe["rows"]], fe["total"], fe["cover"]))
ck("... the earlier bills' lines only in 'Claimed in earlier bills' (1,213.00), no 'From Previous Bill' line", abs(fe["earlier_total"] - 1213) < 0.005 and not any(x["desc"]["value"] == "From Previous Bill" for x in fe["rows"]), fe["earlier_total"])

# ---- the same layout with "From Previous Bill" and "Sub-Total claimed in Previous Bills" shown (not hidden) ---------
F2 = "/tmp/claude-0/bills/ipa-909-shown.xlsx"
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_909_fees.py"), F2, "shown"], check=True, capture_output=True)
c.post("/store/est/projects", headers=H, json={"code": "926", "name": "Villa 926", "client": "Test client"})
pid2 = next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p["code"] == "926")
c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid2), "role": "previous"}, files={"file": ("926.xlsx", open(F2, "rb").read(), "application/octet-stream")})
bid2 = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid2}).json()["id"]
bj = c.get(f"/store/est/ipa/bill/{bid2}", headers=H).json(); fe = bj["fees"][0]
ck("rows 6 / 10 shown: a new bill claims nothing of the earlier bills (sub-total 0.00, cover 0.00)", (fe["total"] or 0) == 0 and (fe["cover"]["value"] or 0) == 0, (fe["total"], fe["cover"]))
ck("... 'Sub-Total claimed in Previous Bills' is not one of this bill's lines", not any("Sub-Total" in str(x["desc"]["value"]) for x in fe["rows"]), [x["desc"]["value"] for x in fe["rows"]])
empty = [x for x in fe["rows"] if not x["head"] and not x["desc"]["value"]]
r1 = empty[0]["r"]
bj = c.put(f"/store/est/ipa/bill/{bid2}", headers=H, json={"set": {SH: {f"{r1},2": "Telecom fee", f"{r1},3": "WIFBP2034577", f"{r1},4": 260}}}).json()
c.post(f"/store/est/ipa/bill/{bid2}/rows", headers=H, json={"sheet": SH, "at": r1 + 1, "n": 1, "like": r1})
bj = c.put(f"/store/est/ipa/bill/{bid2}", headers=H, json={"set": {SH: {f"{r1 + 1},2": "DEWA connection", f"{r1 + 1},3": "DW-1", f"{r1 + 1},4": 100}}}).json()
fe = bj["fees"][0]
b3 = db.get(EB.EstBill, bid2); db.refresh(b3); i3 = EB._inputs(b3); m3 = EB._bill_model(db.get(EB.EstBillFormat, b3.format_id), i3); v3 = BE.calculate(m3, i3)
ck("... two lines typed: 360.00 on the sheet, step 4 and the cover - the earlier 1,213.00 never in it", fe["total"] == 360 and fe["cover"]["value"] == 360 and not fe["differs"], (fe["total"], fe["cover"], fe["differs"], i3[SH].get(f"{fe['total_row']},4")))
ck("... no SN beside 'Sub-Total claimed in Previous Bills'", v3[SH].get("10,1") in (None, ""), v3[SH].get("10,1"))

print("\nFAILED:" if FAIL else "\nALL PASS", FAIL)
c.__exit__(None, None, None)
sys.exit(1 if FAIL else 0)
