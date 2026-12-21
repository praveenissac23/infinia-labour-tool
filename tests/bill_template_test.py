"""Upload bill format = a TEMPLATE, never a bill (01/12/2026, standing rule for every project and contract).
 1 the template is never a previous bill: not in Previous bills, no Bills made on it, nothing carried from it
 2 the first bill from it is IPA 1, every Previous 0; IPA 2 carries only from IPA 1
 3 "figures as IPA 1": the file's figures are IPA 1's own (total = the file's own total, its fee claimed in IPA 1,
   then "claimed in earlier bills" on IPA 2 - never twice); "layout only": IPA 1 starts empty
 4 bills from before the app, uploaded as previous bills, are what the next bill carries on from
 5 the one-time fix: a template taken as "Previous bills - Bill 1" with its first bill still a Draft (925) - made a
   template and that Draft made again as IPA 1; a bill already approved on such a workbook is left for a person
 + Replace: Drafts move to the new template, approved bills keep theirs; a template with approved bills is not deleted
    python3 tests/run_all.py bill_template
"""
import os, sys, json, subprocess, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs("/tmp/claude-0/bills", exist_ok=True)
T = "/tmp/claude-0/bills/ipa01-925.xlsx"
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_925.py"), T], check=True, capture_output=True)
P = "/tmp/claude-0/bills/fee-spares.xlsx"
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_fee_spares.py"), P], check=True, capture_output=True)
import database, models, auth
models.Base.metadata.create_all(database.engine)
from fastapi.testclient import TestClient
import main as M
import est_bills as EB, est_bills_engine as BE, est_onetime
db = database.SessionLocal()
if not db.query(models.User).filter_by(username="admin").first():
    db.add(models.User(username="admin", hashed_password=auth.hash_password("changeme123"), full_name="Administrator", role="admin")); db.commit()
c = TestClient(M.app); c.__enter__()
FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {str(x)[:600]}"))
    if not ok:
        FAIL.append(n)


H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "admin", "password": "changeme123"}).json()["access_token"]}


def project(code):
    c.post("/store/est/projects", headers=H, json={"code": code, "name": f"Villa {code}", "client": "Test client"})
    return next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p.get("code") == code)


def upload(pid, path, role, replaces="", fees=None):
    """fees: the answer to "N authority payment(s) found. Add to IPA 1?" (None: not answered)."""
    r = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid), "role": role, "replaces": str(replaces)},
               files={"file": (os.path.basename(path), open(path, "rb").read(), "application/octet-stream")})
    assert r.status_code == 200, r.text
    if fees is not None and r.json().get("fees_found"):
        a = c.post(f"/store/est/ipa/format/{r.json()['id']}/fees", headers=H, json={"add": fees})
        assert a.status_code == 200, a.text
    return r.json()


WARN = {}


def new(pid):
    r = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid})
    assert r.status_code == 200, r.text
    WARN[pid] = r.json().get("warn", "")
    return c.get(f"/store/est/ipa/bill/{r.json()['id']}", headers=H).json()


def own_total(path):
    m = BE.read_format(open(path, "rb").read(), "x.xlsx")
    m = m[0] if isinstance(m, tuple) else m
    t = m["map"]["total_due"]
    return BE.calculate(m, {})[t["sheet"]][f"{t['r']},{t['c']}"]


lines = lambda b: [l for t in b["progress"] for l in t["lines"]]
import re as _re
# the previous payments: the lines naming a bill (the advance payment received and the table's labels are not)
pays = lambda b: [(x["desc"]["value"], x["amount"]["value"]) for x in b["payments"][0]["rows"]
                  if isinstance(x["desc"]["value"], str) and _re.search(r"(payment|ipa|bill|certificate|application)\D*\d", x["desc"]["value"], _re.I)
                  and not _re.search(r"advance", x["desc"]["value"], _re.I)]
adv = lambda b: [x["amount"]["value"] for x in b["payments"][0]["rows"] if _re.search(r"advance", str(x["desc"]["value"] or ""), _re.I)]
FILE_TOTAL = own_total(T)

# ---- 1-3: a template with its figures as IPA 1 ------------------------------------------------------------------
p1 = project("925")
up = upload(p1, T, "template_ipa1", fees=True)
ck("2 (template) the authority payment found in the file is said on uploading: 1 line, 520.00",
   [(x["desc"], x["ref"], x["amount"]) for x in up["fees_found"]] == [("Change Contractor Fee", "WIFCT385232", 520)], up["fees_found"])
