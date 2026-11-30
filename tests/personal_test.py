"""Personal space (24/11/2026, owner): an admin's own never-forget list at their own address. Admins only; each sees
only their own; a new device signs in once with the login + PIN (5 wrong -> locked 15 min) and keeps a device key;
quick add reads everyday phrasing; a repeating item moves on; reminders go once, to the personal phones only."""
import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
os.environ.setdefault("INFINIA_NO_PUSH", "1")
os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "p.db"))
from datetime import datetime, date, timedelta
from unittest import mock
from fastapi.testclient import TestClient
import main, models, auth, personal as P
from database import SessionLocal

FAIL = []
def ck(l, ok, x=""):
    print(("PASS " if ok else "FAIL ") + l + ("" if ok else f"  [{str(x)[:300]}]"))
    if not ok: FAIL.append(l)

db = SessionLocal()
for u, r in (("owner", "admin"), ("brother", "admin"), ("qs", "office")):
    db.add(models.User(username=u, full_name=u.title() + " Person", role=r, hashed_password=auth.hash_password("pw-" + u)))
db.commit(); db.close()
c = TestClient(main.app)
bearer = lambda u: {"Authorization": "Bearer " + c.post("/auth/login", data={"username": u, "password": "pw-" + u}).json()["access_token"]}
BO, BB, BQ = bearer("owner"), bearer("brother"), bearer("qs")

# ---- set up and sign in ----
ck("a non-admin can't have one", c.post("/users/personal/setup", headers=BQ).status_code == 403)
r = c.post("/users/personal/setup", headers=BO).json(); K = r["url"].split("k=")[1]
ck("an admin gets their own secret address", r["url"].startswith("/portal/me.html?k=") and len(K) >= 12 and r["has_pin"] is False, r)
ck("asking again gives the same address", c.post("/users/personal/setup", headers=BO).json()["url"] == r["url"])
KB = c.post("/users/personal/setup", headers=BB).json()["url"].split("k=")[1]
ck("another admin gets a different address", KB != K)
ck("a wrong address: plain not found", c.get("/users/personal/state?k=nope").status_code == 404 and c.get("/users/personal/items?k=nope").status_code == 404)
ck("no device key: the list is refused", c.get(f"/users/personal/items?k={K}").status_code == 401)
ck("state says sign in", c.get(f"/users/personal/state?k={K}").json() == {"ready": False, "has_pin": False})
ck("someone else's login can't unlock this address", c.post(f"/users/personal/unlock?k={K}", headers=BB, json={"pin": "1234"}).status_code == 404)
ck("unlock needs a login", c.post(f"/users/personal/unlock?k={K}", json={"pin": "1234"}).status_code == 401)
ck("PIN must be 4-6 digits", c.post(f"/users/personal/unlock?k={K}", headers=BO, json={"pin": "12a"}).status_code == 400)
r = c.post(f"/users/personal/unlock?k={K}", headers=BO, json={"pin": "2468", "label": "iPhone"})
D = {"X-Personal-Device": r.json().get("device", "")}
ck("first unlock sets the PIN and gives a device key", r.status_code == 200 and len(D["X-Personal-Device"]) > 30, r.text)
s = SessionLocal(); st = s.get(P.PersonalSettings, s.query(models.User).filter_by(username="owner").one().id)
ck("the PIN and the device key are stored only as hashes", st.pin_hash and "2468" not in st.pin_hash and
   not s.query(P.PersonalDevice).filter(P.PersonalDevice.token_hash == D["X-Personal-Device"]).count()); s.close()
ck("with the key: ready, first name", c.get(f"/users/personal/state?k={K}", headers=D).json() == {"ready": True, "name": "Owner", "has_pin": True})
ck("the key does not open another admin's address", c.get(f"/users/personal/items?k={KB}", headers=D).status_code == 401)
for n in range(4):
    r = c.post(f"/users/personal/unlock?k={K}", headers=BO, json={"pin": "0000"})
ck("wrong PIN: tries left told", r.status_code == 401 and "1 tries left" in r.json()["detail"], r.text)
r = c.post(f"/users/personal/unlock?k={K}", headers=BO, json={"pin": "0000"})
ck("5th wrong PIN: locked 15 min", r.status_code == 429 and "15 min" in r.json()["detail"], r.text)
ck("locked: even the right PIN waits", c.post(f"/users/personal/unlock?k={K}", headers=BO, json={"pin": "2468"}).status_code == 429)
s = SessionLocal(); st = s.query(P.PersonalSettings).filter_by(slug=K).one(); st.locked_until = datetime.utcnow() - timedelta(seconds=1); s.commit(); s.close()
r2 = c.post(f"/users/personal/unlock?k={K}", headers=BO, json={"pin": "2468", "label": "Mac"})
ck("after the lock: the right PIN gives a second device its key", r2.status_code == 200)
D2 = {"X-Personal-Device": r2.json()["device"]}
m = c.get(f"/users/personal/manifest?k={K}")
ck("Home Screen manifest opens at the secret address, as its own app", m.status_code == 200 and m.json()["start_url"] == f"/portal/me.html?k={K}" and m.json()["display"] == "standalone")

