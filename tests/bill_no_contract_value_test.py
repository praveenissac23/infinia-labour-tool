"""Page 1 (IPA) without "Revised Contract Value" (30/11/2026).
Asked: the boxed "Revised Contract Value .... AED" row comes off page 1 of every project's bill, with the empty
spacer row, so "Payment Summary" sits one usual gap under "Interim Bill No / Issue Date"; on new bills and Drafts
only - a bill Awaiting approval / Approved / signed prints exactly as it went out; the contract value is still
worked out and used by other sheets; preview, PDF and Excel the same.
    python3 tests/run_all.py bill_no_contract_value
"""
import os, sys, io, re, json, subprocess, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
HERE = os.path.dirname(os.path.abspath(__file__))
X = {"913": "/tmp/claude-0/bills/rcv-913.xlsx", "emk": "/tmp/claude-0/bills/rcv-emk.xlsx"}
os.makedirs("/tmp/claude-0/bills", exist_ok=True)
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_rcv.py"), X["913"]], check=True, capture_output=True)
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_rcv.py"), X["emk"], "emkaan"], check=True, capture_output=True)
import openpyxl
import database, models, auth
models.Base.metadata.create_all(database.engine)
from fastapi.testclient import TestClient
import main as M
import est_bills as EB, est_bills_engine as BE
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
tok = lambda: c.post("/auth/download-token", headers=H).json()["token"]


def project(code):
    c.post("/store/est/projects", headers=H, json={"code": code, "name": f"Villa {code}", "client": "Test client"})
    return next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p.get("code") == code)


def bill(code, path):
    pid = project(code)
    r = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid)}, files={"file": (os.path.basename(path), open(path, "rb").read(), "application/octet-stream")})
    assert r.status_code == 200, r.text
    return c.post("/store/est/ipa/new", headers=H, json={"project_id": pid, "format_id": r.json()["id"]}).json()["id"]


def excel(bid):
    return openpyxl.load_workbook(io.BytesIO(c.get(f"/export/est/ipa/{bid}?token={tok()}&format=excel").content))


def page1_rows(bid):
    """Page 1 as printed in the Excel file: the shown rows from "Interim Bill No" to "Payment Summary", as text."""
    ws = excel(bid)["IPA"]
    out = []
    for r in range(1, 20):
        if ws.row_dimensions[r].hidden:
            continue
        t = " ".join(str(ws.cell(r, cc).value) for cc in range(1, 6) if ws.cell(r, cc).value not in (None, ""))
        if out or "Interim Bill No" in t:
            out.append(t)
        if "Payment Summary" in t:
            break
    return out


def preview(bid):
    h = c.get(f"/export/est/ipa/{bid}?token={tok()}&format=preview").text
    return h[:h.find("Payment Summary") + 200] if "Payment Summary" in h else h


# ---- 913 / 912 shape ------------------------------------------------------------------------------------------
b1 = bill("913", X["913"])
rows = page1_rows(b1)
ck("913 shape, new bill - Excel page 1: Interim Bill No, one empty row, Payment Summary (no Revised Contract Value)",
   len(rows) == 3 and rows[0].startswith("Interim Bill No") and rows[1] == "" and rows[2] == "Payment Summary", rows)
pv = preview(b1)
ck("913 shape - preview: no Revised Contract Value, no AED 8,570,654.57", "Revised Contract Value" not in pv and "8,570,654.57" not in pv)
i = next(s["i"] for s in c.get(f"/store/est/ipa/bill/{b1}", headers=H).json()["sheets"] if s["name"] == "IPA")
sh = c.get(f"/store/est/ipa/bill/{b1}/sheet/{i}", headers=H).json()["html"]
ck("913 shape - Sheets view (IPA): no Revised Contract Value", "Revised Contract Value" not in sh)
pdf = c.get(f"/export/est/ipa/{b1}?token={tok()}&format=pdf")
ck("913 shape - PDF made", pdf.status_code == 200 and pdf.content[:4] == b"%PDF")
try:
    import pypdf
    t1 = pypdf.PdfReader(io.BytesIO(pdf.content)).pages[0].extract_text()
    ck("913 shape - PDF page 1: no Revised Contract Value; Payment Summary right under Interim Bill No",
       "Revised Contract Value" not in t1 and "Payment Summary" in t1 and "8,570,654.57" not in t1, t1[:400])
