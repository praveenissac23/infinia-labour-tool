"""The store keeper's LPO contact number (15/12/2026): the old numbers on the engineer list and the Store site give
way to the right one, matched by number; other people's numbers stay."""
import os, sys, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
from fastapi.testclient import TestClient
import main as M, models, est_onetime as OT
from database import SessionLocal
c = TestClient(M.app); c.__enter__()
fails = []
def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {x}"))
    if not ok: fails.append(n)
db = SessionLocal()
db.add_all([models.Engineer(name="Keeper A", mobile="94039202"), models.Engineer(name="KEEPER B", mobile="0566826227"),
            models.Engineer(name="Site Eng", mobile="0551112222"), models.Site(code="StoreX", incharge="Keeper A", incharge_mobile="0566826227")])
db.query(models.Setting).filter(models.Setting.key == "store_mobile_20261215").delete()   # the start-up run found nothing here
db.commit(); db.close()
OT.store_mobile(SessionLocal)
db = SessionLocal()
m = {e.name: e.mobile for e in db.query(models.Engineer).all()}
ck("old numbers replaced on the engineer list", m["Keeper A"] == "050 154 3164" and m["KEEPER B"] == "050 154 3164", m)
ck("someone else's number untouched", m["Site Eng"] == "0551112222", m)
ck("the site in-charge number too", db.query(models.Site).filter_by(code="StoreX").one().incharge_mobile == "050 154 3164")
db.close()
H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "admin", "password": "changeme123"}).json()["access_token"]}
db = SessionLocal(); ppl = M._lpo_people(db); db.close()
ck("a new LPO brings the new number for him", ppl["phones"].get("keeper a") == "050 154 3164", ppl["phones"])
db = SessionLocal(); e = db.query(models.Engineer).filter_by(name="Site Eng").one(); e.mobile = "0566826227"; db.commit(); db.close()
OT.store_mobile(SessionLocal)
db = SessionLocal()
ck("done once only", db.query(models.Engineer).filter_by(name="Site Eng").one().mobile == "0566826227"); db.close()
print("\n" + ("ALL PASSED" if not fails else f"{len(fails)} FAILED: {fails}"))
sys.exit(1 if fails else 0)
