"""Subcontractor certificates (11/12/2026): a non-recoverable advance, and Delete for the contracts manager.
    cd app && DATABASE_URL=sqlite:////tmp/claude-0/rt/nr.db INFINIA_NO_SCHED=1 INFINIA_NO_PUSH=1 python3 ../tests/sub_nonrec_delete_test.py
"""
import os, sys, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
from fastapi.testclient import TestClient
import main as M, models, auth, estimation as E, est_pcsheet as PS, est_onetime as OT
from database import SessionLocal
c = TestClient(M.app); c.__enter__()
fails = []
def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {str(x)[:700]}"))
    if not ok: fails.append(n)
eq = lambda a, b: abs((a or 0) - (b or 0)) < 0.005
db = SessionLocal()
role = db.query(models.AccessRole).filter_by(name="Contracts Manager").first() if hasattr(models, "AccessRole") else None
if role is None:
    role = models.AccessRole(name="Contracts Manager", screens="settings,estimation_projects"); db.add(role); db.flush()
for un, pw, perms, rl, rid in [("nr_cm", "cm1234567", "settings,estimation_projects", "office", role.id), ("nr_qs", "qs1234567", "settings,estimation_projects", "office", None)]:
    u = db.query(models.User).filter_by(username=un).first() or models.User(username=un)
    u.full_name = {"nr_cm": "Senior CM", "nr_qs": "Site QS"}[un]; u.role = rl; u.permissions = perms; u.access_role_id = rid
    u.hashed_password = auth.hash_password(pw); db.add(u)
db.commit()
login = lambda u, p: {"Authorization": "Bearer " + c.post("/auth/login", data={"username": u, "password": p}).json()["access_token"]}
A, CM, QS = login("admin", "changeme123"), login("nr_cm", "cm1234567"), login("nr_qs", "qs1234567")
post = lambda p, b, h=A: c.post(p, json=b, headers=h)
pid = post("/store/est/projects", {"code": "979", "client": "Test client"}).json()["id"]

def sub_of(sid):
    return next(x for x in c.get(f"/store/est/projects/{pid}", headers=A).json()["subs"] if x["id"] == sid)

# ---- the 909 steel LPO case: 40,000, 25% advance, not recovered
s1 = post("/store/est/subs", {"project_id": pid, "name": "Steel Works LLC", "scope": "Steel", "kind": "LPO", "lpo": "IC/LPO/TEST0159", "value": 40000,
                              "adv_pct": 25, "adv_rec_mode": "none", "vat_pct": 5, "pay_terms": "-25% Advance payment\n-25% upon delivery"}).json()["id"]
pa = post("/store/est/subpcs", {"sub_id": s1, "pc_type": "Advance", "adv_amount": 10000, "inv_ref": "ADV-1"}).json()["id"]
p2 = post("/store/est/subpcs", {"sub_id": s1, "inv_ref": "INV-2", "work_cum": 20000}).json()["id"]
S = sub_of(s1); pc = {x["id"]: x for x in S["pcs"]}
ck("PC 01 advance: 10,000 + VAT = 10,500", eq(pc[pa]["this"], 10000) and eq(pc[pa]["payable"], 10500), pc[pa])
ck("IPC 2 (50% work): recovery 0.00, certified to date 20,000, previously 10,000, due 10,000 + 500 = 10,500",
   eq(pc[p2]["adv_rec_cum"], 0) and eq(pc[p2]["net_cum"], 20000) and eq(pc[p2]["prev_net"], 10000) and eq(pc[p2]["this"], 10000) and eq(pc[p2]["payable"], 10500), pc[p2])
s = SessionLocal(); doc = PS.build_doc(s, s.get(E.EstSubPC, p2)); s.close()
rows = {r[1]: r for r in doc["cover"]["rows"]}
ck("certificate page: recovery line 0.00, 'Not recovered - advance is part of payment terms'",
   "Less: Advance payment recovery" in rows and eq(rows["Less: Advance payment recovery"][3], 0) and "Not recovered" in rows["Less: Advance payment recovery"][2], doc["cover"]["rows"])
