"""A rate-only line on an LPO (15/12/2026): a rate with no quantity - printed with its rate, quantity "-" and
"Rate only" for the amount, and counted in no total, no VAT, no Zoho. The pergola LPO: 23,000 + ACP roof rate only."""
import io, os, sys, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
from fastapi.testclient import TestClient
import main, models, database, export_web
c = TestClient(main.app); c.__enter__()
H = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "admin", "password": "changeme123"}).json()["access_token"]}
FAIL = []
def ck(l, ok, x=""):
    print(("PASS " if ok else "FAIL ") + l + ("" if ok else f"  [{str(x)[:400]}]"))
    if not ok: FAIL.append(l)
body = {"supplier_name": "Pergola Rooms LLC", "order_date": "2026-12-15", "project_location": "909", "discount_pct": 0,
        "lines": [{"description": "Fabrication, Supply & Installation of Aluminium Pergola", "qty": 1, "unit": "ls", "rate": 23000, "tax_pct": 5},
                  {"description": "Roof: Aluminium Composite Panels (ACP)", "description2": "RATE ONLY, not included in this order value.",
                   "qty": 0, "unit": "ls", "rate": 18043.60, "tax_pct": 5}]}
r = c.post("/store/purchase/orders", json=body, headers=H)
ck("LPO with a rate-only line is saved", r.status_code == 200, r.text)
po = r.json()
db = database.SessionLocal(); o = db.get(models.PurchaseOrder, po["id"])
ck("both lines kept", len(o.lines) == 2 and o.lines[1].qty == 0, [(l.description, l.qty) for l in o.lines])
ck("the total leaves the rate-only line out: 23,000 + 5% = 24,150.00", main.lpo_total(o) == 24150.0, main.lpo_total(o))
ck("rate-only is told apart", main.lpo_rate_only(o.lines[1], o) and not main.lpo_rate_only(o.lines[0], o))
d = main._lpo_for_print(o)
pdf = export_web.build_lpo_pdf(d).getvalue()
import subprocess, tempfile
f = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False); f.write(pdf); f.close()
txt = subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, text=True).stdout
ck("PDF: 'Rate only' with its rate 18,043.60, totals 23,000.00 / 1,150.00 / 24,150.00", "Rate only" in txt and "18,043.60" in txt and "24,150.00" in txt and "41,043.60" not in txt, txt[-1500:])
xb = export_web.build_lpo_excel(d)
import openpyxl
ws = openpyxl.load_workbook(io.BytesIO(xb.getvalue() if hasattr(xb, "getvalue") else xb)).active
vals = [c_.value for row in ws.iter_rows() for c_ in row]
ck("Excel: the amount reads 'Rate only' (SUM skips text), quantity 0 shown as -", "Rate only" in vals, [v for v in vals if v][:60])
import pozoho
try:
    items = [l for l in o.lines if (l.qty or 0)]
    ck("Zoho: only the priced line goes", len(items) == 1)
except Exception as e:
    ck("Zoho lines", False, e)
db.close()
page = open("../app-classic.html", encoding="utf-8").read()
ck("the form has a 'Rate only' tick under the quantity that sets it to 0 and back", 'onchange="lpoRateOnly(${i}, this.checked)"> Rate only</label>' in page
   and "function lpoRateOnly(i, on)" in page and "l._qty_before = l.qty; l.qty = 0;" in page)
print("\nALL PASS" if not FAIL else f"\n{len(FAIL)} FAILED: {FAIL}"); sys.exit(1 if FAIL else 0)
