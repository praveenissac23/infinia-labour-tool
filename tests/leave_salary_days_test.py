"""Leave salary paid instead of leave carries its leave days (owner, 10/12/2026). Live case: ARATHI (IC017), joined
11/02/2025, last day 10/12/2026, basic 3,200: her first year's 30 days were paid as leave salary (before the app), but the
app counted 55 days earned - 2.5 taken = 52.5 unused and paid 5,600.00 again at final settlement (12,210 instead of 9,276).
Now: leave salary in the payroll needs its days; days paid before the app are typed once on the leave card; both
come off the leave balance (People leave card, Staff register) and the final settlement pays only what is left.

    cd app && DATABASE_URL=sqlite:////tmp/lsd.db INFINIA_NO_SCHED=1 INFINIA_NO_PUSH=1 python3 ../tests/leave_salary_days_test.py
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("INFINIA_NO_PUSH", "1")
from datetime import date
from fastapi.testclient import TestClient
import main, models, auth, people
from database import SessionLocal

FAIL = []


def ck(l, ok, x=""):
    print(("PASS " if ok else "FAIL ") + l + ("" if ok else f"  [{str(x)[:500]}]"))
    if not ok:
        FAIL.append(l)


db = SessionLocal()
db.add(models.User(username="a", hashed_password=auth.hash_password("p"), full_name="A", role="admin"))
ar = models.Employee(emp_no="IX017", name="ARATHI TEST", staff=True, pay_group="staff", basic_salary=3200, allowance=4800,
                     total_salary=8000, active=True, joined_on=date(2025, 2, 11), terminated_on=date(2026, 12, 10))
b2 = models.Employee(emp_no="IX018", name="SECOND TEST", staff=True, pay_group="staff", basic_salary=3000, allowance=3000,
                     total_salary=6000, active=True, joined_on=date(2025, 2, 11), terminated_on=date(2026, 12, 10))
db.add_all([ar, b2]); db.commit()
c = TestClient(main.app); c.__enter__()
A = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "a", "password": "p"}).json()["access_token"]}
Q = "last_day=2026-12-10"

d0 = c.get(f"/employees/staff/IX017/settlement?{Q}", headers=A).json()
ck("before: 22 months earned, nothing used - 55 days unused", d0["input"]["leave_days"] == 55, d0["input"]["leave_days"])

# the past: 30 days paid as leave salary before the app - typed once on the Staff Register (Edit)
r = c.put("/employees/staff/IX017", headers=A, json={"leave_paid_before": 30})
ck("Staff Register edit: 'Leave days paid before the app' 30 saved", r.status_code == 200, r.text[:300])
db.expire_all()
lv = people.leave_state(db, db.get(models.Employee, ar.id), db.query(models.PeopleProfile).filter_by(employee_id=ar.id).first(), "office", today=date(2026, 12, 10))
sl = c.get("/employees/staff/IX017/leave", headers=A).json()
ck("Staff Register leave line: 55 earned - 0 taken - 30 paid = 25 unused", sl["accrued"] == 55 and sl["paid_instead"] == 30 and sl["balance"] == 25, sl)
ck("leave card: 55 earned - 30 paid as leave salary = 25", lv["paid_instead"] == 30 and lv["balance"] == 25 and lv["paid_list"][0]["month"] == "Before the app", lv)
d1 = c.get(f"/employees/staff/IX017/settlement?{Q}", headers=A).json()
enc = {r[0] if isinstance(r, (list, tuple)) else r.get("label"): (r[1] if isinstance(r, (list, tuple)) else r.get("amount")) for r in d1.get("payables", [])}
ck("final settlement: 25 unused days, leave encashment 2,666.66 (accountant's figure)", d1["input"]["leave_days"] == 25
   and abs((enc.get("Leave encashment") or 0) - 2666.66) < 0.005, (d1["input"]["leave_days"], d1.get("payables")))
ck("... the settlement says why: '55 earned - 0 taken - 30 paid as leave salary'", "30 paid as leave salary" in str(d1["input"].get("leave_note", "")), d1["input"].get("leave_note"))

# the future: leave salary in a month's payroll needs its days
r = c.post("/employees/pay-items", headers=A, json={"emp_no": "IX018", "month_year": "February 2026", "direction": "add",
                                                     "category": "leave_salary", "amount": 3000})
ck("leave salary without its days: refused, says why", r.status_code == 400 and "leave days" in r.json()["detail"], r.text)
r = c.post("/employees/pay-items", headers=A, json={"emp_no": "IX018", "month_year": "February 2026", "direction": "add",
                                                     "category": "leave_salary", "amount": 3000, "leave_days": 30})
ck("leave salary with 30 days: saved", r.status_code == 200 and r.json()["leave_days"] == 30, r.text)
iid = r.json().get("id")
d2 = c.get(f"/employees/staff/IX018/settlement?{Q}", headers=A).json()
ck("its final settlement: 25 unused days (55 - 30 paid in February 2026)", d2["input"]["leave_days"] == 25, d2["input"]["leave_days"])
r = c.post("/employees/pay-items", headers=A, json={"emp_no": "IX018", "month_year": "March 2026", "direction": "add",
                                                     "category": "taxi", "amount": 50})
ck("other additions: no days asked", r.status_code == 200 and r.json()["leave_days"] == 0, r.text)
r = c.put(f"/employees/pay-items/{iid}", headers=A, json={"emp_no": "IX018", "month_year": "February 2026", "direction": "add",
                                                           "category": "leave_salary", "amount": 1500, "leave_days": 15})
d3 = c.get(f"/employees/staff/IX018/settlement?{Q}", headers=A).json()
ck("corrected to 15 days: 40 unused", r.status_code == 200 and d3["input"]["leave_days"] == 40, d3["input"]["leave_days"])
e2 = db.get(models.Employee, b2.id)
items = db.query(models.PayItem).filter_by(employee_id=b2.id, category="leave_salary").all()
ck("payroll remark: 'Leave salary - 15 days 1,500.00'", "Leave salary - 15 days 1,500.00" in main._auto_remark(items, "", 0), main._auto_remark(items, "", 0))
# People page save (the leave card): the same field
r = c.put("/employees/people/IX018", headers=A, json={"profile": {"leave_paid_before": -5}})
ck("People leave card: saved, never below 0", r.status_code == 200 and (db.query(models.PeopleProfile).filter_by(employee_id=b2.id).first().leave_paid_before or 0) == 0, r.text[:200])
# a vacation already recorded, its leave salary added by hand: no days (they are taken already) - not counted twice
r = c.post("/employees/pay-items", headers=A, json={"emp_no": "IX018", "month_year": "April 2026", "direction": "add",
                                                     "category": "leave_salary", "amount": 3000, "leave_for": "vacation"})
d4 = c.get(f"/employees/staff/IX018/settlement?{Q}", headers=A).json()
ck("leave salary for a vacation already recorded: saved with no days, balance unchanged (40)", r.status_code == 200 and r.json()["leave_days"] == 0 and d4["input"]["leave_days"] == 40, (r.text[:200], d4["input"]["leave_days"]))
# an older leave salary with no days (live: August 2026) can still be corrected without them
old = models.PayItem(employee_id=b2.id, month_year="August 2026", direction="add", category="leave_salary", amount=7000)
db.add(old); db.commit()
r = c.put(f"/employees/pay-items/{old.id}", headers=A, json={"emp_no": "IX018", "month_year": "August 2026", "direction": "add",
                                                              "category": "leave_salary", "amount": 7000, "notes": "corrected note"})
ck("an older leave salary without days: a note can still be corrected", r.status_code == 200, r.text[:200])
c.__exit__(None, None, None)
print("\nALL PASS" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}")
sys.exit(1 if FAIL else 0)