# ---- quick add ----
now = datetime(2026, 11, 24, 19, 20)          # a Tuesday
pp = lambda t: P.parse(t, now)
x = pp("Remind me Thursday 10am to call the bank about the PDC")
ck("'remind me Thursday 10am to call the bank about the PDC'", (x["title"], x["due_on"], x["due_time"], x["tag"], x["remind"]) == ("Call the bank about the PDC", date(2026, 11, 26), "10:00", "work", True), x)
x = pp("pay DEWA bill tonight"); ck("'tonight' -> today 20:00, personal", (x["title"], x["due_on"], x["due_time"], x["tag"]) == ("Pay DEWA bill", date(2026, 11, 24), "20:00", "personal"), x)
x = pp("gym 7:30pm"); ck("'gym 7:30pm' -> today 19:30", (x["due_on"], x["due_time"]) == (date(2026, 11, 24), "19:30"), x)
x = pp("gym 6pm"); ck("a time already gone today -> tomorrow", (x["due_on"], x["due_time"]) == (date(2026, 11, 25), "18:00"), x)
x = pp("note: gift list - watch strap, perfume"); ck("'note: ...' is a note", x["kind"] == "note" and x["due_on"] is None, x)
x = pp("pay credit card every month 28/11"); ck("'every month 28/11' -> monthly from 28/11", (x["title"], x["due_on"], x["repeat"]) == ("Pay credit card", date(2026, 11, 28), "monthly"), x)
x = pp("call home in 2 hours"); ck("'in 2 hours' -> 21:20 with a reminder", (x["due_time"], x["remind"]) == ("21:20", True), x)
x = pp("dentist 4 Dec 4pm"); ck("'4 Dec 4pm'", (x["due_on"], x["due_time"]) == (date(2026, 12, 4), "16:00"), x)
x = pp("renew visa 10/11"); ck("a date already gone this year -> next year", x["due_on"] == date(2027, 11, 10), x)
x = pp("meeting with client next monday 9:30am"); ck("'next monday 9:30am'", (x["due_on"], x["due_time"], x["tag"]) == (date(2026, 11, 30), "09:30", "work"), x)
x = pp("Send proposal fri #personal"); ck("#personal wins over work words", (x["tag"], x["due_on"]) == ("personal", date(2026, 11, 27)), x)
x = pp("note: weekly review ideas tomorrow"); ck("a note keeps every word (no date read from it)", (x["kind"], x["title"], x["due_on"], x["repeat"]) == ("note", "Weekly review ideas", date(2026, 11, 25), ""), x)
for t, want in [("add a new note to follow up with Anoop on the BOQ", ("note", "Follow up with Anoop on the BOQ", None, "")),
                ("Add a note. Check the scaffolding permit.", ("note", "Check the scaffolding permit", None, "")),
                ("put this in my notes call Shafiq about PDC", ("note", "Call Shafiq about PDC", None, "")),
                ("follow up the IPC with Arathi", ("note", "Follow up the IPC with Arathi", None, "")),
                ("buy perfume", ("note", "Buy perfume", None, "")),
                ("add a meeting with the client on Thursday at 3pm", ("event", "Meeting with the client", date(2026, 11, 26), "15:00")),
                ("Put it in my calendar, site visit at villa 920 on Friday 8am.", ("event", "Site visit at villa 920", date(2026, 11, 27), "08:00")),
                ("dentist 4 Dec 4pm to my calendar", ("event", "Dentist", date(2026, 12, 4), "16:00")),
                ("calendar: Diwali party 28/11", ("event", "Diwali party", date(2026, 11, 28), "")),
                ("Remind me, tomorrow at 9am, to sign the payroll.", ("note", "Sign the payroll", date(2026, 11, 25), "09:00")),
                ("set a reminder to pay DEWA tomorrow", ("note", "Pay DEWA", date(2026, 11, 25), ""))]:
    x = pp(t); ck(f"said '{t}' -> {want[0]}", (x["kind"], x["title"], x["due_on"], x["due_time"]) == want, x)
x = P.parse("call the bank tomorrow 10am", now, "note"); ck("the Notes mic: a note that rings at the time it says", (x["kind"], x["title"], x["due_on"], x["due_time"], x["remind"]) == ("note", "Call the bank", date(2026, 11, 25), "10:00", True), x)
x = P.parse("note: Ideas - voice notes, weekly review", now); ck("'weekly' inside a note is just a word, not a repeat", (x["title"], x["repeat"]) == ("Ideas - voice notes, weekly review", ""), x)
x = P.parse("pay rent monthly", now); ck("...but 'monthly' at the end is a repeat", (x["title"], x["repeat"]) == ("Pay rent", "monthly"), x)
x = P.parse("check villa 909 snags", now, "event"); ck("the Calendar mic makes a calendar entry (today when no day said)", (x["kind"], x["due_on"]) == ("event", date(2026, 11, 24)), x)
x = P.parse("chase the LPO", now, None, "task"); ck("an old Reminders page / mic (cached app) now makes a note", (x["kind"], x["title"], x["due_on"]) == ("note", "Chase the LPO", None), x)
x = P.parse("add a note check permits", now, None, "task"); ck("...but words that say note still make a note there", x["kind"] == "note", x)
x = P.parse("review drawings", now, None, "event"); ck("typed on the Calendar page: a calendar entry today", (x["kind"], x["due_on"]) == ("event", date(2026, 11, 24)), x)

x = pp("renew car registration yesterday"); ck("'yesterday' -> overdue at once", (x["title"], x["due_on"]) == ("Renew car registration", date(2026, 11, 23)), x)
for t, want in [("send 3 amendments to client", ("Send 3 amendments to client", None, "")),
                ("order 2 amps for villa 909", ("Order 2 amps for villa 909", None, "")),
                ("pay 1.5 lakh to supplier", ("Pay 1.5 lakh to supplier", None, "")),
                ("pay AED 12.50 to Ali", ("Pay AED 12.50 to Ali", None, "")),
                ("buy sun cream", ("Buy sun cream", None, "")),
                ("3-4 workers for slab", ("3-4 workers for slab", None, "")),
                ("call supplier sat", ("Call supplier", date(2026, 11, 28), "")),
                ("site visit on sun 8am", ("Site visit", date(2026, 11, 29), "08:00"))]:
    x = pp(t); ck(f"'{t}' read right", (x["title"], x["due_on"], x["due_time"]) == want, x)
x = pp("buy milk"); ck("no date: any time, no reminder", (x["title"], x["due_on"], x["remind"]) == ("Buy milk", None, False), x)

# ---- items through the API ---- (the clock is pinned to 24/11/2026 19:00 so the dates below never go stale)
_clock = mock.patch.object(P, "dubai_now", lambda: datetime(2026, 11, 24, 19, 0)); _clock.start()
with mock.patch.object(P, "dubai_now", lambda: datetime(2026, 11, 24, 8, 0)):
    a = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "renew car registration tomorrow"}).json()
