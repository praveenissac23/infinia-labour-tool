"""A total row among a section's lines (TOTAL - VARIATION ORDER - 05 under its items, 19/12/2026): Work done shows it in
its place, read only, with Amount / This month / To date from the sheet's SUM; it is never a line and never counted
twice (section value, line count and total due unchanged; 50% on a line moves the total row and the total due once).
    python3 tests/make_ipa_fee_spares.py /tmp/claude-0/bills/fee-spares.xlsx
    python3 tests/run_all.py bill_sub_total_row
"""
import os, sys, subprocess, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
X = "/tmp/claude-0/bills/fee-spares-st.xlsx"  # its own copy (made in parallel otherwise)
if not os.path.exists(X):
    os.makedirs(os.path.dirname(X), exist_ok=True)
    subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "make_ipa_fee_spares.py"), X], check=True, capture_output=True)
import database, models, auth
models.Base.metadata.create_all(database.engine)
from fastapi.testclient import TestClient
import main as M
import est_bills as EB, est_bills_engine as BE
db = database.SessionLocal()
if not db.query(models.User).filter_by(username="admin").first():
    db.add(models.User(username="admin", hashed_password=auth.hash_password("changeme123"), full_name="Administrator", role="admin")); db.commit()
c = TestClient(M.app); c.__enter__()
FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {str(x)[:600]}"))
    if not ok:
        FAIL.append(n)


H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "admin", "password": "changeme123"}).json()["access_token"]}
meta = c.get("/store/est/meta", headers=H).json()
if not meta.get("projects"):
    c.post("/store/est/projects", headers=H, json={"code": "913", "name": "Asif Akbar villa", "client": "Asif Akbar"})
    meta = c.get("/store/est/meta", headers=H).json()
pid = meta["projects"][-1]["id"]
fid = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid)}, files={"file": ("fee-spares.xlsx", open(X, "rb").read(), "application/octet-stream")}).json()["id"]
bid = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid, "format_id": fid}).json()["id"]
U = f"/store/est/ipa/bill/{bid}"
b0 = c.get(U, headers=H).json()
t0 = next(t for t in b0["progress"] if len(t["lines"]) >= 2)
SH = t0["sheet"]
ls = t0["lines"]
first, last = ls[0]["r"], ls[1]["r"]
due0, n0 = b0["total_due"], len(ls)
b = c.post(f"{U}/rows", headers=H, json={"sheet": SH, "at": last + 1, "n": 1, "like": [last]}).json()
_db = database.SessionLocal(); _b = _db.get(EB.EstBill, bid); _f = _db.get(EB.EstBillFormat, _b.format_id)
_m = EB._bill_model(_f, EB._inputs(_b)); _t = EB._table(_m, SH); _db.close()
at, L = last + 1, BE.get_column_letter
cells = {f"{at},{_t['desc_c']}": "TOTAL - VARIATION ORDER - 05"}
for cc in (_t["amount_c"], _t["tot_c"] + 1, _t["tot_c"] + 2, _t["tot_c"] + 3):
    cells[f"{at},{cc}"] = f"=SUM({L(cc)}{first}:{L(cc)}{last})"
for cc in (_t["prev_c"], _t["tot_c"]) + ((_t["cur_c"],) if _t.get("cur_c") else ()):
    cells[f"{at},{cc}"] = ""
r = c.put(U, headers=H, json={"set": {SH: cells}})
ck("the total row typed", r.status_code == 200, r.text[:300])
b = r.json()
t = next(x for x in b["progress"] if x["sheet"] == SH)
want = sum(x["amount"] or 0 for x in t["lines"] if x["r"] in (first, last))
ck("Work done shows the total row with the SUM of the lines", [(x["label"], round(x["amount"], 2)) for x in t["totals"]] == [("TOTAL - VARIATION ORDER - 05", round(want, 2))], t["totals"])
ck("never a line, never counted twice", len(t["lines"]) == n0 and abs(b["total_due"] - due0) < 0.01, (len(t["lines"]), n0, b["total_due"], due0))
ln = next(x for x in t["lines"] if x["r"] == last)
b = c.put(U, headers=H, json={"set": {SH: {ln["tot_key"]: (ln["prev"] or 0) + 0.5}}}).json()
t = next(x for x in b["progress"] if x["sheet"] == SH)
now = (ln["amount"] or 0) * 0.5
ck("50% on a line: the total row's This month moves by it", abs((t["totals"][0]["now"] or 0) - now) < 0.02, (t["totals"][0], now))
ck("50% on a line: the total due goes up once", b["total_due"] - due0 > 0 and abs((b["total_due"] - due0) - b["total_due"] + due0) < 1e-9 and b["total_due"] - due0 < now * 1.06 + 1, (b["total_due"], due0, now))
# the file's own "TOTAL FOR SITE WORKS" under an item (913 MC Scope): not shown - only a total put in on the bill
_s = {"cells": {}, "maxr": 20}
_t = {"desc_c": 2, "amount_c": 6, "tot_c": 9}
_v = {"5,6": 100.0, "6,2": "TOTAL FOR SITE WORKS", "6,6": 100.0}
ck("the file's own total rows are not shown", EB._sub_totals(_s, _t, [{"r": 5}], [], _v, {}) == [], EB._sub_totals(_s, _t, [{"r": 5}], [], _v, {}))
ck("one typed on the bill is", len(EB._sub_totals(_s, _t, [{"r": 5}], [], _v, {"6,2": "TOTAL FOR SITE WORKS"})) == 1)
print("\nall passed" if not FAIL else f"\n{len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
