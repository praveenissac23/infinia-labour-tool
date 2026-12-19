"""Labour gratuity: same rules as office staff - 21 days' basic a year for
5 years then 30, from one year, capped at 24 months' basic - with Absent
halves on the attendance grid taken out of service. Leave (annual vacation) counts as service from 19/12/2026
(UAE law; owner) - only a leaver gone before then keeps the old rule (vacation not service)."""
import os, sys
from datetime import date, timedelta
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
os.environ.setdefault("INFINIA_NO_PUSH", "1")
from fastapi.testclient import TestClient
import main, models, auth
from database import SessionLocal

T = main._dubai_today()
db = SessionLocal()
db.add(models.User(username="bossg", hashed_password=auth.hash_password("p"), full_name="Boss", role="admin"))
j = T - timedelta(days=3 * 365 - 1)                       # exactly 3 years of days
w = models.Employee(emp_no="L-900", name="MASON NINE", trade="MASON", staff=False, basic_salary=1095,
                    total_salary=1500, active=True, joined_on=j)
n = models.Employee(emp_no="L-901", name="NEW HAND", trade="HELPER", staff=False, basic_salary=1000,
                    total_salary=1200, active=True, joined_on=T - timedelta(days=100))
db.add_all([w, n]); db.commit()
d = T - timedelta(days=30)
def row(day, am, pm):
    db.add(models.DailyRow(employee_id=w.id, emp_no="L-900", month_year="x", full_date=day, am=am, pm=pm))
row(d, "Absent", "Absent")                  # 1 unpaid
row(d + timedelta(days=1), "Present", "Absent")   # 0.5 unpaid
for i in range(2, 12): row(d + timedelta(days=i), "Leave", "Leave")   # 10 leave
row(d + timedelta(days=12), "Present", "Present")
db.commit(); db.close()

c = TestClient(main.app)
H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "bossg", "password": "p"}).json()["access_token"]}
FAIL = []
def ck(l, ok, x=""):
    print(("PASS " if ok else "FAIL ") + l + ("" if ok else f"  [{x}]"))
    if not ok: FAIL.append(l)

r = c.get("/employees/labour-gratuity", headers=H); ck("list loads", r.status_code == 200, r.text)
rows = {x["Code"]: x for x in r.json()["rows"]}
a = rows["L-900"]
ck("absent halves out, leave days counted as service", a["Absent / leave days"] == 1.5, a)
yrs = (3 * 365 - 1.5) / 365
want = round(yrs * 21 * 1095 / 30, 2)                    # a day's basic = basic / 30 (owner, 08/12/2026)
ck("gratuity = years x 21 x day's basic (basic / 30)", abs(a["Gratuity to date"] - want) < 0.02, (a["Gratuity to date"], want))
ck("under a year: none, with the reason", rows["L-901"]["Gratuity to date"] == 0 and "one year" in rows["L-901"]["Note"], rows["L-901"])
ck("total adds up", abs(r.json()["total"] - sum(x["Gratuity to date"] for x in r.json()["rows"])) < 0.02)
tok = c.post("/auth/download-token", headers=H).json().get("token") if c.post("/auth/download-token", headers=H).status_code == 200 else None
if tok:
    for f in ("pdf", "excel"):
        x = c.get(f"/export/labour-gratuity?format={f}&token={tok}"); ck(f"{f} export", x.status_code == 200 and len(x.content) > 500, x.status_code)
    x = c.get(f"/export/labour-gratuity/view?token={tok}"); ck("preview", x.status_code == 200 and "Labour Gratuity" in x.text, x.status_code)
r = c.get("/employees/labour-gratuity/L-900", headers=H); ck("one labourer's page", r.status_code == 200, r.text[:200])
f = r.json()
ck("page gratuity matches the list", abs(f["gratuity"]["amount"] - a["Gratuity to date"]) < 0.01, f["gratuity"])
ck("absence by cycle: 1.5 absent, 10 leave", f["absent_days"] == 1.5 and f["leave_days"] == 10, (f["absent_days"], f["leave_days"]))
ck("salary block", f["worker"]["basic"] == 1095 and f["worker"]["gross"] == 1500, f["worker"])
ck("an office code is not a labourer", c.get("/employees/labour-gratuity/NOPE", headers=H).status_code == 404)
if tok:
    for fm in ("pdf", "excel"):
        x = c.get(f"/export/labour-gratuity?emp_no=L-900&format={fm}&token={tok}"); ck(f"one-labourer {fm}", x.status_code == 200 and len(x.content) > 500, x.status_code)
    x = c.get(f"/export/labour-gratuity/view?emp_no=L-900&token={tok}"); ck("one-labourer preview", x.status_code == 200 and "MASON NINE" in x.text, x.status_code)
print("\nALL PASS" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}")

# Days from before the app (old statements) are taken out of service too
FAIL2 = []
s = SessionLocal(); e = s.query(models.Employee).filter_by(emp_no="L-900").first(); e.past_not_service = 30; e.past_not_service_note = "old statements"; s.commit(); s.close()
f2 = c.get("/employees/labour-gratuity/L-900", headers=H).json()["gratuity"]
yrs2 = (3 * 365 - 1.5 - 30) / 365
ck("past days lower the service", f2["past_days"] == 30 and abs(f2["amount"] - round(yrs2 * 21 * 1095 / 30, 2)) < 0.02, f2)
ck("the screen says how: basic / 30", f2.get("daily_how") == "basic / 30" and f2["daily"] == 36.5, f2)
# The sheet's example: basic 3,200 -> 106.67 a day; 37.3 days -> 3,978.67 (was 105.21 / 3,919.26 with x 12 / 365)
ck("basic 3,200: a day's basic 106.67", round(3200 / 30, 2) == 106.67 and main.day_basic_rule(models.Employee(basic_salary=3200))[:2] == (1, 30))
# Someone who left before 08/12/2026 keeps the figure he was paid on: basic x 12 / 365
s = SessionLocal(); e = s.query(models.Employee).filter_by(emp_no="L-900").first(); e.terminated_on = date(2026, 12, 7); s.commit()
g_old = main.gratuity_detail(e, s); s.close()
yrs3 = (max((date(2026, 12, 7) - j).days + 1, 0) - g_old["unpaid_days"]) / 365
ck("left before 08/12/2026: basic x 12 / 365, as paid", g_old["daily_how"] == "basic x 12 / 365" and g_old["daily"] == 36.0
   and (g_old["amount"] == 0 or abs(g_old["amount"] - round(yrs3 * 21 * 1095 * 12 / 365, 2)) < 0.02), g_old)
print("\nALL PASS (past days)" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}")

# a labourer who left before 19/12/2026 keeps the rule he was settled on: leave days not service
s = SessionLocal(); e = s.query(models.Employee).filter_by(emp_no="L-900").first()
e.past_not_service = 0; e.terminated_on = date(2026, 12, 18); s.commit()
g = main.gratuity_detail(e, s, date(2026, 12, 18)); s.close()
ck("left before 19/12/2026: leave still out", g["vacation_days"] == 10 and g["unpaid_days"] == 11.5, g)
if FAIL:
    sys.exit(1)
