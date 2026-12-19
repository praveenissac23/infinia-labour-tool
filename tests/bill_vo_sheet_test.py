"""A variation moved out of the Cost Proposal Log onto its own sheet, a copy of V03 (19/12/2026, 913 Bill 12 VO-05 ->
V05): the log back to its own lines, V05 with item 1, the sub-headings and items 2-14 (Qty 1 | Item | LS) and its
Total = 283,750.00 (no discount), after V03 in the sheets and in Work done, the Summary's V05 line under V03 linked to
it, All sections and TOTAL DUE unchanged; 50% on item 11 = 42,500 this month on V05, the Summary and All sections,
TOTAL DUE + 44,625 once; the next bill keeps V05 with Previous = this bill's Total.
    python3 tests/make_ipa_like_913_v03.py /tmp/claude-0/bills/913-v03.xlsx
    python3 tests/run_all.py bill_vo_sheet
"""
import os, sys, subprocess, warnings, json, io
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
X = "/tmp/claude-0/bills/913-v03.xlsx"
os.makedirs(os.path.dirname(X), exist_ok=True)
subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "make_ipa_like_913_v03.py"), X], check=True, capture_output=True)
import openpyxl
import database, models, auth
models.Base.metadata.create_all(database.engine)
from fastapi.testclient import TestClient
import main as M
import est_bills as EB, est_bills_engine as BE, est_vosheet as VS
db = database.SessionLocal()
if not db.query(models.User).filter_by(username="admin").first():
    db.add(models.User(username="admin", hashed_password=auth.hash_password("changeme123"), full_name="Administrator", role="admin")); db.commit()
c = TestClient(M.app); c.__enter__()
FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {str(x)[:700]}"))
    if not ok:
        FAIL.append(n)


H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "admin", "password": "changeme123"}).json()["access_token"]}
c.post("/store/est/projects", headers=H, json={"code": "913V", "name": "913 like", "client": "x"})
pid = [p for p in c.get("/store/est/meta", headers=H).json()["projects"] if p.get("code") == "913V"][0]["id"]
r = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid)}, files={"file": ("913-v03.xlsx", open(X, "rb").read(), "application/octet-stream")})
ck("format taken", r.status_code == 200, r.text[:300])
fid = r.json()["id"]
bid = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid, "format_id": fid}).json()["id"]
U = f"/store/est/ipa/bill/{bid}"
CPL = "Cost Proposal Log"
# VO-05 on the Cost Proposal Log as the office put it in
rows = [("line", 1, "Variation for air conditioning works from the Daikin DX system to a VRF system", 68750),
        ("head", "", "Additional cost for shell & core works required to execute the revised basement layout", None),
        ("head", "", "SUPERSTRUCTURE WORK:\nRCC work, blockwork, plastering, and wet area waterproofing", None)] + \
       [("line", i, f"Super item {i}", a) for i, a in ((2, 11000), (3, 4000), (4, 7000), (5, 8000))] + \
       [("head", "", "MEP WORKS:\nElectrical, Plumbing, Water supply", None)] + \
       [("line", i, f"MEP item {i}", a) for i, a in ((6, 20000), (7, 6000), (8, 15000), (9, 8000), (10, 6000))] + \
       [("head", "", "AC WORKS:", None)] + \
       [("line", i, f"AC item {i}", a) for i, a in ((11, 85000), (12, 18000), (13, 15000), (14, 12000))]
b = c.get(U, headers=H).json()
t = next(x for x in b["progress"] if x["sheet"] == CPL)
after = max(l["r"] for l in t["lines"])
o = c.post(f"{U}/line", headers=H, json={"sheet": CPL, "after": after, "kind": "head", "values": {"item": "IV", "desc": "VARIATION ORDER - 05"}}).json()
after = o["added_row"]
for k, it, d, a in rows:
    o = c.post(f"{U}/line", headers=H, json={"sheet": CPL, "after": after, "kind": k, "values": {"item": str(it), "desc": d, "unit": "Item", "amount": a}}).json()
    after = o["added_row"]