ck("...net value certified to date 20,000; previously certified 10,000 'PC 01 Advance 10,000.00'; total 10,500",
   eq(rows["Net value certified to date"][3], 20000) and eq(rows["Less: Previously certified"][3], -10000) and "PC 01 Advance 10,000.00" in rows["Less: Previously certified"][2]
   and eq(rows["TOTAL AMOUNT DUE FOR PAYMENT"][3], 10500), [(r[1], r[2], r[3]) for r in doc["cover"]["rows"]])
ck("...no 'Add: Advance payment' line on IPC 2", "Add: Advance payment" not in rows)
ck("...header Certified Amount = 20,000.00", any(a[1] == "AED 20,000.00" for pair in doc["cover"]["contract"] for a in pair if a[0] == "Certified Amount"), doc["cover"]["contract"])
ck("...Appendix B lists the advance PC, nothing taken off it", any("Advance" in h["name"] for h in doc["hist"]) and doc["cover"]["adv_before"] == 0, doc["hist"])
s = SessionLocal(); dA = PS.build_doc(s, s.get(E.EstSubPC, pa)); s.close()
rA = {r[1]: r for r in dA["cover"]["rows"]}
ck("the advance PC itself: 'Add: Advance payment' 10,000, no recovery line, total 10,500", eq(rA["Add: Advance payment"][3], 10000) and "Less: Advance payment recovery" not in rA
   and eq(rA["TOTAL AMOUNT DUE FOR PAYMENT"][3], 10500), [(r[1], r[3]) for r in dA["cover"]["rows"]])
p3 = post("/store/est/subpcs", {"sub_id": s1, "inv_ref": "INV-3", "work_cum": 40000}).json()["id"]
pc = {x["id"]: x for x in sub_of(s1)["pcs"]}
ck("IPC 3 (100%): previously certified 20,000 (PC 01 + PC 02), recovery still 0, due 20,000", eq(pc[p3]["prev_net"], 20000) and eq(pc[p3]["adv_rec_cum"], 0) and eq(pc[p3]["this"], 20000), pc[p3])
s = SessionLocal(); d3 = PS.build_doc(s, s.get(E.EstSubPC, p3)); s.close()
r3 = {r[1]: r for r in d3["cover"]["rows"]}
ck("...its basis lists every earlier PC: 'PC 01 Advance 10,000.00 + PC 02 10,000.00'", r3["Less: Previously certified"][2] == "PC 01 Advance 10,000.00 + PC 02 10,000.00", r3["Less: Previously certified"])
S = sub_of(s1)
ck("subcontract tiles: certified 40,000, advance left 0, balance work 0", eq(S["certified"], 40000) and eq(S["adv_left"], 0) and eq(S["balance"], 0), {k: S[k] for k in ("certified", "adv_left", "balance", "to_pay")})
r = c.patch(f"/store/est/subpcs/{p2}", json={"adv_rec_cum": 5000, "adv_auto": False}, headers=A)
ck("a recovery typed on a non-recoverable subcontract is not taken", eq({x["id"]: x for x in sub_of(s1)["pcs"]}[p2]["adv_rec_cum"], 0) and eq({x["id"]: x for x in sub_of(s1)["pcs"]}[p2]["payable"], 10500))

# never negative: work just at the advance with 5% retention (10,000 work, 9,500 after retention < 10,000 advance)
s4 = post("/store/est/subs", {"project_id": pid, "name": "Ret Steel", "scope": "Steel", "kind": "LPO", "value": 40000, "adv_pct": 25, "adv_rec_mode": "none", "ret_pct": 5, "vat_pct": 5}).json()["id"]
post("/store/est/subpcs", {"sub_id": s4, "pc_type": "Advance", "adv_amount": 10000})
r4 = post("/store/est/subpcs", {"sub_id": s4, "work_cum": 10000}).json()["id"]
x4 = {x["id"]: x for x in sub_of(s4)["pcs"]}[r4]
ck("work at the advance with retention: this certificate 0.00, never negative", eq(x4["this"], 0) and eq(x4["net_cum"], 10000), x4)
c.patch(f"/store/est/subpcs/{r4}", json={"work_cum": 20000}, headers=A)
x4 = {x["id"]: x for x in sub_of(s4)["pcs"]}[r4]
ck("20,000 work, 5% retention: certified 19,000 - previously 10,000 = 9,000", eq(x4["net_cum"], 19000) and eq(x4["this"], 9000), x4)
s = SessionLocal(); d4 = PS.build_doc(s, s.get(E.EstSubPC, r4)); s.close()
ck("...header Certified Amount = line 3 (19,000.00)", any(a_[1] == "AED 19,000.00" for pair in d4["cover"]["contract"] for a_ in pair if a_[0] == "Certified Amount"), d4["cover"]["contract"])
ck("...the certificate page adds up to the same 9,450", eq({r[1]: r for r in d4["cover"]["rows"]}["TOTAL AMOUNT DUE FOR PAYMENT"][3], 9450), d4["cover"]["rows"])

