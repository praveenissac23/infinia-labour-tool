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

db = SessionLocal(autoflush=False)
db.commit = lambda: None          # an old format re-read on the way saves its model - not here: nothing is written
names = {p.id: p.code for p in db.query(E.EstProject).all()}
ids = [i for (i,) in db.query(EB.EstBill.id).order_by(EB.EstBill.project_id, EB.EstBill.id)]
diff = 0
for bid in ids:
    b = db.get(EB.EstBill, bid)
    try:
        fmt = db.get(EB.EstBillFormat, b.format_id)
        inp = EB._inputs(b)
        model = EB._bill_model(fmt, inp)
        if (b.status or "Draft") in EB.OPEN_STATUS:
            _, vals = EB._calc(model, inp)
        else:                                   # a bill sent: worked out as it is shown and printed
            vals = EB.BE.calculate(model, inp)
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
    db.rollback(); db.expire_all(); gc.collect()
print(f"{len(ids)} bills checked, {diff} different")
