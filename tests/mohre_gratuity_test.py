"""Labour's gratuity as MOHRE works it out (owner, 25/12/2026, after F-742: MOHRE 1,408 against the portal's 1,336.71):
every day from joining to the last working day counts - absences, unpaid leave, days entered before the app included -
for anyone leaving on or after 26/12/2026; leavers before keep their figure.
    python3 tests/run_all.py mohre_gratuity
"""
import os, sys
from datetime import date
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("INFINIA_NO_PUSH", "1")
import main, models
from database import SessionLocal

FAIL = []


def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  [{x}]"))
    if not ok:
        FAIL.append(n)


models.Base.metadata.create_all(main.engine) if hasattr(main, "engine") else None
db = SessionLocal()
e = models.Employee(emp_no="F-9901", name="DEMO CARPENTER", staff=False, basic_salary=1000, total_salary=1400, active=True,
                    joined_on=date(2024, 12, 21), past_not_service=27)
db.add(e); db.commit()
for i in range(11):
    db.add(models.DailyRow(employee_id=e.id, emp_no="F-9901", month_year="x", full_date=date(2026, 9, 1 + i), am="Absent", pm="Absent"))
db.commit()
g = main.gratuity_detail(e, db, date(2026, 12, 25))
ck("last day 25/12/2026 (before the rule): the 38 days stay out, 1,336.71 as settled", g["unpaid_days"] == 38 and abs(g["amount"] - 1336.71) < 0.02, (g["unpaid_days"], g["amount"]))
g = main.gratuity_detail(e, db, date(2026, 12, 26))
ck("last day 26/12/2026: every day counts (736 days), 1,411.51", g["unpaid_days"] == 0 and g["mohre"] and abs(g["amount"] - round(736 / 365 * 700, 2)) < 0.02, (g["unpaid_days"], g["amount"]))
e.terminated_on = date(2026, 12, 20); db.commit()
g = main.gratuity_detail(e, db)
ck("someone who left before keeps the old figure", g["unpaid_days"] == 38 and not g["mohre"], g["unpaid_days"])
# D category labour: absences stay out (the rule is for the F category only)
d = models.Employee(emp_no="D-9901", name="DEMO D", staff=False, basic_salary=1000, total_salary=1400, active=True,
                    joined_on=date(2024, 12, 21), past_not_service=12)
db.add(d); db.commit()
g = main.gratuity_detail(d, db, date(2027, 1, 31))
ck("D category after 26/12/2026: days out of service stay out (12), no MOHRE rule", g["unpaid_days"] == 12 and not g["mohre"], (g["unpaid_days"], g["mohre"]))
# office staff: absences stay unpaid leave, out of service (unchanged)
o = models.Employee(emp_no="MG-2", name="DEMO OFFICE", staff=True, pay_group="staff", basic_salary=3000, total_salary=4000, active=True,
                    joined_on=date(2024, 12, 21), past_not_service=10)
db.add(o); db.commit()
g = main.gratuity_detail(o, db, date(2027, 1, 31))
ck("office staff after 26/12/2026: days out of service stay out (10), no MOHRE rule", g["unpaid_days"] == 10 and not g["mohre"], (g["unpaid_days"], g["mohre"]))
db.close()
print("\nall passed" if not FAIL else f"\n{len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
