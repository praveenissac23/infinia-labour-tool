"""Read-only: every project's authority fees claimed more than once through carried lines (21/12/2026, 912: a 140.00
fee of IPA 08 carried again by IPA 9, 10 and 11). For Accounts to check whether a fee was paid more than once.
Changes nothing. Run from app/ like bill_debug.py:  ../venv/bin/python ../deploy/carry_review.py"""
import os, re, sys, warnings
warnings.filterwarnings("ignore")
for k in ("INFINIA_NO_SCHED", "INFINIA_NO_PUSH", "INFINIA_NO_MAIL"):
    os.environ.setdefault(k, "1")
sys.path.insert(0, os.getcwd())
import main  # noqa: F401
import est_bills as EB, est_bills_engine as BE, estimation as E
from database import SessionLocal

db = SessionLocal(autoflush=False)
db.commit = lambda: None
found = 0
for p in db.query(E.EstProject).order_by(E.EstProject.code).all():
    bills = db.query(EB.EstBill).filter(EB.EstBill.project_id == p.id).order_by(EB.EstBill.seq).all()
    if not bills:
        continue
    by_id = {b.id: b for b in bills}
    chains = {}                          # original bill label -> [(bill label, status, amount, text)]
    for b in bills:
        try:
            fmt = db.get(EB.EstBillFormat, b.format_id)
            inp = EB._inputs(b)
            model = EB._bill_model(fmt, inp)
            vals = BE.calculate(model, inp)
        except Exception as e:  # noqa: BLE001
            print(f"{p.code} bill {b.label}: could not read - {e}")
            continue
        for t in model.get("map", {}).get("fees", []):
            sh, cols = t["sheet"], t["cols"]
            v = vals.get(sh, {})
            for r, k in BE.fee_bill_rows(model, inp, t):
                d = " ".join(str(v.get(f"{r},{cols['desc']}") or "").split())
                a = v.get(f"{r},{cols['amount']}")
                m = EB.CARRY_RE.match(d)
                if k != "line" or not m or not isinstance(a, (int, float)) or not a:
                    continue
                nums = re.findall(r"\d+", m.group(1))
                org = EB._carry_origin(db, b, int(nums[-1]), bills) if nums else None
                chains.setdefault(org or "?", []).append((b.label, b.status, float(a), d))
    for org, rows in chains.items():
        if len(rows) < 2:
            continue
        found += 1
        ob = EB._bill_by_no(bills, int(re.findall(r"\d+", org)[-1])) if org != "?" and re.findall(r"\d+", org) else None
        own = EB._own_fee_lines(db, ob) if ob else []
        refs = ", ".join(f"{x['ref'] or x['desc']} {x['amount']:,.2f}" for x in own) or "-"
        print(f"\n{p.code}: fees of bill {org} ({refs}) carried {len(rows)} times:")
        for lab, st, a, d in rows:
            print(f"   bill {lab} ({st}): {a:,.2f}  {d}")
        print(f"   on {len(rows) + 1} bills in all (entered once + carried {len(rows)}); carried amounts {sum(a for _, _, a, _ in rows):,.2f} - "
              f"Accounts to check which of these the client paid")
print(f"\n{found} chain(s) found")