ck("a date without a time still rings - 09:00 that day", a["due_on"] == "2026-11-25" and a["remind_at"] == "2026-11-25T09:00", a)
b = c.post(f"/users/personal/quick?k={K}", headers=D2, json={"text": "Sign payroll 25/11 9:30am"}).json()
ck("added from the second device too; work", b["tag"] == "work" and b["remind_at"] == "2026-11-25T09:30", b)
n = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "note: Ideas - voice notes, weekly review"}).json()
ck("a note has no title: the line is kept whole", n["kind"] == "note" and n["title"] == "Ideas - voice notes, weekly review" and n["body"] == "" and not n["due_on"] and not n["remind_at"], n)
e = c.post(f"/users/personal/items?k={K}", headers=D, json={"title": "School fees", "due_on": "2026-12-01", "due_time": "", "repeat": "monthly", "remind_before": "1440", "tag": "personal"}).json()
ck("edit form: 1 day before an all-day item -> the day before 09:00", e["remind_at"] == "2026-11-30T09:00", e)
ck("a bad time refused", c.put(f"/users/personal/items/{e['id']}?k={K}", headers=D, json={"due_time": "25:99"}).status_code == 400)
ck("an empty task refused", c.post(f"/users/personal/items?k={K}", headers=D, json={"title": "  "}).status_code == 400)
lst = c.get(f"/users/personal/items?k={K}", headers=D).json()["items"]
ck("the owner sees their 4", sorted(i["title"] for i in lst) == sorted(["Renew car registration", "Sign payroll", "Ideas - voice notes, weekly review", "School fees"]), [i["title"] for i in lst])
# the other admin sees nothing of it, even with their own key
rB = c.post(f"/users/personal/unlock?k={KB}", headers=BB, json={"pin": "1357"}).json()["device"]
ck("the other admin's list is empty", c.get(f"/users/personal/items?k={KB}", headers={"X-Personal-Device": rB}).json()["items"] == [])
ck("the other admin can't change the owner's item", c.put(f"/users/personal/items/{a['id']}?k={KB}", headers={"X-Personal-Device": rB}, json={"title": "x"}).status_code == 404)
# repeat moves on; plain done; undo; snooze; delete
r = c.post(f"/users/personal/items/{e['id']}/done?k={K}", headers=D).json()
ck("monthly ticked: moves to 01/01, reminder the day before at 09:00, not done", r["due_on"] == "2027-01-01" and r["remind_at"] == "2026-12-31T09:00" and not r["done_at"], r)
r = c.post(f"/users/personal/items/{a['id']}/done?k={K}", headers=D).json(); ck("ticked off", bool(r["done_at"]))
r = c.post(f"/users/personal/items/{a['id']}/undone?k={K}", headers=D).json(); ck("undo", not r["done_at"])
with mock.patch.object(P, "dubai_now", lambda: datetime(2026, 11, 24, 20, 5)):
    r = c.post(f"/users/personal/items/{a['id']}/snooze?k={K}", headers=D, json={"how": "tomorrow"}).json()
ck("Later > tomorrow morning: 25/11 09:00 with a reminder", (r["due_on"], r["due_time"], r["remind_at"]) == ("2026-11-25", "09:00", "2026-11-25T09:00"), r)
ck("delete", c.delete(f"/users/personal/items/{n['id']}?k={K}", headers=D).status_code == 200 and
   n["id"] not in [i["id"] for i in c.get(f"/users/personal/items?k={K}", headers=D).json()["items"]])
# review 24/11/2026 - repeats, past rings, snooze, months
with mock.patch.object(P, "dubai_now", lambda: datetime(2026, 11, 24, 15, 0)):
    w = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "water plants daily"}).json()
    ck("'water plants daily' typed at 15:00: rings tomorrow 09:00 (not now, not never)", w["repeat"] == "daily" and w["remind_at"] == "2026-11-25T09:00", w)
    r = c.post(f"/users/personal/items?k={K}", headers=D, json={"title": "Something today", "due_on": "2026-11-24", "due_time": "", "remind_before": "0"}).json()
    ck("edit form: a ring already gone is not set (no instant notification)", r["remind_at"] == "", r)
    r = c.post(f"/users/personal/items?k={K}", headers=D, json={"title": "Yesterday thing", "due_on": "2026-11-23", "remind_before": "0"}).json()
    ck("a date in the past: no ring", r["remind_at"] == "", r)
    dly = c.post(f"/users/personal/items?k={K}", headers=D, json={"title": "Daily 9", "due_on": "2026-11-24", "due_time": "09:00", "repeat": "daily", "remind_before": "0"}).json()
    r = c.post(f"/users/personal/items/{dly['id']}/done?k={K}", headers=D).json()
    ck("daily 09:00 ticked late at 15:00: moves to tomorrow 09:00 (not today again)", (r["due_on"], r["remind_at"]) == ("2026-11-25", "2026-11-25T09:00"), r)
    r = c.post(f"/users/personal/items/{dly['id']}/snooze?k={K}", headers=D, json={"how": "1h"}).json()
    ck("snoozing a repeat moves only this ring - it stays a daily 09:00", (r["due_on"], r["due_time"], r["remind_at"]) == ("2026-11-25", "09:00", "2026-11-24T16:00"), r)
    rent = c.post(f"/users/personal/items?k={K}", headers=D, json={"title": "Rent", "due_on": "2027-01-31", "repeat": "monthly", "remind_before": ""}).json()
ds = []
for _ in range(3):
    with mock.patch.object(P, "dubai_now", lambda: datetime(2027, 6, 1)):
        pass
s2 = SessionLocal(); it = s2.get(P.PersonalItem, rent["id"]); d0 = it.due_on
for _ in range(3):
    d0 = P._next(d0, "monthly", it.base_day); ds.append(d0.isoformat())
s2.close()
ck("monthly on the 31st: 28/02, then 31/03, 30/04 (back to the 31st)", ds == ["2027-02-28", "2027-03-31", "2027-04-30"], ds)

