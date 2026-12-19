"""913 Interim Bill 12 (19/12/2026): VO-05 out of the Cost Proposal Log onto its own sheet "V05", a copy of V03, placed
after V03, with its line on the Summary under V03 (app/est_vosheet.py). Dry run by default - add --apply to save.
Every figure is checked before anything is saved: All sections and TOTAL DUE unchanged, Cost Proposal Log back to its
own lines, V05 = 283,750.00 / 14 lines, REVISED CONTRACT VALUE unchanged, and a trial 50% on V05 item 11 (not saved)
must raise TOTAL DUE by 44,625.00 once. Run from app/ with DATABASE_URL set (the test copy first)."""
import json, os, sys, warnings
warnings.filterwarnings("ignore")
for k in ("INFINIA_NO_SCHED", "INFINIA_NO_PUSH", "INFINIA_NO_MAIL"):
    os.environ.setdefault(k, "1")
sys.path.insert(0, os.getcwd())
import main  # noqa: F401
import models, est_bills as EB, est_vosheet as VS, estimation as E
from database import SessionLocal

APPLY = "--apply" in sys.argv
db = SessionLocal()
REAL_COMMIT = db.commit
db.commit = db.flush                      # saved only at the very end, after every check
p = db.query(E.EstProject).filter(E.EstProject.code == "913").first()
b = next(x for x in db.query(EB.EstBill).filter(EB.EstBill.project_id == p.id).all() if (x.label or "") == "12")
if b.status not in EB.OPEN_STATUS:
    sys.exit(f"Bill 12 is {b.status} - nothing changed.")
admin = db.query(models.User).filter(models.User.role == "admin").order_by(models.User.id).first()


def picture(tag):
    fmt, model, inp, vals = VS._state(db, b)
    prog = EB._progress(model, vals, inp)
    out = {}
    for t in prog:
        v = round(sum(l["amount"] or 0 for l in t["lines"]), 2)
        out[t["sheet"]] = (v, len(t["lines"]))
    f = EB._facts(model, vals)
    S = vals.get("Summary", {})
    rr = next((int(k.split(",")[0]) for k, x in S.items() if isinstance(x, str) and x.strip().upper() == "REVISED CONTRACT VALUE"), None)
    rcv = S.get(f"{rr},3") if rr else None
    allv = round(sum(v for v, n in out.values()), 2)
    print(f"{tag}: " + " | ".join(f"{k} {v:,.2f} ({n})" for k, (v, n) in out.items()))
    print(f"{tag}: All sections {allv:,.2f} | REVISED CONTRACT VALUE {rcv if rcv is None else f'{rcv:,.2f}'} | TOTAL DUE {f['total_due']:,.2f}")
    return out, allv, rcv, f["total_due"]


sec0, all0, rcv0, due0 = picture("before")
inputs_before = b.inputs
hist0 = db.query(EB.func.max(EB.EstBillHist.id)).scalar() or 0
try:
    res = VS.move(db, b, admin, log_sheet="Cost Proposal Log", heading_re=r"VARIATION ORDER\s*-\s*0?5\b", model_sheet="V03", new_sheet="V05",
                  title="V05: Variation for VRF System & Revised Basement Layout",
                  project_row_text="PROJECT NAME: PROPOSED (B+G+1+R) RESIDENTIAL VILLA ON PLOT NO. 347-3106 (WS-25) AT SOBHA HARTLAND, DUBAI, UAE. FOR MR. ASIF AKBAR ALI DUNGERPURWALA",
                  summary_head="VARIATION ORDER - 05", summary_desc="Variation for VRF System & Revised Basement Layout")
except ValueError as e:
    db.rollback()
    sys.exit(f"Stopped - nothing saved: {e}")
print("moved:", res)
sec1, all1, rcv1, due1 = picture("after ")
bad = []
if abs(all1 - all0) > 0.01:
    bad.append(f"All sections {all0:,.2f} -> {all1:,.2f}")
if abs((due1 or 0) - (due0 or 0)) > 0.01:
    bad.append(f"TOTAL DUE {due0:,.2f} -> {due1:,.2f}")
if rcv0 is not None and abs((rcv1 or 0) - rcv0) > 0.01:
    bad.append(f"REVISED CONTRACT VALUE {rcv0:,.2f} -> {rcv1:,.2f}")
if sec1.get("V05") != (283750.0, 14):
    bad.append(f"V05 {sec1.get('V05')}")
cpl0, cpl1 = sec0.get("Cost Proposal Log"), sec1.get("Cost Proposal Log")
if not cpl1 or abs(cpl1[0] - (cpl0[0] - 283750)) > 0.01 or cpl1[1] != cpl0[1] - 14:
    bad.append(f"Cost Proposal Log {cpl0} -> {cpl1}")
fmt, model, inp, vals = VS._state(db, b)
V = vals.get("V05", {})
TITLE = "V05: Variation for VRF System & Revised Basement Layout"
if not any(V.get(f"{r},1") == TITLE for r in range(1, 6)):
    bad.append("the V05 title is not on the sheet: " + str([V.get(f"{r},1") for r in range(1, 6)]))
if not any(str(V.get(f"{r},1") or "").endswith("FOR MR. ASIF AKBAR ALI DUNGERPURWALA") for r in range(1, 6)):
    bad.append("the V05 project name row is not set")
S = vals.get("Summary", {})
print("Summary sections now:", " | ".join(f"{S.get(f'{r},1')} {str(S.get(f'{r},2') or '')[:40]}" for r in sorted(int(k.split(',')[0]) for k, x in S.items()
      if k.endswith(",1") and isinstance(x, str) and VS.ROMAN_RE.match(x.strip() or "-"))))
# a trial 50% on V05 item 11 - worked out, never saved
fmt, model, inp, vals = VS._state(db, b)
t = next(x for x in EB._progress(model, vals, inp) if x["sheet"] == "V05")
l11 = next(l for l in t["lines"] if l["item"] == "11")
trial = json.loads(json.dumps(inp))
trial.setdefault("V05", {})[l11["tot_key"]] = 0.5
_, tv = EB._calc(model, trial)
due_t = EB._facts(model, tv)["total_due"]
print(f"trial 50% on V05 item 11 ({l11['amount']:,.2f}): TOTAL DUE {due1:,.2f} -> {due_t:,.2f} (+{due_t - due1:,.2f})")
if abs((due_t - due1) - 44625) > 1.01:
    bad.append(f"trial 50% on item 11 gives +{due_t - due1:,.2f}, not +44,625.00")
if bad:
    db.rollback()
    sys.exit("Stopped - nothing saved: " + "; ".join(bad))
if APPLY:
    # one undo step for the whole move (not 40 small ones, some of which would leave the bill half moved)
    db.query(EB.EstBillHist).filter(EB.EstBillHist.bill_id == b.id, EB.EstBillHist.id > hist0).delete(synchronize_session=False)
    db.add(EB.EstBillHist(bill_id=b.id, user_id=admin.id, label="VO-05 moved to its own sheet V05", page="sheets", sheet="V05",
                          before=inputs_before, after=b.inputs, state="done"))
    E.M.log_action(db, admin.id, "est_bill_vo_sheet", "913 bill 12: VO-05 moved from the Cost Proposal Log onto its own sheet V05 (a copy of V03)")
    REAL_COMMIT()
    print("Saved.")
else:
    db.rollback()
    print("Dry run - every check passed, nothing saved. Add --apply to save.")
