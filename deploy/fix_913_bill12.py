"""913 Interim Bill 12 (19/12/2026), dry run by default (--apply saves):
 1) "Claim authority fees in this bill" OFF - authorities 0.00, the fees kept for Bill 13;
 2) TOTAL - VARIATION ORDER - 05 row after item 14 on the Cost Proposal Log (bold, SUM formulas over the VO-05 rows:
    Amount, Previous, This month, To date) - read only, never counted again in the section.
Stops without changing anything if the bill is not a Draft. Run from app/ like bill_debug.py."""
import os, re, sys, warnings
warnings.filterwarnings("ignore")
for k in ("INFINIA_NO_SCHED", "INFINIA_NO_PUSH", "INFINIA_NO_MAIL"):
    os.environ.setdefault(k, "1")
sys.path.insert(0, os.getcwd())
import main  # noqa: F401
import models, est_bills as EB, est_bills_engine as BE, estimation as E
from database import SessionLocal

APPLY = "--apply" in sys.argv
SH = "Cost Proposal Log"
LABEL = "TOTAL - VARIATION ORDER - 05"
db = SessionLocal()
REAL_COMMIT = db.commit
db.commit = db.flush                  # saved only at the very end, after every check (or not at all on a dry run)
p = db.query(E.EstProject).filter(E.EstProject.code == "913").first()
b = next(x for x in db.query(EB.EstBill).filter(EB.EstBill.project_id == p.id).all() if (x.label or "") == "12")
if b.status not in EB.OPEN_STATUS:
    sys.exit(f"Bill 12 is {b.status} - nothing changed.")
admin = db.query(models.User).filter(models.User.role == "admin").order_by(models.User.id).first()


def state():
    fmt = db.get(EB.EstBillFormat, b.format_id)
    inp = EB._inputs(b)
    model = EB._bill_model(fmt, inp)
    inp, vals = EB._calc(model, inp)
    return fmt, model, inp, vals


def show(tag):
    fmt, model, inp, vals = state()
    fe = EB._fees(model, vals, inp)
    t = EB._table(model, SH)
    lines = [ln["r"] for ln in t["lines"]]
    amt = sum(float(vals.get(SH, {}).get(f"{r},{t['amount_c']}") or 0) for r in lines if isinstance(vals.get(SH, {}).get(f"{r},{t['amount_c']}"), (int, float)))
    f = EB._facts(model, vals)
    words = ""
    for w in model["map"].get("words", []):
        words = BE.general(vals.get(w["sheet"], {}).get(f"{w['r']},{w['c']}"))
    print(f"{tag}: authorities {(fe[0]['cover'] or {}).get('value') if fe else '-'} | APP B sub-total {fe[0]['total'] if fe else '-'} | "
          f"Cost Proposal Log {amt:,.2f} ({len(lines)} lines) | TOTAL DUE {f['total_due']:,.2f} | {words}")


def sheet_totals():
    """Every row of the Cost Proposal Log whose words say total (the sheet's own totals), and the section's final row."""
    fmt, model, inp, vals = state()
    s_ = next(x for x in model["sheets"] if x["name"] == SH)
    t_ = EB._table(model, SH)
    v_ = vals.get(SH, {})
    out = {}
    for r in range(1, s_["maxr"] + 1):
        words = " ".join(str(v_.get("%d,%d" % (r, c)) or "") for c in range(1, t_["amount_c"]))
        if re.search(r"total", words, re.I) and not words.strip().upper().startswith(LABEL):
            out[words.strip()[:60]] = v_.get("%d,%d" % (r, t_["amount_c"]))
    pr = next((x for x in EB._progress(model, vals, inp) if x["sheet"] == SH), {})
    out["(section final row)"] = (pr.get("final") or {}).get("value")
    return out


