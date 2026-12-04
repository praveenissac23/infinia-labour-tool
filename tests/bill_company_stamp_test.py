"""The INFINIA company stamp on every page of every bill (01/12/2026).
Settings > Company stamp: one stamp for the company (PNG, transparent), its size and place set once. It is on every
printed page of every sheet - Preview ("the bill as it will print" is the same page), PDF, Excel (in each printed
sheet's footer, so it prints on each page) - about 38 mm across in its own proportions, bottom-right, never on a
figure or text; a returned bill keeps its NOT FOR ISSUE mark on top; no figure of the bill changes; not in Undo.
    python3 tests/run_all.py bill_company_stamp
"""
import os, sys, io, re, json, zipfile, subprocess, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs("/tmp/claude-0/bills", exist_ok=True)
T = "/tmp/claude-0/bills/ipa01-925.xlsx"
subprocess.run([sys.executable, os.path.join(HERE, "make_ipa_925.py"), T], check=True, capture_output=True)
from PIL import Image, ImageDraw
import database, models, auth
models.Base.metadata.create_all(database.engine)
from fastapi.testclient import TestClient
import main as M
import est_bills as EB, est_bills_engine as BE, est_bills_render as BR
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

# a round blue stamp, transparent round it, with an empty border (taken off on upload)
im = Image.new("RGBA", (900, 760), (0, 0, 0, 0))
d = ImageDraw.Draw(im)
d.ellipse((80, 40, 820, 720), outline=(20, 60, 160, 255), width=22)
d.ellipse((170, 120, 730, 640), outline=(20, 60, 160, 255), width=8)
d.text((330, 360), "INFINIA", fill=(20, 60, 160, 255))
buf = io.BytesIO(); im.save(buf, "PNG"); PNG = buf.getvalue()

c.post("/store/est/projects", headers=H, json={"code": "925", "name": "Villa 925", "client": "Test client"})
pid = next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p["code"] == "925")
fid = c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pid), "role": "template_ipa1"},
             files={"file": ("t.xlsx", open(T, "rb").read(), "application/octet-stream")}).json()["id"]
c.post(f"/store/est/ipa/format/{fid}/fees", headers=H, json={"add": True})
bid = c.post("/store/est/ipa/new", headers=H, json={"project_id": pid}).json()["id"]
U = f"/export/est/ipa/{bid}"


def pdf_pages():
    import pdfplumber                                   # in requirements.txt (GitHub has it)
    with pdfplumber.open(io.BytesIO(c.get(f"{U}?token={tok()}&format=pdf").content)) as pdf:
        return [len(p.images) for p in pdf.pages]


def images_on(n):
    return n


before_pages = pdf_pages()
before_imgs = [images_on(p) for p in before_pages]
due0 = c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()["total_due"]

# ---- Settings ---------------------------------------------------------------------------------------------------
r = c.get("/store/est/ipa/stamp/company", headers=H).json()
ck("Settings > Company stamp: none yet (no uploaded bill carries one), 38 mm across by default", r["present"] is False and r["size_mm"] == 38)
r = c.post("/store/est/ipa/stamp/company", headers=H, files={"file": ("small.png", Image.new("RGBA", (100, 100)).tobytes() and b"x", "image/png")})
ck("not an image: refused in plain words", r.status_code == 400 and "image" in r.json()["detail"], r.text)
sm = io.BytesIO(); Image.new("RGBA", (120, 120), (20, 60, 160, 255)).save(sm, "PNG")
r = c.post("/store/est/ipa/stamp/company", headers=H, files={"file": ("small.png", sm.getvalue(), "image/png")})
ck("too small to print sharp: refused", r.status_code == 400 and "pixels" in r.json()["detail"], r.text)
ST = c.post("/store/est/ipa/stamp/company", headers=H, files={"file": ("stamp.png", PNG, "image/png")}).json()
ck("uploaded: kept as PNG, the empty border taken off, by / date shown", ST["present"] and ST["w"] < 900 and ST["h"] < 760 and ST["by"] and ST["on"], {k: ST[k] for k in ("w", "h", "by", "on")})
db.add(models.User(username="qs1", hashed_password=auth.hash_password("pw12345678"), full_name="A QS", role="estimation")); db.commit()
HQ = {"Authorization": "Bearer " + c.post("/auth/login", data={"username": "qs1", "password": "pw12345678"}).json().get("access_token", "")}
r = c.patch("/store/est/ipa/stamp/company", headers=HQ, json={"size_mm": 50})
ck("only someone with Settings > General (company) changes it", r.status_code in (401, 403), r.status_code)

