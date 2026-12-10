"""LPO for two sites (16 Nov 2026): Project location '912,925' prints every site's plot and delivery address, each
with its site; a plot typed by hand wins; one site prints as before."""
import os, sys, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, os.getcwd())
import main as M, models
from database import SessionLocal
from types import SimpleNamespace as NS
fails = []
def ck(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"  -> {x!r}"))
    if not ok: fails.append(n)
db = SessionLocal()
for code, plot, addr in (("T912", "3473253", "SOBHA HARTLAND-WS37"), ("T925", "3471006", "SOBHA HARTLAND-VE225"), ("T926", "", "")):
    db.add(models.Site(code=code, plot_no=plot, address=addr))
db.commit()
O = lambda loc, plot="": NS(project_location=loc, plot_no=plot)
ck("two sites: both plots, each with its site", M.lpo_plot_text(O("T912,T925", "3473253")) == "T912 \u2013 3473253 (WS37)\nT925 \u2013 3471006 (VE225)", M.lpo_plot_text(O("T912,T925", "3473253")))
ck("...also when the plot box is empty", M.lpo_plot_text(O("T912, T925")) == "T912 \u2013 3473253 (WS37)\nT925 \u2013 3471006 (VE225)")
ck("...written with / or &", M.lpo_plot_text(O("T912 / T925")) == M.lpo_plot_text(O("T912 & T925")) == "T912 \u2013 3473253 (WS37)\nT925 \u2013 3471006 (VE225)")
ck("what the form fills in prints site by site", M.lpo_plot_text(O("T912,T925", "T912: 3473253 / T925: 3471006")) == "T912 \u2013 3473253 (WS37)\nT925 \u2013 3471006 (VE225)")
ck("a plot typed by hand wins", M.lpo_plot_text(O("T912,T925", "Plots 3473253 & 3471006")) == "Plots 3473253 & 3471006")
ck("the villa no. from the site's address goes with its plot (WS37 / VE225)", "3471006 (VE225)" in M.lpo_plot_text(O("T912,T925")))
ck("one site: as typed", M.lpo_plot_text(O("T912", "3473253")) == "3473253")
ck("second site has no plot: as typed", M.lpo_plot_text(O("T912,T926", "3473253")) == "3473253")
ck("an unknown site: as typed", M.lpo_plot_text(O("T912,XYZ", "3473253")) == "3473253")
# 907 & 909 (10/12/2026): 907 has no plot in Sites, but "3471003 (VE228)" was typed on its own order - both print,
# also on the order saved with 909's plot alone
db.add(models.Site(code="T907", plot_no="", address="")); db.add(models.Site(code="T909", plot_no="3470997", address="SOBHA HARTLAND-VE233"))
db.add(models.PurchaseOrder(po_no=29990001, ref="IC/LPO/29990001", order_date=__import__("datetime").date(2026, 11, 28), project_location="T907", plot_no="3471003 (VE228)")); db.commit()
ck("site with no plot in Sites: the one typed on its own last order", M.lpo_site_plot("T907") == "3471003 (VE228)", M.lpo_site_plot("T907"))
ck("907 & 909 with 909's plot typed: both plots, each with its site",
   M.lpo_plot_text(O("T907,T909", "3470997")) == "T907 \u2013 3471003 (VE228)\nT909 \u2013 3470997 (VE233)", M.lpo_plot_text(O("T907,T909", "3470997")))
ck("delivery address: both, each with its site", M.lpo_address_text(O("T912,T925")) == "T912 \u2013 SOBHA HARTLAND-WS37\nT925 \u2013 SOBHA HARTLAND-VE225", M.lpo_address_text(O("T912,T925")))
ck("project location printed as 'T912 & T925'", M.lpo_location_text(O("T912,T925")) == "T912 & T925" and M.lpo_location_text(O("T912")) == "T912")
ck("delivery address: one site", M.lpo_address_text(O("T912")) == "SOBHA HARTLAND-WS37")
ck("delivery address: none", M.lpo_address_text(O("")) == "" and M.lpo_address_text(O("T926")) == "")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
html = open(os.path.join(ROOT, "app-classic.html"), encoding="utf-8").read()
ck("the form fills every site's plot", "function lpoPlotFor" in html and "lpoPlotFor(sites.join" in html)
ck("bell: the same ding-dong for every new pop-up, can be switched off", "function bellChime" in html and "if (fresh.length) bellChime();" in html and "[[1047, 0, 1.2], [784, 0.32, 1.4]]" in html
   and 'id="notif-sound"' in html and "input:checked:not([data-local])" in html)
ck("desktop notifications offered on computers too, not only phones", "if (!phone || navigator.webdriver) return;" not in html and "Get notifications on this computer" in html)
print("\nFAILED: " + ", ".join(fails) if fails else "\nall passed")
sys.exit(1 if fails else 0)