# the sub-total "from Current Bill" counted earlier bills' fees again: worked out afresh (as the app now does on opening)
_fmt0, _m0, _i0, _v0 = state()
b.inputs = EB.json.dumps(_i0); EB._save_totals(b, _m0, _v0); db.flush()
show("before")
tot0 = sheet_totals()
print("sheet totals before:", tot0)
# 1) authority fees held
fmt, model, inp, vals = state()
own = [x for t_ in EB._fees(model, vals, inp) for x in t_["rows"] if not x["head"] and not x.get("carry") and (x["amount"]["value"] or 0)]
if own and not EB.fees_held(EB._inputs(b)):           # fees of its own: not claimed in this bill (the next bill claims them)
    EB.set_fee_hold(b.id, {"claim": False}, db, admin)
    fmt, model, inp, vals = state()
elif not own:
    print("Bill 12 has no authority fee of its own - nothing to hold; the sub-total now counts this bill only.")
fe = EB._fees(model, vals, inp)
if any((x["total"] or 0) or ((x["cover"] or {}).get("value") or 0) for x in fe):
    db.rollback()
    sys.exit("Authorities are not 0.00 after the switch (a carried line?) - nothing saved: "
             + str([(x["total"], (x["cover"] or {}).get("value")) for x in fe]))
# 2) the VO-05 total row
fmt, model, inp, vals = state()
s = next(x for x in model["sheets"] if x["name"] == SH)
t = EB._table(model, SH)
v = vals.get(SH, {})
dc = t.get("desc_c") or 2
if any(isinstance(v.get(f"{r},{dc}"), str) and v.get(f"{r},{dc}").strip().upper().startswith("TOTAL - VARIATION ORDER - 05") for r in range(1, s["maxr"] + 1)):
    print("The VO-05 total row is there already.")
else:
    heads = EB._heads(model, s, t, v, inp, {})
    vo5 = next((h["r"] for h in heads if "VARIATION ORDER - 05" in (h["desc"] or "").upper()), None)
    after = [ln["r"] for ln in t["lines"] if vo5 and ln["r"] > vo5]
    if not vo5 or len(after) != 14:
        sys.exit(f"VO-05 not as expected (heading row {vo5}, {len(after)} lines under it) - nothing changed.")
    first, last = vo5 + 1, max(after)
    at = last + 1
    EB.add_rows(b.id, {"sheet": SH, "at": at, "n": 1, "like": [last]}, db, admin)
    inp = EB._inputs(b)
    put = inp.setdefault(SH, {})
    L = BE.get_column_letter
    for c in range(1, (t.get("last_c") or s["maxc"]) + 1):
        put[f"{at},{c}"] = ""
    put[f"{at},{dc}"] = LABEL
    for c in (t["amount_c"], t["tot_c"] + 1, t["tot_c"] + 2, t["tot_c"] + 3):
        put[f"{at},{c}"] = f"=SUM({L(c)}{first}:{L(c)}{last})"
    b.inputs = EB.json.dumps(inp)
    db.flush()
    EB.format_cells(b.id, {"sheet": SH, "rows": [at], "set": {"b": True}}, db, admin)
    fmt, model, inp, vals = state()
    b.inputs = EB.json.dumps(inp)
    EB._save_totals(b, model, vals)
    db.commit()
    vv = vals.get(SH, {})
    ka, kn, kt = "%d,%d" % (at, t["amount_c"]), "%d,%d" % (at, t["tot_c"] + 2), "%d,%d" % (at, t["tot_c"] + 3)
    print("VO-05 total row %d: amount %s, this month %s, to date %s" % (at, vv.get(ka), vv.get(kn), vv.get(kt)))
show("after ")
tot1 = sheet_totals()
print("sheet totals after: ", tot1)
if tot1 != tot0:
    db.rollback()
    sys.exit("A total on the Cost Proposal Log changed with the new row (it would count VO-05 twice) - nothing saved.")
if not APPLY:
    db.rollback()
    print("Dry run - nothing saved. Add --apply to save.")
else:
    REAL_COMMIT()
    print("Saved.")