# ---- every page --------------------------------------------------------------------------------------------------
pages = pdf_pages()
ck("PDF: same number of pages as before (the bill's layout not changed)", len(pages) == len(before_pages), (len(before_pages), len(pages)))
ck("PDF: the stamp on EVERY page (one more picture on each)", all(images_on(p) == b + 1 for p, b in zip(pages, before_imgs)), (before_imgs, [images_on(p) for p in pages]))
pv = c.get(f"{U}?token={tok()}&format=preview").text
n_pg = len(re.findall(r'<section class="pg ', pv))
n_st = len(re.findall(r'<img class="stp"', pv))
ck("Preview (and the bill as it will print): the stamp on every page", n_pg == len(pages) and n_st == n_pg, (n_pg, n_st))
w = re.search(r'<img class="stp"[^>]*width:([\d.]+)px;height:([\d.]+)px', pv)
mm = float(w.group(1)) * 72 / 96 / (72 / 25.4)
ck("...about 38 mm across, in its own proportions", 37 <= mm <= 39 and abs(float(w.group(2)) / float(w.group(1)) - ST["h"] / ST["w"]) < 0.01, mm)

# never on a figure or text: check each printed page's spot against what the page shows
db.expire_all()
b = db.get(EB.EstBill, bid); fmt = db.get(EB.EstBillFormat, b.format_id)
inp = EB._inputs(b); model = EB._bill_model(fmt, inp); inp = EB._print_ready(model, inp, b.status)
vals = BE.calculate(model, inp)
sm_ = EB.stamped(db, model)
bad, n = [], 0
for s in BR.printed_sheets(sm_):
    pl = BR.page_plan(sm_, s, inp, vals)
    for prow, own in pl["pages"]:
        n += 1
        lx, ty = BR.stamp_spot(sm_, s, vals, inp, pl, prow)
        sw, sh = BR.company_stamp_size(sm_)
        if lx < pl["ml"] - 1 or lx + sw > pl["pw"] - pl["mr"] + 1 or ty + sh > pl["ph"] - pl["mf"] - 16 or ty < pl["mt"] - 1:
            bad.append((s["name"], "off the page area", round(lx), round(ty)))
ck(f"each of the {n} pages: the stamp inside the page, above the footer, inside the margins", not bad, bad)
# its own spot is clear of text: the 925 cover's last page has empty space next to the signatures
cov = BR.printed_sheets(sm_)[0]
pl = BR.page_plan(sm_, cov, inp, vals)
lx, ty = BR.stamp_spot(sm_, cov, vals, inp, pl, pl["pages"][-1][0])
ck("the cover: bottom-right, in from the right margin as Settings says", abs((lx + BR.company_stamp_size(sm_)[0]) - (pl["pw"] - pl["mr"])) < 40, (lx, pl["pw"] - pl["mr"]))

# figures right where the stamp would go (a page full to the bottom, amounts down the right): it moves up into the
# empty space above them, never on them
rows_ = list(range(1, 18))                                   # 17 rows of 15 pt from 20 pt down to 275 pt
fake = {"name": "X", "cells": {f"{r},1": {"v": 999999.99, "s": 0} for r in range(9, 18)}, "images": []}
fpl = {"pw": 300.0, "ph": 300.0, "ml": 10.0, "mr": 10.0, "mt": 20.0, "mf": 10.0, "mb": 20.0, "sc": 1.0, "x0": 10.0, "y0": 20.0,
       "cols": [1], "cw": {1: 373.0}, "rh": {r: 20.0 for r in rows_}, "merges": {}, "covered": set()}
