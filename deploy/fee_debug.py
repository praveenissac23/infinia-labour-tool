"""Read-only: a bill's authority fees table, row by row (19/12/2026). Changes nothing. Run from app/ like bill_debug.py:
   ../venv/bin/python ../deploy/fee_debug.py 913 12"""
import os, sys, warnings
warnings.filterwarnings("ignore")
for k in ("INFINIA_NO_SCHED", "INFINIA_NO_PUSH", "INFINIA_NO_MAIL"):
    os.environ.setdefault(k, "1")
sys.path.insert(0, os.getcwd())
import main  # noqa: F401
import est_bills as EB, est_bills_engine as BE, estimation as E
from database import SessionLocal

db = SessionLocal(autoflush=False)
db.commit = lambda: None
code, label = sys.argv[1], sys.argv[2]
p = db.query(E.EstProject).filter(E.EstProject.code == code).first()
b = next(x for x in db.query(EB.EstBill).filter(EB.EstBill.project_id == p.id).all() if (x.label or "") == label)
fmt = db.get(EB.EstBillFormat, b.format_id)
inp = EB._inputs(b)
model = EB._bill_model(fmt, inp)
inp2, vals = EB._calc(model, inp)
for t in model["map"].get("fees", []):
    sh = t["sheet"]
    s = next(x for x in model["sheets"] if x["name"] == sh)
    print("FEES", t, "| this-bill head", EB._this_bill_head(model, inp2, t))
    kinds = dict(BE.fee_rows(model, inp2, t))
    hid = set(s.get("hidden_rows") or []) | set(int(x) for x in (inp2.get(sh) or {}).get("_hide") or [])
    for r in range(t["head_row"], t["total_row"] + 2):
        cells = []
        for k, c in t["cols"].items():
            key = f"{r},{c}"
            cell = s["cells"].get(key) or {}
            cells.append(f"{k}={str(vals.get(sh, {}).get(key))[:40]!s} f={cell.get('f', '')} in={str((inp2.get(sh) or {}).get(key))[:30]}")
        print(f"  r{r} {kinds.get(r, 'hidden' if r in hid else '-')}: " + " | ".join(cells))
    print("  _held:", (inp2.get(sh) or {}).get("_held"), "| _rows:", (inp2.get(sh) or {}).get("_rows"))
    print("  carry:", [x for x in (inp2.get(sh) or {}).get("_carry") or []])
    cov = EB._fee_cover(model, vals, t)
    print("  cover:", cov)
