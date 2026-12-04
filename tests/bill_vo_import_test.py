"""A variation's own Excel file put in full into the bill's Amendment Log (04/12/2026).
908-like bill (Amendment Log blocks + APP A-Summary lettered lines) and a VO-03 file shaped like
908_-V03-_Additional_works_R5 (VOR cover, BOQ with working columns H-J, SD / MS sheets, 21 items, item 9 Absorbed,
"15 Staff" a/b/c, GRAND TOTAL 97,585.65).
    python3 tests/run_all.py bill_vo_import
"""
import os, sys, json, subprocess, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs("/tmp/claude-0/bills", exist_ok=True)
B = "/tmp/claude-0/bills/"
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_908.py"), B + "ipa-908.xlsx"], check=True, capture_output=True)
subprocess.run([sys.executable, os.path.join(HERE, "make_vo_908b.py"), B + "vo-908-real.xlsx"], check=True, capture_output=True)
for args, name in ((["908"], "vo-908"), (["913"], "vo-913"), (["908", "r6"], "vo-908-r6"), (["908", "vo5"], "vo-908-05"),
                   (["908", "vo4"], "vo-908-04"), (["908", "summary"], "vo-908-summary")):
    subprocess.run([sys.executable, os.path.join(HERE, "make_vo_908.py"), B + name + ".xlsx"] + args, check=True, capture_output=True)
import database, models, auth
models.Base.metadata.create_all(database.engine)
from fastapi.testclient import TestClient
import main as M
import estimation as E, est_bills as EB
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
c.post("/store/est/projects", headers=H, json={"code": "908", "name": "Villa 908", "client": "Test client", "plot_no": "3471008"})
pid = next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p["code"] == "908")
p = db.get(E.EstProject, pid); p.plot_no = "3471008"; db.commit()
fid = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid), "role": "template_ipa1"},
             files={"file": ("908-IPA.xlsx", open(B + "ipa-908.xlsx", "rb").read(), "application/octet-stream")}).json()["id"]
c.post(f"/store/est/ipa/format/{fid}/fees", headers=H, json={"add": False})
bid = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid}).json()["id"]
vs = {}
for seq, ref, title, st, amt in ((1, "V01", "LIFT", "Approved", 125000), (3, "V03", "VARIATION FOR ADDITIONAL WORK", "Submitted", 97585.65),
                                 (5, "V05", "REJECTED ITEM", "Rejected", 1000)):
    v = E.EstVariation(project_id=pid, seq=seq, ref=ref, title=title, status=st, submitted_amount=amt, approved_amount=amt if st == "Approved" else 0)
    db.add(v); db.commit(); vs[ref] = v.id
AM, SM = "Amendment Log", "APP A-Summary"


def bill():
    return c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()


def table(bj, sh=AM):
    return next(t for t in bj["progress"] if t["sheet"] == sh)


def sheet_vals():
    b = db.get(EB.EstBill, bid); db.refresh(b)
    fmt = db.get(EB.EstBillFormat, b.format_id)
    inputs = EB._inputs(b)
    model = EB._bill_model(fmt, inputs)
    import est_bills_engine as BE
    return model, BE.calculate(model, inputs), inputs


def rd(name, var, sheet=""):
    return c.post(f"/store/est/ipa/bill/{bid}/vo/read", headers=H, data={"var_id": str(var), "sheet": sheet},
                  files={"file": (name + ".xlsx", open(B + name + ".xlsx", "rb").read(), "application/octet-stream")})


def summary_rows(model, values):
    s = next(x for x in model["sheets"] if x["name"] == SM)
    out = []
    for r in range(1, s["maxr"] + 1):
        a, d, cc = (values[SM].get(f"{r},{k}") for k in (1, 2, 3))
        if a or d:
            out.append((r, a, d, cc))
    return out


b0 = bill()
due0 = b0["total_due"]
model, values, _ = sheet_vals()
grand0 = next(x[3] for x in summary_rows(model, values) if x[2] == "GRAND TOTAL")