fm = c.get(f"/store/est/ipa/format/{up['id']}/sheet/0", headers=H).json()
ib = next((x["i"] for x in fm.get("sheets") or [] if x["name"] == "APP B"), None)
appb = c.get(f"/store/est/ipa/format/{up['id']}/sheet/{ib}", headers=H).json()["html"] if ib is not None else ""
ck("2 the template holds no authority payments: opened, APP B has its headings and total row but no payment line",
   "Change Contractor Fee" not in appb and "WIFCT385232" not in appb and "Invoice reference" in appb, appb[:300])
db.expire_all()
_tm = EB._model(db.get(EB.EstBillFormat, up["id"]))
ck("2 ...and the template's cover adds 0.00 for authorities", (BE.calculate(_tm, {})["IPA"].get("8,2") or 0) == 0)
lst = c.get(f"/store/est/ipa/list?project_id={p1}", headers=H).json()
f1 = lst["formats"][0]
ck("1 the upload is the bill format (template), not a previous bill", f1["template"] and f1["role"] == "template_ipa1" and f1["no"] is not None)
ck("2 the next bill is IPA 1 from the template", lst["next_from"]["0"]["kind"] == "template" and lst["next_from"]["0"]["label"] == "1", lst["next_from"])
b1 = new(p1)
ck("2 IPA 1: bill no. 1", str(b1["label"]) == "1", b1["label"])
ck("2 IPA 1: every Previous % is 0", all((l["prev"] or 0) == 0 for l in lines(b1)), [(l["r"], l["prev"]) for l in lines(b1)])
ck("2 IPA 1: no previous payments (Less Previous Progressive Payments 0)", pays(b1) == [], pays(b1))
ck("2 IPA 1: the advance payment received stays on APP A (the advance recovery is worked out from it)", adv(b1) == [50000], adv(b1))
fe = b1["fees"][0]
ck("3 IPA 1: the template's fee is THIS bill's line, nothing claimed in earlier bills",
   [x["desc"]["value"] for x in fe["rows"] if not x["head"]] == ["Change Contractor Fee"] and fe["total"] == 520 and not fe["earlier"], (fe["rows"], fe["earlier"]))
ck("3 IPA 1: work done this month = the file's work done (This month = Total)", all(abs((l["total"] or 0) - (l["prev"] or 0) - (l["total"] or 0)) < 1e-9 for l in lines(b1)) and any((l["total"] or 0) > 0 for l in lines(b1)))
ck(f"3 IPA 1 total due = the file's own total ({FILE_TOTAL:,.2f}), so nothing to warn about", abs(b1["total_due"] - FILE_TOTAL) < 0.005 and not WARN[p1], (b1["total_due"], FILE_TOTAL, WARN[p1]))
lst = c.get(f"/store/est/ipa/list?project_id={p1}", headers=H).json()
ck("1 the template still is not a previous bill once IPA 1 is made on it (the next bill carries from IPA 1)",
   lst["next_from"]["0"]["kind"] == "bill" and lst["next_from"]["0"]["id"] == b1["id"])
b2 = new(p1)
fe2 = b2["fees"][0]
ck("2 IPA 2: bill no. 2, Previous % = IPA 1's Total %", str(b2["label"]) == "2" and all(abs((l2["prev"] or 0) - (l1["total"] or 0)) < 1e-9 for l1, l2 in zip(lines(b1), lines(b2))))
typed2 = [x for x in fe2["rows"] if not x["head"] and not x["carry"] and x["desc"]["value"]]
ck("3 IPA 2: the fee claimed in IPA 1 shows as claimed in earlier bills and is not typed again on IPA 2",
   any(e.get("desc") == "Change Contractor Fee" for e in fe2["earlier"]) and not typed2, (fe2["earlier"], typed2))
ck("...while IPA 1 is not paid it is carried as Pending (the rule of 10/11/2026), and only that",
   [(x["desc"]["value"], x["amount"]["value"]) for x in fe2["rows"] if x["carry"]] == [("Carried from IPA 01 (Pending) - Change Contractor Fee", 520.0)] and fe2["total"] == 520,
   [(x["desc"]["value"], x["amount"]["value"]) for x in fe2["rows"]])
ck("2 IPA 2: previous payments has IPA 1 only", [d for d, a in pays(b2)] == ["Payment Application No 1"], pays(b2))