b = c.get(U, headers=H).json()
sec = lambda b, sh: next((x for x in b["progress"] if x["sheet"] == sh), None)
val = lambda t: round(sum(l["amount"] or 0 for l in t["lines"]), 2)
ck("set-up: Cost Proposal Log 422,750 with VO-05 (17 lines)", val(sec(b, CPL)) == 139000 + 283750 and len(sec(b, CPL)["lines"]) == 17, (val(sec(b, CPL)), len(sec(b, CPL)["lines"])))
due0 = b["total_due"]
db.expire_all(); bb = db.get(EB.EstBill, bid); f_, m_, i_, v_ = VS._state(db, bb)
rcv0 = v_["Summary"]
rcv_r = next(int(k.split(",")[0]) for k, x in rcv0.items() if x == "REVISED CONTRACT VALUE")
rcv0 = rcv0[f"{rcv_r},3"]
all0 = sum(val(t) * 1 for t in b["progress"])
# the move
admin = db.query(models.User).filter_by(username="admin").first()
res = VS.move(db, bb, admin, log_sheet=CPL, heading_re=r"VARIATION ORDER - 05", model_sheet="V03", new_sheet="V05",
              title="V05: Variation for VRF System & Revised Basement Layout",
              project_row_text="PROJECT NAME: PROPOSED (B+G+1+R) RESIDENTIAL VILLA ON PLOT NO. 347-3106 (WS-25) AT SOBHA HARTLAND, DUBAI, UAE. FOR MR. ASIF AKBAR ALI DUNGERPURWALA",
              summary_head="VARIATION ORDER - 05", summary_desc="Variation for VRF System & Revised Basement Layout")
db.commit()
ck("moved: 14 lines, 4 sub-headings", res["moved"] == 14 and res["heads"] == 4, res)
b = c.get(U, headers=H).json()
names = [s["name"] for s in b["sheets"]]
ck("sheets: V05 straight after V03 (visible)", names.index("V05") == names.index("V03") + 1, names)
cpl, v05 = sec(b, CPL), sec(b, "V05")
ck("Cost Proposal Log back to 139,000 (3 lines)", val(cpl) == 139000 and len(cpl["lines"]) == 3, (val(cpl), len(cpl["lines"])))
ck("V05: 14 lines, 283,750.00", v05 and len(v05["lines"]) == 14 and val(v05) == 283750, (v05 and len(v05["lines"]), v05 and val(v05)))
ck("V05: in order, Qty 1 | Item | LS", [l["item"] for l in v05["lines"]] == [str(i) for i in range(1, 15)] and all(l["unit"] == "Item" for l in v05["lines"]),
   [(l["item"], l["desc"][:20], l["unit"], l["amount"]) for l in v05["lines"]])
ck("V05: the sub-headings in place", [h["desc"].split("\n")[0][:20] for h in v05["heads"] if h["added"]] ==
   ["Additional cost for ", "SUPERSTRUCTURE WORK:", "MEP WORKS:", "AC WORKS:"], [(h["r"], h["desc"][:30], h["added"]) for h in v05["heads"]])
