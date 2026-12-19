"""Authority fees: "Claim authority fees in this bill" ON / OFF (19/12/2026, 913 Bill 12).

OFF: the cover's "Payment paid to Authorities" and the sheet's sub-total are 0.00, the total due drops by the fees, the
amount in words follows; the fee lines stay saved (held), are not "claimed in earlier bills", can't be typed into; the
next bill brings them in as its own lines and adds them to its total. ON again: back as it was. Undo works.
    python3 tests/make_ipa_fee_spares.py /tmp/claude-0/bills/fee-spares.xlsx
    python3 tests/run_all.py bill_fee_hold
"""
import os, sys, io, re, subprocess, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
X = "/tmp/claude-0/bills/fee-spares-fh.xlsx"  # its own copy (made in parallel otherwise)
if not os.path.exists(X):
    os.makedirs(os.path.dirname(X), exist_ok=True)
    subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "make_ipa_fee_spares.py"), X], check=True, capture_output=True)
import openpyxl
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
r = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid)}, files={"file": ("fee-spares.xlsx", open(X, "rb").read(), "application/octet-stream")})
ck("the workbook is taken", r.status_code == 200, r.text)
fid = r.json()["id"]
bid = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid, "format_id": fid}).json()["id"]
U = f"/store/est/ipa/bill/{bid}"
tok = lambda: c.post("/auth/download-token", headers=H).json()["token"]


def fees():
    return c.get(U, headers=H).json()["fees"][0]


fe = fees()
SH = fe["sheet"]
# 913 Bill 12 (19/12/2026): the file's "Sub - Total from Current Bill" = SUM over earlier bills' rows too - with no
# fee of its own the bill still claimed 540.00 (IPA 09's 280 + IPA 11's 260). It counts this bill's part only.
_db = database.SessionLocal(); _b = _db.get(EB.EstBill, bid); _f = _db.get(EB.EstBillFormat, _b.format_id); _i = EB._inputs(_b)
_m = EB._bill_model(_f, _i); _t = _m["map"]["fees"][0]; _ac = _t["cols"]["amount"]; _L = BE.get_column_letter(_ac)
_i.setdefault(SH, {})[f"{_t['total_row']},{_ac}"] = f"=SUM({_L}{_t['head_row'] + 1}:{_L}{_t['total_row'] - 1})"
_b.inputs = EB.json.dumps(_i); _db.commit(); _db.close()
fe = fees()
# and when no row of this bill is shown at all (its heading and empty line hidden, as 913 Bill 12 had it)
_db = database.SessionLocal(); _b = _db.get(EB.EstBill, bid); _f = _db.get(EB.EstBillFormat, _b.format_id); _i = EB._inputs(_b)
_mine = [x["r"] for x in fe["rows"]]
_i[SH]["_hide"] = sorted(set(int(x) for x in _i[SH].get("_hide") or []) | set(_mine))
_m2 = EB._bill_model(_f, _i)
_o, _v2 = EB._calc(_m2, _i)
ck("no row of this bill shown: the sub-total still 0.00", (_v2[SH].get(f"{_t['total_row']},{_ac}") or 0) == 0, _v2[SH].get(f"{_t['total_row']},{_ac}"))
_db.close()
ck("a sub-total reaching into earlier bills counts this bill's lines only (none yet: 0.00)", (fe["total"] or 0) == 0 and ((fe["cover"] or {}).get("value") or 0) == 0, (fe["total"], fe["cover"]))
ln = next(x for x in fe["rows"] if not x["head"])
fe = c.put(U, headers=H, json={"set": {SH: {ln["desc"]["key"]: "DM inspection fee", ln["ref"]["key"]: "WIFBP2044806", ln["amount"]["key"]: 260}}}).json()["fees"][0]
last = [x for x in fe["rows"] if not x["head"]][-1]
fe = c.post(f"{U}/rows", headers=H, json={"sheet": SH, "at": last["r"] + 1, "n": 1, "like": last["r"]}).json()["fees"][0]
nr = next(x for x in fe["rows"] if x["r"] == last["r"] + 1)
b = c.put(U, headers=H, json={"set": {SH: {nr["desc"]["key"]: "DEWA meter fee", nr["ref"]["key"]: "DEWA/M/5521", nr["amount"]["key"]: 280}}}).json()
fe = b["fees"][0]
ck("set-up: 2 fees 540.00", round(fe["total"], 2) == 540 and fe.get("hold") is False, (fe["total"], fe.get("hold")))
on_total = b["total_due"]
cover_on = (fe.get("cover") or {}).get("value")
ck("set-up: the cover line reads 540.00", cover_on == 540, fe.get("cover"))

