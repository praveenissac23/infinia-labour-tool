"""Visa names (owner, 08/12/2026): "Visa Expenses" typed after the person's name is taken off - the papers said
"Amaresh Ram Visa Expenses Visa Expenses". The title says Visa Expenses once; the visas already in progress are tidied
once with the deploy; completed ones (in petty cash / Zoho already) stay as they are."""
import os, sys, tempfile
os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mktemp(suffix='.db')}"
os.environ["INFINIA_CRED_KEY_FILE"] = tempfile.mktemp(suffix=".key")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import main as M, models, visa as V
from database import SessionLocal, engine
models.Base.metadata.create_all(bind=engine); M._add_missing_columns()
s = SessionLocal(); fails = 0
def ok(c, m, i=""):
    global fails
    print(("PASS " if c else "FAIL ") + m + ("" if c else f"  {i}")); fails += 0 if c else 1
admin = models.User(username="ad", full_name="PRO One", hashed_password="x", role="admin")
s.add(admin); s.commit()
ok(V.clean_name("Amaresh Ram Visa Expenses") == "Amaresh Ram", "'Amaresh Ram Visa Expenses' -> 'Amaresh Ram'")
ok(V.clean_name("Lince  visa expense") == "Lince", "'Lince visa expense' -> 'Lince'")
ok(V.clean_name("Arun New Visa expense") == "Arun New Visa expense", "kept when it says the kind ('New')")
ok(V.clean_name("Bhim Bahadoor Visa Renewal Expenses") == "Bhim Bahadoor Visa Renewal Expenses", "'... Visa Renewal Expenses' kept (the kind)")
ok(V.title_of("Amaresh Ram") == "Amaresh Ram Visa Expenses" and V.title_of("Bhim Bahadoor Visa Renewal Expenses") == "Bhim Bahadoor Visa Renewal Expenses",
   "title: Visa Expenses once")
f = V.create({"person": "MD Shajad Visa Expenses", "kind": "other"}, s, admin)
ok(f["person"] == "MD Shajad", "typed with 'Visa Expenses': saved as the name", f["person"])
v = V.file_for(s, "MD Shajad Visa Expenses", admin.id)
ok(v.id == f["id"], "a later payment typed the same way goes to the same visa")
# visas already in progress / completed before the change
a = models.VisaFile(person="Amaresh Ram Visa Expenses", kind="other", stages="[]", done="[]", started_on=M._dubai_today(), status="ongoing")
b = models.VisaFile(person="Ceaser Visa Expenses", kind="other", stages="[]", done="[]", started_on=M._dubai_today(), status="completed")
c2 = models.VisaFile(person="Vijay Kumar Visa Renewal Expenses", kind="other", stages="[]", done="[]", started_on=M._dubai_today(), status="ongoing")
s.add_all([a, b, c2]); s.commit()
s.query(models.Setting).filter(models.Setting.key == "visa_tidy_names_20261208").delete(); s.commit()   # as on live before the deploy
V.tidy_names(SessionLocal); s.expire_all()
ok(s.get(models.VisaFile, a.id).person == "Amaresh Ram", "in progress: tidied to 'Amaresh Ram'")
ok(s.get(models.VisaFile, b.id).person == "Ceaser Visa Expenses", "completed: left as it went to petty cash")
ok(s.get(models.VisaFile, c2.id).person == "Vijay Kumar Visa Renewal Expenses", "'Visa Renewal Expenses' left (title shows it once)")
s.get(models.VisaFile, a.id).person = "Amaresh Ram Visa Expenses"; s.commit()
V.tidy_names(SessionLocal); s.expire_all()
ok(s.get(models.VisaFile, a.id).person == "Amaresh Ram Visa Expenses", "runs once only")
# Supplier / contact: a pick list of the ones used before (PRO petty cash and visa payments), most used first
s.add_all([models.PettyCash(book="pro", on_date=M._dubai_today(), description="x", supplier="MOHRE", paid=10),
           models.PettyCash(book="pro", on_date=M._dubai_today(), description="y", supplier="MOHRE", paid=10),
           models.PettyCash(book="pro", on_date=M._dubai_today(), description="z", supplier="GDRFA", paid=10),
           models.PettyCash(book="site", on_date=M._dubai_today(), description="w", supplier="Hardware shop", paid=10)]); s.commit()
h = V.held_listing(s)
ok(h["suppliers"][:2] == ["MOHRE", "GDRFA"] and "Hardware shop" not in h["suppliers"], "supplier pick list: MOHRE, GDRFA (PRO's own, most used first)", h["suppliers"])
# Ongoing visas: the latest first (by the date it started)
from datetime import timedelta as _td
old = models.VisaFile(person="Older One", kind="other", stages="[]", done="[]", started_on=M._dubai_today() - _td(days=30), status="ongoing")
s.add(old); s.commit()
on = V.held_listing(s)["ongoing"]
ok([d["started"] for d in on] == sorted([d["started"] for d in on], reverse=True) and on[-1]["person"] == "Older One", "ongoing visas: latest first", [(d["person"], d["started"]) for d in on])
# review: a reopened old "X Visa Expenses" file takes a payment typed that way; a note save is not a rename;
# two spellings tidy to one name only once; "Mohre" and "MOHRE" counted together
r = models.VisaFile(person="Ceaser Visa Expenses", emp_no="F-9", kind="other", stages="[]", done="[]", started_on=M._dubai_today(), status="ongoing")
s.add(r); s.commit()
ok(V.file_for(s, "Ceaser Visa Expenses", admin.id).id == r.id, "reopened 'Ceaser Visa Expenses': the payment goes to it, not a new visa")
V.edit(r.id, {"person": "Ceaser Visa Expenses", "note": "waiting for medical"}, s, admin); s.expire_all()
rr = s.get(models.VisaFile, r.id)
ok(rr.person == "Ceaser Visa Expenses" and rr.emp_no == "F-9" and rr.status == "ongoing" and rr.note == "waiting for medical", "a note saved: name, code and the visa kept", (rr.person, rr.emp_no, rr.status))
m1 = models.VisaFile(person="Moses Visa Expenses", kind="other", stages="[]", done="[]", started_on=M._dubai_today(), status="ongoing")
m2 = models.VisaFile(person="moses visa expense", kind="other", stages="[]", done="[]", started_on=M._dubai_today(), status="ongoing")
s.add_all([m1, m2]); s.commit()
s.query(models.Setting).filter(models.Setting.key == "visa_tidy_names_20261208").delete(); s.commit()
V.tidy_names(SessionLocal); s.expire_all()
ok(sorted([s.get(models.VisaFile, m1.id).person.lower(), s.get(models.VisaFile, m2.id).person.lower()]).count("moses") == 1, "two spellings: only one becomes 'Moses'")
s.add_all([models.PettyCash(book="pro", on_date=M._dubai_today(), description="q", supplier="Gdrfa", paid=1),
           models.PettyCash(book="pro", on_date=M._dubai_today(), description="q", supplier="gdrfa", paid=1)]); s.commit()
ok(V.suppliers(s)[0].lower() == "gdrfa", "spellings counted together (GDRFA 3, MOHRE 2)", V.suppliers(s))
print("\nALL PASS" if not fails else f"\n{fails} FAILED"); sys.exit(1 if fails else 0)
