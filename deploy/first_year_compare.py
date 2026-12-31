"""Read-only: gratuity of office/local staff with leave in their first year, old rule (earned days counted) vs
the rule of 31/12/2026 (no annual leave before one year - first-year leave is unpaid, out of service)."""
import os, sys
sys.path.insert(0, os.getcwd())
import main, models
from database import SessionLocal

db = SessionLocal()
rows = []
for r in db.query(models.StaffLeave).filter(models.StaffLeave.employee_id.in_(
        db.query(models.Employee.id).filter(models.Employee.staff == True))).all():
    e = r.employee if hasattr(r, "employee") else db.query(models.Employee).get(r.employee_id)
    a = main.annual_leave_from(e)
    if "before one year" in (r.reason or "") or (r.kind == "vacation" and a and r.on_date < a):
        rows.append(r)
ids = sorted({r.employee_id for r in rows})
print(f"{'Code':8} {'Name':28} {'Days':>5} {'Old':>11} {'New':>11} {'Change':>10}")
for i in ids:
    e = db.query(models.Employee).get(i)
    main.STAFF_FIRST_YEAR_OUT = False; old = main.gratuity_detail(e, db)
    main.STAFF_FIRST_YEAR_OUT = True; new = main.gratuity_detail(e, db)
    n = sum(r.portion or 0 for r in rows if r.employee_id == i)
    print(f"{e.emp_no:8} {e.name[:28]:28} {n:5.0f} {old['amount']:11,.2f} {new['amount']:11,.2f} {new['amount']-old['amount']:10,.2f}")
print("Gratuity as of today; nothing saved.")
db.close()