# sign out a device - its notification address goes with it
s3 = SessionLocal(); d2id = s3.query(P.PersonalDevice).filter(P.PersonalDevice.token_hash == P._h(D2["X-Personal-Device"])).one().id; s3.close()
c.post(f"/users/personal/push/subscribe?k={K}", headers=D2, json={"subscription": {"endpoint": "https://push.example/mac", "keys": {"p256dh": "k", "auth": "a"}}})
dv = c.get(f"/users/personal/devices?k={K}", headers=D2).json()["devices"]
ck("devices listed, this one marked", len(dv) == 2 and sum(1 for x in dv if x["this"]) == 1, dv)
c.post(f"/users/personal/forget-device?k={K}", headers=D2)
s3 = SessionLocal(); ck("signed out: that device's notifications stop", s3.query(P.PersonalPush).filter_by(endpoint="https://push.example/mac").count() == 0); s3.close()
ck("a signed-out device is refused", c.get(f"/users/personal/items?k={K}", headers=D2).status_code == 401)
ck("the other device still works", c.get(f"/users/personal/items?k={K}", headers=D).status_code == 200)
D3 = {"X-Personal-Device": c.post(f"/users/personal/unlock?k={K}", headers=BO, json={"pin": "2468"}).json()["device"]}
ck("a lost phone: sign out all others", c.post(f"/users/personal/sign-out-others?k={K}", headers=D).json()["signed_out"] == 1 and
   c.get(f"/users/personal/items?k={K}", headers=D3).status_code == 401 and c.get(f"/users/personal/items?k={K}", headers=D).status_code == 200)
ck("change PIN needs the current one", c.post(f"/users/personal/pin?k={K}", headers=D, json={"old": "1111", "new": "9876"}).status_code == 401 and
   c.post(f"/users/personal/pin?k={K}", headers=D, json={"old": "2468", "new": "9876"}).status_code == 200)
# forty guesses at once are forty tries
import threading
codes = []
def guess(): codes.append(c.post(f"/users/personal/unlock?k={K}", headers=BO, json={"pin": "0001"}).status_code)
th = [threading.Thread(target=guess) for _ in range(12)]; [t.start() for t in th]; [t.join() for t in th]
ck("12 wrong PINs at once: at most 5 checked, the rest locked out", codes.count(401) <= 5 and codes.count(429) >= 7, codes)
s3 = SessionLocal(); st3 = s3.query(P.PersonalSettings).filter_by(slug=K).one(); st3.locked_until = None; st3.pin_tries = 0; s3.commit(); s3.close()
# an admin who stops being admin loses it
s = SessionLocal(); s.query(models.User).filter_by(username="brother").one().role = "office"; s.commit(); s.close()
ck("no longer admin: refused", c.get(f"/users/personal/items?k={KB}", headers={"X-Personal-Device": rB}).status_code == 403)

# ---- reminders ----
s = SessionLocal(); uid = s.query(P.PersonalSettings).filter_by(slug=K).one().user_id
s.add(P.PersonalPush(user_id=uid, endpoint="https://push.example/abc", p256dh="k", auth="a"))
s.add(models.PushSubscription(user_id=uid, endpoint="https://push.example/work", p256dh="k", auth="a")) if hasattr(models, "PushSubscription") else None
s.commit(); s.close()
sent = []
import push
os.environ["INFINIA_NO_PUSH"] = "0"
with mock.patch.object(push, "available", lambda: True), mock.patch.object(push, "vapid_keys", lambda *a: ("key", "pub")), \
     mock.patch.object(push, "send", lambda key, pub, sub, msg, ttl=0: (sent.append((sub.endpoint, msg)), 201)[1]):
    n1 = P.due_reminders(SessionLocal, datetime(2026, 11, 25, 9, 30))
    n2 = P.due_reminders(SessionLocal, datetime(2026, 11, 25, 9, 31))
ck("by 09:30 the three due reminders (car 09:00, plants 09:00, payroll 09:30) ring once each", n1 == 3 and n2 == 0, (n1, n2, sent))
ck("only to the personal phone, never the work one", {e for e, _ in sent} == {"https://push.example/abc"}, sent)
ck("the notification names the thing and opens it on the page", any(m["title"] == "Sign payroll" and f"k={K}&open=" in m["url"] and m["body"].startswith("09:30") for _, m in sent), sent)
with mock.patch.object(push, "available", lambda: True), mock.patch.object(push, "vapid_keys", lambda *a: ("key", "pub")), \
     mock.patch.object(push, "send", lambda *a, **k: 201):
    s = SessionLocal(); it = P.PersonalItem(user_id=uid, title="Old one", remind_at=datetime(2026, 11, 20, 9, 0)); s.add(it); s.commit(); iid = it.id; s.close()
    n3 = P.due_reminders(SessionLocal, datetime(2026, 11, 25, 9, 32))
s = SessionLocal()
s = SessionLocal()
s.add(P.PersonalPush(user_id=uid, endpoint="https://push.example/broken", p256dh="", auth=""))
it2 = P.PersonalItem(user_id=uid, title="After a broken one", remind_at=datetime(2026, 11, 25, 9, 33)); s.add(it2); s.commit(); s.close()
got = []
def flaky(key, pub, sub, msg, ttl=0):
    if sub.endpoint.endswith("broken"): raise ValueError("bad key")
    got.append(sub.endpoint); return 201
with mock.patch.object(push, "available", lambda: True), mock.patch.object(push, "vapid_keys", lambda *a: ("key", "pub")), mock.patch.object(push, "send", flaky):
    P.due_reminders(SessionLocal, datetime(2026, 11, 25, 9, 34))
s = SessionLocal()
ck("a broken notification address is dropped; the reminder still reaches the good phone", got == ["https://push.example/abc"] and
   s.query(P.PersonalPush).filter_by(endpoint="https://push.example/broken").count() == 0, got); s.close()
os.environ["INFINIA_NO_PUSH"] = "1"
with mock.patch.object(push, "available", lambda: True):
    ck("the test copy (INFINIA_NO_PUSH) never reaches a phone", c.post(f"/users/personal/push/test?k={K}", headers=D).json()["sent"] == 0)
s = SessionLocal()
ck("a reminder 5 days old (server was off) is not rung late, just marked", n3 == 0 and s.get(P.PersonalItem, iid).reminded_at is not None); s.close()

r = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "meeting with the client 30/11 3pm"}).json()
ck("a calendar entry with a time rings 15 min before", r["kind"] == "event" and r["remind_at"] == "2026-11-30T14:45", r)
r = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "call the bank 26/11 10am", "kind": "note"}).json()
ck("quick add into Notes with a time: a note that rings then", r["kind"] == "note" and r["remind_at"] == "2026-11-26T10:00", r)
r = c.put(f"/users/personal/items/{r['id']}?k={K}", headers=D, json={"kind": "task", "due_on": "2026-12-01", "due_time": "09:00", "remind_before": 0}).json()
ck("a note moved to Reminders gets its date and ring", r["kind"] == "task" and r["remind_at"] == "2026-12-01T09:00", r)
c.delete(f"/users/personal/items/{r['id']}?k={K}", headers=D)