# ---- what can go in ---------------------------------------------------------------------------------------------
o = c.get(f"/store/est/ipa/bill/{bid}/vo/options", headers=H).json()
ck("options: the Amendment Log found, the project's own variations listed, a rejected one not allowed",
   o["sheet"] == AM and {vs["V03"], vs["V05"]} <= {x["id"] for x in o["variations"]} and not next(x for x in o["variations"] if x["id"] == vs["V05"])["allowed"]
   and all(db.get(E.EstVariation, x["id"]).project_id == pid for x in o["variations"]), o)
r = rd("vo-913", vs["V03"])
ck("a VO of another project is refused: 'This VO belongs to project 913, not 908.'", r.status_code == 400 and r.json()["detail"] == "This VO belongs to project 913, not 908.", r.text)
r = rd("vo-908", vs["V05"])
ck("a variation Rejected in the register: refused", r.status_code == 400 and "Rejected" in r.json()["detail"], r.text)
r = rd("vo-908", vs["V01"])
ck("the file is VO-03 but V01 was picked: refused", r.status_code == 400 and "VO-03" in r.json()["detail"], r.text)
bad = B + "vo-908-bad.xlsx"
import openpyxl
wb = openpyxl.load_workbook(B + "vo-908.xlsx"); ws = wb["VO-03"]
for row in ws.iter_rows():
    if row[1].value == "GRAND TOTAL":
        row[5].value = 97500.00
wb.save(bad)
r = rd("vo-908-bad", vs["V03"])
ck("lines not adding up to the GRAND TOTAL: stopped, the difference shown", r.status_code == 400 and "85.65" in r.json()["detail"] and "97,500.00" in r.json()["detail"], r.text)

# ---- the preview ------------------------------------------------------------------------------------------------
pv = rd("vo-908", vs["V03"]).json()
lines = [ln for g in pv["groups"] for ln in g["lines"]]
ck("preview: VO-03, 21 items, 97,585.65 = GRAND TOTAL, awaiting approval (V03 Submitted)",
   pv["vo"] == 3 and pv["count"] == 21 == len(lines) and abs(pv["total"] - 97585.65) < 0.005 and pv["state"] == "awaiting", {k: pv.get(k) for k in ("vo", "count", "total", "state")})
ck("heading 'VO-03 – VARIATION FOR ADDITIONAL WORK (IC/908/VOR-03/26)'", pv["head"] == "VO-03 \u2013 VARIATION FOR ADDITIONAL WORK (IC/908/VOR-03/26)", pv["head"])
ck("Refs 03.1 ... 03.14, 03.15a/b/c, 03.16 ...; file order kept", [ln["ref"] for ln in lines][:3] == ["03.1", "03.2", "03.3"] and [ln["ref"] for ln in lines][14:17] == ["03.15a", "03.15b", "03.15c"] and lines[-1]["ref"] == "03.19", [ln["ref"] for ln in lines])
ck("descriptions kept as written (line breaks, 'Location: ...')", lines[0]["desc"] == "Demolition of existing boundary wall coping\nLocation: Front boundary", lines[0]["desc"])
it4 = lines[3]
ck("amounts at full precision (26.783 x 156 = 4,178.148)", abs(it4["amount"] - 4178.148) < 1e-9, it4)
it9 = lines[8]
ck("item 9 Absorbed: 0.00, its rate kept; 7,500.00 in the Absorbed figure", it9["absorbed"] and it9["amount"] == 0 and it9["rate"] == 7500 and pv["absorbed"] == 7500, it9)
ck("the working columns and SD / MS sheets never read (no 123456 / 999999 / 'internal')", "123456" not in json.dumps(pv) and "999999" not in json.dumps(pv) and "internal" not in json.dumps(pv))
ck("register: Absorbed 0.00 -> 7,500.00 shown before it changes", any(x["field"] == "absorbed_amount" and x["to"] == 7500 for x in pv["register"]), pv["register"])
ck("sub-headings per group: ADDITIONAL WORKS / 03.15 Staff / ADDITIONAL WORKS", [(g["ref"], g["title"]) for g in pv["groups"]] == [("", "ADDITIONAL WORKS"), ("03.15", "Staff"), ("", "ADDITIONAL WORKS")], [(g["ref"], g["title"]) for g in pv["groups"]])
ck("nothing saved by reading", bill()["total_due"] == due0 and "VO-03" not in json.dumps(table(bill())))