# ---- 3: layout only ----------------------------------------------------------------------------------------------
p2 = project("926")
upload(p2, T, "template", fees=False)
b = new(p2)
ck("3 layout only: IPA 1 with nothing done, no fee, no previous payments",
   str(b["label"]) == "1" and all((l["prev"] or 0) == 0 and (l["total"] or 0) == 0 for l in lines(b)) and b["fees"][0]["total"] == 0
   and not any(x["desc"]["value"] for x in b["fees"][0]["rows"]) and not b["fees"][0]["earlier"] and pays(b) == [],
   ([(l["prev"], l["total"]) for l in lines(b)], b["fees"][0]))
ck("3 layout only: one empty fee line ready to type", len(b["fees"][0]["rows"]) == 1)
ck("3 layout only: figures typed in the file outside the % lines (MC SCOPE 250,000) are said, not left silently on IPA 1",
   "IPA 1 already comes to AED" in WARN[p2] and "Clear them" in WARN[p2], WARN[p2])
p6 = project("930")
upload(p6, P, "template_ipa1", fees=False)                              # a file showing earlier payments, said to be IPA 1's figures
b6 = new(p6)
ck("3 figures as IPA 1 from a file with earlier payments: IPA 1 has none (Previous 0), and the difference with the file is said",
   pays(b6) == [] and all((l["prev"] or 0) == 0 for l in lines(b6)) and "the file says" in WARN[p6], (pays(b6), WARN[p6]))

# ---- the question not answered: held out, asked again on the card, no IPA 1 until answered ----------------------
p7 = project("931")
u7 = upload(p7, T, "template_ipa1")                          # the box closed without an answer
l7 = c.get(f"/store/est/ipa/list?project_id={p7}", headers=H).json()
ck("unanswered: the Primary template card says 1 authority payment is held out (520.00)",
   [x["amount"] for x in l7["formats"][0]["held_fees"]] == [520], l7["formats"][0].get("held_fees"))
r = c.post("/store/est/ipa/new", headers=H, json={"project_id": p7})
ck("...+ New bill asks for the answer first (nothing lost silently)", r.status_code == 400 and "add to IPA 1?" in r.json()["detail"], r.text)
# replaced before IPA 1: what was held out still goes on IPA 1 with its answer
c.post(f"/store/est/ipa/format/{u7['id']}/fees", headers=H, json={"add": True})
u7b = upload(p7, T, "template_ipa1", replaces=u7["id"])
b7 = new(p7)
ck("replaced before IPA 1: the payment answered Yes still goes on IPA 1 (it was never on a bill)",
   [x["desc"]["value"] for x in b7["fees"][0]["rows"] if x["desc"]["value"]] == ["Change Contractor Fee"] and b7["fees"][0]["total"] == 520, b7["fees"][0]["rows"])

# ---- previous payments named any way are emptied on IPA 1; the advance (or mobilisation) payment stays ------------
import openpyxl as _ox
T2 = "/tmp/claude-0/bills/ipa01-925-pays.xlsx"
_wb = _ox.load_workbook(T); _a = _wb["APP A"]
_a["B5"] = "Mobilisation Payment 10%"
_a["B7"], _a["E7"] = 1, 30000                                # a bill named by its number only
_a["B8"], _a["E8"] = "PC-02", 20000
_wb.save(T2)
p8 = project("932")
upload(p8, T2, "template", fees=False)
b8 = new(p8)
rows8 = [(x["desc"]["value"], x["amount"]["value"]) for x in b8["payments"][0]["rows"] if x["desc"]["value"] not in (None, "") or x["amount"]["value"] not in (None, "")]
ck("IPA 1: earlier bills named '1' or 'PC-02' are emptied too; the mobilisation (advance) payment and the table's label stay",
   rows8 == [("Mobilisation Payment 10%", 50000), ("Previous Payments", None)], rows8)

# ---- 4: bills from before the app, plus a template ---------------------------------------------------------------
p3 = project("927")
upload(p3, T, "template", fees=False)
upload(p3, P, "previous")                                  # Interim Bill 10, uploaded as a previous bill
lst = c.get(f"/store/est/ipa/list?project_id={p3}", headers=H).json()
ck("4 the uploaded previous bill is a previous bill; the next bill carries on from it (not IPA 1)",
   lst["next_from"]["0"]["kind"] == "format" and lst["next_from"]["0"]["label"] == "10", lst["next_from"])
b = new(p3)
ck("4 ...the next bill is IPA 11, its Previous % from bill 10", str(b["label"]) == "11" and any((l["prev"] or 0) > 0 for l in lines(b)), (b["label"], [l["prev"] for l in lines(b)]))

