"""The day's backup runs beside the first sign-in, not inside it (13/12/2026): a 110-second backup in the login
froze the one worker and showed "Working offline" to everyone."""
import os, sys, time, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
from fastapi.testclient import TestClient
import main as M, models
from database import SessionLocal
c = TestClient(M.app); c.__enter__()
fails = []
def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {x}"))
    if not ok: fails.append(n)
db = SessionLocal(); db.query(models.Backup).filter(models.Backup.trigger.in_(M.ROUTINE_TRIGGERS)).delete(synchronize_session=False); db.commit(); db.close()
real = M.build_backup_data
def slow(db):
    time.sleep(3)
    return real(db)
M.build_backup_data = slow
t = time.time()
r = c.post("/auth/login", data={"username": "admin", "password": "changeme123"})
took = time.time() - t
ck("sign-in answers at once while the day's backup is being made", r.status_code == 200 and took < 2, f"{r.status_code} {took:.1f}s")
t = time.time(); r2 = c.get("/auth/me", headers={"Authorization": "Bearer " + r.json()["access_token"]})
ck("...and the app keeps answering others meanwhile", r2.status_code == 200 and time.time() - t < 2)
c.post("/auth/login", data={"username": "admin", "password": "changeme123"})
for _ in range(40):
    if not M._AUTO_BACKUP_LOCK.locked(): break
    time.sleep(0.25)
db = SessionLocal()
n = db.query(models.Backup).filter(models.Backup.trigger == "auto").count(); db.close()
ck("the backup is made once, in the background", n == 1, n)
print("\n" + ("ALL PASSED" if not fails else f"{len(fails)} FAILED: {fails}"))
sys.exit(1 if fails else 0)