# ---- move cards like Trello ----
a1 = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "first anytime note", "kind": "note"}).json()
a2 = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "second anytime note", "kind": "note"}).json()
a3 = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "third note 26/11 10am", "kind": "note"}).json()
r = c.post(f"/users/personal/order?k={K}", headers=D, json={"ids": [a2["id"], a1["id"]]}).json()
pos = {i["id"]: i["pos"] for i in r["items"]}
ck("a new order is kept (second now first)", pos == {a2["id"]: 0, a1["id"]: 1}, r)
lst = {i["id"]: i for i in c.get(f"/users/personal/items?k={K}", headers=D).json()["items"]}
ck("...and every device sees it", lst[a2["id"]]["pos"] == 0 and lst[a1["id"]]["pos"] == 1 and lst[a3["id"]]["pos"] is None)
r = c.post(f"/users/personal/order?k={K}", headers=D, json={"ids": [a3["id"], a2["id"], a1["id"]], "moved": a3["id"], "to": "anytime"}).json()
x = [i for i in r["items"] if i["id"] == a3["id"]][0]
ck("dropped into Anytime: its date and ring are taken away", x["due_on"] == "" and x["remind_at"] == "" and x["pos"] == 0, x)
r = c.post(f"/users/personal/order?k={K}", headers=D, json={"ids": [a1["id"]], "moved": a1["id"], "to": "tomorrow"}).json()
x = r["items"][0]
ck("dropped into Tomorrow: dated tomorrow and rings at 09:00", x["due_on"] == "2026-11-25" and x["remind_at"] == "2026-11-25T09:00", x)
with mock.patch.object(P, "dubai_now", lambda: datetime(2026, 11, 24, 15, 0)):
    o = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "old one 23/11 10am", "kind": "note"}).json()
    r = c.post(f"/users/personal/order?k={K}", headers=D, json={"ids": [o["id"]], "moved": o["id"], "to": "today"}).json()["items"][0]
ck("an overdue 10:00 note dropped into Today at 15:00 stays today (its gone time taken off), not overdue again", r["due_on"] == "2026-11-24" and r["due_time"] == "", r)
c.delete(f"/users/personal/items/{o['id']}?k={K}", headers=D)
ck("dropped into This week / Later: refused (pick the date in the note)", c.post(f"/users/personal/order?k={K}", headers=D, json={"ids": [a2["id"]], "moved": a2["id"], "to": "later"}).status_code == 400)
rB2 = c.post(f"/users/personal/unlock?k={KB}", headers=BB, json={"pin": "1357"}).json().get("device", rB)
r = c.post(f"/users/personal/order?k={KB}", headers={"X-Personal-Device": rB2}, json={"ids": [a2["id"]]})
ck("another admin's device can't reorder these", r.status_code != 200 or r.json()["items"] == [], r.text)
lst = {i["id"]: i for i in c.get(f"/users/personal/items?k={K}", headers=D).json()["items"]}
ck("...and nothing of theirs changed", lst[a2["id"]]["pos"] == 1)
for z in (a1, a2, a3):
    c.delete(f"/users/personal/items/{z['id']}?k={K}", headers=D)

# ---- voice: written out on the server, in its own short process ----
fake = tempfile.mkdtemp(); os.makedirs(os.path.join(fake, "faster_whisper"))
open(os.path.join(fake, "faster_whisper", "__init__.py"), "w").write(
    "import os\nclass S:\n    def __init__(s, t): s.text = t\n"
    "class WhisperModel:\n    def __init__(s, d, **k): s.d = d\n"
    "    def transcribe(s, path, **k):\n        n = os.path.getsize(path)\n"
    "        if n == 4444: raise ValueError('broken clip')\n"
    "        return iter([S(' Remind me tomorrow 9am'), S(' to sign the payroll.')]), None\n")
import voice_stt
mdir = os.path.join(fake, "model"); os.makedirs(mdir)
ck("voice before the server is set up: says so (the page then uses the keyboard mic)",
   c.get(f"/users/personal/voice?k={K}", headers=D).json() == {"ready": False} and
   c.post(f"/users/personal/voice?k={K}", headers={**D, "Content-Type": "audio/mp4"}, content=b"x" * 5000).status_code == 503)
open(os.path.join(mdir, "model.bin"), "wb").write(b"m")
sys.path.insert(0, fake); os.environ["PYTHONPATH"] = fake + os.pathsep + os.environ.get("PYTHONPATH", ""); os.environ["INFINIA_VOICE_DIR"] = mdir
ck("voice set up: ready", c.get(f"/users/personal/voice?k={K}", headers=D).json() == {"ready": True})
ck("voice needs this device's key", c.post(f"/users/personal/voice?k={K}", headers={"Content-Type": "audio/mp4"}, content=b"x" * 5000).status_code == 401)
r = c.post(f"/users/personal/voice?k={K}", headers={**D, "Content-Type": "audio/mp4"}, content=b"x" * 5000)
ck("a clip comes back as text", r.status_code == 200 and r.json() == {"text": "Remind me tomorrow 9am to sign the payroll."}, r.text)
ck("an empty clip: nothing, no error", c.post(f"/users/personal/voice?k={K}", headers={**D, "Content-Type": "audio/webm"}, content=b"x" * 10).json() == {"text": ""})
ck("a huge upload is refused", c.post(f"/users/personal/voice?k={K}", headers={**D, "Content-Type": "audio/mp4"}, content=b"x" * 6_000_001).status_code == 413)
r = c.post(f"/users/personal/voice?k={K}", headers={**D, "Content-Type": "audio/mp4"}, content=b"x" * 4444)
ck("a clip that can't be read: a plain message, the app carries on", r.status_code == 500 and "try again" in r.json()["detail"], r.text)
w1 = P._VW["p"]
c.post(f"/users/personal/voice?k={K}", headers={**D, "Content-Type": "audio/mp4"}, content=b"y" * 6000)
ck("live mode: the speech model stays loaded between updates (one worker)", w1 is not None and P._VW["p"] is w1 and w1.poll() is None)
P._VW["last"] = 0; P._stop_worker()
ck("idle: the worker is stopped and its memory given back", P._VW["p"] is None and w1.wait(5) is not None)
r = c.post(f"/users/personal/voice?k={K}", headers={**D, "Content-Type": "audio/mp4"}, content=b"x" * 5000)
ck("after being stopped it starts again by itself", r.status_code == 200 and r.json()["text"].startswith("Remind me"), r.text)
P._stop_worker()
ck("another admin's device can't use this address's voice", c.post(f"/users/personal/voice?k={KB}", headers={**D, "Content-Type": "audio/mp4"}, content=b"x" * 5000).status_code == 401)