order = [x[0] for x in b["progress"]] if False else [x["sheet"] for x in b["progress"]]
ck("Work done: V05 after V03", order.index("V05") == order.index("V03") + 1, order)
ck("TOTAL DUE unchanged", abs(b["total_due"] - due0) < 0.01, (b["total_due"], due0))
db.expire_all(); bb = db.get(EB.EstBill, bid); f_, m_, i_, v_ = VS._state(db, bb)
V = v_["V05"]
tot_r = res["total_row"]
ck("V05 sheet: Total = 283,750.00", round(V[f"{tot_r},6"], 2) == 283750, V.get(f"{tot_r},6"))
ck("V05 sheet: title", V.get("3,1") == "V05: Variation for VRF System & Revised Basement Layout", V.get("3,1"))
S = v_["Summary"]
rr = next(int(k.split(",")[0]) for k, x in S.items() if x == "REVISED CONTRACT VALUE")
ck("Summary: REVISED CONTRACT VALUE unchanged", abs(S[f"{rr},3"] - rcv0) < 0.01, (S[f"{rr},3"], rcv0))
vline = next((int(k.split(",")[0]) for k, x in S.items() if x == "Variation for VRF System & Revised Basement Layout"), None)
vo3 = next((int(k.split(",")[0]) for k, x in S.items() if x == "Variation attributable to increased material costs"), None)
ck("Summary: V05 line under V03, 283,750 linked", vline and vo3 and vline == vo3 + 2 and round(S.get(f"{vline},3") or 0, 2) == 283750 and S.get(f"{vline - 1},2") == "VARIATION ORDER - 05",
   (vo3, vline, S.get(f"{vline},3") if vline else None))
romans = [S[k] for k in sorted((k for k, x in S.items() if k.endswith(",1") and isinstance(x, str) and VS.ROMAN_RE.match(x.strip() or "-")), key=lambda k: int(k.split(",")[0]))]
ck("Summary: sections numbered I, II, III ... with no gap", romans == [VS._roman(n) for n in range(1, len(romans) + 1)] and romans[-1] == VS._roman(len(romans)), romans)
hid = set(int(x) for x in (i_.get("V05") or {}).get("_hide") or [])
ck("V05: no discount, grand total hidden; V03's own rows hidden", all(r in hid for r in (tot_r + 1, tot_r + 2)), sorted(hid)[-5:])
# 50% on item 11
l11 = next(l for l in v05["lines"] if l["item"] == "11")
b2 = c.put(U, headers=H, json={"set": {"V05": {l11["tot_key"]: 0.5}}}).json()
ck("50% on item 11: TOTAL DUE + 44,625 once", abs((b2["total_due"] - due0) - 44625) < 1.01, (b2["total_due"], due0))
db.expire_all(); bb = db.get(EB.EstBill, bid); f_, m_, i_, v_ = VS._state(db, bb)
ck("50% on item 11: 42,500 this month on V05's Total and the Summary line", round(v_["V05"][f"{tot_r},11"], 2) == 42500 and round(v_["Summary"][f"{vline},8"], 2) == 42500,
   (v_["V05"].get(f"{tot_r},11"), v_["Summary"].get(f"{vline},8")))
# exports
tok = c.post("/auth/download-token", headers=H).json()["token"]
x = c.get(f"/export/est/ipa/{bid}?token={tok}&format=excel")
wb = openpyxl.load_workbook(io.BytesIO(x.content))
vis = [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"]
ck("Excel: V05 after V03", "V05" in vis and vis.index("V05") == vis.index("V03") + 1, vis)
pdf = c.get(f"/export/est/ipa/{bid}?token={tok}&format=pdf")
ck("PDF made", pdf.status_code == 200 and pdf.content[:4] == b"%PDF", pdf.status_code)
prev = c.get(f"/export/est/ipa/{bid}?token={tok}&format=preview").text
ck("Preview: V05 after V03", prev.find("V05: Variation for VRF") > prev.find("V03: Variation") > 0, (prev.find("V03: Variation"), prev.find("V05: Variation for VRF")))
# next bill keeps V05, Previous = this Total
c.post(f"{U}/status", headers=H, json={"status": "Submitted"})
n = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid, "format_id": fid}).json()
b3 = c.get(f"/store/est/ipa/bill/{n['id']}", headers=H).json()
v5 = sec(b3, "V05")
ck("next bill: V05 kept, item 11 Previous 50%", v5 and next(l for l in v5["lines"] if l["item"] == "11")["prev"] == 0.5 and len(v5["lines"]) == 14,
   v5 and [(l["item"], l["prev"]) for l in v5["lines"]])
print("\nall passed" if not FAIL else f"\n{len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
