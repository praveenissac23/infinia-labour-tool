"""Read-only: each current employee's gratuity today - without the MOHRE rule (absence / unpaid days out) next to
with it (25/12/2026: every service day counts). Changes nothing. Run from app/ like bill_debug.py."""
import os, sys, warnings
warnings.filterwarnings("ignore")
for k in ("INFINIA_NO_SCHED", "INFINIA_NO_PUSH", "INFINIA_NO_MAIL"):
    os.environ.setdefault(k, "1")
sys.path.insert(0, os.getcwd())
import main as M, models
from database import SessionLocal
from datetime import date
AT = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else None   # e.g. 2026-12-26: the figures as of that day

db = SessionLocal(autoflush=False)
db.commit = lambda: None
rule = M.all_days_are_service
tot_old = tot_new = 0.0
n = 0
for (eid,) in db.query(models.Employee.id).filter(models.Employee.active == True, models.Employee.terminated_on.is_(None)).order_by(models.Employee.staff.desc(), models.Employee.name):  # noqa: E712
    e = db.get(models.Employee, eid)
    M.all_days_are_service = lambda *a, **k: False
    o = M.gratuity_detail(e, db, AT) if AT else M.gratuity_detail(e, db)
    M.all_days_are_service = rule
    g = M.gratuity_detail(e, db, AT) if AT else M.gratuity_detail(e, db)
    if abs(g["amount"] - o["amount"]) >= 0.01:
        n += 1
        tot_old += o["amount"]; tot_new += g["amount"]
        print(f"{'Office' if e.staff else 'Labour'} | {e.name} | basic {e.basic_salary or 0:,.0f} | days not counted {o['unpaid_days']:g} -> {g['unpaid_days']:g}"
              f" | {o['amount']:,.2f} -> {g['amount']:,.2f} | +{g['amount'] - o['amount']:,.2f}")
    db.expire_all()
print(f"{n} people change | total {tot_old:,.2f} -> {tot_new:,.2f} | +{tot_new - tot_old:,.2f}")