# ---- a recoverable advance works as before
s2 = post("/store/est/subs", {"project_id": pid, "name": "Recover Co", "scope": "Blockwork", "value": 100000, "adv_pct": 10, "vat_pct": 5}).json()["id"]
post("/store/est/subpcs", {"sub_id": s2, "pc_type": "Advance", "adv_amount": 10000})
q2 = post("/store/est/subpcs", {"sub_id": s2, "work_cum": 50000}).json()["id"]
q = {x["id"]: x for x in sub_of(s2)["pcs"]}[q2]
ck("recoverable: 50% work takes back 5,000 of the advance; due 50,000 - 5,000 = 45,000", eq(q["adv_rec_cum"], 5000) and eq(q["this"], 45000), q)

# ---- the one-time fix: an LPO set to "fixed % - 0" with the advance typed back, same total after
s3 = post("/store/est/subs", {"project_id": pid, "name": "Old Steel", "scope": "Steel", "kind": "LPO", "lpo": "IC/LPO/OLD0001", "value": 40000, "adv_pct": 25,
                              "adv_rec_mode": "pct", "adv_rec_pct": 0, "vat_pct": 5}).json()["id"]
o1 = post("/store/est/subpcs", {"sub_id": s3, "pc_type": "Advance", "adv_amount": 10000}).json()["id"]
o2 = post("/store/est/subpcs", {"sub_id": s3, "work_cum": 20000}).json()["id"]
c.patch(f"/store/est/subpcs/{o2}", json={"adv_rec_cum": 10000, "adv_auto": False}, headers=A)
before = {x["id"]: x["payable"] for x in sub_of(s3)["pcs"]}
OT.nonrec_advance(SessionLocal, lpo="IC/LPO/OLD0001")
S3 = sub_of(s3); after = {x["id"]: x for x in S3["pcs"]}
ck("one-time fix: set to Not recovered, IPC 2 recovery 0, previously 10,000, total unchanged 10,500",
   S3["adv_nonrec"] and eq(after[o2]["adv_rec_cum"], 0) and eq(after[o2]["prev_net"], 10000) and eq(after[o2]["payable"], before[o2]) and eq(after[o2]["payable"], 10500), after[o2])
s = SessionLocal()
ck("...done once (marked)", s.query(models.Setting).filter_by(key="est_nonrec_lpo_20261211").first() is not None); s.close()