# ---- the page and the Settings card ----
root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
page = open(os.path.join(root, "portal", "me.html"), encoding="utf-8").read()
ck("the page has its own notification worker (not the work app's)", 'register("/portal/me-sw.js", { scope: "/portal/me" })' in page and os.path.exists(os.path.join(root, "portal", "me-sw.js")))
ck("swipe between Next / Calendar / Notes / Done, months slide with a strip that lights up", 'class="pager" id="pager"' in page and "scroll-snap-type: x mandatory" in page and 'id="mstrip"' in page and "function monthChanged" in page)
ck("voice like Claude: words type out live, keeps listening until ✓ (no stop on a pause), ✕ throws it away",
   "new MediaRecorder(" in page and "webkitSpeechRecognition" not in page and "r.start(1000)" in page and "pump(L)" in page and
   'onclick="finishRec()"' in page and 'onclick="cancelRec()"' in page and "now - loud" not in page and "liveText(t)" in page)
ck("voice not set up / no mic: falls back to the keyboard's own mic", "if (VOICE === false ||" in page and "Voice is not set up on the server yet" in page)
ck("the mic tap starts at once (no waiting first - the iPhone ignores a mic, keyboard or sound started after a wait)",
   "\nfunction speak(kind) {" in page and "async function speak" not in page and "voiceReady();\n  await load();" in page and "touch-action: manipulation" in page)
ck("5 reminder sounds to pick in settings, each plays when tapped, kept on this phone",
   page.count('notes: [[') == 5 and 'id="soundList"' in page and "localStorage.setItem(\"me_sound\", k)" in page and "play(k);" in page)
ck("the sound is woken by the first touch (the iPhone stays quiet otherwise)", '["touchend", "pointerdown", "keydown"].forEach' in page)
ck("the page carries an up-to-date version stamp (run python3 deploy/build_temporary_pages.py after changing me.html)",
   P.page_stamp(page) in page and 'name="me-build" content="' + P.page_stamp(page) + '"' in page)
v = c.get("/users/personal/version")
ck("the server tells the page its newest version, never cached", v.json()["v"] == P.page_stamp(page) and "no-store" in v.headers.get("cache-control", ""))
ck("the app checks for a new version on every open and reloads itself; a Refresh button in settings",
   "checkVersion();" in page and "if (!document.hidden) { checkVersion();" in page and 'onclick="hardRefresh()"' in page and '"&r=" + Date.now()' in page and 'sessionStorage.setItem("me_reload", v)' in page)
ck("every section can show as List, Compact, Grid or Tiles - a small icon on its page and its dashboard card (not in settings), kept on the phone",
   all(f'["{k}",' in page for k in ("list", "compact", "grid", "tiles")) and "function nextLay" in page and '<div id="layRows">' not in page and 'class="slay" onclick="nextLay(' in page and
   'lay-${lay("notes")}' in page and 'wrapLay("cal"' in page and 'wrapLay("done"' in page and 'localStorage.setItem("me_lay_" + sec, v)' in page)
ck("remind me: a Custom choice for any amount before (minutes / hours / days / weeks)", '["custom", "Custom…"]' in page and 'id="e-cn"' in page and "n * +$(\"e-cu\").value" in page)
r = c.post(f"/users/personal/items?k={K}", headers=D, json={"kind": "event", "title": "Site handover", "due_on": "2026-12-10", "due_time": "15:00", "remind_before": "300"}).json()
ck("a custom 5 hours before rings at 10:00 for a 15:00 meeting", r["remind_at"] == "2026-12-10T10:00" and r["remind_before"] == 300, r)
c.delete(f"/users/personal/items/{r['id']}?k={K}", headers=D)
ck("no space wasted: ＋, 🎤 and layout are small buttons in the header (no add bar or + New note tile)", "function headActs()" in page and 'id="hacts"' in page and "+ New note" not in page and "Speak a ${K1[kind]}</button><button" not in page)
ck("calendar: a small + by the day (no big Add-on-this-day button)", "+ Add on this day" not in page and 'class="dplus"' in page)
ck("Done: group by day / section / work-personal / none, sort newest / oldest / A-Z, kept on the phone",
   "function pickDone()" in page and all(x in page for x in ('["day", "Day"]', '["kind", "Section"]', '["tag", "Work / Personal"]', '["az", "A to Z"]', '"me_done_group"', '"me_done_sort"')))
r = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "chase the LPO", "here": "note"}).json()
ck("quick add on the Notes page: a note", r["kind"] == "note", r)
ck("deleting it removes it from the list", c.delete(f"/users/personal/items/{r['id']}?k={K}", headers=D).json() == {"ok": True} and all(i["id"] != r["id"] for i in c.get(f"/users/personal/items?k={K}", headers=D).json()["items"]))
ck("tapping a swipe action (Delete) does not close the row first", 'if (e.target.closest && e.target.closest(".sact")) { SW = null; return; }' in page)
ck("the box follows the page: on Reminders it adds a reminder", "here: HERE()" in page)
ck("no hint lines on the dashboard cards", "No meetings coming up" not in page and "Nothing due. Tap" not in page and "No notes. Tap" not in page)
ck("every panel (settings too) closes with ✕ or a swipe down", 'class="shx" onclick="closeSheet()"' in page and "if (drag && dy > 90) closeSheet()" in page)
ck("laptop: dashboard in three columns with a full month calendar (pick a day, move months); phone keeps the week strip",
   "@media (min-width: 1024px)" in page and "function dashMonth(byDay)" in page and "dMove(1)" in page and "dPick(" in page and 'class="dgrid"' in page and "<div class=\"wk\">" in page)