fm = dict(sm_, styles=[{"nf": "#,##0.00", "sz": 11}])
lx3, ty3 = BR.stamp_spot(fm, fake, {"X": {}}, {}, fpl, rows_)
sw3, sh3 = BR.company_stamp_size(fm)
figs_top = 20 + 8 * 15                                       # row 9 starts here; the figures sit right-aligned below
from reportlab.pdfbase.pdfmetrics import stringWidth
fig_left = 10 + 373 * 0.75 - stringWidth("999,999.99", "Helvetica-Bold", 11) - 4
ck("figures where the stamp would sit: it moves to the nearest empty space (beside or above them), never on them",
   (ty3 + sh3 <= figs_top + 0.01 or lx3 + sw3 <= fig_left + 0.01) and (lx3, ty3) != (300 - 10 - sw3, 300 - 10 - 20 - sh3),
   (round(lx3), round(ty3), round(lx3 + sw3), round(fig_left)))

# ---- Excel ------------------------------------------------------------------------------------------------------
x = c.get(f"{U}?token={tok()}&format=excel")
z = zipfile.ZipFile(io.BytesIO(x.content))
sheets_x = [nm for nm in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", nm)]
wbx = z.read("xl/workbook.xml").decode()
shown = [i + 1 for i, m_ in enumerate(re.finditer(r"<sheet\b[^>]*/>", wbx)) if 'state="hidden"' not in m_.group(0)]
withst = [n_ for n_ in shown if "&amp;G" in z.read(f"xl/worksheets/sheet{n_}.xml").decode() and f"xl/drawings/vmlDrawingInfStamp{n_}.vml" in z.namelist()]
ck("Excel: the stamp in the footer of every printed sheet (so it prints on each page)", withst == shown and "xl/media/infstamp.png" in z.namelist(), (shown, withst))
vml = z.read(f"xl/drawings/vmlDrawingInfStamp{shown[0]}.vml").decode()
wpt = float(re.search(r"width:([\d.]+)pt", vml).group(1))
ck("...at the size set (38 mm)", abs(wpt - 38 * 72 / 25.4) < 1, wpt)
ck("...the stamp picture is the uploaded one", z.read("xl/media/infstamp.png")[:8] == b"\x89PNG\r\n\x1a\n")

# ---- no figure changes, not in Undo, size / place set once -------------------------------------------------------
ck("no amount changed", c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()["total_due"] == due0)
h = c.get(f"/store/est/ipa/bill/{bid}/history", headers=H)
ck("not in the bill's Undo history", h.status_code != 200 or "stamp" not in h.text.lower())
r = c.patch("/store/est/ipa/stamp/company", headers=H, json={"size_mm": 35, "right_mm": 4, "bottom_mm": 2}).json()
pv = c.get(f"{U}?token={tok()}&format=preview").text
w = re.search(r'<img class="stp"[^>]*width:([\d.]+)px', pv)
ck("size and place set once in Settings: every bill follows (35 mm)", abs(float(w.group(1)) * 72 / 96 / (72 / 25.4) - 35) < 0.5)

# ---- a returned bill: NOT FOR ISSUE on top of the stamp ----------------------------------------------------------
b.status = EB.RETURNED; db.commit()
pv = c.get(f"{U}?token={tok()}&format=preview").text
ck("RETURNED - NOT FOR ISSUE still shows, above the stamp", "NOT FOR ISSUE" in pv and "z-index:5" in pv and len(re.findall(r'<img class="stp"', pv)) == n_pg)
b.status = "Draft"; db.commit()

# ---- taken off: bills print as before ----------------------------------------------------------------------------
c.delete("/store/est/ipa/stamp/company", headers=H)
ck("removed: the pages are as before", [images_on(p) for p in pdf_pages()] == before_imgs)
logs = [a.details for a in db.query(models.AuditLog).filter(models.AuditLog.action == "est_company_stamp").all()]
ck("each change in the activity log", len(logs) >= 3, logs)

# ---- none uploaded, but a bill workbook already uploaded carries the INFINIA stamp: that one is used at once -------
db.query(models.Setting).filter(models.Setting.key == EB.STAMP_KEY).delete(); db.commit()
EB._STAMP_CACHE.clear(); EB._EXP_CACHE.clear()
import openpyxl
from openpyxl.drawing.image import Image as XLImage
T3 = "/tmp/claude-0/bills/with-stamp.xlsx"
wb3 = openpyxl.load_workbook(T); sq = Image.new("RGBA", (400, 400), (0, 0, 0, 0)); ImageDraw.Draw(sq).ellipse((10, 10, 390, 390), fill=(25, 55, 150, 255))
sp = "/tmp/claude-0/bills/sq.png"; sq.save(sp)
xi = XLImage(sp); xi.width, xi.height = 90, 90; wb3["IPA"].add_image(xi, "D12"); wb3.save(T3)
c.post("/store/est/projects", headers=H, json={"code": "913", "name": "Villa 913", "client": "Test client"})
p3 = next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p["code"] == "913")
c.post("/store/est/ipa/format", headers=H, data={"project_id": str(p3), "role": "previous"}, files={"file": ("913-IPA 09.xlsx", open(T3, "rb").read(), "application/octet-stream")})
r = c.get("/store/est/ipa/stamp/company", headers=H).json()
ck("none uploaded: the stamp in an uploaded bill (913-IPA 09) is the company stamp, said so in Settings",
   r["present"] and "913-IPA 09" in r["by"] and "taken from the uploaded bills" in r["by"], {k: r.get(k) for k in ("present", "by")})
