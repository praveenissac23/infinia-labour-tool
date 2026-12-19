"""Read-only: one project's bill format(s) and bills, saved to a zip for Claude to rebuild the bill on a test copy
(19/12/2026). Changes nothing. Run from app/ like bill_debug.py:  ../venv/bin/python ../deploy/dump_bill.py 913
Writes ~/dump_<code>.zip (the format Excel files, their models, every bill's inputs and signers)."""
import io, json, os, sys, warnings, zipfile
warnings.filterwarnings("ignore")
for k in ("INFINIA_NO_SCHED", "INFINIA_NO_PUSH", "INFINIA_NO_MAIL"):
    os.environ.setdefault(k, "1")
sys.path.insert(0, os.getcwd())
import main  # noqa: F401
import est_bills as EB, estimation as E
from database import SessionLocal

db = SessionLocal(autoflush=False)
db.commit = lambda: None
code = sys.argv[1]
p = db.query(E.EstProject).filter(E.EstProject.code == code).first()
out = os.path.expanduser(f"~/dump_{code}.zip")
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    meta = {"project": {"id": p.id, "code": p.code, "name": getattr(p, "name", "")}, "formats": [], "bills": []}
    for f in db.query(EB.EstBillFormat).filter(EB.EstBillFormat.project_id == p.id).all():
        meta["formats"].append({"id": f.id, "name": f.name, "filename": f.filename, "role": f.role, "contract_id": f.contract_id, "checked": f.checked})
        if f.data:
            z.writestr(f"format_{f.id}.xlsx", bytes(f.data))
        z.writestr(f"format_{f.id}_model.json", f.model or "")
    for b in db.query(EB.EstBill).filter(EB.EstBill.project_id == p.id).order_by(EB.EstBill.seq).all():
        meta["bills"].append({"id": b.id, "format_id": b.format_id, "contract_id": b.contract_id, "seq": b.seq, "label": b.label,
                              "status": b.status, "total_due": b.total_due, "issue_date": b.issue_date.isoformat() if b.issue_date else None})
        z.writestr(f"bill_{b.id}_inputs.json", b.inputs or "{}")
        z.writestr(f"bill_{b.id}_signs.json", b.signs or "")
    z.writestr("meta.json", json.dumps(meta, indent=1, default=str))
print("saved", out, os.path.getsize(out), "bytes")