# ---- Confirm --------------------------------------------------------------------------------------------------
r = c.post(f"/store/est/ipa/bill/{bid}/vo/import", headers=H, json={"token": "nope"})
ck("Confirm without a valid read: refused", r.status_code == 400, r.text)
r = c.post(f"/store/est/ipa/bill/{bid}/vo/import", headers=H, json={"token": pv["token"]})
ck("Confirm: imported", r.status_code == 200 and r.json()["vo_done"]["lines"] == 21, r.text[:600])
bj = bill()
t = table(bj)
vo_lines = [ln for ln in t["lines"] if ln.get("vo")]
ck("21 lines on Work done's Amendment Log, each marked Awaiting approval, % locked", len(vo_lines) == 21 and all(ln["vo"]["state"] in ("awaiting", "absorbed") and ln.get("locked") for ln in vo_lines),
   [(ln["item"], ln.get("vo")) for ln in t["lines"]])
ck("lines in the file's order, after the sheet's own blocks", [ln["item"] for ln in vo_lines][:2] == ["03.1", "03.2"] and t["lines"].index(vo_lines[0]) > 3)
ck("item 9 shows Absorbed", next(ln for ln in vo_lines if ln["item"] == "03.9")["vo"]["state"] == "absorbed")
heads = [h["desc"] or h["item"] for h in t["heads"]]
ck("the VO heading and its sub-headings on the screen", any("VO-03" in h for h in heads) and any("Staff" in h for h in heads), heads)
model, values, inputs = sheet_vals()
sr = summary_rows(model, values)
newl = next((x for x in sr if str(x[2]).startswith("VO-03")), None)
ck("APP A-Summary: a line 'D  VO-03 – VARIATION FOR ADDITIONAL WORK' after C", newl and newl[1] == "D" and [x[1] for x in sr if x[1] in ("A", "B", "C", "D")] == ["A", "B", "C", "D"], sr)
ck("awaiting approval: it counts 0.00 - the summary and TOTAL DUE unchanged", newl and newl[3] == 0 and bj["total_due"] == due0, (newl, bj["total_due"], due0))
ck("no error anywhere on the bill (#DIV/0! of a 0.00 block)", "#DIV" not in json.dumps(values) and "#REF" not in json.dumps(values))
db_v = db.get(E.EstVariation, vs["V03"]); db.refresh(db_v)
ck("register V03: Absorbed 7,500.00 (Dashboard tiles match)", db_v.absorbed_amount == 7500, db_v.absorbed_amount)
log = db.query(models.AuditLog).filter_by(action="est_bill_vo").order_by(models.AuditLog.id.desc()).first()
ck("activity log: project, VO, file, lines, total, user, DD/MM/YYYY HH:mm",
   log and all(x in log.details for x in ("project 908", "VO-03", "vo-908.xlsx", "21 lines", "97,585.65", "Administrator")) and __import__("re").search(r"\d\d/\d\d/\d{4} \d\d:\d\d", log.details), log and log.details)
l1 = next(ln for ln in vo_lines if ln["item"] == "03.1")
r = c.put(f"/store/est/ipa/bill/{bid}", headers=H, json={"set": {AM: {l1["tot_key"]: 0.5}}})
ck("a % on a line awaiting approval: refused", r.status_code == 400 and "awaiting approval" in r.json()["detail"], r.text)

