"""Gratuity service and annual leave (owner, 19/12/2026 - UAE law, nothing more):
- annual leave counts as service for everyone working on or after 19/12/2026;
- a vacation taken before one year of service stays unpaid leave in the pay (no leave salary then, balance kept), but
  the days within the leave earned by then (none in the first 6 months, 2 days per full month after) count as service;
  days beyond that stay out, like any unpaid leave;
- genuine unpaid leave stays out;
- someone who left before 19/12/2026 keeps the old figure (vacation not service).
Example (the 913-style case Shafeeq raised): basic 4,400, joined 20/12/2025, 14 days' vacation 15-28/10/2026
(9 full months -> 18 days earned): at one year 365 days count, gratuity 3,080.00 (it was 0 - 351 days).
    python3 tests/run_all.py leave_service
"""
import os, sys
from datetime import date
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("INFINIA_NO_PUSH", "1")
from fastapi.testclient import TestClient
import main, models, auth
main.ALL_DAYS_SERVICE_FROM = __import__("datetime").date(2099, 1, 1)   # these check the rules before 26/12/2026 (MOHRE rule: mohre_gratuity_test)
from database import SessionLocal

FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  [{x}]"))
    if not ok:
        FAIL.append(n)


db = SessionLocal()
db.add(models.User(username="ls1", hashed_password=auth.hash_password("p"), full_name="LS", role="admin"))
for code, name, basic, joined in (("LS1", "FIRST YEAR", 4400, date(2025, 12, 20)), ("LS2", "EARLY LEAVE", 3000, date(2025, 12, 20)),
                                  ("LS3", "UNPAID TOO", 3000, date(2024, 1, 1)), ("LS4", "LEFT BEFORE", 3000, date(2024, 1, 1)),
                                  ("LS5", "ACROSS YEAR", 3000, date(2025, 12, 20)), ("LS6", "OLD ENTRY", 3000, date(2026, 1, 1))):
    db.add(models.Employee(emp_no=code, name=name, staff=True, pay_group="staff", scheme="gratuity", basic_salary=basic,
                           allowance=0, total_salary=basic, active=True, joined_on=joined))
db.commit(); db.close()
with TestClient(main.app) as c:
    H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "ls1", "password": "p"}).json()["access_token"]}
    post = lambda **k: c.post("/employees/leave", headers=H, json=k)
    r = post(emp_no="LS1", kind="vacation", **{"from": "2026-10-15", "to": "2026-10-28"})
    ck("first-year vacation saved", r.status_code == 200, r.text[:200])
    # 4 months in: nothing earned yet - all 10 days stay out; 8 months in: 16 earned, 20 taken - 4 stay out
    post(emp_no="LS2", kind="vacation", **{"from": "2026-04-20", "to": "2026-04-29"})
    post(emp_no="LS2", kind="vacation", **{"from": "2026-08-12", "to": "2026-08-31"})
    post(emp_no="LS3", kind="vacation", **{"from": "2025-05-01", "to": "2025-05-30"})
    post(emp_no="LS3", kind="unpaid", **{"from": "2025-08-01", "to": "2025-08-10"})
    post(emp_no="LS4", kind="vacation", **{"from": "2025-05-01", "to": "2025-05-30"})
    post(emp_no="LS5", kind="vacation", **{"from": "2026-12-10", "to": "2027-01-08"})   # starts before the year, ends after
    s = SessionLocal()
    E = lambda code: s.query(models.Employee).filter_by(emp_no=code).first()
    e1 = E("LS1")
    kinds = {main._leave_kind(l) for l in s.query(models.StaffLeave).filter_by(employee_id=e1.id).all()}
    ck("pay unchanged: the first-year days are still unpaid leave", kinds == {"unpaid"}, kinds)
    g = main.gratuity_detail(e1, s, date(2026, 12, 19))
    ck("one year: all 14 days within the 18 earned count", g["service_days"] == 365 and g["unpaid_days"] == 0 and g["first_year_counted"] == 14, g)
    ck("one year: gratuity 3,080.00 (was 0)", g["amount"] == 3080.0, g)
    g = main.gratuity_detail(E("LS2"), s, date(2026, 12, 19))
    ck("days beyond what was earned stay out (10 + 4)", g["first_year_counted"] == 16 and g["unpaid_days"] == 14, g)
    g = main.gratuity_detail(E("LS3"), s, date(2027, 1, 31))
    ck("after a year: vacation is service, unpaid leave is not", g["vacation_days"] == 0 and g["unpaid_days"] == 10, g)
    e4 = E("LS4"); e4.terminated_on = date(2026, 11, 30); s.commit()
    g = main.gratuity_detail(e4, s)
    ck("left before 19/12/2026: as settled - vacation not service", g["vacation_days"] == 30 and g["unpaid_days"] == 30, g)
    g = main.gratuity_detail(E("LS5"), s, date(2027, 2, 28))
    ck("a first-year vacation running past the anniversary: all 30 days within what was earned", g["first_year_counted"] == 30 and g["unpaid_days"] == 0, g)
    # entered as vacation before the 17/11/2026 rule: 20 days 2 months in - nothing earned, all stay out
    e6 = E("LS6")
    for i in range(20):
        s.add(models.StaffLeave(employee_id=e6.id, on_date=date(2026, 3, 1 + i), portion=1.0, kind="vacation", reason="Annual vacation"))
    s.commit()
    g = main.gratuity_detail(e6, s, date(2027, 2, 28))
    ck("old first-year vacation entry: beyond what was earned stays out", g["vacation_days"] == 20 and g["unpaid_days"] == 20, g)
    # a first-year day the accountant marked paid does not cancel a genuine unpaid day
    e5 = E("LS5")
    for l in s.query(models.StaffLeave).filter_by(employee_id=e5.id).all():
        l.pay_rule = "paid"
    for i in range(10):
        s.add(models.StaffLeave(employee_id=e5.id, on_date=date(2027, 2, 1 + i), portion=1.0, kind="unpaid", reason="Unpaid leave"))
    s.commit()
    g = main.gratuity_detail(e5, s, date(2027, 2, 28))
    ck("paid first-year days do not turn genuine unpaid leave into service", g["unpaid_days"] == 10 and g["first_year_counted"] == 0, g)
    # labour: Leave halves in the first 6 months stay out, after a year they count
    s.add(models.Employee(emp_no="LS-L1", name="LABOUR NEW", staff=False, basic_salary=1200, total_salary=1500, active=True, joined_on=date(2025, 12, 20)))
    s.commit()
    w = E("LS-L1")
    for i in range(4):
        s.add(models.DailyRow(employee_id=w.id, emp_no="LS-L1", month_year="x", full_date=date(2026, 3, 2 + i), am="Leave", pm="Leave"))
    for i in range(5):
        s.add(models.DailyRow(employee_id=w.id, emp_no="LS-L1", month_year="x", full_date=date(2027, 1, 5 + i), am="Leave", pm="Leave"))
    s.commit()
    g = main.gratuity_detail(w, s, date(2027, 2, 28))
    ck("labour: first-6-month leave out (4), after a year counted", g["vacation_days"] == 4 and g["unpaid_days"] == 4, g)
    s.close()
print("\nall passed" if not FAIL else f"\n{len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
