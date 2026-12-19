"""Read-only: how a client bill's total is worked out, cell by cell (19/12/2026). Changes nothing.
    sudo -u infinia bash -c 'cd ~/infinia-labour-tool/app && DATABASE_URL=$(sudo cat /proc/$(systemctl show infinia -p MainPID --value)/environ | tr "\\0" "\\n" | grep ^DATABASE_URL= | cut -d= -f2-) INFINIA_NO_SCHED=1 ../venv/bin/python ../deploy/bill_debug.py 913 12'
"""
import os, sys, warnings
warnings.filterwarnings("ignore")
os.environ.setdefault("INFINIA_NO_SCHED", "1")
os.environ.setdefault("INFINIA_NO_PUSH", "1")
os.environ.setdefault("INFINIA_NO_MAIL", "1")
sys.path.insert(0, os.getcwd())
import main  # noqa: F401 - loads the app the way the server does (estimation imports main)
import est_bills as EB, est_bills_engine as BE, estimation as E
from database import SessionLocal

code, label = sys.argv[1], sys.argv[2]
db = SessionLocal()
p = db.query(E.EstProject).filter(E.EstProject.code == code).first()
b = next(x for x in db.query(EB.EstBill).filter(EB.EstBill.project_id == p.id).all() if (x.label or "") == label)
fmt = db.get(EB.EstBillFormat, b.format_id)
inp = EB._inputs(b)
model = EB._bill_model(fmt, inp)
inp2, vals = EB._calc(model, inp)
mp = model["map"]
td = mp["total_due"]
print(f"bill {b.id} '{b.label}' {b.status} stored total {b.total_due}")
s = next(x for x in model["sheets"] if x["name"] == td["sheet"])
def show(sh, r0, r1, cols):
    sx = next(x for x in model["sheets"] if x["name"] == sh)
    for r in range(r0, r1 + 1):
        out = []
        for c in cols:
            cell = sx["cells"].get(f"{r},{c}") or {}
            v = vals.get(sh, {}).get(f"{r},{c}")
            i = (inp2.get(sh) or {}).get(f"{r},{c}")
            if v is None and not cell and i is None:
                continue
            out.append(f"[{c}] v={str(v)[:40]!s} f={str(cell.get('f',''))[:50]} in={str(i)[:30]}")
        if out:
            print(f"  {sh}!{r}: " + " | ".join(out))
print("COVER", td)
show(td["sheet"], td["r"] - 9, td["r"] + 1, range(1, td["c"] + 3))
print("hidden", s.get("hidden_rows"), "blank", (inp2.get(td["sheet"]) or {}).get("_blank"), "rows", (inp2.get(td["sheet"]) or {}).get("_rows"))
for pm in mp.get("payments", []):
    print("PAYMENTS", pm)
    show(pm["sheet"], pm["head_row"], pm["total_row"] + 1, [pm["cols"].get(k) for k in ("desc", "submitted", "received", "amount") if pm["cols"].get(k)])
    print("blank", (inp2.get(pm["sheet"]) or {}).get("_blank"), "rows", (inp2.get(pm["sheet"]) or {}).get("_rows"))
