"""913 Interim Bill 12: VARIATION ORDER - 05 put in under its heading on the Cost Proposal Log (19/12/2026).
Item 1, then sub-headings and items 2-14, each line Qty 1 | Item | LS | amount, 0% - the same "+ Line / + Section"
the bill page uses, so each one shows "added", can be undone, and the Work done page and the sheet stay one.
Dry run by default (prints the figures, saves nothing). Add --apply to save. Run from app/ like bill_debug.py.
Stops without changing anything if the bill is not a Draft, or VO-05 already has lines under it."""
import os, sys, warnings
warnings.filterwarnings("ignore")
for k in ("INFINIA_NO_SCHED", "INFINIA_NO_PUSH", "INFINIA_NO_MAIL"):
    os.environ.setdefault(k, "1")
sys.path.insert(0, os.getcwd())
import main  # noqa: F401
import models, est_bills as EB, est_bills_engine as BE, estimation as E
from database import SessionLocal

APPLY = "--apply" in sys.argv
SH = "Cost Proposal Log"
SUPER = "SUPERSTRUCTURE WORK:\nRCC work, blockwork, plastering, and wet area waterproofing"
MEP = "MEP WORKS:\nElectrical, Plumbing, Water supply"
ROWS = [
    ("line", 1, "Variation for air conditioning works from the Daikin DX system shown in the tender drawings to a VRF system as per the DM approved drawings, including all associated changes to equipment, piping, controls and specifications", 68750),
    ("head", "", "Additional cost for shell & core works required to execute the revised basement layout as per the post-approval drawing, which converts the basement parking shown on the authority-approved plan (A-101) into habitable spaces: home theatre, family lounge, gym, changing room, maid's and driver's rooms, pantry, laundry / store, powder room, toilet and bath, with a reduced parking / entrance foyer area", None),
    ("head", "", SUPER, None),
    ("line", 2, "Additional blockwork partitions to form the new basement rooms", 11000),
    ("line", 3, "Additional RCC lintels, stiffeners and upstands for the new door openings and wet areas", 4000),
    ("line", 4, "Internal plastering to the new partition walls", 7000),
    ("line", 5, "Wet area waterproofing to the new toilet, bath, powder room, pantry and laundry in the basement", 8000),
    ("head", "", MEP, None),
    ("line", 6, "Additional lighting and power points, circuits and DB modifications for the new basement rooms", 20000),
    ("line", 7, "Additional data, TV and telephone points to the new rooms", 6000),
    ("line", 8, "Additional drainage and plumbing connections for the new toilet, bath, powder room, pantry and laundry", 15000),
    ("line", 9, "Hot and cold water supply extensions to the new basement wet areas", 8000),
    ("line", 10, "Builder's work, sleeves and re-routing of services to suit the revised basement layout", 6000),
    ("head", "", "AC WORKS:", None),
    ("line", 11, "Additional AC indoor units for home theatre, family lounge, gym and maid's / driver's rooms", 85000),
    ("line", 12, "Extension of refrigerant piping, condensate drain piping and insulation to the new units", 18000),
    ("line", 13, "Additional ducting, grilles and diffusers for the new basement rooms", 15000),
    ("line", 14, "Exhaust and fresh air ventilation for the basement toilets, bath, changing room and laundry", 12000),
]
assert sum(r[3] or 0 for r in ROWS) == 283750

db = SessionLocal()
if not APPLY:
    db.commit = db.flush                     # dry run: worked out in full, rolled back at the end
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
    s = next(x for x in model["sheets"] if x["name"] == SH)
    t = EB._table(model, SH)
    return model, inp, vals, s, t


def figures(tag):
    model, inp, vals, s, t = state()
    v = vals.get(SH, {})
    ac = t.get("amount_c") or 6
    lines = [ln["r"] for ln in t["lines"]]
    amt = sum(float(v.get(f"{r},{ac}") or 0) for r in lines if isinstance(v.get(f"{r},{ac}"), (int, float)))
    print(f"{tag}: Cost Proposal Log {amt:,.2f} | {len(lines)} lines | TOTAL DUE {float(b.total_due or 0):,.2f}")


figures("before")
model, inp, vals, s, t = state()
v = vals.get(SH, {})
dc, ic = t.get("desc_c") or 2, t.get("item_c") or 1
heads = EB._heads(model, s, t, v, inp, {})
vo5 = next((h["r"] for h in heads if "VARIATION ORDER - 05" in (h["desc"] or "").upper()), None)
like_line = next((ln["r"] for ln in t["lines"] if "STEEL STAIRCASE" in str(v.get(f"{ln['r']},{dc}") or "").upper()), None)
like_head = next((h["r"] for h in heads if "COST PROPOSAL - 06" in (h["desc"] or "").upper()), None)
if not (vo5 and like_line and like_head):
    sys.exit(f"Could not find the rows (VO-05 {vo5}, Steel Staircase {like_line}, COST PROPOSAL - 06 {like_head}) - nothing changed.")
if any(ln["r"] > vo5 for ln in t["lines"]):
    sys.exit("VO-05 already has lines under it - nothing changed.")
cells = {c: (s["cells"].get(f"{like_line},{c}") or {}).get("v") for c in (3, 4, 5, 6)}
if cells[4] != "Item" or cells[5] != "LS" or not isinstance(cells[6], (int, float)):
    sys.exit(f"Steel Staircase row is not Qty | Item | LS | amount ({cells}) - nothing changed.")

after = vo5
for kind, item, desc, amount in ROWS:
    out = EB.add_line(b.id, {"sheet": SH, "after": after, "kind": kind, "like": like_line if kind == "line" else like_head,
                             "values": {"item": str(item), "desc": desc}, "page": "work"}, db, admin)
    after = out["added_row"]
    if kind == "line":                           # Qty 1 | Item | LS | amount, typed like the line it is modelled on
        inp = EB._inputs(b)
        put = inp.setdefault(SH, {})
        put[f"{after},3"], put[f"{after},4"], put[f"{after},5"], put[f"{after},6"] = 1, "Item", "LS", float(amount)
        b.inputs = EB.json.dumps(inp)
        db.flush()
model, inp, vals, s, t = state()
b.inputs = EB.json.dumps(inp)
EB._save_totals(b, model, vals)
db.commit()
figures("after ")
if not APPLY:
    db.rollback()
    print("Dry run - nothing saved. Add --apply to save.")
else:
    print("Saved.")