# ---- Delete: contracts manager / admin, latest only, reason, paid asks again, history, restore
meta = lambda h: c.get("/store/est/meta", headers=h).json()["me"]
ck("the contracts manager and an admin may delete; a QS may not", meta(CM)["pc_delete"] and meta(A)["pc_delete"] and not meta(QS)["pc_delete"])
r = post(f"/store/est/subpcs/{p3}/delete", {"reason": "entered twice"}, QS)
ck("a QS is refused", r.status_code == 403, r.text)
r = post(f"/store/est/subpcs/{p3}/delete", {"reason": ""}, CM)
ck("a reason is required", r.status_code == 400, r.text)
r = post(f"/store/est/subpcs/{p2}/delete", {"reason": "wrong"}, CM)
ck("only the latest can be deleted - the app says which first", r.status_code == 400 and "PC 03" in r.json()["detail"], r.text)
ck("the old remove (DELETE) no longer removes a certificate", c.delete(f"/store/est/subpcs/{p3}", headers=A).status_code == 400)
s = SessionLocal(); x = s.get(E.EstSubPC, p3); x.status = "Paid"; x.paid_amount = 21000; s.commit(); s.close()
r = post(f"/store/est/subpcs/{p3}/delete", {"reason": "invoice cancelled"}, CM)
ck("a paid one asks again: 'This PC is marked as paid (AED 21,000.00). Delete anyway?'", r.status_code == 409 and "21,000.00" in r.json()["detail"]["msg"], r.text)
r = post(f"/store/est/subpcs/{p3}/delete", {"reason": "invoice cancelled", "paid_ok": True}, CM)
ck("...deleted when confirmed", r.status_code == 200, r.text)
S = sub_of(s1)
ck("totals follow straight away: certified 20,000, 2 certificates, 1 in the deleted list", eq(S["certified"], 20000) and len(S["pcs"]) == 2 and S["deleted_pcs"] == 1, {k: S[k] for k in ("certified", "deleted_pcs")})
dl = c.get(f"/store/est/subs/{s1}/deleted", headers=A).json()
ck("history: PC 03, reason, who, DD/MM/YYYY HH:mm, restorable by an admin", dl and dl[0]["seq"] == 3 and dl[0]["reason"] == "invoice cancelled" and dl[0]["by"] == "Senior CM"
   and len(dl[0]["at"]) == 16 and dl[0]["at"][2] == "/" and dl[0]["can_restore"], dl)
ck("...not restorable by the contracts manager", not c.get(f"/store/est/subs/{s1}/deleted", headers=CM).json()[0]["can_restore"])
pdf = c.get(f"/store/est/deleted-pcs/{dl[0]['id']}/pdf", headers=A)
ck("...its PDF is kept", pdf.status_code == 200 and pdf.content[:4] == b"%PDF", pdf.status_code)
s = SessionLocal()
ck("...activity log entry", s.query(models.AuditLog).filter(models.AuditLog.action == "est_pc_deleted").count() >= 1); s.close()
ck("a QS cannot restore", post(f"/store/est/deleted-pcs/{dl[0]['id']}/restore", {}, CM).status_code == 403)
r = post(f"/store/est/deleted-pcs/{dl[0]['id']}/restore", {}, A)
S = sub_of(s1); back = [x for x in S["pcs"] if x["seq"] == 3]
ck("an admin brings it back: PC 03 again, paid, totals back to 40,000", r.status_code == 200 and back and back[0]["status"] == "Paid" and eq(S["certified"], 40000), (r.text, S["certified"]))
ck("a subcontract with certificates can't be removed by a non-admin", c.delete(f"/store/est/subs/{s1}", headers=CM).status_code == 400)
post(f"/store/est/subpcs/{back[0]['id']}/delete", {"reason": "again", "paid_ok": True}, CM)
post(f"/store/est/subpcs/{p2}/delete", {"reason": "both out"}, CM)
dl2 = c.get(f"/store/est/subs/{s1}/deleted", headers=A).json()
ck("PC 03 and PC 02 both deleted: only PC 02 can come back first", [r_["seq"] for r_ in dl2 if r_["can_restore"]] == [2], dl2)
ck("...PC 03 first is refused", post(f"/store/est/deleted-pcs/{next(r_['id'] for r_ in dl2 if r_['seq'] == 3 and not r_['restored'])}/restore", {}, A).status_code == 400)
post(f"/store/est/deleted-pcs/{next(r_['id'] for r_ in dl2 if r_['seq'] == 2)}/restore", {}, A)
n3 = post("/store/est/subpcs", {"sub_id": s1, "inv_ref": "INV-3b", "work_cum": 30000}).json()["id"]
ck("the next certificate takes the number again (a new PC 03)", next(x for x in sub_of(s1)["pcs"] if x["id"] == n3)["seq"] == 3)
dl = [r_ for r_ in c.get(f"/store/est/subs/{s1}/deleted", headers=A).json() if r_["seq"] == 3 and not r_["restored"]]
r = post(f"/store/est/deleted-pcs/{dl[0]['id']}/restore", {}, A)
ck("a newer PC made since: no restore", r.status_code == 400 and not dl[0]["can_restore"], r.text)

print("\n" + ("ALL PASSED" if not fails else f"{len(fails)} FAILED: {fails}"))
sys.exit(1 if fails else 0)
