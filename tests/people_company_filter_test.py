"""Staff register, company filter (24/12/2026): labour with the company only as words ("Infinia", from the
attendance sheets, no company picked) show under that company - Labour 75, Infinia picked, showed "No one here".
    python3 tests/run_all.py people_company_filter
"""
import os, sys
sys.path.insert(0, os.getcwd())
os.environ.setdefault("INFINIA_NO_PUSH", "1")
from fastapi.testclient import TestClient
import main, models, auth
from database import SessionLocal

FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  [{x}]"))
    if not ok:
        FAIL.append(n)


db = SessionLocal()
if not db.query(models.User).filter_by(username="pcf").first():
    db.add(models.User(username="pcf", hashed_password=auth.hash_password("p"), full_name="PCF", role="admin"))
inf = db.query(models.Company).filter(models.Company.name == "INFINIA CONTRACTING L.L.C.").first()
if not inf:
    inf = models.Company(name="INFINIA CONTRACTING L.L.C.", short_name="Infinia", active=True); db.add(inf)
pr = db.query(models.Company).filter(models.Company.name == "PRIME INFINIA").first()
if not pr:
    pr = models.Company(name="PRIME INFINIA", short_name="Prime Infinia", active=True); db.add(pr)
db.commit()
for code, co, cid in (("PCF1", "Infinia", None), ("PCF2", "Prime Infinia", None), ("PCF3", "Infinia", inf.id), ("PCF4", "Prime Infinia", pr.id)):
    db.add(models.Employee(emp_no=code, name=f"WORKER {code}", staff=False, company=co, company_id=cid, basic_salary=1000, total_salary=1200, active=True))
db.commit()
ids = (inf.id, pr.id); db.close()
with TestClient(main.app) as c:
    H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "pcf", "password": "p"}).json()["access_token"]}
    got = lambda cid: sorted(r["emp_no"] for r in c.get(f"/employees/people?group=labour&company_id={cid}", headers=H).json()["rows"] if r["emp_no"].startswith("PCF"))
    ck("Infinia picked: the labour typed 'Infinia' show, with those linked to it", got(ids[0]) == ["PCF1", "PCF3"], got(ids[0]))
    ck("Prime Infinia picked: only Prime Infinia's", got(ids[1]) == ["PCF2", "PCF4"], got(ids[1]))
print("\nall passed" if not FAIL else f"\n{len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