# ---- one undo step ----------------------------------------------------------------------------------------------
r = c.post(f"/store/est/ipa/bill/{bid}/undo", headers=H, json={})
bj = bill()
ck("Undo in one step: the block and the summary line gone", r.status_code == 200 and not any(ln.get("vo") for ln in table(bj)["lines"]) and "VO-03" not in json.dumps(table(bj)["heads"]), r.text[:300])
pv = rd("vo-908", vs["V03"]).json()
c.post(f"/store/est/ipa/bill/{bid}/vo/import", headers=H, json={"token": pv["token"]})

# ---- approved in the register: the amounts count ----------------------------------------------------------------
db_v.status, db_v.approved_amount = "Approved", 97585.65; db.commit()
bj = bill()
t = table(bj)
vo_lines = [ln for ln in t["lines"] if ln.get("vo")]
ck("V03 Approved in the register: lines billable, no longer locked", all(ln["vo"]["state"] in ("approved", "absorbed") for ln in vo_lines) and not any(ln.get("locked") for ln in vo_lines if ln["vo"]["state"] == "approved"), [(ln["item"], ln["vo"]) for ln in vo_lines][:3])
model, values, inputs = sheet_vals()
sr = summary_rows(model, values)
newl = next(x for x in sr if str(x[2]).startswith("VO-03"))
grand = next(x[3] for x in sr if x[2] == "GRAND TOTAL")
ck("summary line D = 97,585.65; the summary's GRAND TOTAL (Approved Variation) up by it", abs(newl[3] - 97585.65) < 0.005 and abs(grand - grand0 - 97585.65) < 0.005, (newl, grand, grand0))
s_am = next(x for x in model["sheets"] if x["name"] == AM)
amt = {ln["item"]: ln["amount"] for ln in vo_lines}
ck("line amounts as the file: 03.4 = 4,178.148, 03.9 = 0.00 (absorbed)", abs(amt["03.4"] - 4178.148) < 1e-9 and amt["03.9"] == 0, (amt.get("03.4"), amt.get("03.9")))
l1 = next(ln for ln in vo_lines if ln["item"] == "03.1")
r = c.put(f"/store/est/ipa/bill/{bid}", headers=H, json={"set": {AM: {l1["tot_key"]: 0.5}}})
bj = r.json() if r.status_code == 200 else {}
ck("50% on 03.1 (3,500.00): TOTAL DUE goes up", r.status_code == 200 and bj["total_due"] > due0, (r.status_code, r.text[:300]))
due_half = bj.get("total_due")
model, values, inputs = sheet_vals()
newl = next(x for x in summary_rows(model, values) if str(x[2]).startswith("VO-03"))
ck("the summary line's This bill = 1,750.00", abs((values[SM].get(f"{newl[0]},8") or 0) - 1750) < 0.005, values[SM].get(f"{newl[0]},8"))

# ---- the next revision (R5 -> R6) -------------------------------------------------------------------------------
pv = rd("vo-908-r6", vs["V03"]).json()
d = pv.get("diff") or {}
ck("R6 preview: 03.2 changed, 03.20 new, 03.18 omitted - shown before saving",
   pv["mode"] == "revision" and any(x["ref"] == "03.2" for x in d.get("changed", [])) and d.get("added") == ["03.20"] and d.get("omitted") == ["03.18"], d)
r = c.post(f"/store/est/ipa/bill/{bid}/vo/import", headers=H, json={"token": pv["token"]})
ck("R6 confirmed", r.status_code == 200, r.text[:500])
bj = bill()
vo_lines = [ln for ln in table(bj)["lines"] if ln.get("vo")]
by = {ln["item"]: ln for ln in vo_lines}
ck("03.18 Omitted at 0.00, 03.20 added where the file has it (after 03.17), 03.2 re-priced 1,950.00",
   by["03.18"]["vo"]["state"] == "omitted" and by["03.18"]["amount"] == 0 and "03.20" in by and abs(by["03.2"]["amount"] - 1950) < 0.005
   and [ln["item"] for ln in vo_lines].index("03.20") == [ln["item"] for ln in vo_lines].index("03.17") + 1, [(ln["item"], ln["amount"], ln["vo"]["state"]) for ln in vo_lines])
