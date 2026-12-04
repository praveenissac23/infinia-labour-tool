"""908 (04/12/2026): VO-03 put into the Amendment Log of the bill being made with the normal deploy (est_onetime
vo908_v03), from the figures read out of 908_-V03-_Additional_works_R5.xlsx (deploy/vo908_v03_r5.json) - exactly as
"Import VO file" does it; once; nothing when the bill already has VO-03.
    python3 tests/run_all.py bill_vo_onetime
"""
import os, sys, json, subprocess, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs("/tmp/claude-0/bills", exist_ok=True)
F = "/tmp/claude-0/bills/ipa-908-onetime.xlsx"          # its own file: tests run side by side
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_908.py"), F], check=True, capture_output=True)
import database, models, auth
models.Base.metadata.create_all(database.engine)
from fastapi.testclient import TestClient
import main as M
import estimation as E, est_bills as EB, est_bills_engine as BE, est_onetime as OT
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
c.post("/store/est/projects", headers=H, json={"code": "908", "name": "Villa 908", "client": "Test client"})
pid = next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p["code"] == "908")
p = db.get(E.EstProject, pid); p.plot_no = "3471008"; db.commit()
for v in db.query(E.EstVariation).filter(E.EstVariation.project_id == pid, E.EstVariation.ref == "V03").all():
    db.delete(v)
db.add(E.EstVariation(project_id=pid, seq=3, ref="V03", title="VARIATION FOR ADDITIONAL WORK", status="Submitted", submitted_amount=97585.65)); db.commit()
db.query(models.Setting).filter(models.Setting.key == "est_onetime_vo908_v03_20261204").delete(); db.commit()
fid = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid), "role": "template_ipa1"},
             files={"file": ("908-IPA.xlsx", open(F, "rb").read(), "application/octet-stream")}).json()["id"]
c.post(f"/store/est/ipa/format/{fid}/fees", headers=H, json={"add": False})
bid = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid}).json()["id"]
b = db.get(EB.EstBill, bid); b.status = "Returned to Prepared by"; db.commit()     # as 908 Interim Bill 9 is on live
OT.VO908_CASE = {"label": "0", "format_id": b.format_id}
OT.vo908_v03(database.SessionLocal)
ck("another bill than the one checked (label): nothing imported", not any(ln.get("vo") for ln in next(x for x in c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()["progress"] if x["sheet"] == "Amendment Log")["lines"]))
OT.VO908_CASE = {"label": str(b.label).strip(), "format_id": b.format_id}
due0 = c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()["total_due"]
OT.vo908_v03(database.SessionLocal)
bj = c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()
t = next(x for x in bj["progress"] if x["sheet"] == "Amendment Log")
vo = [ln for ln in t["lines"] if ln.get("vo")]
ck("with the deploy: VO-03's 21 lines on the Amendment Log (03.1 ... 03.21), awaiting approval (V03 Submitted)",
   len(vo) == 21 and vo[0]["item"] == "03.1" and vo[-1]["item"] == "03.21" and all(ln["vo"]["state"] in ("awaiting", "absorbed") for ln in vo), [(ln["item"], ln.get("vo")) for ln in vo][:3])
ck("the real file's wording: 03.4 'Additional blockwork ... Location: GF - Guest Bath Closure'", "Location: GF - Guest Bath Closure" in next(ln for ln in t["lines"] if ln["item"] == "03.4")["desc"])
ck("TOTAL DUE unchanged while V03 awaits approval", bj["total_due"] == due0, (bj["total_due"], due0))
b = db.get(EB.EstBill, bid); db.refresh(b)
meta = json.loads(b.inputs)["Amendment Log"]["_vos"][0]
ck("kept: VO-03, total 97,585.65, 21 lines, from 908_-V03-_Additional_works_R5.xlsx", meta["vo"] == 3 and abs(meta["total"] - 97585.65) < 0.005 and meta["count"] == 21 and "R5" in meta["file"], meta.get("file"))
ck("written to the activity log", db.query(models.AuditLog).filter(models.AuditLog.action == "est_bill_vo", models.AuditLog.details.like("%VO-03 imported%")).count() == 1)
OT.vo908_v03(database.SessionLocal)
b = db.get(EB.EstBill, bid); db.refresh(b)
ck("runs once: nothing added twice", len([ln for ln in next(x for x in c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()["progress"] if x["sheet"] == "Amendment Log")["lines"] if ln.get("vo")]) == 21)
v = db.query(E.EstVariation).filter(E.EstVariation.project_id == pid, E.EstVariation.ref == "V03").first()
v.status, v.approved_amount = "Approved", 97585.65; db.commit()
bj = c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()
t = next(x for x in bj["progress"] if x["sheet"] == "Amendment Log")
import est_bills as _EB
ck("the import's undo label is not left over for later changes", _EB._WHY.get() is None, _EB._WHY.get())
ck("V03 approved in the register: its lines count (03.8 = 38,625.00) and take %", next(ln for ln in t["lines"] if ln["item"] == "03.8")["amount"] == 38625 and not next(ln for ln in t["lines"] if ln["item"] == "03.8").get("locked"))
print("\nFAILED:" if FAIL else "\nALL PASS", FAIL)
c.__exit__(None, None, None)
sys.exit(1 if FAIL else 0)