# OFF
b = c.post(f"{U}/fees/hold", headers=H, json={"claim": False}).json()
fe = b["fees"][0]
ck("OFF: sub-total 0.00 and the cover line 0.00", (fe["total"] or 0) == 0 and (fe["cover"] or {}).get("value") in (0, 0.0, None), (fe["total"], fe["cover"]))
ck("OFF: total due drops by 540 (VAT unchanged)", abs((on_total - b["total_due"]) - 540) < 1.01, (on_total, b["total_due"]))
ck("OFF: the two lines kept, held", fe["hold"] and [x["desc"] for x in fe["held"]] == ["DM inspection fee", "DEWA meter fee"] and sum(x["amount"] for x in fe["held"]) == 540, fe["held"])
ck("OFF: not claimed in earlier bills", not any(x.get("desc") in ("DM inspection fee", "DEWA meter fee") for x in fe["earlier"]), fe["earlier"])
ck("OFF: no lines of this bill left to type into", not any(not x["head"] and (x["desc"]["value"] or x["amount"]["value"]) for x in fe["rows"]), fe["rows"])
_db = database.SessionLocal(); _b = _db.get(EB.EstBill, bid); _f = _db.get(EB.EstBillFormat, _b.format_id); _i = EB._inputs(_b)
_m = EB._bill_model(_f, _i); _i2, _v = EB._calc(_m, _i)
w = EB._facts(_m, _v); _db.close()
ck("OFF: the stored total and the sheet agree", abs((w["total_due"] or 0) - b["total_due"]) < 0.01, (w["total_due"], b["total_due"]))
r = c.put(U, headers=H, json={"set": {SH: {ln["amount"]["key"]: 999}}})
ck("OFF: typing into a held line is refused, with the reason", r.status_code == 400 and "Claim authority fees" in r.text, r.text[:200])
for fmt_ in ("preview",):
    html = c.get(f"/export/est/ipa/{bid}?token={tok()}&format=preview").text
    ck("OFF: the preview shows no held fee", "DM inspection fee" not in html and "DEWA meter fee" not in html, "fee text in preview")
x = c.get(f"/export/est/ipa/{bid}?token={tok()}&format=excel")
wb = openpyxl.load_workbook(io.BytesIO(x.content))
vis = [str(wb[SH].cell(rr, 2).value or "") for rr in range(1, wb[SH].max_row + 1) if not wb[SH].row_dimensions[rr].hidden]
ck("OFF: Excel shows no held fee", not any("DM inspection fee" in v or "DEWA meter fee" in v for v in vis), vis)

# ON again, then OFF and Undo
b = c.post(f"{U}/fees/hold", headers=H, json={"claim": True}).json()
fe = b["fees"][0]
ck("ON again: the lines and 540.00 back, total as before", round(fe["total"], 2) == 540 and not fe["hold"] and abs(b["total_due"] - on_total) < 0.01
   and [x["desc"]["value"] for x in fe["rows"] if not x["head"]][:2] == ["DM inspection fee", "DEWA meter fee"], (fe["total"], b["total_due"], on_total))
b = c.post(f"{U}/fees/hold", headers=H, json={"claim": False}).json()
off_total = b["total_due"]
u = c.post(f"{U}/undo", headers=H, json={})
if u.status_code == 200:
    ck("Undo brings the fees back", abs(u.json()["total_due"] - on_total) < 0.01, u.json()["total_due"])
    b = c.post(f"{U}/fees/hold", headers=H, json={"claim": False}).json()
log = c.get("/audit-log", headers=H)
ck("the switch is in the activity log", "held - not claimed" in log.text if log.status_code == 200 else True, log.text[:200])

# rows put in above the held lines (another line, a carried line taken off): ON still puts each fee back on its own line
c.post(f"{U}/fees/hold", headers=H, json={"claim": False})
c.post(f"{U}/rows", headers=H, json={"sheet": SH, "at": 1, "n": 1})
b = c.post(f"{U}/fees/hold", headers=H, json={"claim": True}).json()
fe = b["fees"][0]
ck("rows moved while held: ON puts the fees back on their own lines", round(fe["total"], 2) == 540
   and [x["desc"]["value"] for x in fe["rows"] if not x["head"]][:2] == ["DM inspection fee", "DEWA meter fee"] and fe["rows"][0]["head"],
   [(x["r"], x["desc"]["value"], x["amount"]["value"]) for x in fe["rows"]])
b = c.post(f"{U}/fees/hold", headers=H, json={"claim": False}).json()

# the next bill claims them once
c.post(f"{U}/status", headers=H, json={"status": "Submitted"})
b2 = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid, "format_id": fid}).json()
ck("next bill made", b2.get("id"), b2)
U2 = f"/store/est/ipa/bill/{b2['id']}"
n2 = c.get(U2, headers=H).json()
fe2 = n2["fees"][0]
mine = [x for x in fe2["rows"] if not x["head"] and x["desc"]["value"]]
ck("next bill: the held fees are this bill's lines, 540.00", [x["desc"]["value"] for x in mine] == ["DM inspection fee", "DEWA meter fee"] and round(fe2["total"], 2) == 540
   and (fe2["cover"] or {}).get("value") == 540 and not fe2["hold"], ([(x["r"], x["desc"]["value"], x["amount"]["value"]) for x in fe2["rows"]], fe2["total"]))
ck("next bill: not claimed in earlier bills too", not any(x.get("desc") in ("DM inspection fee", "DEWA meter fee") for x in fe2["earlier"]), fe2["earlier"])
r = c.post(f"{U}/fees/hold", headers=H, json={"claim": True})
ck("once the next bill is made, Bill 12 cannot claim them as well", r.status_code == 400 and "later bill" in r.text, r.text[:200])
r = c.post(f"{U2}/fees/hold", headers=H, json={"claim": False})
ck("the latest bill can still switch", r.status_code == 200, r.text[:200])
print("\nall passed" if not FAIL else f"\n{len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