ck("moving cards: a hold picks it up even with a tiny wobble; the minute refresh never rebuilds mid-drag; pinned stay first; only with All showing",
   "LP = setTimeout(() => { LP = null; dragStart(it, LP0.x, LP0.y); }, 380);" in page and "if (DR) return; ITEMS = d.items" in page and "(b.pinned - a.pinned) || (a.pos" in page and 'FILTER !== "all") { toast("Choose All to move notes")' in page)
main = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "main.py")).read()
ck("the app still starts if the personal tables can't be changed", "try:                                                     # never let the personal space stop the app starting\n    personal.create_tables(engine)" in main)
ck("it is called Planner (tab, Home Screen icon, Settings card)", "<title>Planner</title>" in page and 'apple-mobile-web-app-title" content="Planner"' in page
   and c.get(f"/users/personal/manifest?k={K}").json()["short_name"] == "Planner" and "Open my Planner" in open("../app-classic.html", encoding="utf-8").read())
ck("a note added without a day gets a one-tap Remind me? line that goes away by itself (nothing to answer)",
   "if (isNote(i) && !i.due_on) {" in page and "askRemind(i.id); }" in page and "✓ Saved · " in page and "RASK = setTimeout(hideAsk, 12000)" in page and 'id="rask"' in page)
ck("while there is text in the box the times sit above it: one tap saves the note with that reminder (no reopening)",
   'id="qnow"' in page and "function qNow(has)" in page and '''<button onclick="quickAdd('${k}')">''' in page and "...when })" in page and "function qPick()" in page)
r = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "Follow up with Sayed regarding 909 drawings", "here": "note", "due_on": "2026-11-27", "due_time": "09:00"}).json()
ck("typed + a time tapped: saved once as a note that rings then (and so shows on the calendar)", (r["kind"], r["title"], r["due_on"], r["due_time"], r["remind_at"]) ==
   ("note", "Follow up with Sayed regarding 909 drawings", "2026-11-27", "09:00", "2026-11-27T09:00"), r)
c.delete(f"/users/personal/items/{r['id']}?k={K}", headers=D)
r = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "call the bank tomorrow 10am", "here": "note", "due_on": "2026-11-30", "due_time": "19:00"}).json()
ck("the tapped time wins over a time in the words", (r["title"], r["due_on"], r["due_time"]) == ("Call the bank", "2026-11-30", "19:00"), r)
c.delete(f"/users/personal/items/{r['id']}?k={K}", headers=D)
ck("a bad date from the page is refused, nothing saved", c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "x y z", "due_on": "tomorrow"}).status_code == 400)
x = P.parse("Site walk with consultant", now, None, "event", date(2026, 11, 29)); ck("typed on the Calendar with 29/11 picked: on that day", (x["kind"], x["title"], x["due_on"], x["due_time"]) == ("event", "Site walk with consultant", date(2026, 11, 29), ""), x)
x = P.parse("site walk 3pm", now, None, "event", date(2026, 11, 29)); ck("...with a time said: that day at that time", (x["due_on"], x["due_time"]) == (date(2026, 11, 29), "15:00"), x)
x = P.parse("site walk friday 3pm", now, None, "event", date(2026, 11, 29)); ck("...but a day in the words wins over the picked day", x["due_on"] == date(2026, 11, 27), x)
r = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "Site walk with consultant", "here": "event", "day": "2026-11-29"}).json()
ck("the Calendar tab's box saves on the picked day (was: today)", (r["kind"], r["due_on"]) == ("event", "2026-11-29"), r)
c.delete(f"/users/personal/items/{r['id']}?k={K}", headers=D)
ck("Calendar tab: one-tap times on the picked day; the box says which day; messages show at the top, not over the box",
   "quickAdd('at:${t}')" in page and "when = { day: CALSEL }" in page and "`Add on ${DAY[d.getDay()]}" in page and ".toast { position: fixed; left: 50%; transform: translateX(-50%); top:" in page)
ck("the header's 'today' counts meetings too; the phone dashboard starts with the week", "// notes and meetings" in page and 'class="dcard dweek"' in page)
ck("the same one-tap choices are in the note panel; ring / repeat / pin are folded under More (simple first)", "function setWhen(how)" in page and 'class="qw"' in page and '<details class="more"' in page)
ck("anything with a date - note or calendar entry - is on the calendar", "ITEMS.filter(i => i.due_on && keep(i))" in page and 'ITEMS.filter(i => i.due_on && !i.done_at && keep(i))' in page)
ck("Notes page: no Finished list (ticked notes are under Done)", "<div class=\"sec\">Finished</div>" not in page)
ck("move notes like Trello: hold (phone) or drag (laptop); empty Today / Tomorrow / Anytime appear as drop places while dragging",
   "function dragStart" in page and "function dragEnd" in page and "}, 380);" in page and '"/users/personal/order"' in page and 'class="sec dz' in page and 'document.addEventListener("mousedown"' in page)
ck("Dashboard: notes (with their reminders) and calendar together, each with its own mic", "function renderDash()" in page and 'dhead("Reminders"' not in page and 'dhead("Calendar", "event"' in page and 'dhead("Notes", "note"' in page and "TITLES = { dash: \"Dashboard\"" in page)
ck("four tabs: Dashboard, Calendar, Notes, Done (no separate Reminders)", all(f'data-v="{v}"' in page for v in ("dash", "cal", "notes", "done")) and 'data-v="rem"' not in page and 'data-v="next"' not in page)
ck("notes with a time come first (Overdue, Today, Tomorrow...), then the rest; old reminders show as notes", "function notesGrouped" in page and '["nodate", "Anytime"]' in page and 'const isNote = i => i.kind === "note" || i.kind === "task"' in page)
ck("the edit panel: Note (any note can get a date, time and ring) or Calendar", '["note", "event"].map' in page and "Remind me on" in page)
ck("swipe a row: left for its actions, right to tick it off", "function swipeWrap" in page and '"touchmove"' in page and "{ passive: false }" in page and "x > 80" in page)
ck("a section's mic sends its kind; the box shows where the line will go", "kind: TARGET" in page and "setTarget(L.kind)" in page and 'id="tgt"' in page)
ck("light / dark / as the phone", "html[data-theme=dark]" in page and "function setTheme" in page)
ck("Calm glass: soft glows top and bottom, glass header buttons and floating glass bar, solid cards", "Calm glass" in page and
   "#app::before" in page and "#app::after" in page and "backdrop-filter: blur(28px)" in page and "Bright red" not in page)