# ---- Replace / Delete ------------------------------------------------------------------------------------------
t_old = next(f for f in c.get(f"/store/est/ipa/list?project_id={p1}", headers=H).json()["formats"] if f["template"])
db.expire_all()
x = db.get(EB.EstBill, b1["id"]); x.status = "Approved"; db.commit()       # IPA 1 approved, IPA 2 still a Draft
r = c.delete(f"/store/est/ipa/format/{t_old['id']}", headers=H)
ck("a template with an approved bill on it cannot be deleted", r.status_code == 400 and "Replace" in r.json()["detail"], r.text)
up2 = upload(p1, T, "template_ipa1", replaces=t_old["id"])
ck("2 Replace never brings authority payments to any bill again (none found, none kept to add)",
   up2["fees_found"] == [] and EB._model(db.get(EB.EstBillFormat, up2["id"])).get("moved_fees") == [])
db.expire_all()
ck("Replace: the approved IPA 1 keeps the format it was issued with; the Draft IPA 2 moves to the new template",
   db.get(EB.EstBill, b1["id"]).format_id == t_old["id"] and db.get(EB.EstBill, b2["id"]).format_id == up2["id"] and up2["kept_old_layout"] == [])
lst = c.get(f"/store/est/ipa/list?project_id={p1}", headers=H).json()
ck("Replace: the old template is kept only for the bill issued on it, and is no longer in use",
   {f["id"]: f["role"] for f in lst["formats"]} == {t_old["id"]: "template_old", up2["id"]: "template_ipa1"}, [(f["id"], f["role"]) for f in lst["formats"]])

# ---- 5: the one-time fix (only the cases named - on live, 925's upload 87 / bill 57) ---------------------------
ck("5 on live only 925 is named", est_onetime.TEMPLATE_BILL1 == [("925", 87, 57, 107569.00)])
p4 = project("928")
upload(p4, T, "")                                          # as before 01/12/2026: taken as "Previous bills - Bill 1"
bad = new(p4)
ck("5 set-up: before the fix the template was taken as Bill 1 (its fee claimed earlier, its total not the file's)",
   bad["fees"][0]["earlier"] and abs(bad["total_due"] - FILE_TOTAL) > 1, (bad["label"], bad["total_due"]))
db.expire_all()
xb = db.get(EB.EstBill, bad["id"]); sig = EB._inputs(xb)
p5 = project("929")
upload(p5, T, "")
appr = new(p5)
db.expire_all(); ya = db.get(EB.EstBill, appr["id"]); ya.status = "Approved"; db.commit()
due_appr = ya.total_due
db.query(models.Setting).filter(models.Setting.key == "est_onetime_template_fees_20261201").delete()   # it ran at start, before these
db.query(models.AuditLog).filter(models.AuditLog.action == "est_onetime").delete(); db.commit()
f928 = db.get(EB.EstBill, bad["id"]).format_id
est_onetime.template_bill1(database.SessionLocal, [("928", f928, bad["id"], FILE_TOTAL + 1)])     # the total named is not met
db.expire_all()
ck("5 IPA 1 not coming to the figure named: nothing changed, and it is tried again at the next start",
   abs(db.get(EB.EstBill, bad["id"]).total_due - bad["total_due"]) < 0.005 and (db.get(EB.EstBillFormat, f928).role or "") == ""
   and not db.query(models.Setting).filter(models.Setting.key == "est_onetime_template_fees_20261201").first())
f929 = db.get(EB.EstBill, appr["id"]).format_id
CASES = [("928", f928, bad["id"], FILE_TOTAL), ("929", f929, appr["id"], FILE_TOTAL)]
est_onetime.template_bill1(database.SessionLocal, CASES)
db.expire_all()
fixed = c.get(f"/store/est/ipa/bill/{bad['id']}", headers=H).json()
ck("5 928: the Draft is IPA 1 now - total due the file's own, the fee claimed in it, nothing earlier, no previous payments",
   str(fixed["label"]) == "1" and abs(fixed["total_due"] - FILE_TOTAL) < 0.005 and fixed["fees"][0]["total"] == 520 and not fixed["fees"][0]["earlier"]
   and pays(fixed) == [] and all((l["prev"] or 0) == 0 for l in lines(fixed)), (fixed["label"], fixed["total_due"], fixed["fees"][0]["earlier"], pays(fixed)))
f4 = next(f for f in c.get(f"/store/est/ipa/list?project_id={p4}", headers=H).json()["formats"])
db.expire_all()
_m4 = EB._model(db.get(EB.EstBillFormat, f4["id"]))
ck("5 928: the template holds no authority payment any more; it is on IPA 1 as this bill's",
   (BE.calculate(_m4, {})["APP B"].get("9,4") or 0) == 0 and _m4.get("moved_fees_add") is True and len(_m4.get("moved_fees") or []) == 1)