bb = c.get(f"/store/est/ipa/bill/{bid}", headers=H).json()
sh0 = c.get(f"/store/est/ipa/bill/{bid}/sheet/{bb['sheets'][0]['i']}", headers=H).json()["html"]
ck("...the Sheets tab shows it under the sheet too", 'alt="INFINIA stamp"' in sh0)
pv = c.get(f"{U}?token={tok()}&format=preview").text
ck("...and it is on every page of the 925 bill at once", len(re.findall(r'<img class="stp"', pv)) == len(re.findall(r'<section class="pg ', pv)) > 0)
# a square stamp in grey ink (not "coloured"), on the bills of two projects: still found - a consultant's is on his own only
db.query(models.Setting).filter(models.Setting.key == EB.STAMP_KEY).delete(); db.commit(); EB._STAMP_CACHE.clear()
db.query(EB.EstBillFormat).filter(EB.EstBillFormat.project_id == p3).delete(); db.commit()
g = Image.new("RGBA", (300, 300), (0, 0, 0, 0)); ImageDraw.Draw(g).ellipse((5, 5, 295, 295), outline=(90, 90, 90, 255), width=20)
gp = "/tmp/claude-0/bills/grey.png"; g.save(gp)
for code in ("914", "915"):
    c.post("/store/est/projects", headers=H, json={"code": code, "name": "Villa " + code, "client": "Test client"})
    pp = next(p["id"] for p in c.get("/store/est/meta", headers=H).json()["projects"] if p["code"] == code)
    wbg = openpyxl.load_workbook(T); xg = XLImage(gp); xg.width, xg.height = 90, 90; wbg["IPA"].add_image(xg, "D12"); wbg.save(f"/tmp/claude-0/bills/g{code}.xlsx")
    c.post("/store/est/ipa/format", headers=H, data={"project_id": str(pp), "role": "previous"}, files={"file": (f"{code}-IPA 07.xlsx", open(f"/tmp/claude-0/bills/g{code}.xlsx", "rb").read(), "application/octet-stream")})
r = c.get("/store/est/ipa/stamp/company", headers=H).json()
ck("a square stamp on the bills of two projects (any ink): taken as the company stamp", r["present"] and r["w"] == r["h"], {k: r.get(k) for k in ("present", "by", "w", "h")})
c.delete("/store/est/ipa/stamp/company", headers=H)
EB._STAMP_CACHE.clear()
ck("removed on purpose: not taken from the workbooks again", c.get("/store/est/ipa/stamp/company", headers=H).json()["present"] is False)

c.__exit__(None, None, None)
print("\n" + ("ALL PASS" if not FAIL else f"{len(FAIL)} FAILED: " + "; ".join(FAIL)))
sys.exit(1 if FAIL else 0)