except ImportError:
    print("(pypdf not here - PDF text not read)")
db.expire_all()
bl = db.get(EB.EstBill, b1); fmt = db.get(EB.EstBillFormat, bl.format_id); inp = EB._inputs(bl)
vals = BE.calculate(EB._bill_model(fmt, inp), inp)
ck("the contract value is still worked out (other sheets use it): Progress = work done / 8,570,654.57",
   vals["IPA"].get("10,3") == 8570654.57 and isinstance(vals["Progress"].get("1,2"), (int, float)) and vals["Progress"]["1,2"] > 0, (vals["IPA"].get("10,3"), vals["Progress"].get("1,2")))
xw = excel(b1)
ck("Excel: the row is in the file, only hidden (value kept)", xw["IPA"].row_dimensions[10].hidden and xw["IPA"]["C10"].value not in (None, ""), xw["IPA"]["C10"].value)

# ---- a bill sent for approval before the change keeps its page 1 exactly ------------------------------------
b2 = bill("912", X["913"])
db.expire_all(); bl = db.get(EB.EstBill, b2); inp = EB._inputs(bl)
inp["IPA"]["_hide"] = [x for x in inp["IPA"].get("_hide", []) if x not in (10, 11)]   # as made before 30/11/2026
bl.inputs = json.dumps(inp); bl.status = "Awaiting approval"; db.commit()
before = page1_rows(b2)
ck("Awaiting approval (made before): page 1 unchanged - Revised Contract Value still there", any("Revised Contract Value" in x for x in before), before)
c.get(f"/store/est/ipa/bill/{b2}", headers=H)                                         # opened: not touched
ck("...opening it does not change it", page1_rows(b2) == before and "Revised Contract Value" in preview(b2))
for st in ("Approved", "Submitted", "Paid"):
    bl.status = st; db.commit()
    ck(f"{st}: page 1 unchanged", page1_rows(b2) == before)

# ---- a Draft made before the change: comes off on opening and on export -----------------------------------
bl.status = "Draft"; db.commit()
ck("a Draft made before: Excel export already without the row", not any("Revised Contract Value" in x for x in page1_rows(b2)), page1_rows(b2))
c.get(f"/store/est/ipa/bill/{b2}", headers=H)
db.expire_all()
ck("...and opening it stores it (rows 10, 11 hidden on the bill)", {10, 11} <= set(EB._inputs(db.get(EB.EstBill, b2))["IPA"].get("_hide", [])))

# ---- Emkaan shape: Original / Approved Variation / Revised, then a gap -----------------------------------
b3 = bill("915", X["emk"])
rows = page1_rows(b3)
ck("Emkaan shape: only the Revised Contract Value row off; Original and Approved Variation stay; one gap before Payment Summary",
   not any("Revised Contract Value" in x for x in rows) and any("Original Contract Value" in x for x in rows) and any("Appoved Variation" in x for x in rows)
   and rows[-2] == "" and rows[-1] == "Payment Summary" and rows[-3] != "", rows)
db.expire_all(); bl = db.get(EB.EstBill, b3); fmt = db.get(EB.EstBillFormat, bl.format_id); inp = EB._inputs(bl)
ck("Emkaan shape: the revised value still worked out (8,570,654.57)", round(BE.calculate(EB._bill_model(fmt, inp), inp)["IPA"].get("12,3") or 0, 2) == 8570654.57)

c.__exit__(None, None, None)
print("\n" + ("ALL PASS" if not FAIL else f"{len(FAIL)} FAILED: " + "; ".join(FAIL)))
sys.exit(1 if FAIL else 0)
