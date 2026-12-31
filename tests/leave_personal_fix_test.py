"""One-time fix 31/12/2026: leave entered as vacation before one year was unpaid leave for a personal reason. After
the fix it is out of gratuity service: 378 days - (14 + 0.5 + 2.6) = 360.9 < 365, so no gratuity (it was 2,875.94).
Pay and leave balance unchanged. Runs once.
    python3 tests/run_all.py leave_personal_fix
"""
import os, sys
from datetime import date
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("INFINIA_NO_PUSH", "1")
from fastapi.testclient import TestClient
import main, models, auth, est_onetime
from database import SessionLocal

FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  [{x}]"))
    if not ok:
        FAIL.append(n)


db = SessionLocal()
db.add(models.User(username="lpf", hashed_password=auth.hash_password("p"), full_name="LPF", role="admin"))
db.add(models.Employee(emp_no="TT024", name="DEMO ENGINEER", staff=True, pay_group="staff", scheme="gratuity", basic_salary=4000,
                       allowance=6000, total_salary=10000, active=True, joined_on=date(2025, 12, 19), past_not_service=2.6))
db.commit(); db.close()
with TestClient(main.app) as c:
    H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "lpf", "password": "p"}).json()["access_token"]}
    # saved before the 31/12/2026 rule, as the app did then: "vacation before one year of service"
    s = SessionLocal(); e = s.query(models.Employee).filter_by(emp_no="TT024").first()
    for i in range(14):
        s.add(models.StaffLeave(employee_id=e.id, on_date=date(2026, 11, 9 + i), portion=1.0, kind="unpaid",
                                reason="Unpaid leave - vacation before one year of service"))
    s.commit(); s.close()
    c.post("/employees/leave", headers=H, json={"emp_no": "TT024", "kind": "absent", "from": "2026-11-23", "to": "2026-11-23", "portion": 0.5})
    s = SessionLocal(); e = s.query(models.Employee).filter_by(emp_no="TT024").first()
    g0 = main.gratuity_detail(e, s, date(2026, 12, 31)); s.close()
    ck("first-year leave is out of service (rule of 31/12/2026): no gratuity", g0["first_year_counted"] == 0 and g0["amount"] == 0, (g0["unpaid_days"], g0["amount"]))
    s = SessionLocal(); s.query(models.Setting).filter_by(key="leave_personal_unpaid_20261231").delete(); s.commit(); s.close()   # marked at start-up (no such code there)
    est_onetime.leave_personal_unpaid(SessionLocal, emp_no="TT024")
    s = SessionLocal(); e = s.query(models.Employee).filter_by(emp_no="TT024").first()
    g = main.gratuity_detail(e, s, date(2026, 12, 31))
    kinds = {main._leave_kind(l) for l in s.query(models.StaffLeave).filter_by(employee_id=e.id).filter(models.StaffLeave.on_date <= date(2026, 11, 22)).all()}
    ck("after: 17.1 days out, under one year, no gratuity", abs(g["unpaid_days"] - 17.1) < 0.01 and g["amount"] == 0, (g["unpaid_days"], g["amount"]))
    ck("the days are still unpaid leave (pay unchanged)", kinds == {"unpaid"}, kinds)
    s.close()
    # the settlement: under a year of counted service -> leave at 2 days a month (24), on basic: 3,200.00
    st = c.get("/employees/staff/TT024/settlement?last_day=2026-12-31", headers=H).json()
    sv = st.get("input") or {}
    ck("settlement: 24 unused leave days, not 30", sv.get("leave_days_auto") == 24 or st.get("leave_days_auto") == 24,
       (sv.get("leave_days_auto"), st.get("leave_days_auto"), sv.get("leave_note") or st.get("leave_note")))
    ck("settlement: AED 13,200.00 (no gratuity, 3,200 leave, 10,000 December)", abs((st.get("net") or 0) - 13200) < 0.01, st.get("net"))
    est_onetime.leave_personal_unpaid(SessionLocal, emp_no="TT024")
    s = SessionLocal()
    ck("runs once", s.query(models.Setting).filter_by(key="leave_personal_unpaid_20261231").count() == 1); s.close()
print("\nall passed" if not FAIL else f"\n{len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