ck("5 928: the upload is the template now (figures as IPA 1)", f4["role"] == "template_ipa1" and f4["template"])
ck("5 928: the people who sign were kept", all(EB._inputs(db.get(EB.EstBill, bad["id"])).get(sh, {}).get(k) == v
                                              for sh, cs in sig.items() if isinstance(cs, dict) and sh == "IPA" for k, v in cs.items() if k in ("27,2", "28,2")))
logs = [a.details for a in db.query(models.AuditLog).filter(models.AuditLog.action.in_(("est_bill_template_fix", "est_onetime"))).all()]
ck("5 activity log: the fix for 928, and 929 listed for a person (approved, not changed)",
   any("928" in x and "IPA 1" in x for x in logs) and any("929" in x and "look at" in x for x in logs), logs)
ck("5 929 (approved): not changed", abs(db.get(EB.EstBill, appr["id"]).total_due - due_appr) < 0.005 and db.get(EB.EstBill, appr["id"]).status == "Approved")
ck("5 the bill as it was is kept to put back", db.query(models.Setting).filter(models.Setting.key == f"est_template_bill1_backup_{bad['id']}").first() is not None)
est_onetime.template_bill1(database.SessionLocal, CASES)
db.expire_all()
ck("5 runs once", abs(db.get(EB.EstBill, bad["id"]).total_due - FILE_TOTAL) < 0.005 and
   db.query(models.AuditLog).filter(models.AuditLog.action == "est_bill_template_fix").count() == 1)

# ---- a template uploaded before the rule (live 925: format 91, IPA 1 Awaiting approval, its 520 in the template) ----
p9 = project("933")
u9 = upload(p9, T, "")
db.expire_all()
f9 = db.get(EB.EstBillFormat, u9["id"]); f9.role = "template_ipa1"; db.commit()     # as made by 1d4a096
EB._MODEL_CACHE.pop(f9.id, None); EB._LIST_CACHE.pop(f9.id, None)
b9 = new(p9)
db.expire_all()
x9 = db.get(EB.EstBill, b9["id"]); i9 = EB._inputs(x9)
for k in [k for k in i9.get("APP B", {}) if _re.match(r"^\d+,\d+$", k)]:
    i9["APP B"].pop(k)                                         # the old IPA 1: its fee only in the template's cells
x9.inputs = json.dumps(i9); x9.status = "Awaiting approval"; db.commit()
b9 = c.get(f"/store/est/ipa/bill/{x9.id}", headers=H).json()
due9 = b9["total_due"]
db.expire_all(); t9 = db.get(EB.EstBill, x9.id).updated_at
ck("set-up: the old IPA 1 shows the 520 from the template", b9["fees"][0]["total"] == 520 and abs(due9 - FILE_TOTAL) < 0.005, (b9["fees"][0]["total"], due9))
db.query(models.Setting).filter(models.Setting.key == "est_onetime_template_strip_20261201").delete(); db.commit()
est_onetime.template_fees_strip(database.SessionLocal)
db.expire_all()
_m9 = EB._model(db.get(EB.EstBillFormat, f9.id))
b9b = c.get(f"/store/est/ipa/bill/{x9.id}", headers=H).json()
ck("the template no longer holds the authority payment (APP B total 0 when opened)", (BE.calculate(_m9, {})["APP B"].get("9,4") or 0) == 0 and _m9.get("moved_fees") == [])
ck("...the bill Awaiting approval shows and totals exactly as before (its 520 kept as its own)",
   abs(b9b["total_due"] - due9) < 0.005 and b9b["fees"][0]["total"] == 520 and [x["desc"]["value"] for x in b9b["fees"][0]["rows"] if x["desc"]["value"]] == ["Change Contractor Fee"]
   and db.get(EB.EstBill, x9.id).status == "Awaiting approval", (b9b["total_due"], b9b["fees"][0]))
db.expire_all()
ck("...its updated date did not move (nothing on it changed)", db.get(EB.EstBill, x9.id).updated_at == t9, (t9, db.get(EB.EstBill, x9.id).updated_at))
ck("...written in the activity log", any("933" in (a.details or "") and "taken out of the primary template" in a.details
                                         for a in db.query(models.AuditLog).filter(models.AuditLog.action == "est_bill_template_fix").all()))

c.__exit__(None, None, None)
print("\n" + ("ALL PASS" if not FAIL else f"{len(FAIL)} FAILED: " + "; ".join(FAIL)))
sys.exit(1 if FAIL else 0)