ck("its own Home Screen icon", 'href="/portal/me-icon-180.png"' in page and m.json()["icons"][0]["src"] == "/portal/me-icon-192.png" and os.path.exists(os.path.join(root, "portal", "me-icon-512.png")))
ck("the page: not indexed, no referrer, iPhone app look", 'name="robots" content="noindex' in page and 'name="referrer" content="no-referrer"' in page and "apple-mobile-web-app-capable" in page)
app = open(os.path.join(root, "app-classic.html"), encoding="utf-8").read()
ck("Settings card for admins only", 'id="pg-me-card"' in app and 'show("pg-me-card", CURRENT_ROLE === "admin")' in app)
# moving background (27/11/2026): "i told you about background animations, not page navigation; page navigation i need
# instant and fast elastic" then "background animations 6 options?" -> "All six in Settings". The first set was too
# faint and slow to see at all ("i cannot see any animations"), so these are stronger and move visibly.
_pg = open('../portal/me.html', encoding='utf-8').read()
ck('six backgrounds to choose from', '[["aurora", "Aurora"], ["tide", "Tide"], ["bubbles", "Bubbles"], ["breathe", "Breathe"], ["silk", "Silk"], ["fireflies", "Fireflies"]]' in _pg
   and all(f'#bg [data-v={v}]' in _pg for v in ('aurora', 'tide', 'bubbles', 'breathe', 'silk', 'fireflies'))
   and all('@keyframes ' + k in _pg for k in ('bgA1', 'bgA2', 'bgA3', 'bgT1', 'bgT2', 'bgRise', 'bgSway', 'bgBreath', 'bgTurn', 'bgSilk', 'bgWander', 'bgGlow')))
ck('...picked in Settings > Background, kept on this phone, Aurora to begin with', 'id="bgSeg"' in _pg and 'localStorage.setItem("me_bg", v)' in _pg and ': "aurora"; }' in _pg)
import re as _re
_secs = [float(x) for x in _re.findall(r'animation: bg\w+ calc\(([\d.]+)s \* var\(--mo, 1\)\)', _pg)]
ck('...slow but seen: every sweep takes between 5 and 40 seconds (44 s and more could not be seen moving)', len(_secs) >= 11 and min(_secs) >= 5 and max(_secs) <= 40, sorted(_secs))
ck('...only the chosen one runs (the others are stopped)', '#bg .sc:not(.on) i, #bg .sc:not(.on) b { animation-play-state: paused !important; }' in _pg)
ck('...it sits behind everything and never takes a tap', '#bg { position: absolute; inset: 0; z-index: 0; overflow: hidden; pointer-events: none; display: none; }' in _pg)
ck('a page shows at once: nothing on it is hidden, faded or slid in', 'arrive(' not in _pg and '.pg:not(.on)' not in _pg and 'aRise' not in _pg and 'aSlide' not in _pg)
_show = _pg[_pg.index('function show(v) {'):_pg.index('// ---------------- add, tick, later')]
ck('a tapped tab changes the page straight away, not by a slow glide', 'pg.scrollLeft = k * pg.clientWidth;' in _show and 'VIEW = v; navOn();' in _show and 'smooth' not in _show)
ck('...with one quick spring (a third of a second)', 'duration: 330, easing: "cubic-bezier(.2, 1.45, .4, 1)"' in _show and '.nav .ind.spring' in _pg)
ck('Settings has Background movement: Gentle, Very slow, Off; the phone\'s Reduce Motion starts it Off',
   'Background movement</h3>' in _pg and 'id="moSeg"' in _pg and '["slow", "Gentle"], ["slower", "Very slow"], ["off", "Off"]' in _pg and 'prefers-reduced-motion: reduce' in _pg)
ck('...with it Off the still glow is back and nothing moves', 'html.mo #bg { display: block; } html.mo #app::before, html.mo #app::after { display: none; }' in _pg)

# notes: a title, then a description; the Notes list shows only the title (30/11/2026: "Only the title should show
# when I open notes tab. Now it lists completely.")
import personal as _P
ck("a long note typed in one go: short title cut at a word, the rest is the description, nothing lost",
   _P.split_title("Remind me to collect the signed certificate from the consultant office on Sobha Hartland villa 908 and ask about the advance")
   == ("Remind me to collect the signed certificate from the…", "…consultant office on Sobha Hartland villa 908 and ask about the advance"))
ck("...a short first sentence is the title", _P.split_title("Check advance recovery on 908. Then reply to accounts with the figures.")
   == ("Check advance recovery on 908.", "Then reply to accounts with the figures."))
ck("...the first line is the title, the next lines the description", _P.split_title("Buy milk\nand bread\nand eggs") == ("Buy milk", "and bread\nand eggs"))
ck("...a short note stays as it is", _P.split_title("Call the bank") == ("Call the bank", ""))
long_ = "Ask the consultant whether the advance recovery on project 908 leaves out the variations and send it to accounts"
q = c.post(f"/users/personal/quick?k={K}", headers=D, json={"text": "note: " + long_}).json()
ck("quick / voice note: saved as title + description", len(q["title"]) <= 61 and q["body"] and (q["title"].rstrip("…") + " " + q["body"].lstrip("…")).replace("  ", " ").startswith(long_[:40]), q)
_pg = open('../portal/me.html', encoding='utf-8').read()
ck("the note sheet has Title, then Description", 'id="e-title"' in _pg and '<label for="e-text">Description</label>' in _pg and 'p.title = $("e-title").value.trim()' in _pg)
ck("the list shows only the title (and a small Details tag when there is more)", '<div class="t1">${esc(i.title || (i.body || "").split("\\n")[0])}</div>' in _pg
   and "≡ Details" in _pg and 'esc(i.title)}${isNote(i) && i.body' not in _pg)
ck("...an old note saved as one long line shows two lines, then …", ".it .t1 { font-size: 16px; line-height: 1.3; word-break: break-word; display: -webkit-box; -webkit-line-clamp: 2;" in _pg)

print("\n" + ("ALL PASS" if not FAIL else f"{len(FAIL)} FAILED"))
sys.exit(1 if FAIL else 0)
