"""Read-only: every client bill's saved total next to the total worked out now (19/12/2026). Changes nothing.
Run from app/ with the live DATABASE_URL (same as bill_debug.py). One bill at a time (memory cap)."""
import os, sys, warnings, gc
warnings.filterwarnings("ignore")
for k in ("INFINIA_NO_SCHED", "INFINIA_NO_PUSH", "INFINIA_NO_MAIL"):
    os.environ.setdefault(k, "1")
sys.path.insert(0, os.getcwd())
import main  # noqa: F401
import est_bills as EB, estimation as E
from database import SessionLocal

db = SessionLocal()
names = {p.id: p.code for p in db.query(E.EstProject).all()}
ids = [b.id for b in db.query(EB.EstBill).order_by(EB.EstBill.project_id, EB.EstBill.id).all()]
diff = 0
for bid in ids:
    b = db.get(EB.EstBill, bid)
    try:
        fmt = db.get(EB.EstBillFormat, b.format_id)
        inp = EB._inputs(b)
        model = EB._bill_model(fmt, inp)
        _, vals = EB._calc(model, inp)
        td = model["map"]["total_due"]
        now = vals.get(td["sheet"], {}).get(f"{td['r']},{td['c']}")
        now = round(float(now or 0), 2)
    except Exception as e:  # noqa: BLE001
        print(f"{names.get(b.project_id)} bill {b.label} ({b.status}): could not work out - {e}")
        continue
    saved = round(float(b.total_due or 0), 2)
    if abs(now - saved) > 0.5:
        diff += 1
        print(f"{names.get(b.project_id)} bill {b.label} ({b.status}): saved {saved:,.2f}  now {now:,.2f}")
    db.expire_all(); gc.collect()
print(f"{len(ids)} bills checked, {diff} different")