ck("the % already claimed kept (03.1 at 50%)", abs(by["03.1"]["total"] - 0.5) < 1e-9 and bj["total_due"] == due_half, (by["03.1"]["total"], bj["total_due"], due_half))
model, values, inputs = sheet_vals()
newl = next(x for x in summary_rows(model, values) if str(x[2]).startswith("VO-03"))
ck("block total = R6's GRAND TOTAL 97,585.65 on the summary", abs(newl[3] - 97585.65) < 0.005, newl)

tok = c.post("/auth/download-token", headers=H).json()["token"]
for f_ in ("excel", "pdf"):
    r = c.get(f"/export/est/ipa/{bid}?token={tok}&format={f_}")
    ck(f"the bill exports to {f_} with the VO block", r.status_code == 200 and len(r.content) > 5000, r.status_code)
if True:
    import openpyxl as _ox, io as _io
    r = c.get(f"/export/est/ipa/{bid}?token={tok}&format=excel")
    ws = _ox.load_workbook(_io.BytesIO(r.content))[AM]
    refs = [ws.cell(rr, 1).value for rr in range(1, ws.max_row + 1)]
    ck("the Excel's Amendment Log has the VO heading, 03.1 ... 03.19 and the TOTAL", any(isinstance(v, str) and v.startswith("VO-03") for v in refs) and "03.1" in refs and "03.19" in refs, refs[-30:])

# ---- the real file's layout (description in B under the heading in C, B:C merged; "V.O:" / "Cost:" on the cover)
pv = rd("vo-908-real", vs["V03"]).json()
ln4 = [ln for g in pv.get("groups", []) for ln in g["lines"]][3] if pv.get("groups") else {}
ck("the real layout: 21 items, 97,585.648 = GRAND TOTAL, the descriptions read from the merged B:C, the sheet's title as sub-heading",
   pv.get("count") == 21 and abs(pv.get("sum", 0) - 97585.648) < 1e-6 and ln4.get("desc", "").endswith("Location : GF - Room 4")
   and pv["groups"][0]["title"] == "VARIATION FOR ADDITIONAL WORK & EXTENDED PRELIMINARIES" and pv["cover"]["total"] == 97585.648, {k: pv.get(k) for k in ("count", "sum", "detail")})

# ---- review 04/12/2026: VO order, + Line after a VO, guards on revisions and the register -------------------------
for ref in ("V04", "V05"):
    v_ = E.EstVariation(project_id=pid, seq=int(ref[1:]), ref=ref, title="VARIATION FOR ADDITIONAL WORK", status="Approved",
                        submitted_amount=97585.65, approved_amount=97585.65)
    db.add(v_); db.commit(); vs[ref] = v_.id
for name, ref in (("vo-908-05", "V05"), ("vo-908-04", "V04")):
    pv = rd(name, vs[ref]).json()
    r = c.post(f"/store/est/ipa/bill/{bid}/vo/import", headers=H, json={"token": pv.get("token")})
    ck(f"{ref} imported", r.status_code == 200, r.text[:300])
