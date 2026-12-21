"""Authority fees carried ONCE (21/12/2026, 912 IPA 11: a 140.00 fee of IPA 08 was carried again by IPA 9, 10 and 11).
- a Pending bill's carry brings only the fees ENTERED in that bill, one line each, named after it and with its
  invoice reference: "Carried from IPA 01 (Pending) - Change Contractor Fee" | WIFCT385232 | 520.00;
- never a carried line again: a later bill while both are still Pending carries nothing (IPA 2 entered none, and
  IPA 1's fee was claimed on IPA 2 already);
- the original bill marked Received: the carried fee comes off the Draft at once;
- a bill sent before this rule that carried a sum ("Carried from Payment Application No 1 (Pending)"): that bill's
  fees are not carried again either.
    python3 tests/run_all.py bill_carry_once
"""
import os, sys, subprocess, warnings, re
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs("/tmp/claude-0/bills", exist_ok=True)
T = "/tmp/claude-0/bills/ipa01-925-co.xlsx"
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_925.py"), T], check=True, capture_output=True)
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
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {str(x)[:700]}"))
    if not ok:
        FAIL.append(n)


H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "admin", "password": "changeme123"}).json()["access_token"]}
c.post("/store/est/projects", headers=H, json={"code": "912C", "name": "Villa 912C", "client": "x"})
pid = next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p.get("code") == "912C")
r = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid), "role": "template_ipa1"},
           files={"file": ("t.xlsx", open(T, "rb").read(), "application/octet-stream")})
fid = r.json()["id"]
if r.json().get("fees_found"):
    c.post(f"/store/est/ipa/format/{fid}/fees", headers=H, json={"add": True})


def new():
    r = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid})
    assert r.status_code == 200, r.text
    return c.get(f"/store/est/ipa/bill/{r.json()['id']}", headers=H).json()


carried = lambda b: [(x["desc"]["value"], (x.get("ref") or {}).get("value"), x["amount"]["value"]) for x in b["fees"][0]["rows"] if x.get("carry")]
b1 = new()
ck("IPA 1: its own fee 520.00", b1["fees"][0]["total"] == 520, b1["fees"][0])
c.post(f"/store/est/ipa/bill/{b1['id']}/status", headers=H, json={"status": "Submitted"})
b2 = new()
ck("IPA 2 (IPA 1 Pending): IPA 1's fee carried once, named after IPA 1, with its invoice reference",
   carried(b2) == [("Carried from IPA 01 (Pending) - Change Contractor Fee", "WIFCT385232", 520.0)] and b2["fees"][0]["total"] == 520, carried(b2))
due2 = b2["total_due"]
# the original bill marked Received on IPA 2: the carried fee comes off at once
pay = next(x for x in b2["payments"][0]["rows"] if re.search(r"No\.?\s*0?1\b", str(x["desc"]["value"] or "")))
rk = pay["received"]["key"]
b2r = c.put(f"/store/est/ipa/bill/{b2['id']}", headers=H, json={"set": {b2["payments"][0]["sheet"]: {rk: "2026-12-20"}}}).json()
ck("IPA 1 marked Received: the carried fee is off IPA 2 straight away", carried(b2r) == [] and (b2r["fees"][0]["total"] or 0) == 0, carried(b2r))
b2p = c.put(f"/store/est/ipa/bill/{b2['id']}", headers=H, json={"set": {b2["payments"][0]["sheet"]: {rk: "Pending"}}}).json()
ck("...Pending again: back once", carried(b2p) == [("Carried from IPA 01 (Pending) - Change Contractor Fee", "WIFCT385232", 520.0)], carried(b2p))
c.post(f"/store/est/ipa/bill/{b2['id']}/status", headers=H, json={"status": "Submitted"})
b3 = new()
ck("IPA 3 (IPA 1 and IPA 2 still Pending): nothing carried - IPA 2 entered no fee, IPA 1's was claimed on IPA 2",
   carried(b3) == [] and (b3["fees"][0]["total"] or 0) == 0, (carried(b3), b3["fees"][0]["total"]))
ear = [e for e in b3["fees"][0]["earlier"] if str(e.get("desc") or "").startswith("Carried from")]
ck("IPA 3's 'Claimed in earlier bills': IPA 2's carried line marked a carried copy of IPA 01's fee",
   ear and all("carried copy of IPA 01 fee" in (e.get("note") or "") for e in ear), ear)
# a bill sent before 21/12/2026 that carried IPA 1's fees as one sum: not carried again
db.expire_all()
x2 = db.get(EB.EstBill, b2["id"]); inp = EB._inputs(x2)
for sh, d in inp.items():
    if isinstance(d, dict) and d.get("_carry"):
        d["_carry"] = [{"from": b1["id"], "label": "Payment Application No 1", "amount": 520.0}]
x2.inputs = EB.json.dumps(inp); db.commit()
x3 = db.get(EB.EstBill, b3["id"]); x3.inputs = EB.json.dumps(EB._inputs(x3)); db.commit()
b3b = c.get(f"/store/est/ipa/bill/{b3['id']}", headers=H).json()
ck("a bill sent before the rule carried IPA 1's sum: IPA 3 still carries nothing", carried(b3b) == [], carried(b3b))
print("\nall passed" if not FAIL else f"\n{len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