bj = bill()
items = [ln["item"] for ln in table(bj)["lines"] if ln.get("vo")]
ck("VO order kept: VO-04 put in after VO-03 and before VO-05", items.index("04.1") > items.index("03.19") and items.index("05.1") > items.index("04.19"), items[::7])
model, values, inputs = sheet_vals()
sr = summary_rows(model, values)
labels = [(x[1], str(x[2])[:5]) for x in sr if str(x[2]).startswith("VO-")]
ck("APP A-Summary: D VO-03, E VO-04, F VO-05", labels == [("D", "VO-03"), ("E", "VO-04"), ("F", "VO-05")], labels)
due1 = bj["total_due"]
l41 = next(ln for ln in table(bj)["lines"] if ln["item"] == "04.1")
r = c.put(f"/store/est/ipa/bill/{bid}", headers=H, json={"set": {AM: {l41["tot_key"]: 0.5}}})
model, values, inputs = sheet_vals()
e = next(x for x in summary_rows(model, values) if str(x[2]).startswith("VO-04"))
ck("a VO put in before a later VO bills its %: VO-04 This bill 1,750.00, TOTAL DUE up", abs((values[SM].get(f"{e[0]},8") or 0) - 1750) < 0.005 and r.json()["total_due"] > due1, (values[SM].get(f"{e[0]},8"), r.json().get("total_due"), due1))
grand_a = next(x[3] for x in summary_rows(model, values) if x[2] == "GRAND TOTAL")
l419 = next(ln for ln in table(bill())["lines"] if ln["item"] == "04.19")
r = c.post(f"/store/est/ipa/bill/{bid}/line", headers=H, json={"sheet": AM, "kind": "line", "after": l419["r"], "values": {"item": "04.22", "desc": "Extra", "amount": 1000}})
model, values, inputs = sheet_vals()
sr = summary_rows(model, values)
e = next(x for x in sr if str(x[2]).startswith("VO-04"))
grand_b = next(x[3] for x in sr if x[2] == "GRAND TOTAL")
ck("+ Line after a VO's last line: the Summary still reads the VO's TOTAL (98,585.65), GRAND TOTAL up by 1,000.00",
   r.status_code == 200 and abs(e[3] - 98585.65) < 0.005 and abs(grand_b - grand_a - 1000) < 0.005 and len([x for x in sr if x[1] == "A"]) == 1, (r.status_code, e, grand_a, grand_b))
l320 = next(ln for ln in table(bill())["lines"] if ln["item"] == "03.20")
c.put(f"/store/est/ipa/bill/{bid}", headers=H, json={"set": {AM: {l320["prev_key"]: 1.0}}})
pv = rd("vo-908", vs["V03"]).json()
ck("a revision dropping a line claimed before: said in the preview with the amount taken back",
   any("03.20 was claimed 100%" in w and "1,250.00" in w for w in pv.get("warnings", [])), pv.get("warnings"))
db_v.status = "Submitted"; db.commit()
r = rd("vo-908", vs["V03"])
ck("a revision while the register is back at Submitted, with lines already claimed: refused", r.status_code == 400 and "set it back to Approved" in r.json()["detail"], r.text)
db_v.status, db_v.approved_amount = "Approved", 90000; db.commit()
r = rd("vo-908", vs["V03"])
ck("approved at 90,000.00 in the register, the file 97,585.65: refused", r.status_code == 400 and "90,000.00" in r.json()["detail"], r.text)
db_v.approved_amount = 97585.65; db.commit()
pv = rd("vo-908-summary", vs["V03"]).json()
ck("a file with a Summary sheet of its BOQ: the items counted once (21, 97,585.65)", pv.get("count") == 21 and abs(pv.get("total", 0) - 97585.65) < 0.005, {k: pv.get(k) for k in ("count", "total", "detail")})
wb = openpyxl.load_workbook(B + "vo-908.xlsx"); wb["VOR-03"]["D10"] = 95000; wb.save(B + "vo-908-cover.xlsx")
r = rd("vo-908-cover", vs["V03"])
ck("the cover's total not the BOQ's GRAND TOTAL: stopped", r.status_code == 400 and "95,000.00" in r.json()["detail"], r.text)

# ---- only a bill being made ---------------------------------------------------------------------------------------
b = db.get(EB.EstBill, bid); db.refresh(b); b.status = "Approved"; db.commit()
r = rd("vo-908", vs["V03"])
ck("an approved bill is never changed by an import", r.status_code == 400 and "Draft" in r.json()["detail"], r.text)
b.status = "Draft"; db.commit()

print("\nFAILED:" if FAIL else "\nALL PASS", FAIL)
c.__exit__(None, None, None)
sys.exit(1 if FAIL else 0)
