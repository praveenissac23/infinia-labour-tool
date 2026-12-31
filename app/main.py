"""
Infinia Labour Tool - Web Backend
====================================
FastAPI application. Reuses the desktop app's own calculation and
validation logic (data_engine.py, daily_attendance.py, payroll_cycle.py)
directly - the only thing that changed is the storage layer, from
pickled sessions/JSON files to a real multi-user database.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Optional
import os
import re
import io
import uuid
import json
import threading
from urllib.parse import quote

import base64, gzip
from fastapi import FastAPI, Depends, HTTPException, status, UploadFile, File, Form, Body, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.responses import StreamingResponse, HTMLResponse
from html import escape
from sqlalchemy.orm import Session, joinedload, object_session
from sqlalchemy import and_, or_, func, text
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from database import get_db, engine, Base, SessionLocal
import models
import mailer
import schemas
import services
import auth
import payroll_cycle as pcyc
import reports as rp
import export_web
import inksave  # noqa: F401  - every PDF black on white (light heading rows, no solid colour)
import office_money as _om   # office pay to the fils from November 2026 (owner, 31/10/2026)

import push  # noqa: E402  (its tables are made with the rest)
import watch  # noqa: E402  (its table too)
import offline_once  # noqa: E402  (working offline: a save sent twice is done once - its table too)
from dmytext import dmy_text  # noqa: E402  (dates inside stored text read dd/mm/yyyy on the way out)
Base.metadata.create_all(bind=engine)

app = FastAPI(title="Infinia Labour Tool API")

import tabrights  # noqa: E402


async def _tab_gate(request: Request):
    """Settings > Access tab by tab: an endpoint that belongs to one tab
    (tabrights.GATES) is refused to a login without that tab ticked. Who
    is asking is read from the same token the endpoint reads; a request
    with no valid sign-in is left to the endpoint to refuse."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if not path or (request.method, path) not in tabrights.GATES:
        return
    body = None
    if tabrights.needs_body(request.method, path):
        try:
            body = await request.json()
        except Exception:
            body = None
    db = SessionLocal()
    try:
        tok = (request.headers.get("authorization") or "")
        user = None
        try:
            if tok.lower().startswith("bearer "):
                user = auth.get_user_from_token_string(tok[7:].strip(), db)
            elif request.query_params.get("token"):
                user = auth.get_download_user_from_token(request.query_params.get("token"), db)
        except HTTPException:
            user = None
        # A login never ticked tab by tab keeps exactly what its broad
        # rights allowed before; the tab checks are for ticked logins.
        if user is None or user.role == "admin" or not tabrights.split(user.permissions)[2]:
            return
        params = dict(request.query_params)
        params.update(request.path_params or {})
        need = tabrights.need_for(request.method, path, params, body, db)
        if not need:
            return
        if not set(need) & set(effective_tabs(user)):
            names = tabrights.PATH_LABEL.get(need[0], need[0])
            if len(need) > 1:
                names += " (or " + ", ".join(tabrights.LEAVES[n]["label"] if n in tabrights.LEAVES else n for n in need[1:4]) + ")"
            raise HTTPException(status_code=403,
                detail=f"Not ticked for this login: {names}. An admin can tick it under Settings > Access.")
    finally:
        db.close()


app.router.dependencies.append(Depends(_tab_gate))


# A report opened in its own browser tab that cannot be made (no cards for
# that month, a link that has expired) used to show the raw server reply -
# {"detail": "..."} on a white page. A person opening a report gets a page
# that says what happened, in the app's own look, with a way back. Calls
# made by the app itself still get the usual reply to read.
from fastapi.exceptions import HTTPException as _HTTPExc  # noqa: E402
from fastapi.exception_handlers import http_exception_handler as _default_http_handler  # noqa: E402
from fastapi.responses import HTMLResponse as _HTML  # noqa: E402


@app.exception_handler(_HTTPExc)
async def _friendly_report_error(request, exc):
    accept = request.headers.get("accept", "")
    if request.url.path.startswith("/export/") and "text/html" in accept and request.method == "GET":
        msg = exc.detail if isinstance(exc.detail, str) else "This report could not be made."
        if exc.status_code == 401:
            msg = "This link has expired. Go back to the app and press the button again."
        page = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Nothing to show</title><style>
body{{margin:0;background:#F4F2EF;font:15px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif;color:#222;display:flex;min-height:100vh;align-items:center;justify-content:center}}
.box{{background:#fff;border-radius:12px;box-shadow:0 4px 18px rgba(0,0,0,.08);padding:30px 34px;max-width:460px;margin:16px;text-align:center;border-top:4px solid #C0392B}}
h1{{font-size:18px;margin:0 0 8px}} p{{margin:0 0 18px;color:#555}}
button{{font:600 14px Arial;padding:9px 18px;border-radius:7px;border:1px solid #2E3238;background:#2E3238;color:#fff;cursor:pointer}}
</style></head><body><div class="box"><h1>Nothing to show</h1><p>{escape(msg)}</p>
<button onclick="window.close(); history.length > 1 && history.back();">Close</button></div></body></html>"""
        return _HTML(page, status_code=exc.status_code)
    return await _default_http_handler(request, exc)


def drop_leaver_cards(db, month_year=None, closed_too=True):
    """A labourer who has left has no card in the cycles after he left.

    A card is taken away only when it pays nothing - no working, rest,
    holiday or sick day, no overtime, no addition or deduction - and
    the man was not employed in that cycle: his leaving date is before
    it, he has been taken off the list, or every day he has in it reads
    Terminated. A card with anything on it stays, whatever it says.
    Returns the cards removed, as "code cycle"."""
    emps = {e.emp_no: e for e in db.query(models.Employee).all()}
    q = db.query(models.EmployeeSummary)
    if month_year:
        q = q.filter(models.EmployeeSummary.month_year == month_year)
    gone = []
    for sm in q.all():
        e = emps.get(sm.emp_no)
        if e is not None and e.staff:
            continue
        if not closed_too and not pcyc.exact_fils(sm.month_year):
            continue                     # the start-up sweep leaves October 2026 and earlier exactly as they are
        try:
            cs, ce, _ = pcyc.cycle_bounds_for(datetime.strptime(f"25 {sm.month_year}", "%d %B %Y").date())
        except ValueError:
            continue
        paid = sum(float(getattr(sm, f) or 0) for f in (
            "present_days", "sunday_days", "friday_days", "holiday_days", "sick_days",
            "medical_days", "leave_days", "ot_hours", "bh_hours", "final_salary"))
        if paid or sm.adjustments or (sm.absent_days or 0):
            continue
        left = (e is None or not e.active or not employed_during(e, cs, ce)
                or ((sm.terminated_days or 0) > 0))
        if left:
            gone.append(f"{sm.emp_no} {sm.month_year}")
            db.delete(sm)
    if gone:
        db.commit()
    return gone


def _household_into_office(db):
    """Household staff are on the office register now - one tab, one
    right. Anyone set to the household tab moves to office staff, and the
    old household right is taken off every login and role (it is not
    turned into the office right: that one shows office salaries)."""
    changed = False
    for p in db.query(models.PeopleProfile).filter(models.PeopleProfile.group == "household").all():
        p.group = "office"; changed = True
    def strip(v):
        parts = [x.strip() for x in (v or "").split(",") if x.strip()]
        return ",".join(x for x in parts if x != "people_household"), "people_household" in parts
    for u in db.query(models.User).all():
        v, had = strip(u.permissions)
        if had: u.permissions = v; changed = True
    for r in db.query(models.AccessRole).all():
        v, had = strip(r.screens)
        if had: r.screens = v; changed = True
    if changed:
        db.commit()


@app.on_event("startup")
def seed_on_startup():
    """
    Runs the same seeding logic as seed_data.py automatically on every
    startup - idempotent (upserts, never duplicates), so this is safe
    to run every single time the app boots. Needed specifically because
    Render's free tier has no shell access to run a one-off script
    manually; master_data.json (if bundled alongside this file) gets
    picked up automatically the first time the app starts.
    """
    import os
    import seed_data
    # Only seed from master_data.json when there are NO employees yet.
    # Re-running it on every boot meant the file was the permanent source
    # of truth: employees deleted in the app were silently re-inserted at
    # the next restart, which is what kept resurrecting the F793-F798
    # duplicates and eventually crashed startup against the unique index.
    # Once real data exists, the database is authoritative, not the file.
    # Add any newly-introduced columns to tables that already exist.
    # create_all() only creates missing TABLES, never missing columns, so
    # without this a new field works on a fresh database but breaks every
    # existing one - which is exactly what the store rental fields did.
    _add_missing_columns()

    db = SessionLocal()
    try:
        _retire_staff_role(db)
        _grant_storekeeper_to_existing(db)
        _grant_petty_site_to_existing(db)
        _grant_director_petty_to_chief_accountant(db)
        _grant_zoho_to_chief_accountant(db)
        _grant_bank_to_chief_accountant(db)
        _tick_new_accounts_tabs(db)
        _tick_tracker_tab(db)
        _grant_projects_to_chief_accountant(db)
        _grant_est_projects(db)
        _tick_est_tabs(db)
        _grant_camp(db)
        _grant_ppe(db)
        _grant_diesel(db)
        _grant_client_bills(db)
        _grant_cash(db)
        _move_monthly_tick(db)
        _grant_admin_forms(db)
        try:
            _grant_requests_register(db)
        except Exception as e:
            db.rollback(); print("requests register access:", e)
        _grant_docs_office(db)
        _docs_office_to_admin(db)
        _invoices_one_tab(db)
        try:
            import pozoho as _pz
            _w = _pz.drop_admin_lpos(db)
            if _w:
                print("LPOs to delete still in Zoho - reverse them on Sent to Zoho, then restart:", ", ".join(_w))
        except Exception as e:
            db.rollback(); print("drop LPOs:", e)
        _docs_office_full_for_assistant(db)
        try:
            _fix_lpo_0153(db)
        except Exception as e:
            db.rollback(); print("LPO 0153 requests:", e)
        try:
            _fix_lpo_0199(db)
        except Exception as e:
            db.rollback(); print("LPO 0199 renamed pipes:", e)
        try:
            _backfill_asked(db)
        except Exception as e:
            db.rollback(); print("Requests register backfill:", e)
        try:
            _fix_rest_mr0134(db)
        except Exception as e:
            db.rollback(); print("MR-0134 rest:", e)
        try:
            _fix_manzel_work(db)
        except Exception as e:
            db.rollback(); print("Manzel work type:", e)
        try:
            _fix_asked_mr0110(db)
        except Exception as e:
            db.rollback(); print("MR-0110 asked name:", e)
        # _hire_in_to_requests_once(db) - the October data is put right once the purchaser's answers are in
        try:
            import zohoapi as _zn
            _zn.clear_not_vendor_todo(db)
        except Exception as e:
            db.rollback(); print("zoho todo cleanup:", e)
        try:
            import visa as _vs
            _n = _vs.seed_existing(db)
            _vs.new_step_lists(db)
            _vs.drop_if_needed(db)
            _vs.clear_seed_note(db)
            _mv = _vs.move_ongoing_to_held(db) + _vs.tidy_oct15(db)
            if _mv:
                print("visa: moved to the Visa tab -", ", ".join(_mv))
            if _n:
                print(f"visa files: {_n} files opened for the visas in progress")
        except Exception as e:
            db.rollback(); print("visa files seed:", e)
        _grant_zoho_notice(db)
        try:
            _grant_new_notif_groups(db)
        except Exception as e:
            db.rollback(); print("notification groups:", e)
        try:
            import zohosync as _zsg
            _n = _zsg.golive_office_skip(db)
            if _n:
                print(f"go-live: {_n} Office lines (1-14 Oct) marked Not for Zoho - adjusted by the chief accountant")
        except Exception as e:
            db.rollback(); print("go-live office lines:", e)
        try:
            import credentials as _cr
            _cr.grant_once(db)
        except Exception as e:
            print("credentials start-up:", e)
        try:
            import seccheque as _sc
            _sc.grant_once(db)
        except Exception as e:
            print("security cheques start-up:", e)
        _jomon_not_admin(db)
        _drop_market_estimates(db)
        _materials_from_old_lpos(db)
        _leaving_from_attendance(db)
        _enforce_terminations(db)
        _recalculate_all_summaries(db)
        _store_is_not_a_site(db)
        _household_into_office(db)
        drop_leaver_cards(db, closed_too=False)
        try:
            _suppliers_from_old_lpos(db)
        except Exception as e:  # never keep the app from starting over this
            db.rollback(); print("suppliers from old LPOs:", e)
        _migrate_hr(db)
        already_seeded = db.query(models.Employee).count() > 0
    finally:
        db.close()
    if already_seeded:
        seed_data.run(None)          # users/defaults only, no employee import
        return
    json_path = os.path.join(os.path.dirname(__file__), "master_data.json")
    seed_data.run(json_path if os.path.exists(json_path) else None)

# Locked down to specific origins in production - wide open here only
# for local dev/testing against a frontend running on a different port.
# Compressed answers: a 250 KB report is 30 KB on the wire, which is the
# difference between a screen that opens and one that stalls on a poor
# connection.
from fastapi.middleware.gzip import GZipMiddleware
# working offline: a save sent twice is done once (inside the compression, so it keeps the plain answer)
app.middleware("http")(offline_once.once)
class _SlowLog:
    """Any request that takes over 4 seconds is written to the server log with its time (journalctl -u infinia | grep SLOW),
    so a slow page is found by name instead of guessed (16 Nov 2026)."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        import time as _t
        t0, st = _t.monotonic(), [0]

        async def snd(m):
            if m["type"] == "http.response.start":
                st[0] = m["status"]
            await send(m)
        try:
            await self.app(scope, receive, snd)
        finally:
            dt = _t.monotonic() - t0
            if dt > 4 and not scope["path"].startswith(("/store/chat/stream", "/export/")):
                print(f"SLOW {dt:.1f}s {scope['method']} {scope['path']} -> {st[0]}", flush=True)
            _req_time(scope["method"], scope["path"], dt)


# Where the time goes (26/11/2026): every request's time is added up by kind of request, in memory only (a few hundred
# small numbers), and once an hour the 25 that took the most time in total are written to the server log as one line
# (journalctl -u infinia | grep TIMES). deploy/speed_report.sh reads them - a slow screen is then known by its numbers.
_REQ_T, _REQ_T_AT = {}, [0.0]


def _req_shape(method, path):
    return method + " " + re.sub(r"/[^/]*\d[^/]*", "/#", path)[:70]     # /store/requests/158 and /159 count as one


def _req_time(method, path, dt, now=None, out=print):
    try:
        if path.startswith(("/store/chat/stream", "/health")):
            return
        import time as _t
        now = _t.time() if now is None else now
        k = _req_shape(method, path)
        r = _REQ_T.get(k)
        if r is None:
            if len(_REQ_T) >= 400:
                return
            r = _REQ_T[k] = [0, 0.0, 0.0, 0]              # how many, seconds in total, the longest, how many over 1 s
        r[0] += 1; r[1] += dt; r[2] = max(r[2], dt); r[3] += dt >= 1
        if not _REQ_T_AT[0]:
            _REQ_T_AT[0] = now
        elif now - _REQ_T_AT[0] >= 3600:
            top = sorted(_REQ_T.items(), key=lambda x: -x[1][1])[:25]
            out("TIMES " + json.dumps({"calls": sum(v[0] for v in _REQ_T.values()), "over1s": sum(v[3] for v in _REQ_T.values()),
                                       "top": [[k2, v[0], round(v[1] / v[0] * 1000), round(v[2] * 1000), v[3]] for k2, v in top]}), flush=True)
            _REQ_T.clear(); _REQ_T_AT[0] = now
    except Exception:
        pass


app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(_SlowLog)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _freeze_version():
    import hashlib
    try:
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "portal", "help", "freeze.js"), "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:10]
    except OSError:
        return "0"


_FREEZE_V = _freeze_version()


def _savepick_version():
    import hashlib
    try:
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "portal", "help", "savepick.js"), "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:10]
    except OSError:
        return "0"


_SAVEPICK_V = _savepick_version()


# Anything saved (any POST / PUT / PATCH / DELETE) moves this on, so answers kept for a few seconds - the bell -
# are never older than the last change.
_WRITE_GEN = [0]


@app.middleware("http")
async def count_writes(request, call_next):
    # the chat writes all day long and is never part of the worked-out bell (it is added fresh on top)
    if request.method not in ("GET", "HEAD", "OPTIONS") and not request.url.path.startswith("/store/chat/"):
        _WRITE_GEN[0] += 1
        try:
            return await call_next(request)
        finally:
            _WRITE_GEN[0] += 1                      # the change is in now: anything worked out meanwhile is old
    return await call_next(request)


_STAGING = os.environ.get("INFINIA_STAGING") == "1"
_STAGING_BAR = (b'<div style="position:fixed;left:0;right:0;bottom:0;z-index:2147483647;background:#B9770E;color:#fff;'
                b'font:600 12px/24px Arial,sans-serif;text-align:center;pointer-events:none">TEST COPY - data copied from live, '
                b'nothing here reaches Zoho, email or phones</div>')


@app.middleware("http")
async def staging_bar(request, call_next):
    """The test copy (deploy/install-staging.sh) says so on every page, so nobody takes it for live."""
    response = await call_next(request)
    if not _STAGING or "text/html" not in (response.headers.get("content-type") or ""):
        return response
    body = b"".join([c async for c in response.body_iterator])
    if b"</body>" in body:
        body = body.replace(b"</body>", _STAGING_BAR + b"</body>", 1)
    h = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    from starlette.responses import Response as _Resp
    return _Resp(content=body, status_code=response.status_code, headers=h, media_type=response.media_type)


@app.middleware("http")
async def never_cache_api(request, call_next):
    """Every answer from this API is live data and must be fetched fresh.

    With no Cache-Control header a browser is free to answer a repeat
    GET from its own cache, and Chromium does: the notification poll
    was firing every twenty seconds and reaching the server once,
    which is how a new request took five minutes to be seen. Stock,
    requests and the rest were exposed to the same thing.

    Downloads (PDF, Excel, zip) are left alone - they are one-shot and
    the browser has no reason to cache them either way.
    """
    # A download link from a preview may carry the column order and the
    # sort the reader chose; the builders read them from here.
    token = None
    if request.url.path.startswith("/export/") and (request.query_params.get("cols") or request.query_params.get("sort")):
        token = export_web.VIEW_PREFS.set({
            "cols": [c for c in (request.query_params.get("cols") or "").split(",") if c],
            "sort": request.query_params.get("sort") or ""})
    try:
        response = await call_next(request)
    finally:
        if token is not None:
            export_web.VIEW_PREFS.reset(token)
    # Every Preview page gets frozen heading rows (portal/help/freeze.js) - one place, all reports.
    if request.url.path.startswith("/export/") and (response.headers.get("content-type") or "").startswith("text/html"):
        try:
            import gzip as _gz
            raw = b"".join([chunk async for chunk in response.body_iterator])
            zipped = (response.headers.get("content-encoding") or "").lower() == "gzip"
            body = _gz.decompress(raw) if zipped else raw
            tag = f'<script src="/portal/help/freeze.js?v={_FREEZE_V}" defer></script>'.encode()
            if b"<table" in body and b"freeze.js" not in body:
                i = body.rfind(b"</body>")
                body = body[:i] + tag + body[i:] if i >= 0 else body + tag
            # every download asks where to save it; every share offers WhatsApp app / Web (portal/help/savepick.js).
            # First thing in the page, so the page's own share check already sees it.
            if b"savepick.js" not in body:
                sp = f'<script src="/portal/help/savepick.js?v={_SAVEPICK_V}"></script>'.encode()
                low = body[:4000].lower()
                j = low.find(b"<head")
                j = low.find(b">", j) + 1 if j >= 0 else 0
                body = body[:j] + sp + body[j:]
            out = _gz.compress(body) if zipped else body
            headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
            response = HTMLResponse(content=out, status_code=response.status_code, headers=headers)
        except Exception:
            pass
    if not request.url.path.startswith("/export/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# ---------------------------------------------------------------------
# AUTH
# ---------------------------------------------------------------------
# ---------------------------------------------------------------------
# PER-USER SCREEN PERMISSIONS
# ---------------------------------------------------------------------
ALL_SCREENS = ["dashboard", "attendance", "masterdata", "reports", "combine",
               "adjustments", "livecard", "store", "requests", "approvals",
               "errorcheck", "settings", "activity",
               # Office HR and payroll. Its own section because a
               # different person works in it, on a monthly rhythm, and
               # because office salaries need a tighter gate than site
               # headcount - one section behind one right is something
               # we can get right, where the same figures filtered row
               # by row through ten existing screens is not. Admin only
               # until the office staff who should have it are named.
               "hrpayroll",
               # The People register and the Access page, built beside
               # the app at /temporary/Infinia/ and tried by admin alone
               # before anyone else is given them.
               # One right per register, so a login can be given the
               # labour list without the office salaries.
               "people_labour", "people_office", "people_local",
               # Not a screen but a right: who may record a receipt, an
               # issue, a return or a write-off. It was decided by role,
               # which made the store keeper's own job depend on which
               # role his login happened to carry.
               "storekeeper",
               # Expiry Reminder: documents, NOCs, permits, licences - no pay.
               "expiry",
               # Petty cash: one right per cash box, so the site never
               # sees the PRO's box and only the chief accountant the office's.
               "petty_site", "petty_pro", "petty_office",
               # The two directors' own petty cash (what the company owes
               # each of them): admin and the chief accountant only.
               "petty_naveen", "petty_praveen",
               # PDC tracker: post-dated cheques - admin and the chief
               # accountant only; no role has it by default.
               "pdc",
               # Security cheques left with others as a guarantee -
               # admin, the PRO and the chief accountant.
               "security_cheques",
               # Accounts: invoices, and the cash register behind its own
               # password. No role has them by default.
               "accounts_invoices", "accounts_register",
               # Project payment tracker: contract, payments, remaining per
               # project scope - admin and the chief accountant only.
               "accounts_projects",
               # Project expense: cost per project from labour, LPOs, store
               # issues and petty cash - admin and the chief accountant.
               "accounts_expense",
               # Send to Zoho: approve petty cash (and later bank payments)
               # into Zoho Books - the chief accountant; admin.
               "accounts_zoho",
               # Bank: every ADCB payment and receipt, entered once and sent
               # to Zoho - the chief accountant; admin.
               "accounts_bank",
               # Cash forecast: bank now, what goes out and comes in, month by
               # month - the chief accountant; admin (10 Nov 2026).
               "accounts_cash",
               # Labour camp: change who sleeps where (Reports > Labour >
               # Accommodation) - the PRO, the chief accountant and the store
               # keeper; everyone with Labour reports can look.
               "camp",
               # PPE register: record coveralls, shoes, helmets given to
               # workers - the PRO, the store keeper and accounts.
               "ppe",
               # Admin > Forms: the blank HR forms (leave, passport, visa
               # renewal) - admin, the PRO and accounts.
               "admin_forms",
               # Docs to office: the store keeper sends delivery notes to the
               # office (docs_send); the assistant accountant checks them in
               # (docs_verify).
               "docs_send", "docs_verify",

               # Credentials: the company's website and app logins -
               # admin, the PRO and the chief accountant.
               "accounts_credentials",
               # Estimation > Trello: the company's own boards and cards
               # (no seat limits) - everyone in the estimation team.
               "estimation_boards",
               # Estimation > Dashboard, Projects and Tenders: each project's
               # BOQ, client certificates, variations, subcontracts, invoices,
               # payment certificates and site registers.
               "estimation_projects",
               # Settings, tab by tab. "settings" itself (own password,
               # take a backup) is on every login. These were admin only;
               # now each can be given to whoever should have it. Nobody
               # but an admin can make an admin, and a login that hands
               # out rights can only hand out rights it has itself.
               "settings_company",     # General: store in-charge, LPO / invoice signatures
               "settings_data",        # General: restore or delete a backup
               "settings_companies",   # Companies & sites
               "settings_logins",      # Logins: add, delete, reset password, change role
               "settings_access"]      # Access: the roles and their rights

# What a role can see when no explicit permissions have been set, so
# existing accounts keep working exactly as before this was added.
def _dubai_today() -> date:
    """Today in Dubai, whatever clock the server keeps.

    The VPS runs on UTC, four hours behind. Between midnight and four in
    the morning Dubai time, date.today() on the server is still
    yesterday - so a foreman marking the day's attendance early would be
    told it is in the future, and a check for missing days would not
    yet count today. Every 'what day is it' in this file goes through
    here.
    """
    return (datetime.now(timezone.utc) + timedelta(hours=4)).date()


# Three roles, which is what the company actually has. "staff" was a
# catch-all that gave nearly everything away by default; anyone who
# needs an unusual mix gets it through their own permissions instead.
ROLE_DEFAULTS = {
    "admin": ALL_SCREENS,
    # The office approves and orders; a site raises requests and does
    # not approve its own.
    # Settings is on every role: it is where anyone changes their own
    # password and takes a backup. What sits inside it - staff logins,
    # restoring, clearing - is guarded on its own, not by hiding the
    # screen.
    # The office keeps the store, so it records stock in and out by
    # default - exactly what it could do before this became a permission.
    "office": ["dashboard", "store", "requests", "approvals", "reports", "errorcheck",
               "settings", "storekeeper", "petty_site"],
    "site": ["dashboard", "attendance", "store", "requests", "settings", "petty_site"],
}
ROLES = list(ROLE_DEFAULTS)


WORKING_MARKS = {"Present", "Absent", "Sick", "Medical", "Leave", "Half Day", "Half"}


def _leaving_from_attendance(db, emp_nos=None, user_id=None):
    """A labourer marked Terminated on the attendance, with no leaving date
    on his record, has left: his leaving date becomes the day before the
    first Terminated day after his last working day - so he drops off the
    next cycle's grid, the live card and the salary cards, the same as if
    the date had been typed on Master Data. A day marked Present (or any
    working mark) after the Terminated days means it was not a leaving,
    and nothing is changed. Clearing the date on Master Data undoes it."""
    q = db.query(models.Employee).filter(models.Employee.terminated_on.is_(None))
    if emp_nos:
        q = q.filter(models.Employee.emp_no.in_(list(emp_nos)))
    set_for = []
    for e in q.all():
        if e.staff:
            continue
        rows = (db.query(models.DailyRow).filter(models.DailyRow.emp_no == e.emp_no)
                  .order_by(models.DailyRow.full_date).all())
        if not rows:
            continue
        last_work = max((r.full_date for r in rows if (r.am or "") in WORKING_MARKS or (r.pm or "") in WORKING_MARKS), default=None)
        term = [r.full_date for r in rows if r.am == "Terminated" and r.pm == "Terminated"
                and (last_work is None or r.full_date > last_work)]
        if not term:
            continue
        e.terminated_on = min(term) - timedelta(days=1)
        set_for.append(f"{e.emp_no} {e.name} left {e.terminated_on}")
    if set_for:
        db.commit()
        for x in set_for:
            try:
                log_action(db, user_id, "leaving_from_attendance", x + " (marked Terminated on the attendance)")
            except Exception:
                pass
        print("Leaving date taken from the attendance: " + "; ".join(set_for))
    return set_for


def _enforce_terminations(db):
    """Make every stored day after a man's leaving date read Terminated.

    The rewrite normally runs when the leaving date is saved. Anyone
    marked terminated before that existed - or by an older version -
    still has working days sitting after his last day, quietly being
    paid. Running this at startup settles them all, so a restart is
    enough and nobody has to re-save each leaver by hand.
    """
    fixed = 0
    for emp in db.query(models.Employee).filter(models.Employee.terminated_on.isnot(None)).all():
        rows = (db.query(models.DailyRow)
                  .filter(models.DailyRow.emp_no == emp.emp_no,
                          models.DailyRow.full_date > emp.terminated_on)
                  .all())
        touched = [r for r in rows if r.am != "Terminated" or r.pm != "Terminated"
                   or (r.site or "") or (r.ot or 0) or (r.bh or 0)]
        for r in touched:
            r.am = r.pm = "Terminated"
            r.site = ""
            r.engineer = ""
            r.ot = 0
            r.bh = 0
        fixed += len(touched)
    if fixed:
        db.commit()
        print(f"Corrected {fixed} day(s) recorded after a worker's leaving date")


def _store_is_not_a_site(db):
    """Stock top-ups for the central store were raised against "STORE",
    and a delivery booked without choosing a place went to a 'site' of
    that name. It is the central store: moved there, once, at start-up."""
    moved = 0
    for m in db.query(models.StoreMovement).filter(
            (func.upper(models.StoreMovement.location) == "STORE") |
            (func.upper(models.StoreMovement.from_location) == "STORE")).all():
        if (m.location or "").upper() == "STORE":
            m.location = ""
        if (m.from_location or "").upper() == "STORE":
            m.from_location = ""
        moved += 1
    if moved:
        db.commit()
        print(f"Moved {moved} stock movement(s) from 'STORE' to the central store")


def _recalculate_all_summaries(db):
    """Recompute every stored payroll summary from its daily rows.

    Summaries are stored figures, recomputed only when attendance is
    saved or a worker is edited. When the pay rule itself changes - a
    new pay type, a corrected formula - every card would keep showing
    the old arithmetic until someone happened to touch it. Running this
    at startup means a restart alone brings every card, total and
    report into line with the current rule. Deterministic, so running
    it on every restart is harmless; a few seconds for 74 workers."""
    pairs = (db.query(models.EmployeeSummary.emp_no, models.EmployeeSummary.month_year)
               .distinct().all())
    by_no = {e.emp_no: e for e in db.query(models.Employee).all()}
    done = 0
    for emp_no, month_year in pairs:
        emp = by_no.get(emp_no)
        if emp is None:
            continue
        # A cycle before the exact-fils rule (October 2026 and earlier) is closed and paid at the whole dirham:
        # a restart never rewrites it (owner, 31 Oct 2026). Editing its attendance still works it out again, by
        # the rule it was paid under.
        if not pcyc.exact_fils(month_year):
            continue
        try:
            services.recalculate_summary(db, emp, month_year)
            done += 1
        except Exception as e:
            print(f"Could not recalculate {emp_no} {month_year}: {e}")
    if done:
        db.commit()
        print(f"Recalculated {done} payroll summaries against the current pay rules")


def employed_during(emp, cycle_start, cycle_end):
    """Was this man on the books at any point in that cycle?

    He keeps his card for the cycle he left in - the days he worked
    still have to be paid - and disappears from the next one. Every
    past cycle still shows him, because what happened then did happen.
    """
    t = getattr(emp, "terminated_on", None)
    j = getattr(emp, "joined_on", None)
    # Nor is a man who joined after the cycle ended on its books: a worker
    # added today gets no card for last month.
    return (t is None or t >= cycle_start) and (j is None or j <= cycle_end)


def on_books_on(emp, day):
    """On the attendance grid for this day: employed in that day's pay
    cycle, and already joined by that day (a new worker does not appear
    on the days before he started)."""
    b = pcyc.cycle_bounds_for(day)[:2]
    j = getattr(emp, "joined_on", None)
    return employed_during(emp, b[0], b[1]) and (j is None or j <= day)


def _grant_storekeeper_to_existing(db):
    """Recording stock in and out used to be decided by role: anyone not
    on a site login could do it. It is a permission now, which is right
    - but a login whose permissions were saved before today has no such
    tick, and would lose a job it has been doing all along.

    So every existing non-site login that may open the store is given
    it, once. A login created afterwards gets it from its role's
    defaults or from whatever an admin ticks.
    """
    flag = db.query(models.Setting).filter(models.Setting.key == "storekeeper_backfilled").first()
    if flag:
        return
    granted = 0
    for u in db.query(models.User).all():
        raw = (u.permissions or "").strip()
        if not raw:
            continue                       # follows its role's defaults already
        perms = [p for p in raw.split(",") if p]
        if "store" in perms and "storekeeper" not in perms and u.role != "site":
            perms.append("storekeeper")
            u.permissions = ",".join(perms)
            granted += 1
    db.add(models.Setting(key="storekeeper_backfilled", value="1"))
    db.commit()
    if granted:
        print(f"Kept stock in/out for {granted} existing login(s)")


def _grant_zoho_to_chief_accountant(db):
    """Send to Zoho is the chief accountant's alone (with admin): the
    "Chief Accountant" role and the logins that carry it. Once - after
    that it is ticked on Settings > Access like any other right."""
    if db.query(models.Setting).filter(models.Setting.key == "zoho_right_granted").first():
        return
    n = []
    roles = [r for r in db.query(models.AccessRole).all() if (r.name or "").strip().lower() == "chief accountant"]
    ids = {r.id for r in roles}
    holders = [(r, "screens") for r in roles] + [(u, "permissions") for u in db.query(models.User).all()
                                                   if getattr(u, "access_role_id", None) in ids]
    for obj, field in holders:
        perms = [p for p in (getattr(obj, field) or "").split(",") if p]
        if perms and "accounts_zoho" not in perms:
            setattr(obj, field, ",".join(perms + ["accounts_zoho"]))
            n.append(getattr(obj, "username", None) or getattr(obj, "name", "role"))
    db.add(models.Setting(key="zoho_right_granted", value="1"))
    db.commit()
    if n:
        print("Send to Zoho given to: " + ", ".join(n))


def _tick_new_accounts_tabs(db):
    """A login ticked tab by tab sees only ticked tabs: the Bank and Send
    to Zoho tabs are ticked for whoever holds their right. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "zoho_bank_tabs_ticked").first():
        return
    pairs = (("accounts_zoho", "accounts.zoho"), ("accounts_bank", "accounts.bank"))
    for obj in list(db.query(models.User).all()) + list(db.query(models.AccessRole).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        if not any("." in k for k in keys):
            continue
        add = [leaf for right, leaf in pairs if right in keys and leaf not in keys]
        if add:
            setattr(obj, field, ",".join(keys + add))
    db.add(models.Setting(key="zoho_bank_tabs_ticked", value="1"))
    db.commit()


def _tick_tracker_tab(db):
    """Store & Purchasing > Order tracker (2 Nov 2026): a login or role ticked tab by tab sees only ticked tabs, so
    the new tab is ticked for whoever holds a right it is for (requests, approvals, the store keeper's, Send to
    Zoho). Nothing else changes. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "tracker_tab_ticked").first():
        return
    rights = {"requests", "approvals", "storekeeper", "accounts_zoho"}
    for obj in list(db.query(models.User).all()) + list(db.query(models.AccessRole).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        if not any("." in k for k in keys) or "store.tracker" in keys:
            continue
        if rights & set(keys):
            setattr(obj, field, ",".join(keys + ["store.tracker"]))
    db.add(models.Setting(key="tracker_tab_ticked", value="1"))
    db.commit()


def _grant_camp(db):
    """The camp list is changed by the PRO, the chief accountant and the
    store keeper (their roles and logins); everyone who sees Labour
    reports tab by tab gets the Accommodation tab to look at. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "camp_right_granted").first():
        return
    edit_roles = {"pro", "chief accountant", "store keeper"}
    roles = {r.id: r for r in db.query(models.AccessRole).all()}
    for obj in list(roles.values()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        role = obj if not isinstance(obj, models.User) else roles.get(getattr(obj, "access_role_id", None))
        add = []
        if role is not None and (role.name or "").strip().lower() in edit_roles and keys:
            # the right, and its tick on Settings > Access so a re-save keeps it
            add += [k for k in ("camp", "reports.labour.accom_edit") if k not in keys]
        if any(k.startswith("reports.labour") for k in keys) and "reports.labour.accom" not in keys:
            add.append("reports.labour.accom")
        if add:
            setattr(obj, field, ",".join(keys + add))
    db.add(models.Setting(key="camp_right_granted", value="1"))
    db.commit()


def _grant_docs_office(db):
    """Docs to office: the store keeper sends, the assistant and chief
    accountant check in; each gets the Stock > Docs to office tab. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "docs_office_granted").first():
        return
    give = {"store keeper": ["docs_send"], "assistant accountant": ["docs_verify"], "chief accountant": ["docs_verify"]}
    roles = {r.id: r for r in db.query(models.AccessRole).all()}
    for obj in list(roles.values()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        role = obj if not isinstance(obj, models.User) else roles.get(getattr(obj, "access_role_id", None))
        name = (role.name or "").strip().lower() if role is not None else ""
        if name in give and keys:
            # a tab tick only for a login already ticked tab by tab: on one that never was, a lone tick would
            # take away every tab its broad rights give it
            add = [k for k in give[name] + (["admin.docs"] if any("." in k for k in keys) else []) if k not in keys]
            if add:
                setattr(obj, field, ",".join(keys + add))
    db.add(models.Setting(key="docs_office_granted", value="1"))
    db.commit()


def _grant_ppe(db):
    """PPE is recorded by the PRO, the store keeper, the chief and the
    assistant accountant; whoever sees Labour reports tab by tab gets the
    PPE tab to look at. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "ppe_right_granted").first():
        return
    edit_roles = {"pro", "store keeper", "chief accountant", "assistant accountant"}
    roles = {r.id: r for r in db.query(models.AccessRole).all()}
    for obj in list(roles.values()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        role = obj if not isinstance(obj, models.User) else roles.get(getattr(obj, "access_role_id", None))
        add = []
        if role is not None and (role.name or "").strip().lower() in edit_roles and keys:
            add += [k for k in ("ppe",) + (("reports.labour.ppe_edit",) if any("." in k for k in keys) else ()) if k not in keys]
        if any(k.startswith("reports.labour") for k in keys) and "reports.labour.ppe" not in keys:
            add.append("reports.labour.ppe")
        if add:
            setattr(obj, field, ",".join(keys + add))
    db.add(models.Setting(key="ppe_right_granted", value="1"))
    db.commit()


def _grant_diesel(db):
    """Store > Stock > Diesel is new: a login ticked tab by tab that has any Store tab gets it too
    (and a tick for the short-lived Store > Diesel tab moves under Stock). Once."""
    if db.query(models.Setting).filter(models.Setting.key == "diesel_sub_granted").first():
        return
    for obj in list(db.query(models.AccessRole).all()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        had = "store.diesel" in keys
        keys = [k for k in keys if k != "store.diesel"]
        if (had or any(k.startswith("store.store") or k.startswith("store.rentals") for k in keys)) and "store.store.diesel" not in keys:
            keys.append("store.store.diesel")
        setattr(obj, field, ",".join(keys))
    db.add(models.Setting(key="diesel_sub_granted", value="1"))
    db.commit()


def _grant_client_bills(db):
    """Client bills now go QS -> Chief Accountant -> Contracts Manager (10 Nov 2026). The chief accountant's role
    is told of bills waiting for him, and whoever has Accounts > Subcontractor payments gets Accounts > Client
    bills beside it. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "client_bills_granted").first():
        return
    for r in db.query(models.AccessRole).all():
        if (r.name or "").strip().lower() == "chief accountant" and r.notif is not None:
            have = [x for x in (r.notif or "").split(",") if x]
            if "bills" not in have:
                r.notif = ",".join(have + ["bills"])
    for obj in list(db.query(models.AccessRole).all()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        if "accounts.subpay" in keys and "accounts.clientbills" not in keys:
            setattr(obj, field, ",".join(keys + ["accounts.clientbills"]))
    db.add(models.Setting(key="client_bills_granted", value="1"))
    db.commit()


def _grant_cash(db):
    """Accounts > Cash forecast: the chief accountant (his role and the logins on it) and admin only. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "cash_tab_granted2").first():
        return
    roles = [r for r in db.query(models.AccessRole).all() if (r.name or "").strip().lower() == "chief accountant"]
    rid = {r.id for r in roles}
    for obj in roles + [u for u in db.query(models.User).all() if u.access_role_id in rid]:
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        for k in ("accounts_cash", "accounts.cash"):
            if k not in keys:
                keys.append(k)
        setattr(obj, field, ",".join(keys))
    db.add(models.Setting(key="cash_tab_granted2", value="1"))
    db.commit()


def _move_monthly_tick(db):
    """The labour Monthly report moved from Reports > Labour to Payroll > Labour payroll:
    whoever had its tick keeps it under the new place. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "monthly_to_payroll").first():
        return
    for obj in list(db.query(models.AccessRole).all()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        if "reports.labour.monthly" in keys:
            keys = [k for k in keys if k != "reports.labour.monthly"]
            if "payroll.labourpay.monthly" not in keys:
                keys.append("payroll.labourpay.monthly")
            setattr(obj, field, ",".join(keys))
    db.add(models.Setting(key="monthly_to_payroll", value="1"))
    db.commit()


def _docs_office_full_for_assistant(db):
    """Muhsina (assistant accountant) uses the whole Docs to office page:
    she sends transmittals as well as checking them in. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "docs_office_assistant_send").first():
        return
    roles = {r.id: r for r in db.query(models.AccessRole).all()}
    for obj in list(roles.values()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        role = obj if not isinstance(obj, models.User) else roles.get(getattr(obj, "access_role_id", None))
        if role is not None and (role.name or "").strip().lower() == "assistant accountant" and keys:
            add = [k for k in ("docs_send", "docs_verify") + (("admin.docs",) if any("." in k for k in keys) else ()) if k not in keys]
            if add:
                setattr(obj, field, ",".join(keys + add))
    db.add(models.Setting(key="docs_office_assistant_send", value="1"))
    db.commit()


def _invoices_one_tab(db):
    """Tax Invoice and Proforma Invoice became two sub-tabs of one
    Accounts > Invoices tab: whoever had either keeps it there. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "invoices_one_tab").first():
        return
    move = {"accounts.taxinv": "accounts.invoices.tax", "accounts.proforma": "accounts.invoices.proforma"}
    for obj in list(db.query(models.AccessRole).all()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        new = [move[k] for k in keys if k in move and move[k] not in keys]
        if new:
            setattr(obj, field, ",".join(keys + new))
    db.add(models.Setting(key="invoices_one_tab", value="1"))
    db.commit()


def _docs_office_to_admin(db):
    """Docs to office moved from Store > Stock to its own Admin tab:
    whoever had it keeps it there. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "docs_office_admin_tab").first():
        return
    for obj in list(db.query(models.AccessRole).all()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        if any(k in keys for k in ("store.store.docs", "docs_send", "docs_verify")):
            ticked = any("." in k for k in keys)
            keys = [k for k in keys if k != "store.store.docs"]
            if ticked and "admin.docs" not in keys:
                keys.append("admin.docs")
            setattr(obj, field, ",".join(keys))
    db.add(models.Setting(key="docs_office_admin_tab", value="1"))
    db.commit()


def _grant_new_notif_groups(db):
    """A role's notification list is fixed when it is saved, so a notification type added to the app later
    (Trello, subcontractor PCs, client bills ...) would never reach anyone on a saved role. Each new type is
    added once to every saved role whose rights can see it; after that the role's own ticks decide."""
    row = db.query(models.Setting).filter(models.Setting.key == "notif_groups_known").first()
    known = set((row.value or "").split(",")) if row else {"requests", "purchase", "store", "attendance", "expiry", "pdc", "seccheque", "zoho"}
    new = [(g, needs) for g, _l, _k, needs in NOTIF_GROUPS if g not in known]
    if new:
        for r in db.query(models.AccessRole).all():
            if r.notif is None:
                continue                                   # never set up: every type already
            keys = set(k for k in (r.screens or "").split(",") if k)
            have = [x for x in (r.notif or "").split(",") if x]
            add = [g for g, needs in new if g not in have and (keys & set(needs) or "__any__" in needs)]
            if add:
                r.notif = ",".join(have + add)
    ids = ",".join(g for g, *_ in NOTIF_GROUPS)
    if row:
        row.value = ids
    else:
        db.add(models.Setting(key="notif_groups_known", value=ids))
    db.commit()


def _grant_zoho_notice(db):
    """Roles that send to Zoho get the new 'not in Zoho after 3 days'
    reminder in their bell list (a role's list is fixed when saved). Once."""
    if db.query(models.Setting).filter(models.Setting.key == "zoho_notice_granted").first():
        return
    for r in db.query(models.AccessRole).all():
        keys = [k for k in (r.screens or "").split(",") if k]
        if r.notif is not None and "accounts_zoho" in keys:
            have = [x for x in (r.notif or "").split(",") if x]
            if "zoho" not in have:
                r.notif = ",".join(have + ["zoho"])
    db.add(models.Setting(key="zoho_notice_granted", value="1"))
    db.commit()


def _grant_requests_register(db):
    """Purchasing > Requests register (12 Nov 2026) is new, and a saved role or login lists its tabs one by one, so
    nobody would see it. Whoever has the LPO register beside it gets it too. Once - after that the ticks decide."""
    if db.query(models.Setting).filter(models.Setting.key == "reqreg_granted").first():
        return
    for obj in list(db.query(models.AccessRole).all()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        if "store.purchasing.lporegister" in keys and "store.purchasing.reqreg" not in keys:
            setattr(obj, field, ",".join(keys + ["store.purchasing.reqreg"]))
    db.add(models.Setting(key="reqreg_granted", value="1"))
    db.commit()


def _grant_admin_forms(db):
    """Admin > Forms goes to the PRO, the chief and the assistant
    accountant (roles and their logins). Once."""
    if db.query(models.Setting).filter(models.Setting.key == "admin_forms_granted").first():
        return
    roles = {r.id: r for r in db.query(models.AccessRole).all()}
    want = {"pro", "chief accountant", "assistant accountant"}
    for obj in list(roles.values()) + list(db.query(models.User).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        role = obj if not isinstance(obj, models.User) else roles.get(getattr(obj, "access_role_id", None))
        if role is not None and (role.name or "").strip().lower() in want and keys:
            add = [k for k in ("admin_forms", "admin.forms") if k not in keys]
            if add:
                setattr(obj, field, ",".join(keys + add))
    db.add(models.Setting(key="admin_forms_granted", value="1"))
    db.commit()


def _grant_bank_to_chief_accountant(db):
    """Bank goes to the Chief Accountant role and its logins. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "bank_right_granted").first():
        return
    n = []
    roles = [r for r in db.query(models.AccessRole).all() if (r.name or "").strip().lower() == "chief accountant"]
    ids = {r.id for r in roles}
    for obj, field in [(r, "screens") for r in roles] + [(u, "permissions") for u in db.query(models.User).all()
                                                          if getattr(u, "access_role_id", None) in ids]:
        perms = [p for p in (getattr(obj, field) or "").split(",") if p]
        if perms and "accounts_bank" not in perms:
            setattr(obj, field, ",".join(perms + ["accounts_bank"]))
            n.append(getattr(obj, "username", None) or getattr(obj, "name", "role"))
    db.add(models.Setting(key="bank_right_granted", value="1"))
    db.commit()
    if n:
        print("Bank given to: " + ", ".join(n))


def _grant_director_petty_to_chief_accountant(db):
    """Naveen's and Praveen's petty cash are for admin and the chief
    accountant. Admin has every right; the chief accountant is the login
    (or role) already trusted with the office's cash box or the PDCs -
    both kept for admin and the chief accountant alone. Once; after that
    it is ticked on Settings > Access like any other right."""
    if db.query(models.Setting).filter(models.Setting.key == "petty_directors_granted").first():
        return
    n = []
    for obj in list(db.query(models.User).all()) + list(db.query(models.AccessRole).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        perms = [x for x in (getattr(obj, field) or "").split(",") if x]
        if {"petty_office", "pdc"} & set(perms):
            add = [r for r in ("petty_naveen", "petty_praveen") if r not in perms]
            if add:
                setattr(obj, field, ",".join(perms + add))
                n.append(getattr(obj, "username", None) or getattr(obj, "name", "role"))
    db.add(models.Setting(key="petty_directors_granted", value="1"))
    db.commit()
    if n:
        print("Naveen / Praveen petty cash given to: " + ", ".join(n))


def _materials_from_old_lpos(db):
    """Orders raised before LPO lines put their material on the list:
    done once for every line typed by hand on a live (not cancelled)
    order, so the list carries everything bought so far."""
    if db.query(models.Setting).filter(models.Setting.key == "materials_from_lpos").first():
        return
    created, linked = [], 0
    for o in db.query(models.PurchaseOrder).all():
        if (o.status or "issued") == "cancelled":
            continue
        for l in o.lines:
            if l.item_id:
                continue
            it = _item_for_lpo_line(db, None, l.description, l.unit, created)
            if it:
                l.item_id = it.id; linked += 1
    db.add(models.Setting(key="materials_from_lpos", value="1"))
    if created:
        db.add(models.AuditLog(user_id=None, action="materials_from_lpos",
                               details=f"{len(created)} material(s) added from LPO lines: {', '.join(created)}"))
    db.commit()
    if linked:
        print(f"Materials from LPOs: {linked} line(s) linked, {len(created)} material(s) added")


def _drop_market_estimates(db):
    """The market estimates loaded on 04-Oct-2026 were wrong and are taken
    off, once. A price typed on the material list by hand is kept."""
    if db.query(models.Setting).filter(models.Setting.key == "market_estimates_dropped").first():
        return
    n = 0
    for it in db.query(models.StoreItem).filter(models.StoreItem.est_price > 0).all():
        if (it.est_source or "").startswith("["):
            it.est_price = 0; it.est_source = ""; it.est_on = None; n += 1
    db.add(models.Setting(key="market_estimates_dropped", value="1"))
    db.commit()
    if n:
        print(f"Market price estimates removed from {n} material(s)")


def _jomon_not_admin(db):
    """Asked for on 03-Oct-2026: Jomon (the PRO) is not to be an admin;
    the owner gives him the access he needs. Once: his login becomes an
    office login with his own PRO petty cash and Settings (his password)
    only - anything more is ticked on Settings > Access. Never touches
    the last admin left."""
    if db.query(models.Setting).filter(models.Setting.key == "jomon_not_admin").first():
        return
    for u in db.query(models.User).filter(func.lower(models.User.username) == "jomon").all():
        others = db.query(models.User).filter(models.User.role == "admin", models.User.id != u.id).count()
        if u.role == "admin" and others:
            u.role = "office"
            u.permissions = "petty_pro,settings"
            u.access_role_id = None
            print("Jomon is no longer an admin: PRO petty cash and Settings only")
    db.add(models.Setting(key="jomon_not_admin", value="1"))
    db.commit()


def _grant_projects_to_chief_accountant(db):
    """The project payment tracker is for admin and the chief accountant:
    given once to the login (or role) already holding Office petty cash
    or the PDCs - the rights only the chief accountant has."""
    if db.query(models.Setting).filter(models.Setting.key == "projects_right_granted").first():
        return
    n = []
    for obj in list(db.query(models.User).all()) + list(db.query(models.AccessRole).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        perms = [x for x in (getattr(obj, field) or "").split(",") if x]
        if {"petty_office", "pdc"} & set(perms) and "accounts_projects" not in perms:
            setattr(obj, field, ",".join(perms + ["accounts_projects"]))
            n.append(getattr(obj, "username", None) or getattr(obj, "name", "role"))
    db.add(models.Setting(key="projects_right_granted", value="1"))
    db.commit()
    if n:
        print("Project payment tracker given to: " + ", ".join(n))


def _grant_est_projects(db):
    """Estimation > Dashboard / Projects / Tenders: given once to every login
    (and role) that already has Estimation > Trello - the estimation team."""
    if db.query(models.Setting).filter(models.Setting.key == "est_projects_granted").first():
        return
    n = []
    for obj in list(db.query(models.User).all()) + list(db.query(models.AccessRole).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        perms = [x for x in (getattr(obj, field) or "").split(",") if x]
        if "estimation_boards" in perms and "estimation_projects" not in perms:
            setattr(obj, field, ",".join(perms + ["estimation_projects"]))
            n.append(getattr(obj, "username", None) or getattr(obj, "name", "role"))
    db.add(models.Setting(key="est_projects_granted", value="1"))
    db.commit()
    if n:
        print("Estimation projects given to: " + ", ".join(n))


def _tick_est_tabs(db):
    """Logins ticked tab by tab: Accounts > Subcontractor payments for whoever has the Bank,
    and Estimation's Dashboard / Projects / Tenders for whoever has their right. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "est_tabs_ticked").first():
        return
    pairs = (("accounts_bank", ["accounts.subpay"]),
             ("estimation_projects", ["estimation.estdash", "estimation.estproj", "estimation.esttend"]))
    for obj in list(db.query(models.User).all()) + list(db.query(models.AccessRole).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        keys = [k for k in (getattr(obj, field) or "").split(",") if k]
        if not any("." in k for k in keys):
            continue
        add = [leaf for right, leaves in pairs if right in keys for leaf in leaves if leaf not in keys]
        if add:
            setattr(obj, field, ",".join(keys + add))
    db.add(models.Setting(key="est_tabs_ticked", value="1"))
    db.commit()


def _grant_petty_site_to_existing(db):
    """Petty cash was one register open to the store and the office. It
    is three boxes now, each with its own right; everyone who could open
    the old register keeps it as Site petty cash (where its lines went).
    PRO and Office petty cash start with admin alone. Once."""
    if db.query(models.Setting).filter(models.Setting.key == "petty_site_backfilled").first():
        return
    old = {"store", "storekeeper", "approvals"}
    n = 0
    for obj in list(db.query(models.User).all()) + list(db.query(models.AccessRole).all()):
        field = "permissions" if isinstance(obj, models.User) else "screens"
        raw = (getattr(obj, field) or "").strip()
        if not raw:
            continue
        perms = [x for x in raw.split(",") if x]
        if old & set(perms) and "petty_site" not in perms:
            perms.append("petty_site")
            setattr(obj, field, ",".join(perms))
            n += 1
    db.add(models.Setting(key="petty_site_backfilled", value="1"))
    db.commit()
    if n:
        print(f"Site petty cash kept for {n} login(s)/role(s)")


def _retire_staff_role(db):
    """Move anyone left on the old catch-all role onto 'office'.

    Their access must not change in the process: a staff account with no
    permissions of its own was relying on the old default, so that list
    is written into their permissions first. Someone who already had
    explicit permissions - the store keeper, for instance - keeps
    exactly those.
    """
    old_default = [s for s in ALL_SCREENS if s != "activity"]
    moved = 0
    for u in db.query(models.User).filter(models.User.role == "staff").all():
        if not (u.permissions or "").strip():
            u.permissions = ",".join(old_default)
        u.role = "office"
        moved += 1
    if moved:
        db.commit()
        print(f"Moved {moved} account(s) off the retired 'staff' role, access unchanged")


def effective_permissions(user: models.User) -> list:
    if user.role == "admin":
        return list(ALL_SCREENS)          # admin always has everything
    raw = (user.permissions or "").strip()
    if raw:
        return [s for s in raw.split(",") if s in ALL_SCREENS]
    # An unrecognised role - an old account, or one from a future version
    # - gets the narrowest access rather than the widest. Failing closed
    # is the only safe direction here.
    return list(ROLE_DEFAULTS.get(user.role, ROLE_DEFAULTS["site"]))


def effective_tabs(user: models.User) -> list:
    """The tabs this login may open (Settings > Access): every tab for an
    admin; its own ticks; or, never ticked tab by tab, every tab its broad
    rights opened before."""
    if user.role == "admin":
        return sorted(tabrights.LEAVES)
    return tabrights.tabs_of(user.permissions, effective_permissions(user))


def has_tab(user: models.User, *tabs) -> bool:
    return user is not None and (user.role == "admin" or bool(set(tabs) & set(effective_tabs(user))))


def require_screen(screen: str):
    """
    Dependency that blocks an endpoint unless the user may open the screen
    it belongs to. Hiding a menu item is presentation only - without this
    the endpoint is still reachable by anyone with a login.
    """
    def _check(user: models.User = Depends(auth.get_current_user)):
        if screen not in effective_permissions(user):
            raise HTTPException(status_code=403,
                detail=f"You don't have access to {screen}. Ask an admin to enable it.")
        return user
    return _check


def require_any_screen(*screens):
    """Some data belongs to two jobs at once: suppliers are used by the
    keeper (store screen) receiving deliveries and by the office
    (requests screen) placing orders. Either permission opens the door -
    demanding one specific screen was silently blanking the supplier
    list for whoever happened to hold the other."""
    def _check(user: models.User = Depends(auth.get_current_user)):
        perms = effective_permissions(user)
        if not any(s in perms for s in screens):
            raise HTTPException(status_code=403,
                detail=f"You don't have access to this. Ask an admin to enable {' or '.join(screens)}.")
        return user
    return _check


def guard_rights(actor: models.User, screens, what: str = "give"):
    """A login that is not an admin may only give, take away or act over
    rights it holds itself - so the Logins or Access tab can never be
    used to climb above what the login was given."""
    if actor.role == "admin":
        return
    mine = set(effective_permissions(actor)) | set(effective_tabs(actor))
    over = sorted({s for s in (screens or []) if s and s != "settings"} - mine)
    if over:
        labels = ", ".join(tabrights.PATH_LABEL.get(x, x) for x in over)
        raise HTTPException(status_code=403,
            detail=f"Only an admin can {what} rights you do not have yourself: {labels}.")


def guard_target(actor: models.User, target: models.User, what: str):
    """Acting on another login - its password, its role, deleting it: not
    an admin's unless you are one, and not one that can open more than you."""
    if actor.role == "admin":
        return
    if target.role == "admin":
        raise HTTPException(status_code=403, detail=f"Only an admin can {what} an admin login.")
    guard_rights(actor, list(effective_permissions(target)) + list(effective_tabs(target)), f"{what} a login holding")


def log_action(db: Session, user_id, action: str, details: str = ""):
    db.add(models.AuditLog(user_id=user_id, action=action, details=details))
    db.commit()
    # Changes that could hide a loss are told to the admin (watch.py).
    try:
        watch.from_log(db, models, user_id, action, details)
    except Exception:
        db.rollback()


def _where_from(request):
    """'from 37.245.1.2 - Chrome on Windows': the address nginx passes on
    and a short reading of the browser string, for the activity log."""
    if request is None:
        return ""
    ip = (request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip")
          or (request.client.host if request.client else "") or "").split(",")[0].strip()
    ua = request.headers.get("user-agent", "")
    browser = ("Edge" if "Edg/" in ua else "Chrome" if "Chrome/" in ua else "Safari" if "Safari/" in ua
               else "Firefox" if "Firefox/" in ua else "browser")
    device = ("iPhone" if "iPhone" in ua else "Android" if "Android" in ua else "Mac" if "Macintosh" in ua
              else "Windows" if "Windows" in ua else "device")
    return f"from {ip or 'unknown address'} - {browser} on {device}"


@app.post("/auth/login", response_model=schemas.TokenResponse)
async def login(request: Request, form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.username == form_data.username).first()
    if not user or not user.active or not auth.verify_password(form_data.password, user.hashed_password):
        # A refused sign-in is logged under the login it named (when it
        # exists), so "I cannot log in" can be read off the monitor.
        if user:
            log_action(db, user.id, "login_failed", f"wrong password {_where_from(request)}")
            try:
                watch.login_failed(db, models, user, _where_from(request))
            except Exception:
                db.rollback()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect username or password")
    # "Keep me signed in on this phone": a month-long sign-in, kept by the
    # phone and guarded by its own lock.
    try:
        remember = str((await request.form()).get("remember") or "") == "1"
    except Exception:
        remember = False
    token = auth.create_access_token({"sub": user.username}, remember=remember)
    log_action(db, user.id, "login", _where_from(request) + (" - kept signed in" if remember else ""))
    try:
        watch.login_new_device(db, models, user, _where_from(request))
    except Exception:
        db.rollback()
    start_auto_backup()          # the day's backup in the background: the sign-in (and everyone else) never waits for it
    return schemas.TokenResponse(access_token=token, username=user.username,
                                  role=user.role, full_name=user.full_name)


@app.get("/auth/me")
def read_me(user: models.User = Depends(auth.get_current_user)):
    return {"username": user.username, "full_name": user.full_name, "role": user.role}


@app.post("/auth/renew")
def renew_sign_in(token: str = Depends(auth.oauth2_scheme), user: models.User = Depends(auth.get_current_user)):
    """A kept sign-in ("Keep me signed in on this device") runs 30 days from the last time the app was
    opened, not from the day of signing in - so someone using it every day is never asked again."""
    if not auth.kept_token(token):
        return {"access_token": None}
    return {"access_token": auth.create_access_token({"sub": user.username}, remember=True)}


@app.post("/auth/download-token")
def get_download_token(user: models.User = Depends(auth.get_current_user)):
    """
    Issues a 60-second, download-only token - requires the normal
    Authorization header (proper auth, not a URL param), then hands
    back a short-lived token that export/backup links can safely carry
    in their query string instead of the real session token.
    """
    return {"token": auth.create_download_token(user.username)}


@app.post("/auth/change-password")
def change_password(payload: schemas.ChangePasswordRequest, db: Session = Depends(get_db),
                     user: models.User = Depends(auth.get_current_user)):
    if not auth.verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    if len(payload.new_password) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters.")
    user.hashed_password = auth.hash_password(payload.new_password)
    db.commit()
    log_action(db, user.id, "change_password")
    return {"ok": True}


# ---------------------------------------------------------------------
# USER MANAGEMENT (admin only - lets staff have their own logins
# instead of everyone sharing the one admin account)
# ---------------------------------------------------------------------
@app.get("/users", response_model=list[schemas.UserOut])
def list_users(db: Session = Depends(get_db),
                user: models.User = Depends(require_screen("settings_logins"))):
    """Who can log in, and what each may open, is administration - not
    something a store keeper or site engineer needs to read."""
    return db.query(models.User).order_by(models.User.username).all()


@app.post("/users", response_model=schemas.UserOut)
def create_user(payload: schemas.UserIn, db: Session = Depends(get_db),
                 user: models.User = Depends(require_screen("settings_logins"))):
    # Staff can add fellow staff, but only an admin can mint another
    # admin - otherwise any staff login could promote itself (or a new
    # account) to admin, which would make every admin-only restriction
    # meaningless, including the Activity Monitor.
    # office and site are both non-privileged; only an admin can mint
    # another admin, otherwise any login could promote itself.
    if payload.role not in ROLES:
        raise HTTPException(status_code=400, detail="Role must be office, site or admin.")
    if payload.role == "admin" and user.role != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can create an admin account.")
    # A login is typed at a keyboard by somebody who is not the person
    # who made it, so the name is trimmed and lower-cased: "AKHIL " and
    # "akhil" were two different accounts, and a space in the middle is
    # a login nobody can get right twice.
    username = (payload.username or "").strip().lower()
    if not username:
        raise HTTPException(status_code=400, detail="Enter a username.")
    if " " in username:
        raise HTTPException(status_code=400, detail="A username cannot contain spaces.")
    # The change-password screen asks for six characters; making one for
    # somebody else was letting through anything at all, including '123'.
    if len(payload.password or "") < 6:
        raise HTTPException(status_code=400, detail="The password must be at least 6 characters.")
    existing = db.query(models.User).filter(func.lower(models.User.username) == username).first()
    if existing:
        raise HTTPException(status_code=400, detail="That username is already taken.")
    new_user = models.User(
        username=username,
        hashed_password=auth.hash_password(payload.password),
        # Full name is no longer collected when creating a login; fall
        # back to the username so the Activity Monitor and header still
        # have something readable to show.
        full_name=(payload.full_name or "").strip() or username,
        role=payload.role,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    log_action(db, user.id, "create_user", f"{payload.username} ({payload.role})")
    return new_user


@app.delete("/users/{user_id}")
def delete_user(user_id: int, db: Session = Depends(get_db),
                 user: models.User = Depends(require_screen("settings_logins"))):
    """Remove a login for good. Admin only.

    Two things this must not allow: deleting your own account, which
    would sign you out of a system you administer, and removing the last
    admin, which would leave nobody able to restore a backup or add a
    login again.

    Backups, activity entries and adjustments record who made them. The
    login goes, but that history stays and simply no longer names a
    live account - deleting a person should not quietly rewrite what
    was done last month.
    """
    target = db.query(models.User).filter(models.User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target.id == user.id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account.")
    guard_target(user, target, "delete")
    if target.role == "admin":
        others = (db.query(models.User)
                    .filter(models.User.role == "admin", models.User.id != target.id).count())
        if others == 0:
            raise HTTPException(status_code=400,
                detail="This is the only admin account. Make someone else an admin first.")

    username = target.username
    # Detach the history before removing the row, or the database
    # refuses the delete for the sake of those references.
    for model, column in ((models.Backup, "created_by"),
                          (models.AuditLog, "user_id"),
                          (models.SalaryAdjustment, "created_by")):
        db.query(model).filter(getattr(model, column) == target.id) \
                       .update({column: None}, synchronize_session=False)
    db.delete(target)
    db.commit()
    log_action(db, user.id, "delete_user", username)
    return {"ok": True, "detail": f"{username} removed."}


@app.post("/users/{user_id}/name")
def rename_user(user_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                user: models.User = Depends(require_screen("settings_logins"))):
    """Correct a login's username and / or full name. Everything else hangs
    on the login's id, so its rights, history and records stay with it.
    The same rules as making a login: lower case, no spaces, not taken;
    an admin's only by an admin."""
    target = db.query(models.User).filter(models.User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target.id != user.id:
        guard_target(user, target, "rename")
    old = target.username
    if "username" in payload:
        username = str(payload.get("username") or "").strip().lower()
        if not username:
            raise HTTPException(status_code=400, detail="Enter a username.")
        if " " in username:
            raise HTTPException(status_code=400, detail="A username cannot contain spaces.")
        clash = db.query(models.User).filter(func.lower(models.User.username) == username, models.User.id != target.id).first()
        if clash:
            raise HTTPException(status_code=400, detail="That username is already taken.")
        target.username = username
    if "full_name" in payload:
        target.full_name = str(payload.get("full_name") or "").strip()[:120] or target.username
    db.commit()
    log_action(db, user.id, "rename_user", f"{old} -> {target.username} ({target.full_name})")
    return {"ok": True, "username": target.username, "full_name": target.full_name,
            "signin_again": target.id == user.id and old != target.username}


@app.post("/users/{user_id}/reset-password")
def reset_user_password(user_id: int, payload: schemas.ResetPasswordRequest,
                         db: Session = Depends(get_db),
                         user: models.User = Depends(require_screen("settings_logins"))):
    """
    Set another user's password without knowing their current one - for
    when someone forgets theirs. Anyone can reset a staff account (staff
    manage staff), but only an admin can reset an admin's, matching the
    same rule that governs creating and deactivating admins.
    """
    target = db.query(models.User).filter(models.User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target.role == "admin" and user.role != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can reset an admin's password.")
    if target.id != user.id:
        guard_target(user, target, "reset the password of")
    if len(payload.new_password) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters.")
    target.hashed_password = auth.hash_password(payload.new_password)
    db.commit()
    log_action(db, user.id, "reset_password", target.username)
    return {"ok": True}


# Served from /users/audit-log, with the bare path kept for anything
# still asking for it.
#
# nginx forwards only the API path prefixes listed in its rule, and
# /audit-log was never one of them - so on the live server every request
# for it fell through to the frontend and came back 404, and the
# Activity screen has been empty there while working perfectly in
# testing. /users is on that list and this is a log of what users did,
# so it belongs there anyway.
# What each logged action is called on the Activity Monitor, and which
# part of the app it belongs to. An action not listed here is shown
# with its name tidied up, so nothing is ever hidden.
ACTION_GROUPS = {
    "signin": ("Sign-ins", ["login", "login_failed", "change_password", "reset_password"]),
    "attendance": ("Attendance", ["save_attendance", "clear_day", "monthly_note"]),
    "labour": ("Labour & salary", ["save_employee", "import_employees", "deactivate_employee", "delete_employee",
                                   "terminate_employee", "add_adjustment", "remove_adjustment", "edit_adjustment", "rename_site",
                                   "remove_site", "rename_engineer", "remove_engineer"]),
    "office": ("Office payroll", ["payroll_opened", "payroll_approved", "payroll_reopened", "payroll_draft_removed",
                                  "staff_saved", "increment_added", "salary_history_changed", "salary_history_removed",
                                  "loan_added", "loan_changed", "loan_removed", "loan_repaid", "repayment_changed",
                                  "repayment_removed", "leave_added", "leave_changed", "leave_removed",
                                  "pay_item_added", "pay_item_changed", "pay_item_removed", "company_saved",
                                  "settlement_paid_line"]),
    "people": ("People", ["person_added", "person_saved", "person_removed", "asset_issued", "document_saved",
                          "document_deleted"]),
    "store": ("Store", ["store_movement", "store_delete_movement", "store_save_item", "store_remove_item",
                        "stock_added", "opening_stock", "stock_owner_corrected", "store_reset", "hire_in",
                        "hire_return_raised", "hire_return_issued", "hire_return_edited", "hire_return_confirmed",
                        "hire_return_cancelled", "stock_alert_email_failed"]),
    "purchasing": ("Purchasing", ["material_request", "material_request_status", "material_request_receive",
                                  "material_request_delete", "request_line_decision", "create_lpo", "edit_lpo",
                                  "cancel_lpo", "import_suppliers", "delete_supplier", "restore_supplier",
                                  "merge_supplier"]),
    "accounts": ("Accounts & cheques", ["petty_cash_add", "petty_cash_edit", "petty_cash_delete", "pdc_add", "pdc_edit",
                                        "pdc_delete", "pdc_clear", "invoice_add", "invoice_edit", "invoice_cancel", "invoice_convert",
                                        "invoice_terms", "project_payment", "register_entry", "register_wrong_password",
                                        "register_open", "register_password", "credential_added", "credential_changed",
                                        "credential_deleted", "credential_shown", "credentials_exported", "seccheque_added",
                                        "seccheque_changed", "seccheque_returned", "seccheque_deleted"]),
    "chat": ("Chat", ["chat_sent", "chat_file", "chat_voice", "chat_edited", "chat_deleted"]),
    "admin": ("Settings & access", ["create_user", "user_created", "delete_user", "set_permissions", "role_saved",
                                    "role_deleted", "role_assigned", "save_company_settings", "upload_signature",
                                    "create_backup", "download_backup", "restore_backup", "delete_backup",
                                    "fresh_start"]),
}
ACTION_LABELS = {
    "login": "Signed in", "login_failed": "Sign-in refused", "change_password": "Changed own password",
    "reset_password": "Reset a password", "save_attendance": "Attendance saved", "clear_day": "Attendance day cleared",
    "monthly_note": "Monthly note", "save_employee": "Worker saved", "import_employees": "Workers imported",
    "deactivate_employee": "Worker deactivated", "delete_employee": "Worker removed", "terminate_employee": "Worker left",
    "add_adjustment": "Salary adjustment added", "remove_adjustment": "Salary adjustment removed", "edit_adjustment": "Salary adjustment corrected",
    "payroll_opened": "Cycle opened", "payroll_approved": "Cycle approved & locked", "payroll_reopened": "Cycle reopened",
    "payroll_draft_removed": "Draft cycle discarded", "staff_saved": "Staff record saved", "increment_added": "Increment recorded",
    "salary_history_changed": "Salary history changed", "salary_history_removed": "Salary history removed",
    "loan_added": "Loan recorded", "loan_changed": "Loan changed", "loan_removed": "Loan removed", "loan_repaid": "Loan repayment",
    "repayment_changed": "Repayment changed", "repayment_removed": "Repayment removed", "leave_added": "Absence recorded",
    "leave_changed": "Absence changed", "leave_removed": "Absence removed", "pay_item_added": "Addition / deduction added",
    "pay_item_changed": "Addition / deduction changed", "pay_item_removed": "Addition / deduction removed",
    "company_saved": "Company saved", "person_added": "Person added", "person_saved": "Person's file saved",
    "person_removed": "Person removed", "asset_issued": "Item issued", "document_saved": "Document saved",
    "document_deleted": "Document removed", "store_movement": "Stock moved", "store_delete_movement": "Stock movement deleted",
    "store_save_item": "Material saved", "store_remove_item": "Material removed", "stock_added": "Stock received",
    "opening_stock": "Opening stock", "stock_owner_corrected": "Stock corrected", "store_reset": "Store cleared",
    "hire_in": "Rental item in", "hire_return_raised": "Rental return raised", "hire_return_issued": "Rental return issued",
    "hire_return_edited": "Rental return edited", "hire_return_confirmed": "Rental return confirmed",
    "hire_return_cancelled": "Rental return cancelled", "stock_alert_email_failed": "Stock alert email failed",
    "material_request": "Material request raised", "material_request_status": "Request status changed",
    "material_request_receive": "Delivery received", "material_request_delete": "Request deleted",
    "request_line_decision": "Request line decided", "create_lpo": "Purchase order raised", "edit_lpo": "Purchase order edited",
    "cancel_lpo": "Purchase order cancelled", "zoho_pos": "LPO and Zoho", "import_suppliers": "Suppliers imported",
    "delete_supplier": "Supplier deleted", "settlement_paid_line": "Settlement: salary-already-paid line taken out / put back", "restore_supplier": "Supplier added back to the list",
    "merge_supplier": "Supplier merged (earlier feature)", "create_user": "Login created",
    "user_created": "Login created", "delete_user": "Login deleted", "set_permissions": "Rights changed",
    "role_saved": "Role saved", "role_deleted": "Role deleted", "role_assigned": "Role assigned",
    "save_company_settings": "Purchase settings saved", "upload_signature": "Signature uploaded",
    "create_backup": "Backup taken", "download_backup": "Backup downloaded", "restore_backup": "Backup restored",
    "delete_backup": "Backup deleted", "fresh_start": "Start fresh",
    "credential_added": "Saved login added", "credential_changed": "Saved login changed", "credential_deleted": "Saved login deleted",
    "credential_shown": "Password shown / copied", "credentials_exported": "Credentials list opened / downloaded",
    "seccheque_added": "Security cheque added", "seccheque_changed": "Security cheque changed",
    "seccheque_returned": "Security cheque collected back", "seccheque_deleted": "Security cheque removed",
    "petty_cash_add": "Petty cash line added", "petty_cash_edit": "Petty cash line changed", "petty_cash_delete": "Petty cash line deleted",
    "pdc_add": "PDC added", "pdc_edit": "PDC changed", "pdc_delete": "PDC deleted", "pdc_clear": "PDC cleared",
    "invoice_add": "Invoice raised", "invoice_edit": "Invoice changed", "invoice_cancel": "Invoice cancelled",
    "project_payment": "Project payment", "register_entry": "Cash register entry", "register_wrong_password": "Cash register - wrong password",
    "labour_increment": "Labour increment", "labour_rate": "Labour rate changed", "labour_rate_corrected": "Labour rate corrected",
    "chat_sent": "Chat message", "chat_file": "Chat photo / file", "chat_voice": "Chat voice message",
    "chat_edited": "Chat message edited", "chat_deleted": "Chat message deleted",
    "push_on": "Phone notifications turned on", "made_admin": "Made admin", "expiry_saved": "Expiry saved", "expiry_deleted": "Expiry removed",
}
_ACTION_GROUP = {a: g for g, (_, acts) in ACTION_GROUPS.items() for a in acts}

# What the activity log shows: the same entries, said the way a person
# asks about them - "Issued 5 pcs Hand Saw (ITM2287) to 912", not
# "out 5 pcs ITM2287". Item codes get their material, worker codes their
# name, a loan its person. Old entries benefit as much as new ones.
MOVE_WORDS = {"in": "Received", "out": "Issued", "return": "Returned", "transfer": "Moved",
              "adjust": "Count corrected:", "lost": "Written off (lost / damaged):", "opening": "Opening stock:",
              "hire_return": "Sent back to the rental supplier:", "hire_in": "Rental in:"}
_CODE_RX = re.compile(r"\b[A-Za-z]{1,5}[-/]?\d{2,6}\b")


MOVE_LABELS = {"in": "Stock received", "out": "Stock issued to site", "return": "Stock returned", "transfer": "Stock moved site to site",
               "adjust": "Stock count corrected", "lost": "Stock written off", "opening": "Opening stock", "hire_return": "Rental stock sent back"}


def _label(action, details):
    if action == "store_movement":
        k = (details or "").split(" ", 1)[0]
        if k in MOVE_LABELS:
            return MOVE_LABELS[k]
    return ACTION_LABELS.get(action, action.replace("_", " ").capitalize())


def _activity_context(db):
    items = {i.code.upper(): i for i in db.query(models.StoreItem).all() if i.code}
    emps = {(e.emp_no or "").upper(): e.name for e in db.query(models.Employee).all() if e.emp_no}
    loans = {}
    try:
        for l in db.query(models.StaffLoan).all():
            loans[l.id] = l.employee_id
    except Exception:
        pass
    by_id = {e.id: (e.emp_no, e.name) for e in db.query(models.Employee).all()}
    return {"items": items, "emps": emps, "loans": loans, "emp_by_id": by_id}


def _readable(action, details, ctx):
    d = details or ""
    if not d:
        return d
    if action == "store_movement":
        m = re.match(r"^(\w+)\s+([\d.]+)\s+(\S+)\s+(\S+)(.*)$", d)
        if m:
            kind, qty, unit, code, rest = m.groups()
            it = ctx["items"].get(code.upper())
            name = it.name if it else ""
            rest = rest.strip()
            if rest.startswith("- ") and name and rest[2:].startswith(name):
                rest = rest[2 + len(name):].strip()
            try:
                qty = f"{float(qty):g}"
            except ValueError:
                pass
            what = f"{qty} {unit} {name} ({code})" if name else f"{qty} {unit} {code}"
            rest = rest.lstrip("|").strip().replace(" | ", ", ").strip(", ")
            # the "what" column already says received / issued / written off
            return what + (f", {rest}" if rest else "")
    if action == "store_remove_item":
        m = re.match(r"^(\S+) - (.+)$", d.strip())
        if m:
            return f"{m.group(2)} ({m.group(1)})"
    if action == "store_delete_movement":
        m = re.match(r"^#(\d+) (\w+) ([\d.]+) (\S*) (.+?) - (.+?) on (\d{4}-\d{2}-\d{2})$", d.strip())
        if m:
            _id, kind, qty, unit, name, where, on = m.groups()
            try:
                on = f"{datetime.strptime(on, '%Y-%m-%d'):%d/%m/%Y}"
            except ValueError:
                pass
            return f"{MOVE_WORDS.get(kind, kind.capitalize())} {qty} {unit} {name} - {where}, dated {on} (entry #{_id})"
    if action == "store_delete_movement" and re.fullmatch(r"#\d+", d.strip()):
        return f"Movement {d.strip()} - its details were not recorded at the time"
    # loan #12 -> loan #12 (S-101 NAME)
    def loan_sub(m):
        eid = ctx["loans"].get(int(m.group(1)))
        who = ctx["emp_by_id"].get(eid) if eid else None
        if who and who[1] and who[1] not in d:
            return f"{m.group(0)} ({who[0]} {who[1]})"
        return m.group(0)
    d = re.sub(r"loan #(\d+)", loan_sub, d)
    seen = set()

    def code_sub(m):
        c = m.group(0)
        k = c.upper()
        if k in seen:
            return c
        it = ctx["items"].get(k)
        if it and it.name and it.name not in d:
            seen.add(k)
            return f"{it.name} ({c})"
        nm = ctx["emps"].get(k)
        if nm and nm not in d:
            seen.add(k)
            return f"{c} {nm}"
        return c
    return _CODE_RX.sub(code_sub, d)


@app.get("/users/audit-log")
@app.get("/audit-log")
def list_audit_log(limit: int = 500, group: str = "", username: str = "", days: int = 0,
                    q: str = "", db: Session = Depends(get_db),
                    user: models.User = Depends(require_screen("activity"))):
    """Everything anyone did, newest first, with the filters the page
    offers: a part of the app, one login, the last N days, a word."""
    query = (db.query(models.AuditLog, models.User.username, models.User.full_name)
               .outerjoin(models.User, models.AuditLog.user_id == models.User.id))
    if username.strip():
        query = query.filter(models.User.username == username.strip())
    if days and days > 0:
        query = query.filter(models.AuditLog.created_at >= datetime.now(timezone.utc) - timedelta(days=days))
    if group and group in ACTION_GROUPS:
        query = query.filter(models.AuditLog.action.in_(ACTION_GROUPS[group][1]))
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(or_(models.AuditLog.details.ilike(like), models.AuditLog.action.ilike(like),
                                 models.User.username.ilike(like), models.User.full_name.ilike(like)))
    rows = query.order_by(models.AuditLog.created_at.desc()).limit(min(limit, 2000)).all()
    logins = db.query(models.User).order_by(models.User.username).all()
    try:
        ctx = _activity_context(db)
        read = lambda a, d: _readable(a, d, ctx)
    except Exception:
        read = lambda a, d: d
    return {
        "rows": [{
            "id": log.id, "action": log.action,
            "label": _label(log.action, log.details or ""),
            "group": _ACTION_GROUP.get(log.action, "other"),
            "group_label": ACTION_GROUPS.get(_ACTION_GROUP.get(log.action, ""), ("Other",))[0],
            "details": dmy_text(read(log.action, log.details or ""), log.created_at),   # stored text, shown dd/mm/yyyy
            "created_at": log.created_at.isoformat() if log.created_at else None,
            "username": uname or "unknown", "full_name": full_name or "Unknown",
        } for log, uname, full_name in rows],
        "groups": [{"key": k, "label": v[0]} for k, v in ACTION_GROUPS.items()],
        "users": [{"username": u.username, "full_name": u.full_name} for u in logins],
    }


# ---------------------------------------------------------------------
# MASTER DATA - Employees
# ---------------------------------------------------------------------
def _labour(q):
    """The labour side's view of the employee table.

    Office staff are kept in the same table - one person, one record,
    one set of documents and one end of service - but they are paid on
    the office cycle and have no business on the attendance grid, the
    salary cards or the labour import. Every labour query goes through
    here so an accountant never turns up as a labourer marked absent.
    """
    return q.filter(or_(models.Employee.staff == False,  # noqa: E712
                        models.Employee.staff.is_(None)))


def _refuse_if_staff(existing):
    if existing is not None and existing.staff:
        raise HTTPException(status_code=400,
            detail=f"{existing.emp_no} is office staff ({existing.name}). "
                   "Change them under HR & Payroll.")


@app.get("/employees", response_model=list[schemas.EmployeeOut])
def list_employees(active_only: bool = False, month_year: str = "", as_of: str = "",
                    db: Session = Depends(get_db),
                    user: models.User = Depends(auth.get_current_user)):
    """Every logged-in user may read the worker list - the store needs
    names to record who took material. Pay is another matter: only
    someone who can open Master Data or Salary Adjustments sees it, so a
    store keeper or site engineer can no longer read all 74 salaries."""
    perms = effective_permissions(user)
    may_see_pay = any(s in perms for s in ("masterdata", "adjustments", "livecard"))
    q = _labour(db.query(models.Employee))
    if active_only:
        q = q.filter(models.Employee.active == True)  # noqa: E712
    # Asked for a cycle, or for a date, the list is the workforce as it
    # stood then - a man who left in August is still on August's list
    # and gone from September's.
    bounds = None
    try:
        if month_year:
            bounds = pcyc.cycle_bounds_for(datetime.strptime(f"25 {month_year}", "%d %B %Y").date())[:2]
        elif as_of:
            bounds = pcyc.cycle_bounds_for(date.fromisoformat(as_of))[:2]
    except Exception:
        bounds = None
    rows = q.order_by(models.Employee.emp_no).all()
    if bounds:
        rows = [e for e in rows if employed_during(e, bounds[0], bounds[1])]
    if as_of and bounds:
        day = date.fromisoformat(as_of)
        rows = [e for e in rows if e.joined_on is None or e.joined_on <= day]
    if may_see_pay:
        return rows
    # terminated_on goes to everyone: it is not pay information, and the
    # attendance screen cannot mark a leaver correctly without it.
    return [{"id": e.id, "emp_no": e.emp_no, "name": e.name, "trade": e.trade or "",
             "active": e.active, "terminated_on": e.terminated_on,
             "company": e.company, "pay_type": e.pay_type,
             "total_salary": 0, "basic_salary": 0} for e in rows]


def norm_emp_no(code):
    """A worker's code as it is kept: capitals, no spaces. "f- 771",
    "F - 771" and "F-771 " are all F-771 - typed with a stray space, the
    same man was once put on the books twice and paid twice."""
    return re.sub(r"\s+", "", str(code or "")).upper()


def find_by_code(db, code):
    """The worker with this code - exactly, or the same code typed with
    spaces or in small letters."""
    code = str(code or "").strip()
    e = db.query(models.Employee).filter(models.Employee.emp_no == code).first()
    if e:
        return e
    n = norm_emp_no(code)
    return next((x for x in db.query(models.Employee).all() if norm_emp_no(x.emp_no) == n), None)


@app.post("/employees", response_model=schemas.EmployeeOut)
def upsert_employee(emp: schemas.EmployeeIn, db: Session = Depends(get_db),
                     user: models.User = Depends(require_screen("masterdata"))):
    # Worker names and trades are kept exactly as typed. The office
    # enters them in capitals on purpose, so they print large and clear
    # on the cards - only stray spaces are trimmed.
    emp.name = (emp.name or "").strip()
    emp.trade = (emp.trade or "").strip()
    emp.pay_type = "fixed" if (emp.pay_type or "").strip().lower() == "fixed" else "daily"
    existing = find_by_code(db, emp.emp_no)
    emp.emp_no = existing.emp_no if existing else norm_emp_no(emp.emp_no)
    if not emp.emp_no:
        raise HTTPException(status_code=400, detail="A worker number is needed.")
    _refuse_if_staff(existing)
    was = ((existing.terminated_on, round(existing.basic_salary or 0, 2), round(existing.total_salary or 0, 2))
           if existing else None)
    if existing:
        # A rate change is kept as history, so it shows on his staff file
        # and cycles before it keep the rate they were paid at.
        # The new rate starts with this cycle, or - an increment agreed
        # late - with the last one; cycles before it keep the old rate.
        cs, _, _ = pcyc.cycle_bounds_for(_dubai_today())
        start = pcyc.cycle_bounds_for(cs - timedelta(days=1))[0] if emp.rate_from == "previous" else cs
        _record_labour_rate(db, existing, emp.basic_salary, emp.total_salary, start,
                            "Changed on Master Data" + (" (from last cycle)" if emp.rate_from == "previous" else ""), user.id)
        for field, value in emp.dict().items():
            if field == "rate_from":
                continue
            if field == "joined_on" and value is None:
                continue                          # not sent: keep the date on file
            setattr(existing, field, value)
    else:
        data = emp.dict()
        data.pop("rate_from", None)
        if not data.get("joined_on"):
            data["joined_on"] = _dubai_today()    # a new worker starts today unless a date is given
        existing = models.Employee(**data)
        db.add(existing)
    db.commit()
    db.refresh(existing)

    # Setting a leaving date rewrites the days after it. Somebody marked
    # Present for the whole month, then found to have left on the 8th,
    # would otherwise keep being paid for a month he did not work - the
    # figure only corrects itself if the days themselves do. Days up to
    # and including his last day are left exactly as they were.
    if existing.terminated_on:
        after = (db.query(models.DailyRow)
                   .filter(models.DailyRow.emp_no == existing.emp_no,
                           models.DailyRow.full_date > existing.terminated_on)
                   .all())
        for r in after:
            r.am = r.pm = "Terminated"
            r.site = ""
            r.engineer = ""
            r.ot = 0
            r.bh = 0
        if after:
            db.commit()
            log_action(db, user.id, "terminate_employee",
                       f"{existing.emp_no} left {existing.terminated_on}, "
                       f"{len(after)} day(s) after it marked Terminated")

    # Salary figures live on the Employee record but are copied into every
    # EmployeeSummary when it's calculated, so editing Total/Basic Salary
    # has to recalculate this worker's existing summaries - otherwise the
    # cards, reports and payroll totals keep showing the OLD salary
    # indefinitely, with no indication they're stale.
    for (cycle,) in db.query(models.EmployeeSummary.month_year).filter(
        models.EmployeeSummary.emp_no == existing.emp_no
    ).distinct().all():
        services.recalculate_summary(db, existing, cycle)

    # A leaving date entered after the next cycle's attendance had begun
    # leaves him an empty card in a cycle he was never employed in - an
    # extra zero line on those salary cards. Such a card goes; one with
    # any pay or any addition/deduction on it is kept, whatever it says.
    if existing.terminated_on:
        dropped = []
        for sm in db.query(models.EmployeeSummary).filter(models.EmployeeSummary.emp_no == existing.emp_no).all():
            try:
                c_start = pcyc.cycle_bounds_for(datetime.strptime(f"25 {sm.month_year}", "%d %B %Y").date())[0]
            except ValueError:
                continue
            if c_start > existing.terminated_on and not (sm.final_salary or 0) and not sm.adjustments \
                    and not (sm.present_days or 0) and not (sm.ot_hours or 0) and not (sm.bh_hours or 0):
                dropped.append(sm.month_year)
                db.delete(sm)
        if dropped:
            db.commit()
            log_action(db, user.id, "terminate_employee",
                       f"{existing.emp_no}: empty card removed for {', '.join(dropped)} (after his leaving date)")

    log_action(db, user.id, "save_employee", f"{emp.emp_no} - {emp.name}")
    if was:
        try:
            if was[0] and not existing.terminated_on:
                watch.alert(db, models, user, "rejoined", "Leaver brought back (leaving date removed)",
                            f"{existing.emp_no} {existing.name}, had left {was[0]:%d/%m/%Y}")
            now = (round(existing.basic_salary or 0, 2), round(existing.total_salary or 0, 2))
            if now != was[1:]:
                watch.alert(db, models, user, "rate_changed", "Labour rate changed on Master Data",
                            f"{existing.emp_no} {existing.name}: basic {was[1]:,.2f} -> {now[0]:,.2f}, "
                            f"salary {was[2]:,.2f} -> {now[1]:,.2f}")
        except Exception:
            db.rollback()
    return existing


@app.delete("/employees/{emp_no}")
def remove_employee(emp_no: str, purge: bool = False, db: Session = Depends(get_db),
                     user: models.User = Depends(require_screen("masterdata"))):
    """Remove a worker, in the way that suits what has happened to them.

    Someone who has worked has attendance and salary behind them, and
    deleting the record would tear a hole in months of payroll. That
    person is marked inactive instead: they leave the daily list and
    every report still adds up.

    A record created by mistake - a typo, a duplicate, someone who never
    started - has nothing behind it, and is genuinely deleted.

    purge=true forces a real delete along with that person's history,
    for a duplicate that was already marked and paid against. It says
    what it is destroying before it does it.
    """
    emp = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")
    _refuse_if_staff(emp)

    rows = db.query(models.DailyRow).filter(models.DailyRow.emp_no == emp_no).count()
    sums = db.query(models.EmployeeSummary).filter(models.EmployeeSummary.emp_no == emp_no).count()
    sum_ids = [s.id for s in db.query(models.EmployeeSummary)
                                .filter(models.EmployeeSummary.emp_no == emp_no).all()]
    adjs = (db.query(models.SalaryAdjustment)
              .filter(models.SalaryAdjustment.summary_id.in_(sum_ids)).count() if sum_ids else 0)
    history = rows + sums + adjs

    if history and not purge:
        emp.active = False
        db.commit()
        log_action(db, user.id, "deactivate_employee", f"{emp_no} ({rows} attendance day(s))")
        return {"ok": True, "action": "deactivated", "attendance_days": rows,
                "adjustments": adjs,
                "detail": f"{emp.name} has {rows} day(s) of attendance behind them, so the record is "
                          f"kept and marked inactive. They no longer appear in the daily list."}

    if purge and history:
        db.query(models.DailyRow).filter(models.DailyRow.emp_no == emp_no).delete(synchronize_session=False)
        if sum_ids:
            (db.query(models.SalaryAdjustment)
               .filter(models.SalaryAdjustment.summary_id.in_(sum_ids))
               .delete(synchronize_session=False))
        (db.query(models.EmployeeSummary)
           .filter(models.EmployeeSummary.emp_no == emp_no).delete(synchronize_session=False))
    db.delete(emp)
    db.commit()
    log_action(db, user.id, "delete_employee", f"{emp_no} ({history} record(s) removed)")
    return {"ok": True, "action": "deleted", "removed_history": history,
            "detail": f"{emp.name} removed." + (f" {history} record(s) went with them." if history else "")}


EMPLOYEE_TEMPLATE_HEADERS = ["Emp No", "Name", "Trade", "Company", "Pay Type", "Total Salary", "Basic Salary"]


@app.get("/employees/template")
def download_employee_template(token: str, db: Session = Depends(get_db)):
    """Blank spreadsheet with the exact columns /employees/import expects,
    so staff can fill it in offline and bring it back."""
    auth.get_download_user_from_token(token, db)
    wb = Workbook()
    ws = wb.active
    ws.title = "Employees"
    for i, h in enumerate(EMPLOYEE_TEMPLATE_HEADERS, start=1):
        c = ws.cell(row=1, column=i, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="C0392B")
        ws.column_dimensions[get_column_letter(i)].width = 18
    ws.append(["D-99", "SAMPLE WORKER", "DRIVER", "Infinia", "Fixed", 2000, 900])
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    # No logo band on a template: it inserts rows at the top, which
    # pushed the column headings off row 1 - so the file this screen
    # hands out was refused by the import that sent people to it.
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=Infinia_Employee_Template.xlsx"},
    )


@app.get("/employees/export")
def export_employees(token: str, db: Session = Depends(get_db)):
    """
    Every active employee's master data, in the exact same column
    format /employees/import expects - export this, edit it, and
    re-import it straight back in without reshaping anything.
    """
    auth.get_download_user_from_token(token, db)
    employees = _labour(db.query(models.Employee)).filter(models.Employee.active == True).order_by(models.Employee.emp_no).all()  # noqa: E712
    wb = Workbook()
    ws = wb.active
    ws.title = "Employees"
    for i, h in enumerate(EMPLOYEE_TEMPLATE_HEADERS, start=1):
        c = ws.cell(row=1, column=i, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="C0392B")
        ws.column_dimensions[get_column_letter(i)].width = 18
    for emp in employees:
        ws.append([emp.emp_no, emp.name, emp.trade, emp.company or "Infinia",
                  "Fixed" if (emp.pay_type or "daily") == "fixed" else "Daily",
                  emp.total_salary, emp.basic_salary])
    buf = io.BytesIO()
    for _ws in wb.worksheets:
        export_web._excel_logo_header(_ws)
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=Infinia_Employee_Export.xlsx"},
    )


def _company_from_cell(db, cell: str) -> str:
    """The company a sheet names, matched to the companies on file by
    short name or full name (case and hyphens ignored); 'Prime' is Prime
    Infinia; anything unknown is Infinia."""
    key = (cell or "").strip().lower().replace("-", " ")
    if not key:
        return "Infinia"
    if key == "prime":
        key = "prime infinia"
    for c in db.query(models.Company).all():
        for n in (c.short_name, c.name):
            if n and n.strip().lower().replace("-", " ") == key:
                return c.short_name or c.name
    return "Infinia"


@app.post("/employees/import")
async def import_employees(file: UploadFile = File(...), mode: str = Form("add_only"),
                            duplicate_handling: str = Form("skip"),
                            db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """
    Bulk create from the filled-in template, with explicit control over
    two independent choices instead of always silently updating:

    mode: 'add_only' leaves every existing employee alone; 'replace'
    deactivates any active employee whose Emp No isn't in this file
    (soft-delete via the same 'active' flag the rest of the app uses -
    never a hard delete, since that would break their historical
    DailyRow/EmployeeSummary records).

    duplicate_handling: what to do when a row's Emp No already exists -
    'skip' leaves the existing record untouched, 'update' overwrites it
    with the file's data, 'add_new' creates a second, separate record
    under a modified Emp No (e.g. "D-01 (1)") so both exist side by side.
    """
    contents = await file.read()
    try:
        wb = load_workbook(io.BytesIO(contents), data_only=True)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read that file - please upload the .xlsx template.")
    ws = wb.active

    header_row = [str(c.value).strip() if c.value else "" for c in ws[1]]
    expected = {h.lower(): i for i, h in enumerate(header_row)}
    required = ["emp no", "name"]
    if not all(r in expected for r in required):
        raise HTTPException(status_code=400, detail="Missing required columns 'Emp No' and 'Name' - please use the template.")

    def unique_suffixed_emp_no(base_emp_no):
        n = 1
        while True:
            candidate = f"{base_emp_no} ({n})"
            if not db.query(models.Employee).filter(models.Employee.emp_no == candidate).first():
                return candidate
            n += 1

    created, updated, skipped, added_as_new, errors = 0, 0, 0, 0, []
    updated_emp_nos = set()
    file_emp_nos = set()
    for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not row or all(v is None or str(v).strip() == "" for v in row):
            continue

        def get(col_name, default=""):
            idx = expected.get(col_name)
            if idx is None or idx >= len(row):
                return default
            val = row[idx]
            return val if val is not None else default

        emp_no = norm_emp_no(get("emp no"))
        name = str(get("name")).strip()
        if not emp_no or not name:
            errors.append(f"Row {row_idx}: missing Emp No or Name, skipped.")
            continue
        try:
            total_salary = float(get("total salary", 0) or 0)
            basic_salary = float(get("basic salary", 0) or 0)
        except (TypeError, ValueError):
            errors.append(f"Row {row_idx} ({emp_no}): Total/Basic Salary must be numbers, skipped.")
            continue
        trade = str(get("trade", "")).strip()
        # A blank Company cell means "not stated", not "make this
        # Infinia" - a sheet exported before this column existed, or
        # one where nobody filled it in for every row, must not silently
        # overwrite a Prime Infinia worker back to Infinia on re-import.
        # A cell that DOES say something is treated as a deliberate
        # choice and is honoured exactly.
        company_cell = str(get("company", "") or "").strip()
        company_stated = bool(company_cell)
        company = _company_from_cell(db, company_cell)
        # Pay Type follows the same rule: blank means not stated, so a
        # sheet without the column cannot turn a foreman back into a
        # day labourer on re-import.
        pay_cell = str(get("pay type", "") or "").strip()
        pay_stated = bool(pay_cell)
        pay_type = "fixed" if pay_cell.lower() in ("fixed", "fixed monthly", "monthly") else "daily"
        file_emp_nos.add(emp_no)

        existing = find_by_code(db, emp_no)
        if existing is not None:
            emp_no = existing.emp_no
        if existing is not None and existing.staff:
            errors.append(f"{emp_no}: office staff ({existing.name}) - left alone; "
                          "change them under HR & Payroll.")
            continue
        if existing:
            if duplicate_handling == "skip":
                skipped += 1
            elif duplicate_handling == "add_new":
                new_emp_no = unique_suffixed_emp_no(emp_no)
                db.add(models.Employee(emp_no=new_emp_no, name=name, trade=trade, company=company, pay_type=pay_type,
                                        total_salary=total_salary, basic_salary=basic_salary, active=True))
                added_as_new += 1
            else:  # update
                existing.name, existing.trade = name, trade
                if company_stated:
                    existing.company = company
                if pay_stated:
                    existing.pay_type = pay_type
                # A new rate from the sheet goes into his rate history, which
                # is what the card pays from - otherwise it would be ignored.
                _record_labour_rate(db, existing, basic_salary, total_salary,
                                    pcyc.cycle_bounds_for(_dubai_today())[0], "Changed by Master Data import", user.id)
                existing.total_salary, existing.basic_salary = total_salary, basic_salary
                existing.active = True
                updated += 1
                updated_emp_nos.add(emp_no)
        else:
            db.add(models.Employee(emp_no=emp_no, name=name, trade=trade, company=company, pay_type=pay_type,
                                    total_salary=total_salary, basic_salary=basic_salary, active=True))
            created += 1

    deactivated = 0
    if mode == "replace":
        active_not_in_file = (
            _labour(db.query(models.Employee))
            .filter(models.Employee.active == True, ~models.Employee.emp_no.in_(file_emp_nos))  # noqa: E712
            .all()
        )
        for emp in active_not_in_file:
            emp.active = False
            deactivated += 1

    db.commit()

    # Any employee whose salary figures were just overwritten needs their
    # existing summaries recalculated, same reason as upsert_employee -
    # otherwise cards and reports keep showing the pre-import salary.
    for emp_no in updated_emp_nos:
        emp_obj = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
        if not emp_obj:
            continue
        for (cycle,) in db.query(models.EmployeeSummary.month_year).filter(
            models.EmployeeSummary.emp_no == emp_no
        ).distinct().all():
            services.recalculate_summary(db, emp_obj, cycle)

    log_action(db, user.id, "import_employees",
               f"{created} created, {updated} updated, {skipped} skipped, "
               f"{added_as_new} added as new, {deactivated} deactivated, {len(errors)} errors")
    return {"created": created, "updated": updated, "skipped": skipped,
            "added_as_new": added_as_new, "deactivated": deactivated, "errors": errors}


# ---------------------------------------------------------------------
# MASTER DATA - Sites / Engineers
# ---------------------------------------------------------------------
@app.get("/sites", response_model=list[schemas.SiteOut])
def list_sites(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    return db.query(models.Site).filter(models.Site.active == True).order_by(models.Site.code).all()  # noqa: E712


@app.post("/sites", response_model=schemas.SiteOut)
def add_site(site: schemas.SiteIn, db: Session = Depends(get_db), user: models.User = Depends(require_any_screen("masterdata", "attendance"))):
    existing = db.query(models.Site).filter(models.Site.code == site.code).first()
    if existing:
        # Saving an existing site used to set nothing but active, so the
        # plot number and the engineer could never be corrected once
        # entered. Anything given is kept; anything left blank is left
        # alone, so a half-filled form cannot wipe what is on record.
        for field in ("plot_no", "project_name", "incharge", "incharge_mobile",
                      "address", "map_url"):
            v = (getattr(site, field, "") or "").strip()
            if v:
                setattr(existing, field, v)
        existing.active = True
        db.commit()
        db.refresh(existing)
        return existing
    new_site = models.Site(**site.dict())
    db.add(new_site)
    db.commit()
    db.refresh(new_site)
    return new_site


@app.put("/sites/{site_id}", response_model=schemas.SiteOut)
def rename_site(site_id: int, site: schemas.SiteIn, db: Session = Depends(get_db),
                 user: models.User = Depends(require_any_screen("masterdata", "attendance"))):
    existing = db.query(models.Site).filter(models.Site.id == site_id).first()
    if not existing:
        raise HTTPException(status_code=404, detail="Site not found")
    existing.code = site.code
    db.commit()
    db.refresh(existing)
    log_action(db, user.id, "rename_site", f"#{site_id} -> {site.code}")
    return existing


@app.delete("/sites/{site_id}")
def remove_site(site_id: int, db: Session = Depends(get_db), user: models.User = Depends(require_any_screen("masterdata", "attendance"))):
    existing = db.query(models.Site).filter(models.Site.id == site_id).first()
    if not existing:
        raise HTTPException(status_code=404, detail="Site not found")
    existing.active = False
    db.commit()
    log_action(db, user.id, "remove_site", existing.code)
    return {"ok": True}


@app.get("/engineers", response_model=list[schemas.EngineerOut])
def list_engineers(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    return db.query(models.Engineer).filter(models.Engineer.active == True).order_by(models.Engineer.name).all()  # noqa: E712


@app.post("/engineers", response_model=schemas.EngineerOut)
def add_engineer(eng: schemas.EngineerIn, db: Session = Depends(get_db),
                  user: models.User = Depends(require_any_screen("masterdata", "attendance"))):
    existing = db.query(models.Engineer).filter(models.Engineer.name == eng.name).first()
    if existing:
        # A number given now is kept; a blank one leaves what is on
        # record, so saving a name again cannot wipe his mobile.
        if (eng.mobile or "").strip():
            existing.mobile = eng.mobile.strip()
        existing.active = True
        db.commit()
        db.refresh(existing)
        return existing
    new_eng = models.Engineer(**eng.dict())
    db.add(new_eng)
    db.commit()
    db.refresh(new_eng)
    return new_eng


@app.put("/engineers/{engineer_id}", response_model=schemas.EngineerOut)
def rename_engineer(engineer_id: int, eng: schemas.EngineerIn, db: Session = Depends(get_db),
                     user: models.User = Depends(require_any_screen("masterdata", "attendance"))):
    existing = db.query(models.Engineer).filter(models.Engineer.id == engineer_id).first()
    if not existing:
        raise HTTPException(status_code=404, detail="Engineer not found")
    existing.name = eng.name
    db.commit()
    db.refresh(existing)
    log_action(db, user.id, "rename_engineer", f"#{engineer_id} -> {eng.name}")
    return existing


@app.delete("/engineers/{engineer_id}")
def remove_engineer(engineer_id: int, db: Session = Depends(get_db), user: models.User = Depends(require_any_screen("masterdata", "attendance"))):
    existing = db.query(models.Engineer).filter(models.Engineer.id == engineer_id).first()
    if not existing:
        raise HTTPException(status_code=404, detail="Engineer not found")
    existing.active = False
    db.commit()
    log_action(db, user.id, "remove_engineer", existing.name)
    return {"ok": True}


# ---------------------------------------------------------------------
# DAILY ATTENDANCE
# ---------------------------------------------------------------------
@app.get("/attendance/last-sites/{target_date}")
def last_sites_before(target_date: str, db: Session = Depends(get_db),
                       user: models.User = Depends(require_screen("attendance"))):
    """Each worker's site and engineer from his last day at a site before
    the given date, looking back two weeks. The attendance screen uses
    this to fill Sunday and Holiday rows the moment the status is
    picked, from the last day actually worked - not just from
    yesterday, which is blank when yesterday was Absent.

    Declared before /attendance/{target_date}, or 'last-sites' would be
    read as a date."""
    try:
        target = date.fromisoformat(target_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date.")
    # Last day at a site, for filling site and engineer.
    sited = (db.query(models.DailyRow)
               .filter(models.DailyRow.full_date < target,
                       models.DailyRow.full_date >= target - timedelta(days=14),
                       models.DailyRow.site.isnot(None), models.DailyRow.site != "")
               .order_by(models.DailyRow.emp_no, models.DailyRow.full_date.desc())
               .all())
    out = {}
    for r in sited:
        if r.emp_no not in out:          # first seen is the latest, by the ordering
            out[r.emp_no] = {"site": r.site, "engineer": r.engineer or "", "on": r.full_date.isoformat()}

    # The most recent day marked at all, whatever the status. A man on
    # Leave stays on Leave until somebody marks him back - he is away,
    # and every day of his absence has to be recorded, not left blank
    # for the office to chase.
    latest = (db.query(models.DailyRow)
                .filter(models.DailyRow.full_date < target,
                        models.DailyRow.full_date >= target - timedelta(days=30))
                .order_by(models.DailyRow.emp_no, models.DailyRow.full_date.desc())
                .all())
    seen = set()
    for r in latest:
        if r.emp_no in seen:
            continue
        seen.add(r.emp_no)
        entry = out.setdefault(r.emp_no, {"site": "", "engineer": "", "on": r.full_date.isoformat()})
        entry["last_am"] = r.am or ""
        entry["last_pm"] = r.pm or ""
        entry["last_on"] = r.full_date.isoformat()
    return out


@app.get("/attendance/{target_date}", response_model=list[schemas.DailyRowOut])
def get_attendance_for_date(target_date: date, db: Session = Depends(get_db),
                             user: models.User = Depends(auth.get_current_user)):
    return db.query(models.DailyRow).filter(models.DailyRow.full_date == target_date).all()


@app.delete("/attendance/{target_date}")
def clear_attendance_for_date(target_date: date, db: Session = Depends(get_db),
                               user: models.User = Depends(require_screen("attendance"))):
    """
    Deletes every worker's attendance row for one specific date - the
    'Clear Day' button's confirmed action. Admin-only, since this wipes
    every worker's entry for the day at once, not just one row.
    """
    count = (
        db.query(models.DailyRow)
        .filter(models.DailyRow.full_date == target_date)
        .delete(synchronize_session=False)
    )
    db.commit()
    log_action(db, user.id, "clear_day", f"{target_date}: {count} row(s) deleted")
    return {"deleted": count}


@app.get("/attendance/completion/{month_year}")
def get_completion_status(month_year: str, mode: str = "cycle",
                           db: Session = Depends(get_db),
                           user: models.User = Depends(auth.get_current_user)):
    """
    Per-day completion status for the calendar: a day is 'complete' when
    every currently-active employee has a saved attendance row for it
    (green = complete, red = incomplete).

    mode="cycle"    - the payroll cycle, 26th of the previous month to
                      the 25th of this one. Used where the view must
                      line up with payroll.
    mode="calendar" - the plain calendar month, 1st to last day. Used by
                      the dashboard/attendance calendars, because a
                      normal month is what people actually recognise
                      when scanning for a date.
    """
    from datetime import datetime as dt, timedelta as td
    import calendar as _cal
    try:
        parsed = dt.strptime(f"25 {month_year}", "%d %B %Y").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="month_year must look like 'August 2026'.")
    if mode == "calendar":
        cycle_start = parsed.replace(day=1)
        last = _cal.monthrange(parsed.year, parsed.month)[1]
        cycle_end = parsed.replace(day=last)
    else:
        cycle_start, cycle_end, _ = pcyc.cycle_bounds_for(parsed)

    # Expected on a day = the workers on that day's grid: active, and on
    # the books in that day's pay cycle (employed_during) - the same rule
    # the attendance screen uses. Counting every active worker left a day
    # red for ever when one of them had a leaving date before the cycle
    # began: he is not on the grid, so he could never be marked.
    active = _labour(db.query(models.Employee)).filter(models.Employee.active == True).all()  # noqa: E712
    total_active = len(active)
    def expected_on(day):
        return {e.emp_no for e in active if on_books_on(e, day)}
    rows = db.query(models.DailyRow.full_date, models.DailyRow.emp_no).filter(
        and_(models.DailyRow.full_date >= cycle_start, models.DailyRow.full_date <= cycle_end,
             or_(models.DailyRow.am != "", models.DailyRow.pm != ""))
        # excludes rows that exist only because auto_fill_sunday_from_saturday
        # pre-filled Site/Engineer with A.M/P.M still blank - those aren't
        # "marked" yet, so they must not count toward the day being complete
    ).all()
    counts_by_date = {}
    for full_date, emp_no in rows:
        counts_by_date.setdefault(full_date, set()).add(emp_no)

    days = []
    d = cycle_start
    while d <= cycle_end:
        want = expected_on(d)
        entered = len(counts_by_date.get(d, set()) & want)
        days.append({"date": d.isoformat(), "entered": entered, "total": len(want),
                      "complete": len(want) > 0 and entered >= len(want)})
        d += td(days=1)
    return {"cycle_start": cycle_start.isoformat(), "cycle_end": cycle_end.isoformat(),
            "total_active": total_active, "days": days}


@app.post("/attendance/save")
def save_attendance(payload: schemas.BulkSaveRequest, db: Session = Depends(get_db),
                     user: models.User = Depends(require_screen("attendance"))):
    """
    Same validation and Holiday-previous-day rules as the desktop app's
    save_all(): every row is validated BEFORE anything is written, a
    row cleared back to fully blank (no A.M/P.M and no Site) deletes
    any existing saved entry instead of being silently skipped, and
    Holiday specifically requires Site/Engineer to come from that
    worker's own saved entry the day before - blocked with the exact
    missing date if that isn't there.

    A row with blank A.M/P.M but a real Site (an auto-filled Sunday
    placeholder, or staff editing just the Site before marking
    A.M/P.M) is kept rather than deleted - every save resubmits ALL
    workers for the date, so treating that the same as a genuine clear
    would silently wipe out every other worker's still-unmarked
    placeholder too.
    """
    errors = []
    blocked = []
    to_process = []

    today = _dubai_today()
    for row_in in payload.rows:
        # Attendance can't be recorded for a day that hasn't happened yet.
        # Without this the app accepted any date at all - a save for
        # 25 December went through months early - and those future days
        # count as worked in the payroll totals, inflating salaries.
        if row_in.full_date > today:
            errors.append(f"{row_in.emp_no}: {row_in.full_date:%d/%m/%Y} is in the future - attendance can only be entered up to today.")
            continue

        employee = db.query(models.Employee).filter(models.Employee.emp_no == row_in.emp_no).first()
        if not employee:
            errors.append(f"{row_in.emp_no}: employee not found.")
            continue

        am, pm = (row_in.am or "").strip(), (row_in.pm or "").strip()
        site_val = (row_in.site or "").strip()
        if not am and not pm:
            if not site_val:
                # Genuinely blank - delete any existing saved entry for this day.
                services.delete_daily_row_if_blank(db, row_in.emp_no, row_in.full_date)
                to_process.append((employee, None))
            else:
                # Blank A.M/P.M but a real Site - an auto-filled placeholder
                # (Saturday -> Sunday) staff hasn't marked yet, or staff
                # editing just the Site before marking A.M/P.M. Every save
                # resubmits ALL workers for the date, so treating this the
                # same as a genuine clear would silently wipe out every
                # other worker's still-unmarked placeholder too - keep/
                # update it instead, skip full validation since it isn't
                # a real attendance entry yet.
                row_in.am, row_in.pm = "", ""
                to_process.append((employee, row_in))
            continue

        # He left. Nothing after that date is a working day, however it
        # arrives - a Sunday prefill, a bulk apply, an import, or a
        # stale page open since before he was marked. The company's own
        # leaving date decides, not what was sent.
        if employee.terminated_on and row_in.full_date > employee.terminated_on:
            am = pm = "Terminated"
            row_in.am = row_in.pm = "Terminated"
            row_in.site = row_in.engineer = ""
            row_in.ot = 0
            row_in.bh = 0
            row_in.comments = (row_in.comments or "")

        site, engineer = row_in.site, row_in.engineer
        # Holiday is paid whether or not a site is known, so a missing
        # site is a convenience gap, not a reason to refuse the day off.
        # A worker with no site anywhere on record - never worked, or
        # every day so far was Absent - saves with Holiday and no site,
        # exactly as marking him Absent or Leave already would.
        if (am in ("Holiday", "Sunday") or pm in ("Holiday", "Sunday")) and not (str(site).strip()):
            prev = services.get_previous_day_site_engineer(db, row_in.emp_no, row_in.full_date)
            if prev is not None:
                site, engineer = prev
                row_in.site, row_in.engineer = site, engineer

        problems = services.validate_row(am, pm, site, engineer, row_in.bh, row_in.comments, row_in.ot)
        if problems:
            errors.append(f"{row_in.emp_no}: " + "; ".join(problems))
            continue

        to_process.append((employee, row_in))

    if errors:
        raise HTTPException(status_code=400, detail={"errors": errors})

    touched_cycles = set()
    for employee, row_in in to_process:
        # Nothing is marked for a man after his leaving date - a whole-grid
        # Sunday or holiday included. The day is stored as Terminated.
        if row_in is not None and employee.terminated_on and row_in.full_date > employee.terminated_on:
            row_in.am = row_in.pm = "Terminated"
            row_in.site = row_in.engineer = ""
            row_in.ot = row_in.bh = 0
        if row_in is not None:
            saved_row = services.upsert_daily_row(db, employee, row_in)
            services.auto_fill_sunday_from_saturday(db, employee, saved_row)
            _, _, month_year = pcyc.cycle_bounds_for(row_in.full_date)
        else:
            # a delete - recalc using whatever cycle the deleted date was in
            if payload.rows:
                _, _, month_year = pcyc.cycle_bounds_for(payload.rows[0].full_date)
            else:
                continue
        touched_cycles.add((employee.emp_no, month_year))

    for emp_no, month_year in touched_cycles:
        employee = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
        services.recalculate_summary(db, employee, month_year)
        # leave at the end of a cycle runs on into the next one (services.leave_runs_on): its card follows
        try:
            ce = pcyc.cycle_end_of(month_year)
            if ce:
                _, _, nxt = pcyc.cycle_bounds_for(ce + timedelta(days=1))
                if db.query(models.EmployeeSummary).filter(models.EmployeeSummary.emp_no == emp_no,
                                                           models.EmployeeSummary.month_year == nxt).first():
                    services.recalculate_summary(db, employee, nxt)
        except Exception as ex:
            print("next cycle recalc:", ex)
    marked_left = _leaving_from_attendance(db, {e for e, _ in touched_cycles}, user.id)
    if marked_left:
        _enforce_terminations(db)
        for no in {x.split(" ")[0] for x in marked_left}:
            w = db.query(models.Employee).filter(models.Employee.emp_no == no).first()
            for (cyc,) in db.query(models.EmployeeSummary.month_year).filter(models.EmployeeSummary.emp_no == no).distinct().all():
                services.recalculate_summary(db, w, cyc)
        drop_leaver_cards(db)
    for month_year in {m for _, m in touched_cycles}:
        drop_leaver_cards(db, month_year)

    saved_count = len([r for e, r in to_process if r is not None])
    if saved_count or blocked:
        the_date = payload.rows[0].full_date if payload.rows else ""
        log_action(db, user.id, "save_attendance", f"{the_date}: {saved_count} worker(s)")
        try:
            d = the_date if isinstance(the_date, date) else _as_date(the_date)
            if d and saved_count:
                _, c_end, label = pcyc.cycle_bounds_for(d)
                if (_dubai_today() - c_end).days > 5:
                    watch.alert(db, models, user, "attendance_past", f"Attendance changed in a past cycle ({label})",
                                f"{d:%d/%m/%Y}: {saved_count} worker(s) saved, cycle ended {c_end:%d/%m/%Y}")
        except Exception:
            db.rollback()

    return {"saved": saved_count, "blocked": blocked}


# ---------------------------------------------------------------------
# EMPLOYEE SUMMARIES / SALARY ADJUSTMENTS
# ---------------------------------------------------------------------
@app.get("/summaries/{month_year}", response_model=list[schemas.EmployeeSummaryOut])
def list_summaries(month_year: str, as_of: str = None, db: Session = Depends(get_db),
                    user: models.User = Depends(auth.get_current_user)):
    """
    as_of (optional, YYYY-MM-DD): limits the Site column to that
    worker's most recent site on or before this date, instead of the
    latest site in the whole cycle - lets Reports answer 'who was
    where as of a given date', not just 'as of cycle end'.
    """
    drop_leaver_cards(db, month_year)
    summaries = (
        db.query(models.EmployeeSummary)
        .options(joinedload(models.EmployeeSummary.adjustments))
        .filter(models.EmployeeSummary.month_year == month_year)
        .order_by(models.EmployeeSummary.emp_no)
        .all()
    )
    # Site isn't a stored summary field - a worker can be at a different
    # site each day - so this picks their single MOST RECENT site in
    # the cycle (optionally as of a given date), not a list of every
    # site they were ever at.
    query = db.query(models.DailyRow.emp_no, models.DailyRow.site, models.DailyRow.full_date).filter(
        models.DailyRow.month_year == month_year, models.DailyRow.site != ""
    )
    if as_of:
        try:
            as_of_date = date.fromisoformat(as_of)
            query = query.filter(models.DailyRow.full_date <= as_of_date)
        except ValueError:
            pass
    latest_site_by_emp = {}
    for emp_no, site, full_date in query.all():
        if not site:
            continue
        current = latest_site_by_emp.get(emp_no)
        if current is None or full_date > current[1]:
            latest_site_by_emp[emp_no] = (site, full_date)

    out = []
    for s in summaries:
        item = schemas.EmployeeSummaryOut.from_orm(s)
        latest = latest_site_by_emp.get(s.emp_no)
        item.sites = latest[0] if latest else ""
        out.append(item)
    return out


@app.get("/summaries/{month_year}/full-cycle")
def get_full_cycle(month_year: str, db: Session = Depends(get_db),
                   user: models.User = Depends(auth.get_current_user)):
    d = services.full_cycle_from(db, month_year)
    cs, ce, _ = pcyc.cycle_bounds_for(datetime.strptime(f"25 {month_year}", "%d %B %Y").date())
    today = _dubai_today()
    return {"on": bool(d), "from": d.isoformat() if d else "", "early": cs <= today < ce,
            "cycle_end": ce.isoformat()}


@app.post("/summaries/{month_year}/full-cycle")
def set_full_cycle(month_year: str, payload: dict = Body(...), db: Session = Depends(get_db),
                   user: models.User = Depends(require_screen("combine"))):
    """Pay the labour cycle before it ends: every card becomes the whole
    cycle's salary - the days still to come count as working days until
    attendance is marked on them. Undo puts the cards back to date."""
    try:
        cs, ce, _ = pcyc.cycle_bounds_for(datetime.strptime(f"25 {month_year}", "%d %B %Y").date())
    except ValueError:
        raise HTTPException(status_code=400, detail="Which cycle? Give it like \"October 2026\".")
    on = bool(payload.get("on", True))
    put_setting(db, services.full_cycle_key(month_year),
                max(_dubai_today(), cs).isoformat() if on else "")
    n = 0
    import paystatus as _ps
    paid_ids = {p.employee_id for p in db.query(models.PayPayment).filter(
        models.PayPayment.kind == "labour", models.PayPayment.month_year == month_year, models.PayPayment.void == False).all()  # noqa: E712
        if _ps.row_state(db, "labour", db.get(models.Employee, p.employee_id), month_year, 0)["locked"]}
    for e in db.query(models.Employee).filter(models.Employee.staff != True).all():  # noqa: E712
        if e.id in paid_ids:
            continue                        # paid already - his card is not repainted
        has = db.query(models.EmployeeSummary).filter(models.EmployeeSummary.emp_no == e.emp_no,
                                                      models.EmployeeSummary.month_year == month_year).first()
        if has or (on and e.active and employed_during(e, cs, ce)):
            services.recalculate_summary(db, e, month_year); n += 1
    log_action(db, user.id, "labour_full_cycle", f"{month_year}: {'full salary' if on else 'back to date'} ({n} cards)")
    return {"ok": True, "on": on, "cards": n}


@app.get("/summaries/{month_year}/by-site")
def summaries_by_site(month_year: str, date_from: str = None, date_to: str = None,
                       db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """
    Site project cost for the cycle, based on actual attendance - reuses
    reports.site_cost_center() directly, the same logic the desktop app
    uses. Each worker's cost per day at a site is their own daily rate
    (total_salary / 30) plus OT/BH at their own hourly rate, summed by
    site - so a worker who was at two sites contributes only their
    actual days at each, never their full salary twice. With no date
    range, uses every date on file for the cycle; with one, costs only
    that exact window.
    """
    daily_rows = _drop_after_leaving(db, db.query(models.DailyRow).filter(models.DailyRow.month_year == month_year).all())
    summaries2 = db.query(models.EmployeeSummary).filter(models.EmployeeSummary.month_year == month_year).all()
    filters = {}
    if date_from:
        filters["date_from"] = datetime.strptime(date_from, "%Y-%m-%d").date()
    if date_to:
        filters["date_to"] = datetime.strptime(date_to, "%Y-%m-%d").date()
    result = rp.site_cost_center(daily_rows, summaries2, filters)
    return {"title": result.title, "note": result.note,
            "columns": [{"key": k, "label": label} for k, label in result.columns],
            "rows": result.rows, "totals": result.totals}


BUILDER_MEASURE_HINTS = {
    "worker_count": "How many distinct workers were at this group at least once - each worker only counts once, no matter how many days.",
    "record_count": "Total worker-days combined - 5 workers present 3 days each = 15 man-days.",
    "final_salary_cost": "Each worker's own daily rate, apportioned across every paid day in this group's window.",
    "ot_amount": "Each row's OT hours valued at that worker's own hourly rate (their monthly salary / 30 / 8).",
    "bh_amount": "Each row's BH hours valued at that worker's own hourly rate (their monthly salary / 30 / 8).",
    "adjustments": "Everything added or taken off by hand this cycle, signed and with its reason - \"+300 Site bonus\", \"-170 Parking fine\".",
    "total_salary": "The worker's monthly salary as entered in Master Data - basic plus fixed allowance. The same figure every cycle.",
    "total_salary_component": "The part of the salary earned for the days paid this cycle: paid days x (salary / 30). Final Salary = this + OT + BH - absence deduction.",
}


@app.get("/reports/builder-catalog")
def builder_catalog(user: models.User = Depends(auth.get_current_user)):
    """
    What's available to pick from in the Report Builder, for both data
    sources - dimensions (things to group by / show as labels, never
    summed) and measures (things summed per group). Site is just one
    dimension among several, same as the desktop app - not a separate
    mode.
    """
    def with_hints(d):
        return [{"key": k, "label": v, "hint": BUILDER_MEASURE_HINTS.get(k)} for k, v in d.items()]

    return {
        "summary": {
            "dimensions": [{"key": k, "label": v} for k, v in rp.BUILDER_SUMMARY_DIMENSIONS.items()],
            "measures": with_hints(rp.BUILDER_SUMMARY_MEASURES),
        },
        "daily": {
            "dimensions": [{"key": k, "label": v} for k, v in rp.BUILDER_DAILY_DIMENSIONS.items()],
            "measures": with_hints(rp.BUILDER_DAILY_MEASURES),
        },
    }


def _report_source_rows(db: Session, month_year: str, date_from: str, date_to: str):
    """
    Picks the rows a report runs over.

    When a date range is given it is used DIRECTLY against full_date, so
    a report can span several cycles or any arbitrary window - previously
    the query was pinned to a single month_year and the range could only
    narrow within it, making a two-cycle report impossible.

    With no range, it falls back to the whole selected cycle.

    Summaries are per-worker-per-cycle, so for a range they are pulled
    for every cycle the range touches; measures that come from summaries
    (e.g. Final Salary Cost) are apportioned by the daily rows that fall
    inside the window, which is what build_custom_report already does.
    """
    filters = {}
    if date_from or date_to:
        q = db.query(models.DailyRow)
        if date_from:
            d1 = datetime.strptime(date_from, "%Y-%m-%d").date()
            q = q.filter(models.DailyRow.full_date >= d1)
            filters["date_from"] = d1
        if date_to:
            d2 = datetime.strptime(date_to, "%Y-%m-%d").date()
            q = q.filter(models.DailyRow.full_date <= d2)
            filters["date_to"] = d2
        daily_rows = _with_day_sites(db, q.all())
        cycles = {r.month_year for r in daily_rows} or {month_year}
        summaries2 = (db.query(models.EmployeeSummary)
                        .filter(models.EmployeeSummary.month_year.in_(cycles)).all())
        return daily_rows, summaries2, filters

    daily_rows = _with_day_sites(db, db.query(models.DailyRow).filter(models.DailyRow.month_year == month_year).all())
    summaries2 = db.query(models.EmployeeSummary).filter(models.EmployeeSummary.month_year == month_year).all()
    return daily_rows, summaries2, filters


class _SitedDay:
    """A day as the reports read it: the stored row, with the site it is charged to."""
    __slots__ = ("_r", "site", "engineer")

    def __init__(self, r, site, engineer):
        self._r, self.site, self.engineer = r, site, engineer

    def __getattr__(self, k):
        return getattr(self._r, k)


def _drop_after_leaving(db, rows):
    """Attendance rows without the days after each man's leaving date - the days his card counts as Terminated."""
    if not rows:
        return rows
    left = dict(db.query(models.Employee.emp_no, models.Employee.terminated_on)
                  .filter(models.Employee.terminated_on.isnot(None),
                          models.Employee.emp_no.in_({r.emp_no for r in rows})).all())
    if not left:
        return rows
    return [r for r in rows if not (left.get(r.emp_no) and r.full_date and r.full_date > left[r.emp_no])]


def _with_day_sites(db, rows):
    """Every paid or unpaid day is charged to a site (Praveen, 28 Oct 2026: "even if it is leave or sick,
    I mark a site - so the cost can be allocated to the site itself").

    A day saved with its site keeps it. A day saved without one - sick, medical, leave, absent, a rest day -
    is charged to the site the same worker was at nearest before it in that cycle (or, at the start of a
    cycle, the first site after it; with no site in the cycle at all, his last site before it), instead of a "No site" line at the foot of the report. A day after a
    man's leaving date (Terminated) costs nothing and is left out. Only the report's copy changes;
    the attendance itself is never touched."""
    from collections import defaultdict
    # a day after he left is not part of any site's cost, nor a "no site" line
    rows = [r for r in rows if not ((r.am or "") == "Terminated" and (r.pm or "") == "Terminated" and not (r.site or "").strip())]
    # ... nor is a day after his leaving date that the sheet still shows worked (the leaving date entered after the
    # attendance, a final settlement say): his card counts it as Terminated and pays nothing for it
    # (services.card_rows), so the reports leave it out too - otherwise his card's pay was spread over days he
    # was not paid for and the site costs added up to more than the cards.
    rows = _drop_after_leaving(db, rows)
    blank = [r for r in rows if not (r.site or "").strip() and (r.am or "") != "Terminated"]
    if not blank:
        return rows
    keys = {(r.emp_no, r.month_year) for r in blank}
    emps, cycles = {k[0] for k in keys}, {k[1] for k in keys}
    known = defaultdict(list)            # (emp, cycle) -> [(date, site, engineer)] in date order
    for emp_no, cyc, d, site, eng in (db.query(models.DailyRow.emp_no, models.DailyRow.month_year, models.DailyRow.full_date,
                                                models.DailyRow.site, models.DailyRow.engineer)
                                         .filter(models.DailyRow.emp_no.in_(emps), models.DailyRow.month_year.in_(cycles),
                                                 models.DailyRow.site.isnot(None), models.DailyRow.site != "")
                                         .order_by(models.DailyRow.full_date).all()):
        if (emp_no, cyc) in keys and (site or "").strip():
            known[(emp_no, cyc)].append((d, site.strip(), eng or ""))
    out, far = [], {}
    for r in rows:
        if (r.site or "").strip() or (r.am or "") == "Terminated":
            out.append(r)
            continue
        days = known.get((r.emp_no, r.month_year)) or []
        before = [x for x in days if x[0] <= r.full_date]
        pick = before[-1] if before else (days[0] if days else None)
        if pick is None:
            # no site at all in this cycle yet (on leave or absent from its first day): his last site before it,
            # or failing that the first one after
            k = (r.emp_no, r.full_date)
            if k not in far:
                D = models.DailyRow
                x = (db.query(D.site, D.engineer).filter(D.emp_no == r.emp_no, D.full_date < r.full_date, D.site.isnot(None), D.site != "")
                       .order_by(D.full_date.desc()).first()
                     or db.query(D.site, D.engineer).filter(D.emp_no == r.emp_no, D.full_date > r.full_date, D.site.isnot(None), D.site != "")
                       .order_by(D.full_date).first())
                far[k] = (None, x[0].strip(), x[1] or "") if x and (x[0] or "").strip() else None
            pick = far[k]
        out.append(_SitedDay(r, pick[1], r.engineer or pick[2]) if pick else r)
    return out


def _only_emps(emp_nos, daily_rows, summaries):
    """The Report Builder's ticked employees (5 Nov 2026): the report - its rows, totals and every export - is made
    of these workers only. Empty = everyone."""
    keep = {x.strip() for x in (emp_nos or "").split(",") if x.strip()}
    if not keep:
        return daily_rows, summaries
    return [r for r in daily_rows if str(r.emp_no) in keep], [x for x in summaries if str(x.emp_no) in keep]


@app.get("/reports/custom")
def custom_report(month_year: str, data_source: str = "daily", dimensions: str = "", measures: str = "",
                   date_from: str = None, date_to: str = None, company: str = "", emp_nos: str = "",
                   db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """
    The Report Builder's own aggregation engine (reports.build_custom_report,
    the same one the desktop app used) - groups by whichever dimensions
    were picked and sums whichever measures were picked. No dimensions
    picked means one overall row; picking 'site' groups by site;
    picking 'emp_no'+'name' groups per worker - grouping is just a
    consequence of what's checked, not a separate toggle.

    data_source matters for accuracy: 'daily' uses each attendance row's
    OWN actual site/date/engineer (correct for a worker who was at
    different sites on different days). 'summary' is one row per worker
    per cycle, so a dimension like 'site' can only show that worker's
    single MOST FREQUENT site for the whole cycle - fine for a worker
    who stayed at one site, misleading for one who moved around, which
    is why 'daily' is the default here.
    """
    dims = [d for d in dimensions.split(",") if d]
    meas = [m for m in measures.split(",") if m]
    daily_rows, summaries2, filters = _report_source_rows(db, month_year, date_from, date_to)
    source = data_source if data_source in ("daily", "summary") else "daily"
    company_by_emp = {e.emp_no: (e.company or "Infinia") for e in db.query(models.Employee).all()}
    # Asking for one company narrows the report to that company's
    # workers, so Infinia and Prime Infinia can be reported separately.
    if company:
        keep = {n for n, c in company_by_emp.items() if c == company}
        daily_rows = [r for r in daily_rows if r.emp_no in keep]
        summaries2 = [s for s in summaries2 if s.emp_no in keep]
    daily_rows, summaries2 = _only_emps(emp_nos, daily_rows, summaries2)
    result = rp.build_custom_report(source, dims, meas, filters, daily_rows, summaries2, company_by_emp)
    return {"title": result.title + (f" - {company}" if company else ""), "note": result.note,
            "columns": [{"key": k, "label": label} for k, label in result.columns],
            "rows": result.rows, "totals": result.totals}


# ---------------------------------------------------------------------
# MONTHLY REPORT - the one report management sees every month end
# ---------------------------------------------------------------------
# The report itself is the report builder with a fixed set of columns,
# so nothing here stores figures: the builder recomputes them for
# whichever cycle is chosen, which is what makes a two-month-old report
# come back on request. What does need keeping is the notes typed
# beside it - the explanation a manager reads before the numbers - and
# those live against the cycle, so an old cycle comes back with the
# notes that went to management with it.
#
# Under /reports/, which nginx forwards. A new prefix would not be.
def _monthly_notes_key(month_year: str) -> str:
    return f"monthly_notes:{month_year.strip()}"


def _load_monthly_notes(db, month_year: str) -> dict:
    """{emp_no: note} for the cycle - empty when nothing was ever written."""
    row = db.query(models.Setting).filter(models.Setting.key == _monthly_notes_key(month_year)).first()
    if not row or not row.value:
        return {}
    try:
        data = json.loads(row.value)
    except Exception:
        return {}
    notes = data.get("notes") if isinstance(data, dict) else None
    return {k: v for k, v in (notes or {}).items() if isinstance(v, str) and v.strip()} \
        if isinstance(notes, dict) else {}


@app.get("/reports/monthly-notes/{month_year}")
def get_monthly_notes(month_year: str, db: Session = Depends(get_db),
                      user: models.User = Depends(require_screen("reports"))):
    return {"month_year": month_year, "notes": _load_monthly_notes(db, month_year)}


@app.post("/reports/monthly-notes/{month_year}")
def save_monthly_note(month_year: str, payload: dict = Body(...), db: Session = Depends(get_db),
                      user: models.User = Depends(require_screen("reports"))):
    """One worker's note for one cycle. Saved the moment the box is
    left, so it is one worker at a time; an empty note removes his line."""
    payload = payload or {}
    if isinstance(payload.get("notes"), dict):
        # The whole page at once, from the Save button: what is sent is
        # what is kept, so a box emptied on screen is emptied here too.
        notes = {str(k).strip(): str(v).strip() for k, v in payload["notes"].items()
                 if str(k).strip() and str(v or "").strip()}
        what = f"{len(notes)} note(s)"
    else:
        emp_no = str(payload.get("emp_no") or "").strip()
        if not emp_no:
            raise HTTPException(status_code=400, detail="Which worker is the note for?")
        note = str(payload.get("note") or "").strip()
        notes = _load_monthly_notes(db, month_year)
        if note:
            notes[emp_no] = note
        else:
            notes.pop(emp_no, None)
        what = f"{emp_no}: {note[:60]}" if note else f"{emp_no}: cleared"
    key = _monthly_notes_key(month_year)
    row = db.query(models.Setting).filter(models.Setting.key == key).first()
    value = json.dumps({"notes": notes, "saved_by": user.full_name or user.username,
                        "saved_on": _dubai_today().isoformat()})
    if row:
        row.value = value
    else:
        db.add(models.Setting(key=key, value=value))
    db.commit()
    log_action(db, user.id, "monthly_note", f"{month_year} {what}")
    return {"ok": True, "month_year": month_year, "notes": notes}


@app.get("/export/{month_year}/custom-report")
def export_custom_report(month_year: str, token: str, data_source: str = "daily",
                          dimensions: str = "", measures: str = "",
                          date_from: str = None, date_to: str = None, format: str = "excel",
                          company: str = "", monthly: str = "", emp_nos: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    dims = [d for d in dimensions.split(",") if d]
    meas = [m for m in measures.split(",") if m]
    daily_rows, summaries2, filters = _report_source_rows(db, month_year, date_from, date_to)
    source = data_source if data_source in ("daily", "summary") else "daily"
    # The download must match what was on screen, company filter and all.
    company_by_emp = {e.emp_no: (e.company or "Infinia") for e in db.query(models.Employee).all()}
    if company:
        keep = {n for n, c in company_by_emp.items() if c == company}
        daily_rows = [r for r in daily_rows if r.emp_no in keep]
        summaries2 = [s for s in summaries2 if s.emp_no in keep]
    daily_rows, summaries2 = _only_emps(emp_nos, daily_rows, summaries2)
    result = rp.build_custom_report(source, dims, meas, filters, daily_rows, summaries2, company_by_emp)
    result_dict = {"columns": [{"key": k, "label": label} for k, label in result.columns],
                    "rows": [{k: v for k, v in r.items() if k != "_emps"} for r in result.rows], "totals": result.totals}
    if not result.columns:
        raise HTTPException(status_code=400, detail="No columns selected.")

    # The monthly report carries a note against each worker, matched by
    # the worker number in the first column. Added here, once, so the
    # Excel and the PDF both have it.
    if monthly:
        # One column for both, at the end: each adjustment on its own
        # line, then the note under it. Two text columns side by side
        # left the numbers with no room; one reads better and fits A4.
        notes = _load_monthly_notes(db, month_year)
        result_dict["columns"] = [c for c in result_dict["columns"] if c["key"] != "adjustments"]
        result_dict["columns"].append({"key": "adjustments_notes", "label": "Adjustments & Notes"})
        for row in result_dict["rows"]:
            adj = str(row.get("adjustments") or "").strip()
            lines = [a.strip() for a in adj.split(", ") if a.strip() and a.strip() != "-"]
            note = notes.get(str(row.get("dim_0", "")), "").strip()
            if note:
                lines.append("Note: " + note)
            row["adjustments_notes"] = "\n".join(lines) if lines else "-"

    safe_name = "".join(c if c.isalnum() else "_" for c in month_year)
    # Through the same builders as every other report in the app, so the
    # preview, the printed copy and the spreadsheet are one document -
    # letterheaded, centred, and the right way up for the columns
    # picked.
    rows, money, totals = export_web.generic_result_rows(result_dict)
    title = "Monthly Payroll Report" if monthly else "Salary Report"
    sub = (((company or "Infinia and Prime Infinia") + "  |  ") if monthly
           else (company + "  |  " if company else "")) + \
          (f"{export_web._day(date_from)} to {export_web._day(date_to)}"
           if (date_from and date_to) else f"Wage cycle {month_year}")
    if format == "rows":
        return {"rows": rows, "money_cols": money, "total_cols": totals,
                "title": title, "subtitle": sub}
    if format == "excel":
        buf = export_web.build_store_report_excel(title, rows, sub, money_cols=money,
                                                  total_cols=totals)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=Infinia_Report_{safe_name}.xlsx"},
        )
    elif format == "pdf":
        buf = export_web.build_store_report_pdf(title, rows, sub, money_cols=money,
                                                total_cols=totals)
        fname = f"Infinia_Monthly_Report_{safe_name}.pdf" if monthly else f"Infinia_Report_{safe_name}.pdf"
        return StreamingResponse(
            buf, media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename={fname}"},
        )
    raise HTTPException(status_code=400, detail="format must be 'excel' or 'pdf'.")


@app.get("/export/{month_year}/custom-report/view")
def view_custom_report(month_year: str, token: str, data_source: str = "daily",
                        dimensions: str = "", measures: str = "",
                        date_from: str = None, date_to: str = None,
                        company: str = "", monthly: str = "", emp_nos: str = "",
                        db: Session = Depends(get_db)):
    """The Report Builder's own table as the sheet that prints."""
    user = auth.get_download_user_from_token(token, db)
    t = quote(auth.create_view_token(user.username), safe="")
    d = export_custom_report(month_year=month_year, token=token, data_source=data_source,
                              dimensions=dimensions, measures=measures,
                              date_from=date_from, date_to=date_to, format="rows",
                              company=company, monthly=monthly, emp_nos=emp_nos, db=db)
    extra = (f"&data_source={quote(data_source, safe='')}"
             f"&dimensions={quote(dimensions, safe='')}"
             f"&measures={quote(measures, safe='')}")
    for k, v in (("date_from", date_from), ("date_to", date_to),
                 ("company", company), ("monthly", monthly), ("emp_nos", emp_nos)):
        if v:
            extra += f"&{k}={quote(str(v), safe='')}"
    url = f"/export/{quote(month_year, safe='')}/custom-report?token={t}{extra}"
    return _preview_page(d["title"], d["subtitle"], d["rows"], url, url,
                         money_cols=d["money_cols"], total_cols=d["total_cols"])


@app.get("/live-card/{emp_no}/{month_year}")
def get_live_card(emp_no: str, month_year: str, db: Session = Depends(get_db),
                   user: models.User = Depends(require_screen("livecard"))):
    # A live card is a worker's full pay picture. The screen was hidden
    # from roles that must not see salaries, but the endpoint answered
    # anyone signed in - so a site engineer could read every wage by
    # calling it directly. Guarded like the screen now.
    """
    Everything needed to render one worker's card on screen: their
    summary totals for the cycle plus every daily row, keyed by actual
    date (not calendar day-of-month) - the cycle runs 26th to 25th
    spanning two calendar months, so day-of-month alone would put late
    dates from the first month out of chronological order against the
    early dates of the second month.
    """
    summary = (
        db.query(models.EmployeeSummary)
        .options(joinedload(models.EmployeeSummary.adjustments))
        .filter(and_(models.EmployeeSummary.emp_no == emp_no, models.EmployeeSummary.month_year == month_year))
        .first()
    )
    rows = (
        db.query(models.DailyRow)
        .filter(and_(models.DailyRow.emp_no == emp_no, models.DailyRow.month_year == month_year))
        .all()
    )
    rows_by_date = {r.full_date.isoformat(): schemas.DailyRowOut.from_orm(r) for r in rows if r.full_date}
    emp = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
    if summary:
        summary_out = schemas.EmployeeSummaryOut.from_orm(summary)
        # The name on the card is read from the master record, not from
        # whatever was stored when the summary was first written. A card
        # headed with a different name than the man clicked in the list
        # beside it is the worst thing a pay screen can show, and it is
        # not worth depending on a recalculation having happened first.
        if emp:
            summary_out.emp_name = emp.name
            summary_out.trade = emp.trade
    else:
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found.")
        summary_out = None

    try:
        parsed = datetime.strptime(f"25 {month_year}", "%d %B %Y").date()
        cycle_start, cycle_end, _ = pcyc.cycle_bounds_for(parsed)
    except ValueError:
        cycle_start, cycle_end = None, None

    return {
        "emp_no": emp_no, "month_year": month_year,
        "summary": summary_out, "days": rows_by_date,
        "cycle_start": cycle_start.isoformat() if cycle_start else None,
        "cycle_end": cycle_end.isoformat() if cycle_end else None,
    }


def _carry_if_paid(db, summary):
    """An addition or deduction changed on a labour card already paid in full: the difference goes to next
    cycle's card straight away - the same as a change of attendance does (services.recalculate_summary) -
    rather than only once someone opened the Paid status card."""
    if summary is None:
        return
    try:
        e = db.get(models.Employee, summary.employee_id) or \
            db.query(models.Employee).filter(models.Employee.emp_no == summary.emp_no).first()
        if e is None or e.staff:
            return
        if db.query(models.PayPayment.id).filter(models.PayPayment.kind == "labour", models.PayPayment.employee_id == e.id,
                                                 models.PayPayment.month_year == summary.month_year,
                                                 models.PayPayment.void == False).first():  # noqa: E712
            import paystatus as _ps
            db.expire(summary)
            _ps.labour_carry(db, e, summary.month_year)
            db.commit()
    except Exception as ex:
        db.rollback(); print("labour carry:", ex)


@app.post("/summaries/{summary_id}/adjustments", response_model=schemas.SalaryAdjustmentOut)
def add_adjustment(summary_id: int, adj: schemas.SalaryAdjustmentIn, db: Session = Depends(get_db),
                    user: models.User = Depends(require_screen("adjustments"))):
    summary = db.query(models.EmployeeSummary).filter(models.EmployeeSummary.id == summary_id).first()
    if not summary:
        raise HTTPException(status_code=404, detail="Summary not found")
    new_adj = models.SalaryAdjustment(summary_id=summary_id, created_by=user.id, **adj.dict())
    db.add(new_adj)
    db.commit()
    db.refresh(new_adj)
    _carry_if_paid(db, summary)
    log_action(db, user.id, "add_adjustment",
               f"{summary.emp_no} - {adj.description}: {'-' if adj.is_deduction else '+'}{adj.amount}")
    return new_adj


@app.put("/summaries/{summary_id}/adjustments/{adjustment_id}", response_model=schemas.SalaryAdjustmentOut)
def edit_adjustment(summary_id: int, adjustment_id: int, adj: schemas.SalaryAdjustmentIn,
                     db: Session = Depends(get_db),
                     user: models.User = Depends(require_screen("adjustments"))):
    """Correct an addition or deduction in place - description, amount or
    direction - instead of removing it and typing it again."""
    row = db.query(models.SalaryAdjustment).filter(models.SalaryAdjustment.id == adjustment_id,
                                                     models.SalaryAdjustment.summary_id == summary_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Adjustment not found")
    desc = (adj.description or "").strip()
    if not desc or not adj.amount or adj.amount <= 0:
        raise HTTPException(status_code=400, detail="Enter a description and an amount above zero.")
    summary = db.query(models.EmployeeSummary).filter(models.EmployeeSummary.id == summary_id).first()
    sign = lambda d: "-" if d else "+"
    before = f"{row.description}: {sign(row.is_deduction)}{row.amount:.2f}"
    row.description, row.amount, row.is_deduction = desc, round(float(adj.amount), 2), bool(adj.is_deduction)
    db.commit()
    db.refresh(row)
    _carry_if_paid(db, summary)
    log_action(db, user.id, "edit_adjustment",
               f"{summary.emp_no if summary else ''} - {before} -> {row.description}: {sign(row.is_deduction)}{row.amount:.2f}")
    return row


# Under /summaries/ rather than its own /adjustments/ prefix: nginx only
# forwards the API path prefixes listed in its rule, and /adjustments/
# was never one of them, so every delete fell through to the frontend
# and came back 405. The add endpoint already lives under /summaries/
# and works; this now does too, without touching server config.
@app.delete("/summaries/{summary_id}/adjustments/{adjustment_id}")
def remove_adjustment(summary_id: int, adjustment_id: int, db: Session = Depends(get_db),
                       user: models.User = Depends(require_screen("adjustments"))):
    adj = db.query(models.SalaryAdjustment).filter(models.SalaryAdjustment.id == adjustment_id,
                                                     models.SalaryAdjustment.summary_id == summary_id).first()
    if not adj:
        raise HTTPException(status_code=404, detail="Adjustment not found")
    summary = db.query(models.EmployeeSummary).filter(models.EmployeeSummary.id == adj.summary_id).first()
    detail = f"{summary.emp_no} - {adj.description}" if summary else adj.description
    db.delete(adj)
    db.commit()
    _carry_if_paid(db, summary)
    log_action(db, user.id, "remove_adjustment", detail)
    return {"ok": True}


@app.get("/")
def root():
    return {"service": "Infinia Labour Tool API", "status": "running",
            "docs": "See /health for a simple status check."}


@app.get("/error-check/{month_year}")
def error_check(month_year: str, db: Session = Depends(get_db),
                 user: models.User = Depends(require_screen("errorcheck"))):
    """
    The desktop app's original three checks (missing AM/P.M, Present
    without Site/Engineer, BH without a comment) can never actually
    happen here - /attendance/save already enforces those exact same
    rules before a row is ever written, so this would always come back
    empty. What genuinely CAN go wrong in the web app instead: a day
    inside the cycle with no entry at all for an active worker, or an
    OT/BH value large enough to be worth a second look.
    """
    try:
        parsed = __import__("datetime").datetime.strptime(f"25 {month_year}", "%d %B %Y").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="month_year must look like 'August 2026'.")
    cycle_start, cycle_end, _ = pcyc.cycle_bounds_for(parsed)

    active_employees = [e for e in _labour(db.query(models.Employee))
                          .filter(models.Employee.active == True).all()   # noqa: E712
                        if employed_during(e, cycle_start, cycle_end)]
    rows = db.query(models.DailyRow).filter(models.DailyRow.month_year == month_year).all()

    # Every name on this screen comes from the master record. The name
    # copied onto a day's row is a snapshot of what the worker was
    # called when it was typed, so after a correction in Master Data
    # this screen went on naming the old one and sent the office looking
    # for the wrong man. The stored name is used only for someone no
    # longer in the list at all.
    name_now = {e.emp_no: e.name for e in db.query(models.Employee).all()}
    def who(r):
        return name_now.get(r.emp_no) or r.emp_name

    dates_by_emp = {}
    for r in rows:
        dates_by_emp.setdefault(r.emp_no, set()).add(r.full_date)

    from datetime import timedelta
    # Only days that have already happened can be missing. On the third
    # of the month the remaining twenty-two are not late, they are
    # simply not here yet - listing them made every worker look
    # twenty-nine days behind on day one.
    today = _dubai_today()
    # Today is not missing - it is not over. Attendance is entered as
    # the day goes on, so the check runs up to yesterday; otherwise
    # every morning the whole workforce reads one day short.
    last_day = min(cycle_end, today - timedelta(days=1))
    all_dates = []
    d = cycle_start
    while d <= last_day:
        all_dates.append(d)
        d += timedelta(days=1)
    cycle_days = (cycle_end - cycle_start).days + 1
    elapsed_days = len(all_dates)

    out = []
    for emp in active_employees:
        entered = dates_by_emp.get(emp.emp_no, set())
        # Nothing is owed for days after he left.
        upto = [d for d in all_dates
                if emp.terminated_on is None or d <= emp.terminated_on]
        missing = [d for d in upto if d not in entered]
        if not entered:
            out.append({"emp_no": emp.emp_no, "name": emp.name, "date": "-", "site": "-",
                        "issue": f"No attendance entered at all for {month_year}.",
                        "kind": "Nothing entered",
                        # The day to open, machine-readable, so the screen
                        # can jump straight there instead of the reader
                        # copying a date out of a sentence.
                        "goto": upto[0].isoformat() if upto else "",
                        "detail": {"Cycle": f"{cycle_start:%d/%m/%Y} to {cycle_end:%d/%m/%Y}",
                                   "Days in cycle": str(len(all_dates)),
                                   "Days entered": "0", "Trade": emp.trade or "-"}})
        elif missing:
            preview = ", ".join(d.strftime("%d/%m/%Y") for d in missing[:5])
            more = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
            out.append({"emp_no": emp.emp_no, "name": emp.name, "date": "-", "site": "-",
                        "issue": f"{len(missing)} day(s) missing: {preview}{more}",
                        "kind": f"{len(missing)} day(s) missing",
                        "goto": missing[0].isoformat(),
                        "detail": {"Trade": emp.trade or "-",
                                   "Days in cycle": str(len(all_dates)),
                                   "Days entered": str(len(entered)),
                                   "Every missing day":
                                       ", ".join(d.strftime("%d/%m/%Y") for d in missing)}})

    # The same man twice: one code typed with a space ("F- 771" beside
    # "F-771") puts him on the report twice and pays him twice.
    paid_codes = {r.emp_no for r in rows}
    emps_all = {e.emp_no: e for e in db.query(models.Employee).all()}
    by_norm = {}
    for c in paid_codes:
        by_norm.setdefault(norm_emp_no(c), []).append(c)
    for n, codes in by_norm.items():
        if len(codes) > 1:
            names = ", ".join(f"{c} ({(emps_all.get(c).name if emps_all.get(c) else '?')})" for c in sorted(codes))
            out.append({"emp_no": " / ".join(sorted(codes)), "name": (emps_all.get(codes[0]).name if emps_all.get(codes[0]) else ""),
                        "date": "-", "site": "-", "kind": "Same worker twice",
                        "issue": f"One worker under {len(codes)} codes this cycle: {names}. He is on the report and paid twice.",
                        "goto": "", "detail": {"Codes": names, "Fix": "Run deploy/fix_duplicate_codes.py, or ask for it to be merged"}})
    by_name = {}
    for c in paid_codes:
        e = emps_all.get(c)
        if e and (e.name or "").strip():
            by_name.setdefault(" ".join(e.name.upper().split()), []).append(c)
    for nm, codes in by_name.items():
        if len(codes) > 1 and len({norm_emp_no(c) for c in codes}) > 1:
            out.append({"emp_no": " / ".join(sorted(codes)), "name": nm, "date": "-", "site": "-",
                        "kind": "Same name twice",
                        "issue": f"{nm} appears under {', '.join(sorted(codes))}. Two men with one name, or one man entered twice?",
                        "goto": "", "detail": {"Codes": ", ".join(sorted(codes))}})

    # Hours worked on a day nobody worked. Absent means the worker was
    # not there, so OT or BH against it is a contradiction - usually a
    # status picked in the wrong row, or hours typed on the wrong line.
    # Holiday is flagged too: a worker who genuinely worked a holiday
    # should be marked Present, not Holiday.
    for r in rows:
        flagged_statuses = {s for s in ((r.am or "").strip(), (r.pm or "").strip())
                            if s in ("Absent", "Holiday")}
        hours = []
        if r.ot and r.ot > 0:
            hours.append(f"{r.ot:g} OT")
        if r.bh and r.bh > 0:
            hours.append(f"{r.bh:g} BH")
        if flagged_statuses and hours:
            marked = " and ".join(sorted(flagged_statuses))
            out.append({
                "emp_no": r.emp_no, "name": who(r), "date": str(r.full_date), "site": r.site or "-",
                "issue": f"{' and '.join(hours)} hour(s) recorded on a day marked {marked}.",
                "kind": f"Hours on an {marked.lower()} day" if marked == "Absent" else f"Hours on a {marked.lower()} day",
                "severity": "contradiction",
                "detail": {
                    "Date": str(r.full_date),
                    "A.M": r.am or "-", "P.M": r.pm or "-",
                    "OT hours": f"{r.ot or 0:g}", "BH hours": f"{r.bh or 0:g}",
                    "Site": r.site or "-", "Engineer": r.engineer or "-",
                    "Comment": r.comments or "none",
                    "What to check": "Either the status is wrong, or the hours belong to another day "
                                     "or another worker. A worker who did work should be marked Present.",
                },
            })

    for r in rows:
        if r.ot and r.ot > 12:
            out.append({"emp_no": r.emp_no, "name": who(r), "date": str(r.full_date), "site": r.site,
                        "issue": f"OT of {r.ot} hours in one day looks unusually high.",
                        "kind": "High OT",
                        "detail": {"Date": str(r.full_date), "A.M": r.am or "-", "P.M": r.pm or "-",
                                   "Site": r.site or "-", "Engineer": r.engineer or "-",
                                   "OT hours": f"{r.ot:g}", "BH hours": f"{r.bh or 0:g}",
                                   "Comment": r.comments or "none"}})
        if r.bh and r.bh > 8:
            out.append({"emp_no": r.emp_no, "name": who(r), "date": str(r.full_date), "site": r.site,
                        "issue": f"BH of {r.bh} hours in one day looks unusually high.",
                        "kind": "High BH",
                        "detail": {"Date": str(r.full_date), "A.M": r.am or "-", "P.M": r.pm or "-",
                                   "Site": r.site or "-", "Engineer": r.engineer or "-",
                                   "OT hours": f"{r.ot or 0:g}", "BH hours": f"{r.bh:g}",
                                   "Comment": r.comments or "none"}})

    # UAE rule: a worker must take home at least 40% of their total
    # salary. Deductions and absences can eat past that without anyone
    # noticing until the pay run, so it is flagged here while there is
    # still time to look at it.
    summaries = (db.query(models.EmployeeSummary)
                   .filter(models.EmployeeSummary.month_year == month_year).all())
    entered_by_emp = {}
    for r in rows:
        entered_by_emp[r.emp_no] = entered_by_emp.get(r.emp_no, 0) + 1
    for s in summaries:
        total = s.total_salary or 0
        entered = entered_by_emp.get(s.emp_no, 0)
        if total <= 0 or entered <= 0:
            continue
        take_home = s.adjusted_final_salary()
        # Measured against the days actually entered for this worker,
        # not the days elapsed - a day nobody has marked yet is the
        # missing-days flag's business, not this one's. Three days in,
        # a man is judged on three days' pay; at the end of a full cycle
        # this is his whole salary and the rule is exactly the legal one.
        so_far = total * entered / cycle_days
        floor = so_far * 0.40
        if take_home < floor - 0.005:
            pct = (take_home / so_far * 100) if so_far else 0
            partial = entered < cycle_days
            adj = sum((-a.amount if a.is_deduction else a.amount) for a in s.adjustments)
            out.append({
                "emp_no": s.emp_no, "name": name_now.get(s.emp_no) or s.emp_name, "date": "-", "site": "-",
                "issue": (f"Final salary AED {take_home:,.2f} is {pct:.0f}% of the "
                          f"AED {so_far:,.2f} for the {entered} day(s) entered so far "
                          f"- below the 40% minimum (AED {floor:,.2f})."
                          if partial else
                          f"Final salary AED {take_home:,.2f} is {pct:.0f}% of the "
                          f"AED {total:,.2f} total - below the 40% minimum "
                          f"(AED {floor:,.2f})."),
                "kind": "Pay below 40%",
                "severity": "legal",
                "detail": {
                    "Total salary": f"AED {total:,.2f}",
                    **({"Pay for days entered": f"AED {so_far:,.2f} ({entered} of {cycle_days} days)"} if partial else {}),
                    "Minimum payable (40%)": f"AED {floor:,.2f}",
                    "Final salary now": f"AED {take_home:,.2f}",
                    "Short by": f"AED {floor - take_home:,.2f}",
                    "Days absent": f"{s.absent_days:g}",
                    "Absence deduction": f"AED {s.deduction:,.2f}",
                    "Adjustments": (f"AED {adj:,.2f}" if s.adjustments else "none"),
                    "What the adjustments were":
                        ", ".join(f"{a.description} {'-' if a.is_deduction else '+'}{a.amount:,.2f}"
                                  for a in s.adjustments) or "-",
                },
            })

    # Everything about one worker belongs together - chasing a man's
    # problems across three separate parts of the list is how one gets
    # missed. Workers with the most serious issue come first, and within
    # a worker the serious ones lead.
    # How many days each worker is short, whatever else is wrong with
    # him - a pay warning is often just the consequence of days not
    # entered yet, and the reminder sheet should still be offered.
    missing_by_emp = {}
    for emp in active_employees:
        entered = dates_by_emp.get(emp.emp_no, set())
        upto = [d for d in all_dates
                if emp.terminated_on is None or d <= emp.terminated_on]
        missing_by_emp[emp.emp_no] = len([d for d in upto if d not in entered])

    rank = {"legal": 0, "contradiction": 1}
    worst_by_emp, count_by_emp = {}, {}
    for x in out:
        r = rank.get(x.get("severity"), 2)
        worst_by_emp[x["emp_no"]] = min(worst_by_emp.get(x["emp_no"], 9), r)
        count_by_emp[x["emp_no"]] = count_by_emp.get(x["emp_no"], 0) + 1
    out.sort(key=lambda x: (worst_by_emp[x["emp_no"]], x["emp_no"],
                            rank.get(x.get("severity"), 2), str(x["date"])))
    for x in out:
        x["issue_count"] = count_by_emp[x["emp_no"]]
        x["days_missing"] = missing_by_emp.get(x["emp_no"], 0)
    return {
        "title": "Check for Errors",
        "note": "Workers paid below the 40% minimum, hours recorded on absent or holiday "
                "days, missing days in this cycle, and unusually high single-day OT/BH values.",
        "rows": out,
    }


@app.get("/export/{month_year}/excel")
def export_excel(month_year: str, token: str, emp_no: str = "", emp_nos: str = "", db: Session = Depends(get_db)):
    # Auth comes ONLY via the ?token= query param here, not the standard
    # Authorization header - this endpoint is meant to be hit by a plain
    # browser navigation (window.open(url)), which can't set custom
    # headers at all. That's also the actual fix for exports doing
    # nothing on mobile: the old fetch()+blob()+<a download> approach
    # loses the "real user tap" context by the time the async blob is
    # ready, so mobile browsers silently block the download. A direct,
    # synchronous navigation has no such problem.
    user = auth.get_download_user_from_token(token, db)
    summaries = (
        db.query(models.EmployeeSummary)
        .options(joinedload(models.EmployeeSummary.adjustments))
        .filter(models.EmployeeSummary.month_year == month_year)
    )
    # One worker's card on its own - for handing to him, or emailing
    # one man's payslip - rather than the whole company in a file.
    if emp_no.strip():
        summaries = summaries.filter(models.EmployeeSummary.emp_no == emp_no.strip())
    summaries = summaries.order_by(models.EmployeeSummary.emp_no).all()
    if not summaries:
        raise HTTPException(status_code=404, detail=("No data found for this worker in this cycle."
                                                     if emp_no.strip() else "No data found for this cycle."))
    if not emp_no.strip():
        summaries = _pick_cards(db, summaries, month_year, emp_nos)
    pairs = []
    for s in summaries:
        rows = db.query(models.DailyRow).filter(
            and_(models.DailyRow.emp_no == s.emp_no, models.DailyRow.month_year == month_year)
        ).all()
        pairs.append((s, _card_grid_rows(db, s, month_year, rows)))
    buf = export_web.build_combined_excel(pairs)
    safe_name = "".join(c if c.isalnum() else "_" for c in month_year)
    fname = (f"Infinia_Card_{summaries[0].emp_no}_{safe_name}.xlsx" if emp_no.strip()
             else f"Infinia_Cards_{safe_name}.xlsx")
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@app.get("/export/{month_year}/pdf")
def export_pdf(month_year: str, token: str, emp_no: str = "", emp_nos: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    summaries = (
        db.query(models.EmployeeSummary)
        .options(joinedload(models.EmployeeSummary.adjustments))
        .filter(models.EmployeeSummary.month_year == month_year)
    )
    if emp_no.strip():
        summaries = summaries.filter(models.EmployeeSummary.emp_no == emp_no.strip())
    summaries = summaries.order_by(models.EmployeeSummary.emp_no).all()
    if not summaries:
        raise HTTPException(status_code=404, detail=("No data found for this worker in this cycle."
                                                     if emp_no.strip() else "No data found for this cycle."))
    if not emp_no.strip():
        summaries = _pick_cards(db, summaries, month_year, emp_nos)
    pairs = []
    for s in summaries:
        rows = db.query(models.DailyRow).filter(
            and_(models.DailyRow.emp_no == s.emp_no, models.DailyRow.month_year == month_year)
        ).all()
        pairs.append((s, _card_grid_rows(db, s, month_year, rows)))
    buf = export_web.build_combined_pdf(pairs)
    safe_name = "".join(c if c.isalnum() else "_" for c in month_year)
    fname = (f"Infinia_Card_{summaries[0].emp_no}_{safe_name}.pdf" if emp_no.strip()
             else f"Infinia_Cards_{safe_name}.pdf")
    return StreamingResponse(
        buf, media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@app.get("/export/{month_year}/cards/view")
def view_salary_cards(month_year: str, token: str, emp_no: str = "", emp_nos: str = "",
                       db: Session = Depends(get_db)):
    """The salary cards on screen, exactly as they print.

    One card per A4 page, the same info block, the same 31-day grid in
    the same status colours, the same day and money totals and the same
    final figure - written out in HTML rather than shown as a PDF in a
    frame, which a phone and a plugin-less browser both draw blank.
    """
    user = auth.get_download_user_from_token(token, db)
    t = quote(auth.create_view_token(user.username), safe="")
    q = (db.query(models.EmployeeSummary)
           .options(joinedload(models.EmployeeSummary.adjustments))
           .filter(models.EmployeeSummary.month_year == month_year))
    if emp_no.strip():
        q = q.filter(models.EmployeeSummary.emp_no == emp_no.strip())
    summaries = q.order_by(models.EmployeeSummary.emp_no).all()
    if not summaries:
        raise HTTPException(status_code=404,
            detail=("No data found for this worker in this cycle." if emp_no.strip()
                    else "No data found for this cycle."))
    if not emp_no.strip():
        summaries = _pick_cards(db, summaries, month_year, emp_nos)
    cards = []
    for sm in summaries:
        rows = db.query(models.DailyRow).filter(
            and_(models.DailyRow.emp_no == sm.emp_no,
                 models.DailyRow.month_year == month_year)).all()
        cards.append(export_web.salary_card_html(sm, _card_grid_rows(db, sm, month_year, rows)))
    who = (f"{summaries[0].emp_name} ({summaries[0].emp_no})" if emp_no.strip()
           else f"{len(summaries)} worker(s)")
    base = f"/export/{quote(month_year, safe='')}"
    tail = (f"?token={t}" + (f"&emp_no={quote(emp_no.strip(), safe='')}" if emp_no.strip() else "")
            + (f"&emp_nos={quote(emp_nos.strip(), safe='')}" if emp_nos.strip() and not emp_no.strip() else ""))
    return _cards_page(f"Salary Card{'' if emp_no.strip() else 's'}",
                        f"{who}  |  Wage cycle {month_year}",
                        cards, f"{base}/pdf{tail}", f"{base}/excel{tail}")


def _cards_page(title, subtitle, cards, pdf_url, excel_url):
    """The card pages wrapped in the same bar every preview carries."""
    logo = export_web.logo_data_uri()
    logo_html = f'<img src="{logo}" alt="Infinia">' if logo else ""
    sheets = "".join(
        f'<div class="page"><div class="mark">{logo_html}</div>'
        f'<div class="head"><div class="co">INFINIA CONTRACTING LLC</div>'
        f'<div class="ti">{escape(title)}</div></div>{c}</div>'
        for c in cards)
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8">
<title>{escape(title)}</title>
<meta name="viewport" content="width=820, minimum-scale=0.3, maximum-scale=4, user-scalable=yes">
<!-- a landscape page keeps its width on a phone (scaled to fit), never squeezed into a portrait one --><script>(function(){{function fit(){{var m=document.querySelector('meta[name=viewport]'),el=document.querySelector('.page,.pg,.paper');if(!m||!el)return;var o=el.style.maxWidth;el.style.maxWidth='none';var w=el.offsetWidth;el.style.maxWidth=o;if(w>800)m.setAttribute('content','width='+(w+24)+', minimum-scale=0.2, maximum-scale=4, user-scalable=yes');}}if(document.readyState!=='loading')fit();else document.addEventListener('DOMContentLoaded',fit);}})();</script>
<style>
  body {{ margin:0; background:#F1EFEA; color:#1F2429;
          font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif; }}
  .bar {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; position:sticky; top:0;
          padding:10px 16px; background:white; border-bottom:1px solid #E2E0DC; z-index:5; }}
  .bar h1 {{ font-size:16px; margin:0 6px 0 0; }}
  .bar .who {{ font-size:12.5px; color:#666; }}
  a.btn {{ display:inline-block; text-decoration:none; font-size:13px; font-weight:600;
           padding:7px 14px; border-radius:6px; border:1px solid #D9B8B3;
           background:#FDF4F3; color:#8C2F26; }}
  a.btn.dark {{ background:#C0392B; border-color:#C0392B; color:white; }}
  a.btn.wa {{ background:#25D366; border-color:#25D366; color:#fff; }}
  .page {{ width:210mm; max-width:calc(100% - 24px); margin:16px auto;
           background:white; padding:8mm; box-sizing:border-box;
           box-shadow:0 1px 6px rgba(0,0,0,.14); page-break-after:always; }}
  .mark img {{ width:42mm; display:block; }}
  .mark {{ min-height:11mm; }}
  .head {{ text-align:center; margin-top:-7mm; margin-bottom:5px; }}
  .head .co {{ font-size:13pt; font-weight:bold; }}
  .head .ti {{ font-size:10pt; font-weight:bold; margin-top:2px; }}
  table {{ border-collapse:collapse; }}
  .info {{ margin:0 auto 6px; background:#D8D8D8; }}
  .info th, .info td {{ border:0.5px solid #B0B0B0; padding:3px 6px;
                        font-size:11.5px; text-align:left; }}
  .info th {{ font-weight:bold; }}
  .grid {{ width:100%; font-size:9px; }}
  .grid th {{ background:#{export_web.BRAND_RED}; color:white; font-weight:bold; }}
  .grid th, .grid td {{ border:0.4px solid #B0B0B0; padding:1.5px 3px; text-align:center; }}
  .grid tbody tr:nth-child(even) td {{ background:#F7F7F7; }}
  .office {{ background:#BFBFBF; border:0.5px solid #B0B0B0; text-align:center;
             font-weight:bold; font-size:10.5px; padding:4px; margin-top:4px; }}
  .foot {{ display:flex; gap:10px; justify-content:center; align-items:flex-start;
           margin-top:6px; flex-wrap:wrap; }}
  .sign {{ width:100%; margin-top:10px; }}
  .sign th {{ font-size:8.5px; color:#5B6167; text-align:left; padding:3px 6px; border:0.5px solid #B0B0B0; background:#F4F4F4; }}
  .sign td {{ height:34px; border:0.5px solid #B0B0B0; }}
  .days, .money {{ background:#D8D8D8; }}
  .days th, .days td, .money th, .money td {{ border:0.5px solid #B0B0B0;
      padding:3px 5px; font-size:10.5px; }}
  .days th, .money th {{ text-align:left; font-weight:bold; }}
  .days td, .money td {{ text-align:right; }}
  .final th {{ background:#{export_web.BRAND_BLACK}; color:white; font-size:8pt;
               padding:7px 10px; text-align:center; }}
  .final td {{ font-size:13.5pt; font-weight:bold; text-align:center; padding:7px 10px;
               border:0.5px solid #B0B0B0; }}
  @media print {{
    body {{ background:white; }} .bar {{ display:none; }}
    .page {{ width:auto; margin:0; padding:0; box-shadow:none; }}
    @page {{ size:A4 portrait; margin:10mm; }}
  }}
</style></head><body>
  <div class="bar">
    <h1>{escape(title)}</h1>
    <span class="who">{escape(subtitle)}</span>
    <span style="margin-left:auto;"></span>
    <a class="btn dark" href="{pdf_url}">Download PDF</a>
    <a class="btn" href="{excel_url}">Download Excel</a>
    <a class="btn" href="#" onclick="window.print();return false;">Print</a>
    {export_web.share_button(pdf_url, title)}
  </div>
  {sheets}
  {export_web.SHARE_JS}
</body></html>""")


def _card_grid_rows(db, sm, month_year, rows):
    """The days printed on a salary card (Excel, PDF, preview) are the days the card is worked out on
    (services.card_rows): a day after a leaver's last day reads Terminated, and a cycle paid early shows its
    days still to come as paid in advance - so the grid always adds up to the totals printed under it."""
    e = db.query(models.Employee).filter(models.Employee.emp_no == sm.emp_no).first()
    if e is None or e.staff:
        return rows
    try:
        return services.card_rows(db, e, month_year, rows)
    except Exception as ex:                      # the print must never fail over this
        print("card rows:", ex)
        return rows


def _pick_cards(db, summaries, month_year, emp_nos):
    """Labour salary cards: only the workers ticked under PAY on the Paid status card (emp_nos = '1001,1002').
    A worker already paid who was ticked again carries "(Already paid)" after his name on the printed card.
    No selection sent = every card, as before."""
    if emp_nos is None or not str(emp_nos).strip():
        return summaries
    want = {x.strip() for x in str(emp_nos).split(",") if x.strip()}
    out = [s for s in summaries if s.emp_no in want]
    if not out:
        raise HTTPException(status_code=404, detail="None of the ticked workers has a card in this cycle.")
    try:
        import paystatus as _ps
        paid = _ps.labour_paid_emp_nos(db, month_year, {s.emp_no for s in out})
    except Exception as ex:
        print("pay status:", ex); paid = set()
    for sm in out:
        if sm.emp_no in paid:
            db.expunge(sm)                     # the label is for the print only - never saved
            sm.emp_name = f"{sm.emp_name} (Already paid)"
    return out


def _get_summary_pairs(month_year: str, db: Session, emp_nos: str = ""):
    drop_leaver_cards(db, month_year)
    summaries = (
        db.query(models.EmployeeSummary)
        .options(joinedload(models.EmployeeSummary.adjustments))
        .filter(models.EmployeeSummary.month_year == month_year)
        .order_by(models.EmployeeSummary.emp_no)
        .all()
    )
    if not summaries:
        raise HTTPException(status_code=404, detail="No data found for this cycle.")
    summaries = _pick_cards(db, summaries, month_year, emp_nos)
    pairs = []
    for s in summaries:
        rows = db.query(models.DailyRow).filter(
            and_(models.DailyRow.emp_no == s.emp_no, models.DailyRow.month_year == month_year)
        ).all()
        pairs.append((s, _card_grid_rows(db, s, month_year, rows)))
    return pairs


@app.get("/export/{month_year}/report-table")
def export_report_table(month_year: str, token: str, columns: str, format: str, db: Session = Depends(get_db)):
    """
    Exports the Report Builder's own preview - whatever columns are
    currently ticked, in one row per worker plus a totals row - as
    opposed to Combine, which always exports the full individual salary
    cards regardless of column selection.
    """
    user = auth.get_download_user_from_token(token, db)
    column_keys = [c for c in columns.split(",") if c]
    if not column_keys:
        raise HTTPException(status_code=400, detail="No columns selected.")
    summaries = (
        db.query(models.EmployeeSummary)
        .options(joinedload(models.EmployeeSummary.adjustments))
        .filter(models.EmployeeSummary.month_year == month_year)
        .order_by(models.EmployeeSummary.emp_no)
        .all()
    )
    site_query = db.query(models.DailyRow.emp_no, models.DailyRow.site, models.DailyRow.full_date).filter(
        models.DailyRow.month_year == month_year, models.DailyRow.site != ""
    )
    latest_site_by_emp = {}
    for emp_no, site, full_date in site_query.all():
        if not site:
            continue
        current = latest_site_by_emp.get(emp_no)
        if current is None or full_date > current[1]:
            latest_site_by_emp[emp_no] = (site, full_date)
    items = []
    for s in summaries:
        item = schemas.EmployeeSummaryOut.from_orm(s)
        latest = latest_site_by_emp.get(s.emp_no)
        item.sites = latest[0] if latest else ""
        items.append(item)
    if not items:
        raise HTTPException(status_code=404, detail="No data found for this cycle.")

    safe_name = "".join(c if c.isalnum() else "_" for c in month_year)
    # Through the same builders as every other report, so the preview,
    # the printed copy and the spreadsheet are one document - the right
    # way up for the columns picked, with the letterhead on it.
    rows, money = export_web.report_table_rows(items, column_keys)
    title, sub = _report_table_heading(month_year)
    if format == "rows":
        # The preview asks for the same rows rather than parsing a file.
        return {"rows": rows, "money_cols": money}
    if format == "excel":
        buf = export_web.build_store_report_excel(title, rows, sub, money_cols=money)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=Infinia_Report_{safe_name}.xlsx"},
        )
    elif format == "pdf":
        buf = export_web.build_store_report_pdf(title, rows, sub, money_cols=money)
        return StreamingResponse(
            buf, media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=Infinia_Report_{safe_name}.pdf"},
        )
    raise HTTPException(status_code=400, detail="format must be 'excel' or 'pdf'.")


def _report_table_heading(month_year):
    return "Salary Report", f"Wage cycle {month_year}"


@app.get("/export/{month_year}/excel-separate")
def export_excel_separate(month_year: str, token: str, emp_nos: str = "", db: Session = Depends(get_db)):
    """One .xlsx per worker, zipped together - the 'Separate Files' option next to Combine."""
    user = auth.get_download_user_from_token(token, db)
    pairs = _get_summary_pairs(month_year, db, emp_nos)
    files = export_web.build_separate_excel_files(pairs)
    buf = export_web.zip_files(files)
    safe_name = "".join(c if c.isalnum() else "_" for c in month_year)
    return StreamingResponse(
        buf, media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename=Infinia_Cards_Separate_{safe_name}.zip"},
    )


@app.get("/export/{month_year}/pdf-separate")
def export_pdf_separate(month_year: str, token: str, emp_nos: str = "", db: Session = Depends(get_db)):
    """One .pdf per worker, zipped together - the 'Separate Files' option next to Combine."""
    user = auth.get_download_user_from_token(token, db)
    pairs = _get_summary_pairs(month_year, db, emp_nos)
    files = export_web.build_separate_pdf_files(pairs)
    buf = export_web.zip_files(files)
    safe_name = "".join(c if c.isalnum() else "_" for c in month_year)
    return StreamingResponse(
        buf, media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename=Infinia_Cards_Separate_{safe_name}.zip"},
    )


def _row_to_dict(obj):
    d = {}
    for col in obj.__table__.columns:
        val = getattr(obj, col.name)
        d[col.name] = val.isoformat() if hasattr(val, "isoformat") else val
    return d


# Daily snapshots older than this are cleared as new ones are taken. 7 (was 40, 14/11/2026): each snapshot is a full copy
# of the data and 40 of them made the database, the staging copy, the nightly dumps and the Acronis backup ~3x bigger.
# The server's nightly dump and Acronis keep the longer history.
BACKUP_KEEP_DAYS = 7


# The backup covers every table the application defines, found by
# walking the models rather than by a list kept here. A list has to be
# remembered: the store was added long after the backup was written and
# never joined it, so for months a snapshot held the payroll side while
# thousands of materials and every movement existed only on the live
# server. Purchase orders were captured but never restored. Settings
# were never captured at all. Each of those was a table somebody forgot.
#
# Walking the schema means a table added next year is in the backup the
# day it is created, with no one having to think about it, and
# tests/backup_completeness_test.py fails the build if this ever stops
# being true.
#
# Only the backups table itself is left out - a backup of backups grows
# on itself every time one is taken.
# The chat is kept for a day only and deleted from everywhere - so it is never put in a backup either.
# offline_requests: the answers kept so a save resent after a dropped line is not made twice - a few days' working
# data, 100+ MB, of no use in a restore (14/11/2026)
BACKUP_SKIP_TABLES = {"backups", "chat_messages", "chat_reads", "chat_seen", "offline_requests"}


def _backup_models():
    """Every mapped model except the ones deliberately skipped, in an
    order where a row never arrives before the rows it points at."""
    by_table = {}
    for mapper in Base.registry.mappers:
        by_table[mapper.class_.__tablename__] = mapper.class_
    out = []
    for table in Base.metadata.sorted_tables:      # parents before children
        if table.name in BACKUP_SKIP_TABLES:
            continue
        model = by_table.get(table.name)
        if model is not None:
            out.append((table.name, model))
    return out


# Files the app keeps on disk rather than in the database: the uploaded
# signature, the logo. Everything in the data directory is taken,
# whatever it is - the same reasoning as walking the schema, so an
# upload added next year is in the backup without anyone remembering.
#
# A cap per file, because that directory is writable and a backup is no
# place for somebody's stray video.
BACKUP_FILE_MAX_BYTES = 8 * 1024 * 1024


def _backup_file_sources():
    """(name, absolute path) for every file worth keeping."""
    out = []
    data_dir = getattr(export_web, "DATA_DIR", None)
    if data_dir and os.path.isdir(data_dir):
        for name in sorted(os.listdir(data_dir)):
            full = os.path.join(data_dir, name)
            if os.path.isfile(full) and not name.startswith("."):
                out.append((name, full))
    # The logo sits beside the code rather than in the data directory.
    logo = getattr(export_web, "LOGO_PATH", None)
    if logo and os.path.isfile(logo) and not any(n == "logo.png" for n, _ in out):
        out.append(("logo.png", logo))
    return out


def build_backup_files() -> dict:
    """Each file as base64, so the snapshot stays one JSON document that
    can be mailed, copied and read anywhere."""
    files = {}
    for name, path in _backup_file_sources():
        try:
            if os.path.getsize(path) > BACKUP_FILE_MAX_BYTES:
                continue
            with open(path, "rb") as f:
                files[name] = base64.b64encode(f.read()).decode("ascii")
        except Exception:
            continue          # a file we cannot read must not stop a backup
    return files


def restore_backup_files(files: dict) -> list:
    """Put the signature and anything beside it back where they live."""
    written = []
    data_dir = getattr(export_web, "DATA_DIR", None)
    if not data_dir or not files:
        return written
    for name, blob in (files or {}).items():
        # Only ever a plain filename, never a path - a backup must not
        # be able to write outside the directory it came from.
        safe = os.path.basename(str(name))
        if not safe or safe.startswith("."):
            continue
        target = export_web.LOGO_PATH if safe == "logo.png" and not os.path.isfile(
            os.path.join(data_dir, safe)) else os.path.join(data_dir, safe)
        try:
            with open(target, "wb") as f:
                f.write(base64.b64decode(blob))
            written.append(safe)
        except Exception:
            continue
    return written


def build_backup_data(db: Session) -> dict:
    """Everything the company would need to rebuild this system.

    Every table, including the activity log: what it costs in size is
    small next to being asked a year from now who changed a figure and
    having no answer because the server was rebuilt. Staff logins are
    included so people can sign in after a restore - passwords are
    stored hashed, never in the clear.
    """
    data = {
        "generated_at": datetime.utcnow().isoformat(),
        "format": 3,
        "tables": [name for name, _ in _backup_models()],
    }
    for name, model in _backup_models():
        q = db.query(model)
        if model is models.AuditLog:       # chat lines in the Activity Monitor last a day - not in a backup
            q = q.filter(~models.AuditLog.action.like("chat\\_%", escape="\\"))
        data[name] = [_row_to_dict(r) for r in q.all()]
    # The uploaded signature and the logo - on disk, not in any table,
    # and gone for good if a snapshot skips them.
    data["files"] = build_backup_files()
    # Format 2 and earlier named four tables differently. Both spellings
    # are written, so a backup taken today can still be read by a server
    # running yesterday's code if a deploy has to be rolled back.
    for old, new in (("daily_rows", "daily_rows"), ("summaries", "employee_summaries"),
                     ("adjustments", "salary_adjustments"), ("users", "users")):
        if new in data and old != new:
            data[old] = data[new]
    return data


# Backups now carry every table, the activity log included, so they are
# stored compressed - a snapshot a day for forty days, each holding the
# whole company, is a lot of text to keep in a database on a small
# server. Plain JSON written by older versions still reads back, so
# nothing taken before today is lost.
_BACKUP_GZIP_PREFIX = "gz:"


def _backup_dump(data: dict) -> str:
    raw = json.dumps(data, default=str)
    packed = base64.b64encode(gzip.compress(raw.encode("utf-8"))).decode("ascii")
    # Only keep the compressed form if it is actually smaller.
    return _BACKUP_GZIP_PREFIX + packed if len(packed) < len(raw) else raw


def scrub_chat_from_backups(SessionLocal) -> int:
    """Backups taken before the chat was left out of them: the chat tables and the chat lines of the
    activity log are taken out, so the chat is gone from everywhere after its day."""
    # 14/11/2026: this ran on EVERY start and loaded every backup (each a full copy of the data) into memory at
    # once - the app grew to 7.5 GB within seconds, was killed, restarted, did it again: the server went dark for
    # 15-30 minutes many times a day. Now: once (a setting remembers it), one backup at a time, let go after each.
    import gc
    db = SessionLocal(); n = 0
    try:
        if get_setting(db, "chat_scrubbed_from_backups"):
            return 0
        ids = [i for (i,) in db.query(models.Backup.id).order_by(models.Backup.id).all()]
    finally:
        db.close()
    for bid in ids:
        db = SessionLocal()
        try:
            b = db.get(models.Backup, bid)
            if not b:
                continue
            try:
                txt = _backup_text(b.data)
                if '"chat_messages"' not in txt and '"chat_reads"' not in txt and '"chat_seen"' not in txt and '"action": "chat_' not in txt:
                    continue
                d = json.loads(txt)
                for t in ("chat_messages", "chat_reads", "chat_seen"):
                    d.pop(t, None)
                if isinstance(d.get("tables"), list):
                    d["tables"] = [t for t in d["tables"] if t not in ("chat_messages", "chat_reads", "chat_seen")]
                if isinstance(d.get("audit_log"), list):
                    d["audit_log"] = [r for r in d["audit_log"] if not str((r or {}).get("action") or "").startswith("chat_")]
                b.data = _backup_dump(d); db.commit(); n += 1
                del d
            except Exception as e:
                db.rollback(); print(f"backup #{b.id}: chat not taken out - {e}")
        finally:
            db.close()
            txt = None
            gc.collect()
    db = SessionLocal()
    try:
        put_setting(db, "chat_scrubbed_from_backups", "1"); db.commit()
    finally:
        db.close()
    return n


def _backup_text(stored: str) -> str:
    """The snapshot as plain JSON, whatever form it was stored in."""
    if stored and stored.startswith(_BACKUP_GZIP_PREFIX):
        return gzip.decompress(base64.b64decode(stored[len(_BACKUP_GZIP_PREFIX):])).decode("utf-8")
    return stored


def _backup_json(b) -> dict:
    return json.loads(_backup_text(b.data))


def _without_password_hashes(data: dict) -> dict:
    """A backup with the stored passwords taken out of it.

    They are of no use in a restore - existing logins are kept, and a
    login that has to be recreated comes back with its name, role and
    permissions and needs a fresh password - so a file that leaves the
    server should not carry them. What is kept on the server keeps
    them; only the copy somebody downloads is stripped.
    """
    data["users"] = [{**u, "hashed_password": ""} for u in data.get("users", [])]
    return data


# Who may hold a complete copy of the company. A backup carries every
# worker's pay and every login, so it goes only to the accounts that are
# allowed to see pay inside the app anyway.
BACKUP_SCREENS = ("approvals", "masterdata", "adjustments", "reports", "livecard")


def _require_backup_reader(user):
    if not any(s in effective_permissions(user) for s in BACKUP_SCREENS):
        raise HTTPException(status_code=403,
            detail="Only office and admin accounts can download a full backup.")


def _coerce_row(model, row):
    """A JSON row back into the types its columns expect - dates and
    times come out of JSON as strings."""
    from sqlalchemy import Date, DateTime
    out = {}
    cols = {c.name: c for c in model.__table__.columns}
    for key, val in dict(row).items():
        col = cols.get(key)
        if col is None:
            continue                       # a column this version no longer has
        if isinstance(val, str) and val:
            if isinstance(col.type, DateTime):
                try:
                    out[key] = datetime.fromisoformat(val)
                    continue
                except ValueError:
                    pass
            elif isinstance(col.type, Date):
                try:
                    out[key] = date.fromisoformat(val)
                    continue
                except ValueError:
                    pass
        out[key] = val
    return out


def restore_backup_data(db: Session, data: dict, keep_usernames: set) -> dict:
    """Put a snapshot back, whole.

    Children are emptied before parents and parents refilled before
    children, both orders taken from the schema, so no row is ever
    written pointing at one that is not there yet.

    Staff logins are the one exception: an admin restoring a snapshot
    must not delete the account they are signed in with, so logins that
    exist now are left alone and only missing ones are put back.
    """
    models_in_order = _backup_models()
    # Anything the snapshot does not carry is left exactly as it is - an
    # older backup cannot wipe a table it never knew about.
    present = [(n, m) for n, m in models_in_order
               if n in data or n in ("employee_summaries", "salary_adjustments")]

    def rows_for(name):
        if name in data:
            return data[name]
        return data.get({"employee_summaries": "summaries",
                         "salary_adjustments": "adjustments"}.get(name, name), [])

    for name, model in reversed(present):          # children first
        if model is models.User:
            continue
        db.query(model).delete(synchronize_session=False)
    db.flush()

    counts = {}
    for name, model in present:                    # parents first
        rows = rows_for(name)
        if model is models.User:
            # Logins already here are left alone, so the admin running
            # the restore keeps the account they are signed in with.
            # A missing one comes back with its own id where that id is
            # free - which keeps "who recorded this" pointing at the
            # right person - and is renumbered when it is not, as it
            # will be on a rebuilt server where a rescue admin already
            # holds id 1. A collision there used to abort the whole
            # restore.
            taken = {u.id for u in db.query(models.User).all()}
            restored = 0
            for r in rows:
                r = _coerce_row(model, r)
                if r.get("username") in keep_usernames:
                    continue
                if r.get("id") in taken:
                    r.pop("id", None)
                else:
                    taken.add(r.get("id"))
                db.add(model(**r))
                db.flush()
                restored += 1
            counts[name] = restored
            db.commit()
            continue
        for r in rows:
            db.add(model(**_coerce_row(model, r)))
        counts[name] = len(rows)
        db.commit()
    db.commit()
    return counts


def _add_missing_columns():
    """Lightweight migration: ALTER TABLE ADD COLUMN for anything the
    models declare but the live table doesn't have yet."""
    from sqlalchemy import inspect, text
    type_sql = {"VARCHAR": "VARCHAR", "FLOAT": "DOUBLE PRECISION", "DATE": "DATE",
                "INTEGER": "INTEGER", "BOOLEAN": "BOOLEAN", "TEXT": "TEXT",
                "DATETIME": "TIMESTAMP WITH TIME ZONE"}
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in have:
                    continue
                t = type_sql.get(str(col.type).split("(")[0].upper())
                if not t:
                    continue
                try:
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN {col.name} {t}'))
                    print(f"Added column {table.name}.{col.name}")
                    # A new column arrives empty on every existing row.
                    # Where the model declares a plain default, apply it
                    # to what is already there - otherwise hundreds of
                    # records sit with nothing in a field the app now
                    # expects to be filled.
                    d = getattr(col.default, "arg", None) if col.default is not None else None
                    if isinstance(d, (str, int, float, bool)):
                        val = f"'{d}'" if isinstance(d, str) else (
                            "TRUE" if d is True else "FALSE" if d is False else str(d))
                        conn.execute(text(
                            f'UPDATE {table.name} SET {col.name} = {val} WHERE {col.name} IS NULL'))
                        print(f"  backfilled {table.name}.{col.name} = {d}")
                except Exception as e:
                    print(f"Could not add {table.name}.{col.name}: {e}")
    # Indexes the models declare on a column added later (ALTER TABLE does
    # not make them): made once, so lookups stay quick as the tables grow.
    have_ix = set()
    for tname in existing_tables:
        try:
            have_ix |= {i["name"] for i in insp.get_indexes(tname)}
        except Exception:
            pass
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        for ix in table.indexes:
            if ix.name in have_ix or ix.unique:
                continue
            cols = ", ".join(c.name for c in ix.columns)
            try:
                with engine.begin() as conn:
                    conn.execute(text(f'CREATE INDEX IF NOT EXISTS {ix.name} ON {table.name} ({cols})'))
                print(f"Added index {ix.name}")
            except Exception as e:
                print(f"Could not add index {ix.name}: {e}")


AUTO_BACKUP_KEEP_DAYS = 7

# Taken by the system as a matter of course, rather than by someone who
# meant to. Only one of these is kept per day, and they are the ones
# pruned; a manual backup, or the one taken before a store clearance,
# was deliberate and is never cleared out from under whoever took it.
ROUTINE_TRIGGERS = ("auto", "daily")


def _todays_routine_backup(db: Session):
    """Today's routine snapshot, if one has already been taken."""
    # only the id - loading the snapshot itself on every login cost a full copy of the data in memory
    return (db.query(models.Backup.id)
              .filter(models.Backup.trigger.in_(ROUTINE_TRIGGERS),
                      func.date(models.Backup.created_at) == _dubai_today())
              .first())

_AUTO_BACKUP_LOCK = threading.Lock()


def start_auto_backup():
    """The day's automatic backup, on its own thread with its own connection (13/12/2026). It used to run inside the
    first sign-in of the day: about 110 seconds in which the one worker answered nobody - the app showed "Working
    offline" to everyone (12/12 and 13/12). One at a time; a second sign-in meanwhile does not start another."""
    if not _AUTO_BACKUP_LOCK.acquire(blocking=False):
        return

    def run():
        db_ = SessionLocal()
        try:
            maybe_create_auto_backup(db_)
        except Exception as e:
            db_.rollback()
            print(f"auto backup failed: {e}", flush=True)
        finally:
            db_.close()
            _AUTO_BACKUP_LOCK.release()
    try:
        threading.Thread(target=run, name="auto-backup", daemon=True).start()
    except Exception:
        _AUTO_BACKUP_LOCK.release()


def maybe_create_auto_backup(db: Session):
    """
    Creates one 'auto' backup per calendar DAY, then prunes automatic
    backups down to the most recent AUTO_BACKUP_KEEP_DAYS - a rolling
    7-day window where day 8 replaces day 1.

    Runs on login rather than a cron job: this app has no scheduler
    process of its own, and a backup is only useful if the data has
    actually been touched, which requires someone to be signed in
    anyway. If nobody logs in on a given day there is nothing new to
    snapshot, so no backup is the correct outcome, not a missed one.

    Manual backups are never pruned - only the automatic ones - so a
    snapshot someone deliberately took before a risky change is never
    silently deleted out from under them.
    """
    if not _todays_routine_backup(db):
        data = build_backup_data(db)
        db.add(models.Backup(created_by=None, trigger="auto", data=_backup_dump(data)))   # compressed, like the others
        db.commit()

    # Prune: keep only the newest N automatic backups.
    old_auto = [i for (i,) in db.query(models.Backup.id)        # ids only - not a copy of the data each
                .filter(models.Backup.trigger.in_(ROUTINE_TRIGGERS))
                .order_by(models.Backup.created_at.desc())
                .offset(AUTO_BACKUP_KEEP_DAYS).all()]
    if old_auto:
        db.query(models.Backup).filter(models.Backup.id.in_(old_auto)).delete(synchronize_session=False)
        db.commit()


# Deliberately under /backup/ rather than a new /admin/ prefix: nginx
# only forwards the API paths listed in its rule, and anything else
# falls through to the frontend, where a POST comes back 405. Reusing a
# prefix that already works means no server config change to deploy
# this - and it belongs with the backups anyway, since it takes one.
@app.post("/backup/store-reset")
def store_reset(payload: dict = Body(...), db: Session = Depends(get_db),
                user: models.User = Depends(auth.require_admin)):
    """Empty the store before it goes live, and touch nothing else.

    The store was filled with practice entries while it was being built,
    at a time when attendance and payroll were already running on real
    data. So this clears the store side only - every stock movement,
    material request and purchase order - and the attendance tables are
    not even named here, let alone deleted from.

    Two things are kept unless explicitly asked for, because they are
    usually typed-up master lists rather than practice:
      the material list  - thousands of items, imported once
      the supplier list  - names, TRNs and payment terms

    Admin only, the exact words must be typed, and a full backup is
    taken first and kept on the server, so this can be undone.
    """
    payload = payload or {}
    if payload.get("confirm") != "CLEAR STORE":
        raise HTTPException(status_code=400,
            detail='Type CLEAR STORE exactly to confirm.')

    also_materials = bool(payload.get("clear_materials"))
    also_suppliers = bool(payload.get("clear_suppliers"))

    # A copy of everything first, so a mistake here costs a restore and
    # not the data.
    db.add(models.Backup(created_by=user.id, trigger="before-store-reset",
                         data=_backup_dump(build_backup_data(db))))
    db.commit()

    # Child rows first, so nothing is left pointing at a deleted parent.
    targets = [("order lines", models.PurchaseOrderLine),
               ("purchase orders", models.PurchaseOrder),
               ("request lines", models.MaterialRequestLine),
               ("material requests", models.MaterialRequest),
               ("stock movements", models.StoreMovement)]
    if also_suppliers:
        targets.append(("suppliers", models.Supplier))
    if also_materials:
        targets.append(("materials", models.StoreItem))

    cleared = {}
    for label, model in targets:
        cleared[label] = db.query(model).delete(synchronize_session=False)
    db.commit()

    log_action(db, user.id, "store_reset",
               ", ".join(f"{n} {k}" for k, n in cleared.items() if n) or "nothing to clear")

    kept = {
        "materials": db.query(models.StoreItem).count(),
        "suppliers": db.query(models.Supplier).count(),
        # Named in the reply on purpose: the one thing worth confirming
        # after a clearance is that the live side is still standing.
        "attendance days": db.query(models.DailyRow).count(),
        "workers": db.query(models.Employee).count(),
        "sites": db.query(models.Site).count(),
    }
    return {"ok": True, "cleared": cleared, "kept": kept,
            "detail": f"Store cleared. Attendance and payroll untouched - "
                      f"{kept['attendance days']} attendance days still on file. "
                      f"Requests start again at MR-0001 and orders at IC/LPO/{LPO_START_NO}. "
                      f"A backup taken just before this is at the top of the list below."}


@app.post("/backup/fresh-start")
def fresh_start(payload: dict = Body(...), db: Session = Depends(get_db),
                 user: models.User = Depends(auth.require_admin)):
    """Clear the test data before going live, keeping the master lists.

    Kept: workers with their company, sites, engineers, the material
    list and every staff login. Cleared: attendance, payroll summaries,
    salary adjustments, stock movements, requests, suppliers and the
    activity log.

    Admin only, and the exact words must be typed - this empties the
    company's records and there is no undo beyond the backup it takes
    first. That backup is kept on the server so it can be restored from
    the list below, whatever else happens.
    """
    if (payload or {}).get("confirm") != "CLEAR EVERYTHING":
        raise HTTPException(status_code=400,
            detail='Type CLEAR EVERYTHING exactly to confirm.')

    # A copy of everything first, kept as a normal backup so it can be
    # restored from Settings if today's figures turn out to be needed.
    db.add(models.Backup(created_by=user.id, trigger="before-fresh-start",
                         data=_backup_dump(build_backup_data(db))))
    db.commit()

    cleared = {}
    # Child-first, so nothing is left pointing at a deleted row.
    for label, model in (("order lines", models.PurchaseOrderLine),
                         ("purchase orders", models.PurchaseOrder),
                         ("request lines", models.MaterialRequestLine),
                         ("material requests", models.MaterialRequest),
                         ("stock movements", models.StoreMovement),
                         ("suppliers", models.Supplier),
                         ("salary adjustments", models.SalaryAdjustment),
                         ("payroll summaries", models.EmployeeSummary),
                         ("attendance days", models.DailyRow)):
        cleared[label] = db.query(model).delete(synchronize_session=False)
    db.commit()
    # The activity log goes last, so this clearance is itself recorded.
    db.query(models.AuditLog).delete(synchronize_session=False)
    db.commit()
    log_action(db, user.id, "fresh_start",
               ", ".join(f"{n} {k}" for k, n in cleared.items() if n))

    kept = {
        "workers": db.query(models.Employee).count(),
        "sites": db.query(models.Site).count(),
        "engineers": db.query(models.Engineer).count(),
        "materials": db.query(models.StoreItem).count(),
        "staff logins": db.query(models.User).count(),
    }
    return {"ok": True, "cleared": cleared, "kept": kept,
            "detail": "Cleared. A backup of what was removed is at the top of the "
                      "backup list, and request numbering starts again at MR-0001."}


@app.post("/backup/create")
def create_backup(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """Any signed-in user can take a backup - it's a data-safety net,
    not something that should be gated behind admin access."""
    data = build_backup_data(db)
    b = models.Backup(created_by=user.id, trigger="manual", data=json.dumps(data, default=str))
    db.add(b)
    db.commit()
    db.refresh(b)
    log_action(db, user.id, "create_backup")
    return {"id": b.id, "created_at": b.created_at.isoformat(), "trigger": b.trigger}


@app.get("/backup/list")
def list_backups(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    # The columns the list shows, never the copies themselves (17 Nov 2026: loading whole rows here read every
    # snapshot - over a GB - into memory, the app was stopped at its 2.5 GB cap and the pages said "offline").
    rows = (
        db.query(models.Backup.id, models.Backup.created_at, models.Backup.trigger, models.User.username)
        .outerjoin(models.User, models.Backup.created_by == models.User.id)
        .order_by(models.Backup.created_at.desc())
        .limit(120)
        .all()
    )
    return [
        {"id": bid, "created_at": at.isoformat(), "trigger": trig,
         "created_by": username or ("automatic" if trig == "auto" else "unknown")}
        for bid, at, trig, username in rows
    ]


@app.get("/backup/latest/download")
def download_latest_backup(token: str = None, db: Session = Depends(get_db)):
    """A complete copy of the system for whoever is signed in.

    The point is that the company's data ends up on several machines
    rather than only the one server, so anyone using the app can hold a
    copy. Every table is included, so any of these files can rebuild the
    business.

    Password hashes are the one thing removed. They are of no use in a
    restore - existing logins are kept and missing ones come back with
    their names, roles and permissions, needing a fresh password - and
    a file sitting in a Downloads folder should not carry them.
    """
    user = auth.get_download_user_from_token(token, db)
    # A full copy carries every worker's pay, so it goes only to the
    # machines that are allowed to see pay anyway. A site engineer or
    # store keeper holding a copy would undo the salary privacy the rest
    # of the app enforces.
    # Only someone who can already see pay in the app gets a file that
    # carries every salary. Approvals marks the office desk; the payroll
    # screens mark an admin. A site engineer, or a store keeper whose
    # login is office in name but store-only in permissions, is not
    # handed one.
    _require_backup_reader(user)
    data = _without_password_hashes(build_backup_data(db))
    data["downloaded_by"] = user.username
    body = json.dumps(data, default=str)
    # Keep one snapshot a day on the server as well, so the two copies
    # match and the list does not fill with one row per person per day.
    today = _dubai_today()
    # One routine snapshot a day, whatever prompted it. Signing in takes
    # one and downloading a copy took another, so a day with both held
    # two identical snapshots of the whole company - and a day that also
    # had a store clearance held three. Only the deliberate ones, taken
    # before something risky, are kept alongside.
    if not _todays_routine_backup(db):
        db.add(models.Backup(created_by=user.id, trigger="daily",
                             data=_backup_dump(build_backup_data(db))))
        # Each snapshot is several megabytes, so old ones are cleared as
        # new ones arrive - otherwise the database quietly grows by a
        # copy of itself every day. Manual backups are left alone: those
        # were taken deliberately, usually before something risky.
        cutoff = datetime.now(timezone.utc) - timedelta(days=BACKUP_KEEP_DAYS)
        db.query(models.Backup).filter(models.Backup.trigger.in_(ROUTINE_TRIGGERS),
                                       models.Backup.created_at < cutoff).delete(synchronize_session=False)
        db.commit()
    buf = io.BytesIO(body.encode("utf-8"))
    return StreamingResponse(
        buf, media_type="application/json",
        headers={"Content-Disposition":
                 f'attachment; filename=Infinia_Full_Backup_{today.isoformat()}.json'},
    )


@app.get("/backup/{backup_id}/download")
def download_backup(backup_id: int, token: str, db: Session = Depends(get_db)):
    """One stored snapshot, for whoever may already see pay.

    This is the same complete copy of the company that
    /backup/latest/download hands out, and it was handed to anyone
    signed in: a site engineer or store keeper with a download token
    could take every salary, every login and the audit log with them.
    The gate its twin has always carried belongs here too, and so does
    taking the stored passwords out on the way.
    """
    user = auth.get_download_user_from_token(token, db)
    _require_backup_reader(user)
    b = db.query(models.Backup).filter(models.Backup.id == backup_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Backup not found.")
    log_action(db, user.id, "download_backup", f"backup #{backup_id}")
    body = json.dumps(_without_password_hashes(_backup_json(b)), default=str)
    buf = io.BytesIO(body.encode("utf-8"))
    ts = b.created_at.date().isoformat()
    return StreamingResponse(
        buf, media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename=Infinia_Backup_{ts}_{backup_id}.json"},
    )


@app.post("/backup/{backup_id}/restore")
def restore_backup(backup_id: int, db: Session = Depends(get_db),
                    user: models.User = Depends(require_screen("settings_data"))):
    """
    Put the whole system back as it stood when the snapshot was taken.

    Admin only, unlike taking a backup - this overwrites current data,
    so it stays behind the higher bar. Every table the snapshot carries
    is replaced: workers, sites, engineers, attendance, payroll,
    adjustments, the store, purchase orders, settings and the activity
    log. Anything the snapshot does not carry is left alone, so an older
    backup cannot wipe a table it never knew about.

    Staff logins are the exception: those on the server now are kept, so
    the admin doing the restore cannot lock themselves out, and only
    missing ones are put back.
    """
    b = db.query(models.Backup).filter(models.Backup.id == backup_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Backup not found.")
    data = _backup_json(b)

    keep = {u.username for u in db.query(models.User).all()}
    counts = restore_backup_data(db, data, keep)
    files = restore_backup_files(data.get("files") or {})
    if files:
        counts["files"] = len(files)

    log_action(db, user.id, "restore_backup",
               f"restored from backup #{backup_id}: "
               + ", ".join(f"{n} {c}" for n, c in counts.items() if c))
    return {"ok": True, "restored_from": backup_id, "restored": counts,
            "detail": "Restored " + ", ".join(f"{c} {n.replace('_', ' ')}"
                                               for n, c in counts.items() if c) + "."}



@app.delete("/backup/{backup_id}")
def delete_backup(backup_id: int, db: Session = Depends(get_db),
                   user: models.User = Depends(require_screen("settings_data"))):
    """
    Remove a single backup. Useful for clearing out snapshots taken
    before a known-bad state, so nobody restores one by mistake later -
    a real risk, since a backup's date alone doesn't say whether the
    data inside it was correct.
    """
    at = db.query(models.Backup.created_at).filter(models.Backup.id == backup_id).scalar()   # not the copy itself
    if not db.query(models.Backup.id).filter(models.Backup.id == backup_id).first():
        raise HTTPException(status_code=404, detail="Backup not found")
    when = at.isoformat() if at else str(backup_id)
    db.query(models.Backup).filter(models.Backup.id == backup_id).delete(synchronize_session=False)
    db.commit()
    log_action(db, user.id, "delete_backup", f"#{backup_id} ({when})")
    return {"ok": True, "deleted": backup_id}


def _app_build():
    """The moment app.html last changed. A browser holding an older copy
    of the page compares this with what it loaded and fetches afresh."""
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    # 23/11/2026: the same fingerprint the page carries inside it (app-version.json is written with app.html), so a
    # page can tell for certain whether it IS the current one - not a guess from a note kept on the phone.
    try:
        with open(os.path.join(root, "app-version.json"), encoding="utf-8") as f:
            b = str((json.load(f) or {}).get("build") or "")
        if b:
            return b
    except (OSError, ValueError):
        pass
    try:
        return int(os.path.getmtime(os.path.join(root, "app.html")))
    except OSError:
        return 0


@app.get("/health")
def health_check():
    return {"status": "ok", "build": _app_build()}


# ---------------------------------------------------------------------
# STORE / INVENTORY
# ---------------------------------------------------------------------
CENTRAL = ""   # empty location string means the central store
CENTRAL_LABEL = "Central store"


def i_unit(row):
    """The unit on a report row, for a sentence that reads naturally."""
    return (row.get("unit") or "").strip() or "off"


def _drop_empty(rows, *cols):
    """Take out a column nothing in this report filled in.

    A slip number or a remark earns a column when somebody has written
    one. A column of dashes all the way down the page is not
    information - it is a wider report saying nothing, and on paper it
    squeezes the columns that do say something."""
    for col in cols:
        if all((r.get(col) or "-") == "-" for r in rows):
            for r in rows:
                r.pop(col, None)
    return rows


def _price_book(db, items):
    """What each material cost when it was bought, in date order: the LPO
    rate (after the order's discount, before VAT) and any cost written on
    a receipt. Cancelled orders are left out. An LPO line without a
    material picked is matched on the material's name."""
    import bisect
    by_name = {}
    for i in items.values():
        by_name.setdefault((i.name or "").strip().lower(), i.id)
    book = {}
    q = (db.query(models.PurchaseOrderLine, models.PurchaseOrder)
           .join(models.PurchaseOrder, models.PurchaseOrder.id == models.PurchaseOrderLine.order_id)
           .filter(models.PurchaseOrderLine.rate > 0))
    for ln, po in q.all():
        if (po.status or "issued") == "cancelled" or not po.order_date:
            continue
        iid = ln.item_id or by_name.get((ln.description or "").strip().lower())
        if not iid:
            continue
        rate = float(ln.rate or 0) * (1 - float(po.discount_pct or 0) / 100)
        book.setdefault(iid, []).append((po.order_date, round(rate, 4), po.ref))
    for m in db.query(models.StoreMovement).filter(models.StoreMovement.kind == "in",
                                                   models.StoreMovement.unit_cost > 0).all():
        book.setdefault(m.item_id, []).append((m.moved_on, round(float(m.unit_cost), 4), (m.reference or "").strip()))
    for v in book.values():
        v.sort(key=lambda t: t[0])

    def price(iid, on):
        """The latest price on or before that day; failing that, the
        first one known after it. None when it was never priced."""
        v = book.get(iid)
        if not v:
            return None
        k = bisect.bisect_right([t[0] for t in v], on) if on else len(v)
        return v[k - 1][1] if k else v[0][1]
    return price


MOVE_TYPES = {"out": "From store", "transfer": "Moved between sites", "direct": "Delivered direct"}


def _place_label(loc):
    """A location as it should read on paper. The central store is an
    empty string in the ledger, which prints as a blank column and looks
    like missing data rather than the yard."""
    return (loc or "").strip() or CENTRAL_LABEL

# What a site can still be holding.
#
# A consumable is spent where it is used. Fifty bags of cement sent to
# 901 are in the wall within a day or two, so carrying them as stock at
# that site forever makes every site look like a warehouse and buries
# the few things that really are there - the drill that has to come
# back, the hired scaffolding somebody is paying for by the week.
#
# In the central store everything is stock, consumables included,
# because there it genuinely is sitting on a shelf. It is only at a site
# that a consumable stops being stock. What was sent is not lost: it
# stays in the ledger and shows as what was last sent there, which is
# the question a keeper actually asks before sending more.
# Changed 27-Oct-2026 (Praveen): every type is shown where it is - a consumable sent to a site is counted there until
# it comes back (returned) or is written off, so the store and the site lists show assets, consumables and rentals.
HELD_AT_SITE = ("returnable", "asset", "rental", "consumable")
# Tools and equipment that go out and come back (the issue-and-return register) - not consumables.
TOOL_TYPES = ("returnable", "asset", "rental")


def _held_at_site(item) -> bool:
    return (getattr(item, "item_type", "") or "consumable") in HELD_AT_SITE


def _ever_stocked(db) -> set:
    """Item ids the store has ever received. A material that has never
    come in is not "running low" - it is not stocked yet - and on the
    first morning of an empty store, saying otherwise put a warning
    against every material with a reorder level, before anything had
    happened at all."""
    M = models.StoreMovement
    return {iid for (iid,) in db.query(M.item_id).filter(M.kind == "in").distinct().all()}


def _stock_map(db: Session, upto: date = None, by_owner: bool = False):
    """
    Current quantity of every item at every location, derived from the
    movement ledger rather than stored - so a balance can never drift
    away from the history that produced it.

    Returns {(item_id, location): qty}. 'upto' gives the position as at
    a date, which is what makes stock-as-at reporting possible.

    by_owner returns {(item_id, location, owner_id): qty} instead, where
    owner_id None means ours and a supplier id means hired in from that
    trader. Every caller that does not ask for it gets exactly the
    figures it got before, summed across owners - the yard holding 240
    standards is still 240 whoever they belong to.

    Summed by the database, not in Python. The first version loaded
    every movement as an object and added them up one by one - fine
    with a few hundred, a noticeable wait with a couple of years of
    them, and every store screen asks for this several times over.
    Three grouped sums come back as a few hundred rows however long
    the ledger grows. The arithmetic is exactly what it was:
      in / adjust        -> +qty at location
      lost               -> -qty at from_location
      out/return/transfer -> -qty at from_location, +qty at location
    """
    M = models.StoreMovement
    cols = [M.item_id, M.kind, M.from_location, M.location]
    if by_owner:
        cols.append(M.owner_id)
    base = db.query(*cols, func.sum(M.qty))
    if upto:
        base = base.filter(M.moved_on <= upto)
    rows = base.group_by(*cols).all()
    stock = {}
    def add(key, q):
        stock[key] = stock.get(key, 0) + q
    for row in rows:
        if by_owner:
            item_id, kind, frm, loc, owner, total = row
            # Whose it is travels with the quantity, so a key is only
            # ever added to by movements of the same ownership - hired
            # stock cannot be issued out of the owned pile.
            here, there = (item_id, frm, owner), (item_id, loc, owner)
        else:
            item_id, kind, frm, loc, total = row
            here, there = (item_id, frm), (item_id, loc)
        total = float(total or 0)
        if kind in ("in", "adjust"):
            add(there, total)
        elif kind in ("lost", "hire_return"):
            # Both leave our books where they stood: one written off,
            # the other handed back to the trader who owns it.
            add(here, -total)
        elif kind in ("out", "return", "transfer"):
            add(here, -total)
            add(there, total)
    return stock


def _rental_supplier_map(db: Session):
    """Which trader each rental material belongs to.

    A material marked Rental IS rented - that is what the type means,
    and the supplier named on the material is who it is rented from.
    Ownership recorded on a movement is the finer case, for something
    owned that happens to be hired in as well; it wins where it is set,
    because it describes a particular quantity rather than a material.
    """
    out = {}
    by_key = None                                  # every supplier read once, not once per material
    for it in db.query(models.StoreItem).filter(models.StoreItem.item_type == "rental").all():
        sid = None
        if (it.rental_supplier or "").strip():
            if by_key is None:
                by_key = {}
                for sp in db.query(models.Supplier.id, models.Supplier.name_key).order_by(models.Supplier.id).all():
                    by_key.setdefault(sp[1], sp[0])
            sid = by_key.get(_supplier_key(it.rental_supplier))
        out[it.id] = sid
    return out


def _rental_positions(db: Session, supplier_id: int = None, upto: date = None):
    """Every quantity of rented material and where it stands.

    Keyed {(item_id, location, owner_id): qty}, where owner_id is what
    the ledger recorded - often nothing, because a Rental material is
    rented whether or not anyone said so on the movement. Settling a
    return has to put the stock back under the same name it went in
    under, or a location is driven negative to make a total agree.
    """
    rentals = _rental_supplier_map(db)
    out = {}
    for (item_id, loc, owner), qty in _stock_map(db, upto=upto, by_owner=True).items():
        if qty <= 1e-9:
            continue
        whose = owner if owner is not None else rentals.get(item_id, "NOT_RENTAL")
        if whose == "NOT_RENTAL":
            continue                      # owned material, not rented from anyone
        if item_id not in rentals and owner is None:
            continue
        if supplier_id is not None and whose != supplier_id:
            continue
        out[(item_id, loc, owner)] = qty
    return out


def _draw_from(positions, item_id, qty, prefer=""):
    """Take a quantity of rented material off, from where it stands.

    The place the lorry loaded from goes first, then anywhere else
    holding it, so the ledger records the return against the locations
    that really gave it up - and under the same owner the quantity was
    booked with. Returns [(location, owner_id, qty)], and shortens the
    positions it was given so several draws run off one pool.
    """
    out = []
    here = sorted([(loc, owner, q) for (i, loc, owner), q in positions.items()
                   if i == item_id and q > 1e-9],
                  key=lambda x: (x[0] != prefer, x[0]))
    left = qty
    for loc, owner, have in here:
        if left <= 1e-9:
            break
        take = min(have, left)
        positions[(item_id, loc, owner)] = have - take
        out.append((loc, owner, take))
        left -= take
    return out, left


def _is_rented(db: Session, item_id: int) -> bool:
    """Whether any of this material is rented - used only to word a
    message, so a store with nothing on rent is never told its own stock
    is 'ours' as though there were another kind."""
    it = db.query(models.StoreItem).filter(models.StoreItem.id == item_id).first()
    if it is not None and it.item_type == "rental":
        return True
    return db.query(models.StoreMovement.id).filter(
        models.StoreMovement.item_id == item_id,
        models.StoreMovement.owner_id.isnot(None)).first() is not None


def _on_rent(db: Session, supplier_id: int = None, upto: date = None, location: str = None):
    """Every rented material in hand, from whom, and since when.

    A material marked Rental is rented, wherever it was entered and
    however its movements were booked - the type is the answer, and
    anything else is an explanation the store keeper should not have to
    hear. The supplier named on the material says whose it is; a
    movement that names an owner outright overrides it, which is how an
    owned material hired in as well is kept apart.

    One entry per (item, supplier), with the quantity in hand and the
    date it came, which is what turns "60 standards" into "60
    standards, out 34 days".
    """
    rentals = _rental_supplier_map(db)
    held, where = {}, {}
    for (item_id, loc, owner), qty in _stock_map(db, upto=upto, by_owner=True).items():
        if qty <= 1e-9:
            continue
        if owner is None and item_id not in rentals:
            continue                       # owned material, not rented
        whose = owner if owner is not None else rentals.get(item_id)
        if supplier_id is not None and whose != supplier_id:
            continue
        # Asked for one place, answer for that place only - the figure
        # on screen has to be the figure standing there, or a site count
        # cannot be checked against it.
        if location is not None and (loc or "") != location:
            continue
        held[(item_id, whose)] = held.get((item_id, whose), 0) + qty
        spot = where.setdefault((item_id, whose), {})
        name = loc or CENTRAL
        spot[name] = round(spot.get(name, 0) + qty, 2)
    if not held:
        return []
    # When it came. Any movement that first brought the material in
    # counts, receipts and corrections alike - a rental with no date
    # beside it is the one nobody chases.
    firsts = dict(
        ((i, o), d) for i, o, d in
        db.query(models.StoreMovement.item_id, models.StoreMovement.owner_id,
                 func.min(models.StoreMovement.moved_on))
          .filter(models.StoreMovement.kind.in_(("in", "adjust")),
                  models.StoreMovement.qty > 0)
          .group_by(models.StoreMovement.item_id, models.StoreMovement.owner_id).all())
    # Each delivery on its own: 50 ledgers on the 1st and 10 more a week later are two hires, out 27 and
    # 20 days - not 60 out since the 1st. What has gone back is taken off the oldest first (the first in
    # is the first returned), so the dates left are those of what is still standing.
    receipts = {}
    M_ = models.StoreMovement
    q_rec = db.query(M_.item_id, M_.owner_id, M_.moved_on, M_.qty).filter(M_.kind.in_(("in", "adjust")), M_.qty > 0,
                                                                         M_.item_id.in_({k[0] for k in held}))
    if upto is not None:
        q_rec = q_rec.filter(M_.moved_on <= upto)
    for i, o, d, q in q_rec.order_by(M_.moved_on, M_.id).all():
        receipts.setdefault((i, o), []).append((d, float(q or 0)))
    items = {i.id: i for i in db.query(models.StoreItem).all()}
    sups = {s.id: s for s in db.query(models.Supplier).all()}
    today = _dubai_today()
    out = []
    for (item_id, whose), qty in held.items():
        it, sup = items.get(item_id), sups.get(whose)
        since = firsts.get((item_id, whose)) or firsts.get((item_id, None))
        recs = receipts.get((item_id, whose)) or receipts.get((item_id, None)) or []
        batches, left = [], qty
        for d, q in reversed(recs):              # the newest deliveries are the ones still out
            if left <= 1e-9:
                break
            take = min(q, left)
            batches.append({"since": d.isoformat(), "qty": round(take, 2), "days": (today - d).days})
            left -= take
        if left > 1e-9 and since:                # more in hand than the deliveries on file explain
            batches.append({"since": since.isoformat(), "qty": round(left, 2), "days": (today - since).days})
        batches.sort(key=lambda b: b["since"])
        if batches:
            since = date.fromisoformat(batches[0]["since"])
        out.append({
            "item_id": item_id,
            "code": it.code if it else "", "name": it.name if it else "(removed)",
            "unit": it.unit if it else "", "item_type": it.item_type if it else "",
            "supplier_id": whose,
            # A rental material with nobody named still shows, because a
            # hidden one is how it goes back unaccounted for.
            "supplier": sup.name if sup else "(no supplier set)",
            "qty": round(qty, 2),
            "since": since.isoformat() if since else "",
            "days": (today - since).days if since else 0,
            # one entry a delivery still out: when it came, how many, how long
            "batches": batches,
            # Where it is standing, so a rental can be counted against
            # the site holding it rather than one number for everywhere.
            "by_location": where.get((item_id, whose), {}),
        })
    out.sort(key=lambda r: (r["supplier"].lower(), r["name"].lower()))
    return out


# The old name, kept so nothing that still calls it breaks.
_on_hire = _on_rent


# ---- ONE RULE for rental stock (01 Nov 2026, owner: "if any items are rental - even if I add it as rental, even
# if I get it from the purchase as rental - it must be under rental") -------------------------------------------
# Whatever screen books it, stock that comes in is put right before it is written:
#   - into a Rental material with no supplier said: it is the rental supplier's (the supplier on the delivery when
#     that is a supplier on file, else the material's rental supplier);
#   - in as a supplier's (rental) onto one of our own materials: it goes onto that material's Rental twin
#     ('Ledger 1.2M' -> 'Rental Ledger 1.2M', made if there is none), so our own Asset / Consumable stock and
#     the supplier's rental stock are never one row.
# A movement can opt out with m._rental_rule_off = True (the data correction moving old rows, a reassignment
# that says exactly where each part goes).
def _rental_rule_before_flush(session, flush_context, instances):
    news = [o for o in session.new if isinstance(o, models.StoreMovement)
            and (o.kind or "") in ("in", "adjust") and not getattr(o, "_rental_rule_off", False)]
    if not news:
        return
    import purchasing as _pu
    with session.no_autoflush:
        for m in news:
            item = m.item if m.item is not None else (session.get(models.StoreItem, m.item_id) if m.item_id else None)
            if item is None:
                continue
            if m.owner_id is None and (item.item_type or "") == "rental":
                if (m.kind or "") == "adjust" and float(m.qty or 0) < 0:
                    continue                      # a count taking stock off: drawn from whoever holds it
                keys = [k for k in (_supplier_key(m.supplier or ""), _supplier_key(item.rental_supplier or "")) if k]
                sup = None
                for k in keys:
                    sup = session.query(models.Supplier).filter(models.Supplier.name_key == k).first()
                    if sup is not None:
                        break
                if sup is not None:
                    m.owner_id = sup.id
                    if not (m.supplier or "").strip():
                        m.supplier = sup.name
                    m.notes = ((m.notes or "") + (" - " if (m.notes or "").strip() else "") + "rental (supplier's)")[:500]
            elif m.owner_id is not None and (item.item_type or "") != "rental":
                sup = session.get(models.Supplier, m.owner_id)
                ri, _how = _pu.rental_item_for(session, item, sup, flush=False)
                m.item = ri
                if ri.id:
                    m.item_id = ri.id


from sqlalchemy import event as _sa_event                  # noqa: E402
from sqlalchemy.orm import Session as _SaSession           # noqa: E402
if not getattr(_SaSession, "_infinia_rental_rule", False):
    _sa_event.listen(_SaSession, "before_flush", _rental_rule_before_flush)
    _SaSession._infinia_rental_rule = True


def _supplier_key(name: str) -> str:
    """Fold a supplier name to a comparison key: lower case, punctuation
    dropped, spacing collapsed, and the usual trading suffixes removed.
    "AL RAHA TRADING LLC", "Al-Raha Trading" and "al raha  trading llc."
    all land on "al raha", so one supplier is one record."""
    s = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower())
    s = " ".join(s.split())
    for suffix in (" llc", " l l c", " trading", " general trading", " co", " company",
                   " est", " establishment", " fzc", " fze", " ltd", " limited"):
        while s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    return s


def _tidy_supplier_name(name: str) -> str:
    """Store the name the way it should be read: each word capitalised,
    but abbreviations people write in capitals (LLC, FZE, ADNOC) kept."""
    keep = {"llc", "fze", "fzc", "uae", "adnoc", "gi", "pvc", "upvc", "ppr", "opc"}
    out = []
    for w in " ".join((name or "").split()).split(" "):
        if not w:
            continue
        if w.lower() in keep:
            out.append(w.upper())
        elif w[1:] != w[1:].lower() and w[1:] != w[1:].upper():
            out.append(w)                      # written in mixed case on purpose (SafeGuard, McLaren): kept as typed
        else:
            out.append(w[0].upper() + w[1:].lower())
    return " ".join(out)


def _find_or_create_supplier(db, name, contact_person="", phone=""):
    """Look a supplier up by its folded key, creating it the first time.
    Contact details fill in as they are learned: a blank phone today is
    filled by tomorrow's delivery note, but an existing one is never
    overwritten with an empty box."""
    key = _supplier_key(name)
    if not key:
        return None
    sup = db.query(models.Supplier).filter(models.Supplier.name_key == key).first()
    if not sup:
        sup = models.Supplier(name=_tidy_supplier_name(name), name_key=key,
                              contact_person=_proper_name((contact_person or "").strip()),
                              phone=(phone or "").strip(), active=True)
        db.add(sup)
        db.flush()
        return sup
    if contact_person and contact_person.strip():
        sup.contact_person = _proper_name(contact_person.strip())
    if phone and phone.strip():
        sup.phone = phone.strip()
    return sup


# What the purchase manager types on an order is the latest word on the
# supplier: the supplier list takes it, so the list never has to be kept
# up by hand. A box left empty on the order never blanks the list, and
# the order's default terms ("Due on Receipt") only fill empty terms.
LPO_SUPPLIER_FIELDS = (("trn", "supplier_trn", "TRN"), ("contact_person", "supplier_contact", "contact"),
                       ("phone", "supplier_phone", "phone"), ("email", "supplier_email", "email"),
                       ("address", "supplier_address", "address"), ("payment_terms", "terms", "terms"))


def _supplier_from_lpo(db, supplier, src, user=None):
    """Copy an order's supplier details onto the supplier record. src is
    the order payload or a saved order. Returns what changed."""
    if not supplier:
        return []
    changed = []
    for field, attr, label in LPO_SUPPLIER_FIELDS:
        v = " ".join(str(getattr(src, attr, "") or "").split()) if field != "address" else str(getattr(src, attr, "") or "").strip()
        if not v:
            continue
        cur = (getattr(supplier, field, "") or "").strip()
        if field == "payment_terms" and cur and v.lower() == "due on receipt":
            continue
        if field == "contact_person":
            v = _proper_name(v)
        if v != cur:
            setattr(supplier, field, v)
            changed.append(label)
    if not supplier.active and not getattr(supplier, "deleted_at", None):   # a deleted one stays deleted
        supplier.active = True
        changed.append("back on the list")
    return changed


def _suppliers_from_old_lpos(db):
    """Orders raised before the list learned from them: link each to its
    supplier (creating it) and fill the supplier's empty boxes from its
    most recent order. Only empty boxes - anything already on the list
    stays as it is."""
    changed = 0
    orders = (db.query(models.PurchaseOrder).filter(models.PurchaseOrder.status != "cancelled")
                .order_by(models.PurchaseOrder.id.desc()).all())
    for o in orders:
        sup = None
        if o.supplier_id:
            sup = db.query(models.Supplier).filter(models.Supplier.id == o.supplier_id).first()
        if not sup and (o.supplier_name or "").strip():
            sup = _find_or_create_supplier(db, o.supplier_name)
            if sup:
                o.supplier_id = sup.id
                changed += 1
        if not sup:
            continue
        for field, attr, _ in LPO_SUPPLIER_FIELDS:
            v = str(getattr(o, attr, "") or "").strip()
            if v and not (getattr(sup, field, "") or "").strip():
                setattr(sup, field, _proper_name(v) if field == "contact_person" else v)
                changed += 1
    db.commit()
    return changed



@app.get("/store/suppliers")
def list_suppliers(db: Session = Depends(get_db),
                    user: models.User = Depends(require_any_screen("store", "requests", "approvals"))):
    # Everything a purchase order prints, so choosing a supplier on the
    # LPO screen fills the TRN, address and terms rather than asking for
    # them again. rental: a supplier we rent from - the LPO's Rental tick is set by itself for them.
    import purchasing as _pu
    rent = _pu.rental_suppliers(db)
    return [{"id": s.id, "name": s.name, "contact_person": s.contact_person or "",
             "phone": s.phone or "", "notes": s.notes or "",
             "trn": s.trn or "", "email": s.email or "",
             "payment_terms": s.payment_terms or "", "rental": s.id in rent}
            for s in supplier_on_list(db.query(models.Supplier)).order_by(models.Supplier.name).all()]


# Everything a purchase order prints. A supplier saved from the master
# screen carries all of it or none of it: half a record is only found
# later, with an order already waiting to go out.
SUPPLIER_REQUIRED = (
    ("name", "the supplier's name"),
    ("contact_person", "a contact person"),
    ("phone", "a phone number"),
    ("trn", "the TRN"),
    ("email", "an email address"),
    ("payment_terms", "payment terms"),
)


def _check_supplier_complete(payload):
    missing = [label for field, label in SUPPLIER_REQUIRED
               if not (getattr(payload, field, "") or "").strip()]
    if missing:
        raise HTTPException(status_code=400, detail="Still needed: " + ", ".join(missing) + ".")


@app.post("/store/suppliers")
def save_supplier(payload: schemas.SupplierIn, db: Session = Depends(get_db),
                   user: models.User = Depends(require_any_screen("store", "requests", "approvals"))):
    _check_supplier_complete(payload)
    sup = _find_or_create_supplier(db, payload.name, payload.contact_person, payload.phone)
    if sup is not None and sup.deleted_at:
        # added again by hand under the name of one deleted earlier: the same record comes back on the list
        sup.deleted_at, sup.active = None, True
        log_action(db, user.id, "restore_supplier", f"Supplier {sup.name} (id {sup.id}) added back to the supplier list")
    if payload.notes:
        sup.notes = payload.notes
    # The details a purchase order needs, editable from the supplier
    # screen as well as learned from the orders themselves.
    for field in ("trn", "address", "email", "payment_terms"):
        v = (getattr(payload, field, "") or "").strip()
        if v:
            setattr(sup, field, v)
    db.commit()
    _copy_supplier_to_zoho(db, sup)
    return {"id": sup.id, "name": sup.name, "contact_person": sup.contact_person or "",
            "phone": sup.phone or ""}


@app.put("/store/suppliers/{supplier_id}")
def update_supplier(supplier_id: int, payload: schemas.SupplierIn,
                     db: Session = Depends(get_db),
                     user: models.User = Depends(require_any_screen("store", "requests", "approvals"))):
    """Edit a supplier in place. Renaming recomputes the folded key and
    refuses a name that would collide with another supplier - two
    records silently becoming aliases of each other is how contact
    numbers get lost."""
    sup = db.query(models.Supplier).filter(models.Supplier.id == supplier_id).first()
    if not sup or sup.deleted_at:
        raise HTTPException(status_code=404, detail="Supplier not found.")
    _check_supplier_complete(payload)
    name = _proper_name((payload.name or "").strip())
    key = _supplier_key(name)
    clash = db.query(models.Supplier).filter(models.Supplier.name_key == key,
                                              models.Supplier.id != supplier_id).first()
    if clash:
        raise HTTPException(status_code=400,
            detail=f'That name matches the existing supplier "{clash.name}".')
    sup.name = _tidy_supplier_name(name)
    sup.name_key = key
    sup.contact_person = _proper_name((payload.contact_person or "").strip())
    sup.phone = (payload.phone or "").strip()
    # These three were accepted and then dropped on the floor: an edit
    # that changed a TRN or the payment terms saved neither, and the old
    # value stayed on every order printed afterwards.
    sup.trn = (payload.trn or "").strip()
    sup.email = (payload.email or "").strip()
    sup.payment_terms = (payload.payment_terms or "").strip()
    if (payload.address or "").strip():
        sup.address = payload.address.strip()
    if payload.notes is not None:
        sup.notes = payload.notes
    db.commit()
    _copy_supplier_to_zoho(db, sup)
    return {"id": sup.id, "name": sup.name, "contact_person": sup.contact_person,
            "phone": sup.phone}


def _copy_supplier_to_zoho(db, sup):
    """The portal is the master supplier list: a linked supplier's change
    is copied to its Zoho vendor. Never stops the save itself."""
    try:
        import supzoho
        supzoho.copy_to_zoho(db, sup)
    except Exception:
        db.rollback()


# ---- Delete a supplier (Purchasing > Suppliers) ------------------------------------------------------------
# Owner, 31 Oct 2026: "No need to merge. Whatever in past is ok. I should have a delete option against supplier.
# I will correct it myself." A supplier nothing uses is deleted outright. One that is used is taken off the list
# (deleted_at set, the row kept): every past LPO, request, return note, report, Zoho link and PDF stays exactly
# as it is, and the supplier can no longer be picked.
# Every record that points at a supplier by its id: (label, model, column).
def _supplier_refs():
    import estimation as E
    return [("LPOs", models.PurchaseOrder, "supplier_id"),
            ("material requests", models.MaterialRequest, "supplier_id"),
            ("material request lines", models.MaterialRequestLine, "supplier_id"),
            ("return notes", models.HireReturn, "supplier_id"),
            ("store movements (rental from it)", models.StoreMovement, "owner_id"),
            ("subcontracts / LPOs on Estimation projects", E.EstSub, "supplier_id")]


def _supplier_usage(db, sup):
    """What uses this supplier: [(label, count)] for the non-zero ones, plus its Zoho link."""
    out = []
    for label, model, col in _supplier_refs():
        n = db.query(func.count(model.id)).filter(getattr(model, col) == sup.id).scalar() or 0
        if n:
            out.append((label, int(n)))
    zlog = db.query(func.count(models.ZohoLog.id)).filter(models.ZohoLog.source == "supplier",
                                                          models.ZohoLog.item_id == sup.id).scalar() or 0
    if zlog:
        out.append(("Zoho log entries", int(zlog)))
    if (sup.zoho_id or "").strip():
        out.append(("link to a Zoho vendor", 1))
    return out


def _refuse_deleted_supplier(sup):
    """A new LPO (or an LPO switched to another supplier) cannot be made out to a supplier deleted from the list."""
    if sup is not None and getattr(sup, "deleted_at", None):
        raise HTTPException(status_code=400, detail=f"{sup.name} was deleted from the supplier list - "
                                                    "pick the supplier from the list.")


def supplier_on_list(q):
    """A Supplier query narrowed to the suppliers on the list - not switched off, not deleted. Every supplier
    picker, search and the list itself use it; past records look their supplier up by id and still find it."""
    return q.filter(models.Supplier.active == True, models.Supplier.deleted_at.is_(None))  # noqa: E712


@app.get("/store/suppliers/{supplier_id}/usage")
def supplier_usage(supplier_id: int, db: Session = Depends(get_db),
                   user: models.User = Depends(require_any_screen("store", "requests", "approvals"))):
    """Before a delete: what uses this supplier (so the question can say what stays as it is)."""
    sup = db.get(models.Supplier, supplier_id)
    if not sup or sup.deleted_at:
        raise HTTPException(status_code=404, detail="Supplier not found.")
    used = _supplier_usage(db, sup)
    return {"id": sup.id, "name": sup.name, "zoho_id": sup.zoho_id or "",
            "used": [{"what": w, "count": n} for w, n in used], "in_use": bool(used),
            "lpos": next((n for w, n in used if w == "LPOs"), 0)}


@app.delete("/store/suppliers/{supplier_id}")
def delete_supplier(supplier_id: int, db: Session = Depends(get_db),
                    user: models.User = Depends(require_any_screen("store", "requests", "approvals"))):
    """Same right as Edit. Nothing uses it: the row is deleted. Something uses it: it is taken off the list
    and out of every picker (deleted_at), the row kept so everything already recorded against it - LPOs,
    requests, return notes, hired stock, subcontracts, Zoho links, reports, PDFs - stays exactly the same."""
    sup = db.get(models.Supplier, supplier_id)
    if not sup or sup.deleted_at:
        raise HTTPException(status_code=404, detail="Supplier not found.")
    used = _supplier_usage(db, sup)
    name = sup.name
    if not used:
        db.delete(sup)
        db.commit()
        log_action(db, user.id, "delete_supplier", f"Supplier {name} (id {supplier_id}) deleted - nothing used it")
        return {"ok": True, "deleted": name, "kept_for_records": False}
    sup.deleted_at = datetime.now(timezone.utc)
    sup.active = False
    db.commit()
    log_action(db, user.id, "delete_supplier",
               f"Supplier {name} (id {supplier_id}) removed from the supplier list - used by "
               + ", ".join(f"{n} {w}" for w, n in used) + "; those records stay exactly as they are")
    return {"ok": True, "deleted": name, "kept_for_records": True,
            "used": [{"what": w, "count": n} for w, n in used]}


@app.post("/store/request-lines/{line_id}/decision")
def decide_request_line(line_id: int, payload: schemas.LineDecisionIn,
                         db: Session = Depends(get_db),
                         user: models.User = Depends(require_screen("approvals"))):
    """Approve or reject one material without touching the rest.

    The office often wants nine of ten materials and not the tenth. The
    request itself then follows its lines: rejected outright only when
    every material is turned down, approved once anything is approved,
    and left waiting while decisions are still outstanding."""
    if payload.decision not in ("approved", "rejected", "pending"):
        raise HTTPException(status_code=400, detail="Decision must be approved, rejected or pending.")
    line = db.query(models.MaterialRequestLine).filter(
        models.MaterialRequestLine.id == line_id).first()
    if not line:
        raise HTTPException(status_code=404, detail="Request line not found.")
    if payload.decision == "rejected":
        if (line.qty_received or 0) > 0:
            raise HTTPException(status_code=400,
                detail="Some of this has already arrived, so it can't be rejected now.")
        if line.supplier_id:
            raise HTTPException(status_code=400,
                detail="This has already been ordered from a supplier, so it can't be rejected now.")
    line.status = payload.decision
    line.reject_reason = (payload.reason or "").strip() if payload.decision == "rejected" else ""

    mr = line.request
    states = [l.status or "pending" for l in mr.lines]
    if all(s == "rejected" for s in states):
        mr.status = "rejected"
    elif mr.status in ("pending", "approved", "rejected"):
        # Anything approved moves the request forward; otherwise it waits.
        mr.status = "approved" if any(s == "approved" for s in states) else "pending"
    elif mr.status in ("ordered", "partial", "delivered"):
        # the rest of an 'approve less' decided after the first part was ordered or came (14/11/2026): settle as
        # 'not needed' does, so a request whose rest is rejected closes instead of staying part delivered
        if not [l for l in mr.lines if (l.status or "pending") != "rejected"]:
            mr.status, mr.closed_on = ("delivered" if any((l.qty_received or 0) > 0 for l in mr.lines) else "rejected"), _dubai_today()
        else:
            _settle_status(mr)
    db.commit()
    log_action(db, user.id, "request_line_decision",
               f"{mr.ref} line {line_id} {payload.decision}")
    return _mr_out(mr)


@app.post("/store/request-lines/{line_id}/link-item")
def link_line_item(line_id: int, payload: schemas.LinkLineItemIn,
                    db: Session = Depends(get_db),
                    user: models.User = Depends(require_any_screen("requests", "approvals"))):
    """Attach a store item to a line that was typed as free text.

    Someone asks for "Cushions", which isn't in the catalogue yet. The
    request is fine, but the delivery can't be received into stock
    because there's nothing to count it against. Rather than a dead end
    at the delivery modal, the keeper adds it to the item list from
    there and the line is linked to it."""
    line = db.query(models.MaterialRequestLine).filter(
        models.MaterialRequestLine.id == line_id).first()
    if not line:
        raise HTTPException(status_code=404, detail="Request line not found.")
    item = db.query(models.StoreItem).filter(models.StoreItem.id == payload.item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found.")
    line.item_id = item.id
    if not line.unit:
        line.unit = item.unit
    db.commit()
    return {"ok": True, "item_id": item.id, "code": item.code}


@app.get("/store/items", response_model=list[schemas.StoreItemOut])
def list_store_items(active_only: bool = True, db: Session = Depends(get_db),
                      user: models.User = Depends(require_any_screen("store", "requests", "approvals"))):
    # Read by whoever raises or approves a request, not only the keeper:
    # the request form is a list of these items. A login with the
    # requests right and not the store right was refused here, and the
    # form it opened had no materials, no site and no name to pick.
    q = db.query(models.StoreItem)
    if active_only:
        q = q.filter(models.StoreItem.active == True)  # noqa: E712
    return q.order_by(models.StoreItem.code).all()


# Recognising a material from its name. Units follow UN/CEFACT Rec 20
# symbols (t, kg, m, m2, m3, L) plus Rec 21 packaging (bag, drum, roll).
# Rules run top to bottom, first match wins, so the specific ones
# (welding rod -> box) sit above the general ones (rod -> kg). A rule
# only fires on whole words, so "sanding disc" never matches "sand".
UNIT_RULES = [
    (("cement", "gypsum powder", "grout", "plaster", "mortar", "adhesive powder", "tile adhesive", "white cement", "putty"), "bag", "powders are bought by the bag"),
    (("rebar", "rebars", "reinforcement", "tor steel", "tmt"), "t", "rebar is bought by the tonne"),
    (("sand", "aggregate", "gravel", "sweet soil", "crush", "readymix", "ready mix", "concrete"), "m3", "loose material is measured in cubic metres"),
    (("nail", "nails", "screw", "screws", "binding wire"), "kg", "loose fixings are bought by weight"),
    (("cable", "wire", "conduit", "trunking", "hose", "rope", "chain", "gi pipe", "pvc pipe", "ppr pipe", "upvc", "duct", "tube pipe"), "m", "run material is measured by the metre"),
    (("paint", "primer", "thinner", "curing compound", "admixture", "bitumen", "sealer", "chemical", "diesel", "petrol", "oil", "waterproofing liquid"), "L", "liquids are measured in litres"),
    (("plywood", "gypsum board", "mdf", "gi sheet", "cement board", "shutter ply", "marine ply"), "sheet", "boards are counted in sheets"),
    (("mesh roll", "geotextile", "membrane", "felt", "polythene", "shade net", "hessian", "insulation roll"), "roll", "rolled goods are counted in rolls"),
    (("welding rod", "electrode", "welding electrodes"), "box", "welding rods come by the box"),
    (("silicone", "sealant cartridge", "pu foam", "gun foam"), "tube", "cartridges are counted in tubes"),
    (("glove", "gloves", "boot", "boots", "goggle", "goggles"), "pair", "safety wear comes in pairs"),
]


def _suggest_unit(name: str):
    words = " " + " ".join((name or "").lower().replace("/", " ").replace("-", " ").split()) + " "
    for keys, unit, reason in UNIT_RULES:
        for k in keys:
            if f" {k} " in words or (k.endswith(" ") and k in words):
                return unit, k, reason
    return None, None, None


@app.get("/store/items/suggest-units")
def suggest_units(db: Session = Depends(get_db),
                   user: models.User = Depends(require_screen("store"))):
    """Walk the whole catalogue and propose a standard unit for every
    material whose name identifies it - cement to bags, rebar to tonnes,
    cable to metres. Nothing is changed here: the keeper reviews the
    list and applies only the rows they agree with."""
    out = []
    for it in db.query(models.StoreItem).filter(models.StoreItem.active == True).all():  # noqa: E712
        unit, matched, reason = _suggest_unit(it.name)
        if unit and unit.lower() != (it.unit or "").lower().strip():
            out.append({"id": it.id, "code": it.code, "name": it.name,
                        "current": it.unit, "suggested": unit,
                        "matched": matched, "reason": reason})
    return {"suggestions": out}


@app.post("/store/items/apply-units")
def apply_units(payload: schemas.ApplyUnitsIn, db: Session = Depends(get_db),
                 user: models.User = Depends(require_screen("store"))):
    """Apply the unit changes the keeper ticked in the review."""
    done = 0
    for ch in payload.changes:
        it = db.query(models.StoreItem).filter(models.StoreItem.id == ch.id).first()
        if it and ch.unit and ch.unit.strip():
            it.unit = ch.unit.strip()
            done += 1
    db.commit()
    return {"updated": done}


def _item_for_lpo_line(db, item_id, description, unit, created):
    """The material behind an LPO line. A line picked from the list keeps
    its material. A line typed by hand is matched to the list by name
    (case and spacing aside); if it is not there, it is added - with the
    next ITM code, the unit from the line - so every material the
    company buys is on the material list, and the Issued-to-sites and
    Site-costs reports can price it from this order."""
    if item_id:
        it = db.query(models.StoreItem).filter(models.StoreItem.id == item_id).first()
        if it:
            return it
    name = " ".join((description or "").split())
    if not name:
        return None
    key = name.lower()
    it = db.query(models.StoreItem).filter(func.lower(models.StoreItem.name) == key).first()
    if it:
        if not it.active:
            it.active = True
        return it
    it = models.StoreItem(code=_next_item_code(db), name=name, unit=(unit or "").strip() or "pcs",
                          item_type="consumable", category="", reorder_level=0.0, active=True)
    db.add(it)
    db.flush()
    created.append(f"{it.code} {it.name}")
    return it


def _lpo_lines_to_materials(db, order, created):
    """Every line on the order points at a material on the list. On a rental LPO a material made new for it is a
    Rental material, rented from the LPO's supplier (01/11/2026) - so what comes on it books straight into Rentals."""
    fresh = set()
    rental = _lpo_is_rental(order)
    for l in order.lines:
        if rental and not l.item_id and (l.description or "").strip():
            # a rental LPO's 'Ledger 1.8m' is the Rental material already on the list ('Rental Ledger 1.8M') - not a new one
            import purchasing as _pu
            same = db.query(models.StoreItem).filter(func.lower(models.StoreItem.name) == " ".join(l.description.split()).lower()).first()
            if same is None:
                twin, _h = _pu.rental_item_for(db, None, None, name=l.description, create=False, retype_ok=False)
                if twin is not None:
                    l.item_id = twin.id
                    continue
        n0 = len(created)
        it = _item_for_lpo_line(db, l.item_id, l.description, l.unit, created)
        if it and len(created) > n0:
            fresh.add(it.id)
        if it and not l.item_id:
            l.item_id = it.id
    if fresh and rental:
        sup = (order.supplier_name or "").strip()
        for it in db.query(models.StoreItem).filter(models.StoreItem.id.in_(list(fresh))).all():
            if (it.item_type or "") != "rental":
                it.item_type = "rental"
                it.rental_supplier = it.rental_supplier or sup


def _next_item_code(db):
    """ITM1, ITM2... The keeper never invents a code; existing items keep
    whatever code they were given."""
    used = {c for (c,) in db.query(models.StoreItem.code).all()}
    n = 1
    while f"ITM{n}" in used:
        n += 1
    return f"ITM{n}"


def _clean_export_qty(v):
    """400.0 -> 400, 7.5 -> 7.5 - counts never carry a fake decimal."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else str(f)


def _person_name(s: str) -> str:
    """A person's name, tidied: "akhil", "AKHIL" and "Akhil" all become
    "Akhil", so the same person can't appear three ways in a list. Only
    fully-capitalised words are folded, so "Mohammed A K" keeps its
    initials."""
    out = []
    for w in " ".join((s or "").split()).split(" "):
        if not w:
            continue
        if len(w) > 1 and w == w.upper() and any(c.isalpha() for c in w):
            w = w.lower()
        out.append(w[0].upper() + w[1:])
    return " ".join(out)


def _proper_name(s: str) -> str:
    """First letter of each word up, the rest untouched, so "cushions"
    becomes "Cushions" while "cement OPC 42.5" keeps OPC as OPC. The
    server does this itself: names arrive from several paths and only
    some of them pass through the browser's tidying."""
    small = {"of", "and", "for", "with", "in", "to", "on", "per", "x", "or", "the", "a"}
    words = " ".join((s or "").split()).split(" ")
    return " ".join(w if (not w or (i and w in small)) else w[0].upper() + w[1:] for i, w in enumerate(words))


def _find_or_create_item(db, name, unit, item_type):
    """Return the catalogue item for a typed-in material, creating it if
    it's genuinely new.

    A material asked for by name only ("Cushions") used to live as loose
    text on one request: it couldn't be received into stock, couldn't be
    given out, and the next person asking typed it slightly differently.
    Adding it to the list at request time means it has a code, a unit,
    and a history from the moment it is first asked for.
    """
    clean = " ".join((name or "").split())
    if not clean:
        return None
    existing = db.query(models.StoreItem).filter(
        func.lower(models.StoreItem.name) == clean.lower()).first()
    if existing:
        return existing
    it = models.StoreItem(code=_next_item_code(db), name=_proper_name(clean),
                          unit=(unit or "pcs").strip() or "pcs",
                          item_type=item_type if item_type in ("consumable", "asset", "rental") else "consumable",
                          category="", reorder_level=0, active=True)
    db.add(it)
    db.flush()
    return it


@app.post("/store/items", response_model=schemas.StoreItemOut)
def upsert_store_item(payload: schemas.StoreItemIn, db: Session = Depends(get_db),
                       user: models.User = Depends(require_screen("store"))):
    # Validate on the server, not just in the browser - a blank code or
    # name creates an item that can't be identified in any report.
    code = (payload.code or "").strip()
    name = _proper_name((payload.name or "").strip())
    if not name:
        raise HTTPException(status_code=400, detail="Item needs a name.")
    if not code:
        # Added by name with no code: if the store already knows a
        # material by that name, this is that material, not a twin.
        # Two "Cement OPC 50kg" rows split the stock between them and
        # every report showed half the truth. The request screen already
        # matched typed names this way; the material form now does too.
        twin = (db.query(models.StoreItem)
                  .filter(func.lower(func.trim(models.StoreItem.name)) == name.lower()).first())
        code = twin.code if twin else _next_item_code(db)
    if payload.item_type == "returnable":
        payload.item_type = "asset"        # retired type, folded into assets
    if payload.item_type not in ("consumable", "asset", "rental"):
        raise HTTPException(status_code=400, detail="Item type must be consumable, asset or rental.")
    # A rental is rented from somebody and has to go back to them, so
    # the name is part of saying it is a rental at all.
    if payload.item_type == "rental" and not (payload.rental_supplier or "").strip():
        raise HTTPException(status_code=400,
            detail="A Rental material is rented from somebody - fill in Rental supplier, "
                   "so it can go back to them. Set the type to Asset if the company owns it.")
    if payload.reorder_level < 0:
        raise HTTPException(status_code=400, detail="Reorder level can't be negative.")
    payload.code, payload.name = code, name

    existing = db.query(models.StoreItem).filter(models.StoreItem.code == code).first()
    # Opening stock is not a column on the item - it is a receipt, so it
    # lands in the ledger like every other quantity and can be traced.
    opening = float(payload.opening_qty or 0)
    opening_where = (payload.opening_location or "").strip()
    fields = payload.dict()
    fields.pop("opening_qty", None)
    fields.pop("opening_location", None)
    # The price is only written when the form sends one (a blank keeps
    # what was there); a typed price is marked as typed.
    if fields.get("est_price") is None:
        fields.pop("est_price", None)
    else:
        if fields["est_price"] < 0:
            raise HTTPException(status_code=400, detail="The price cannot be negative.")
        fields["est_source"] = "typed on the material list"
        fields["est_on"] = _dubai_today()

    is_new = existing is None
    if existing:
        for k, v in fields.items():
            setattr(existing, k, v)
        existing.active = True
    else:
        existing = models.StoreItem(**fields)
        db.add(existing)
    # Naming who a rental is from puts them on the supplier list, the
    # same as a delivery would. Without a record to point at, the
    # rental list cannot group the material under anybody and it sits
    # under "(no supplier set)" however carefully the name was typed.
    if existing.item_type == "rental" and (existing.rental_supplier or "").strip():
        sup = _find_or_create_supplier(db, existing.rental_supplier)
        if sup:
            existing.rental_supplier = sup.name
    db.commit()
    db.refresh(existing)

    # "Already have" applies to a new material, and to one that is on
    # the list but has never been received - which is every material in
    # a store that started on paper. Once anything has come in, the box
    # is ignored: the count is for the start, not a way to top up.
    never_received = existing.id not in _ever_stocked(db)
    # A material marked Rental is hired from somebody, and the form asks
    # who on the same screen. That name is what makes the quantity the
    # trader's rather than ours - without it the count went silently
    # into the owned pile and never reached the hire list.
    hire_owner = None
    if (is_new or never_received) and opening > 0 and existing.item_type == "rental":
        # Named or not, a Rental material shows on the rental list - it
        # is rented either way, and hiding it until the paperwork is
        # tidy is how it goes back unaccounted for. Without a name it
        # sits under "(no supplier set)", which is a visible job to
        # finish rather than a silent omission.
        if (existing.rental_supplier or "").strip():
            hire_owner = _find_or_create_supplier(db, existing.rental_supplier)
    if (is_new or never_received) and opening > 0:
        db.add(models.StoreMovement(
            item_id=existing.id, kind="in", qty=opening,
            location=opening_where, from_location="",
            owner_id=hire_owner.id if hire_owner else None,
            moved_on=_dubai_today(),
            supplier=hire_owner.name if hire_owner else "", incharge="",
            reference="Opening stock",
            notes=(f"Opening stock - on rental from {hire_owner.name}" if hire_owner
                   else "Opening stock - already held when the material was added"),
            created_by=user.id))
        db.commit()
        log_action(db, user.id, "store_movement",
                   f"opening {opening:g} {existing.unit} {existing.code}"
                   + (f" on rental from {hire_owner.name}" if hire_owner else ""))

    log_action(db, user.id, "store_save_item", f"{payload.code} - {payload.name}")
    return existing


@app.delete("/store/items/{item_id}")
def deactivate_store_item(item_id: int, db: Session = Depends(get_db),
                           user: models.User = Depends(require_screen("store"))):
    it = db.query(models.StoreItem).filter(models.StoreItem.id == item_id).first()
    if not it:
        raise HTTPException(status_code=404, detail="Item not found")
    # Deactivate rather than delete - its movement history must survive.
    it.active = False
    db.commit()
    log_action(db, user.id, "store_remove_item", f"{it.code} - {it.name}")
    return {"ok": True}


@app.get("/store/stock")
def store_stock(location: str = None, db: Session = Depends(get_db),
                 user: models.User = Depends(require_any_screen("store", "requests", "approvals"))):
    """
    Stock on hand. Without a location, one row per item showing the
    central-store quantity, how much is out at sites, and the total -
    plus a low flag when it has fallen to or below its reorder level.
    """
    items = db.query(models.StoreItem).filter(models.StoreItem.active == True).all()  # noqa: E712
    stock = _stock_map(db)
    stocked = _ever_stocked(db)
    # Whose it is, alongside how much there is. Only built when anything
    # is actually on hire, so a store that never hires pays nothing for
    # the question and sees no column about it.
    owned_map = _stock_map(db, by_owner=True)
    rentals = _rental_supplier_map(db)
    rented_any = any(
        (o is not None or i in rentals) and abs(q) > 1e-9
        for (i, _l, o), q in owned_map.items())
    sup_names = ({s.id: s.name for s in db.query(models.Supplier).all()} if rented_any else {})
    # Each item's places and owners, gathered once - looping over every
    # stock entry for every item was 3,600 x 3,600 (the 14-second Stock
    # screen of 14 Oct).
    by_item = {}
    for (iid, loc), v in stock.items():
        by_item.setdefault(iid, []).append((loc, v))
    own_by_item = {}
    for (iid, loc, owner), qty in owned_map.items():
        own_by_item.setdefault(iid, []).append((loc, owner, qty))
    rows = []
    for it in items:
        at_central = stock.get((it.id, CENTRAL), 0)
        # A consumable is never counted as standing at a site - see
        # HELD_AT_SITE. Its total is what is in the store, because what
        # went out to a site has been used.
        if _held_at_site(it):
            places = by_item.get(it.id, [])
            out_total = sum(v for loc, v in places if loc != CENTRAL)
            by_site = {loc: v for loc, v in places if loc != CENTRAL and v}
        else:
            out_total, by_site = 0, {}
        if location is not None:
            qty = stock.get((it.id, location), 0) if (location == CENTRAL or _held_at_site(it)) else 0
            rows.append({"item_id": it.id, "code": it.code, "name": it.name,
                          "category": it.category, "unit": it.unit, "item_type": it.item_type,
                          "qty": round(qty, 2), "reorder_level": it.reorder_level,
                          "low": qty <= it.reorder_level and it.reorder_level > 0 and it.id in stocked})
        else:
            row = {"item_id": it.id, "code": it.code, "name": it.name,
                   "category": it.category, "unit": it.unit, "item_type": it.item_type,
                   "central": round(at_central, 2), "out_at_sites": round(out_total, 2),
                   "total": round(at_central + out_total, 2),
                   "by_site": {k: round(v, 2) for k, v in by_site.items()},
                   "reorder_level": it.reorder_level,
                   "low": at_central <= it.reorder_level and it.reorder_level > 0 and it.id in stocked}
            if rented_any:
                # Split the same total by owner, so a row can never read
                # as 240 of ours when 60 of them belong to a trader. A
                # material marked Rental is the trader's whether or not
                # the movement said so - the type is the answer.
                ours = rented = 0.0
                by_owner = {}
                for loc, owner, qty in own_by_item.get(it.id, []):
                    if abs(qty) < 1e-9:
                        continue
                    if not _held_at_site(it) and loc != CENTRAL:
                        continue
                    whose = owner if owner is not None else rentals.get(it.id, "OURS")
                    if whose == "OURS":
                        ours += qty
                    else:
                        rented += qty
                        nm = sup_names.get(whose, "(no supplier set)")
                        by_owner[nm] = round(by_owner.get(nm, 0) + qty, 2)
                row["owned"] = round(ours, 2)
                row["rented"] = round(rented, 2)
                row["rented_from"] = by_owner
            rows.append(row)
    return rows


def _rental_places(db: Session):
    """Every place rented material is currently standing, for the filter.
    Built from the rentals themselves rather than the site list, so it
    offers the places that actually hold something."""
    seen = {}
    for r in _on_rent(db):
        for loc in r["by_location"]:
            seen[loc] = seen.get(loc, 0) + 1
    out = [{"code": CENTRAL, "label": "Central store", "lines": seen.get(CENTRAL, 0)}] \
        if CENTRAL in seen else []
    for loc in sorted(k for k in seen if k != CENTRAL):
        out.append({"code": loc, "label": loc, "lines": seen[loc]})
    return out


def _rental_report_rows(db: Session, location: str = None, supplier: str = ""):
    """The rental picture as a flat table, one line per material per
    place - which is what a report has to be to be checked against
    anything standing in a yard."""
    want = (supplier or "").strip().lower()
    rows = []
    for r in _on_rent(db, location=location):
        if want and want not in (r["supplier"] or "").lower():
            continue
        locs = sorted(r["by_location"].items())
        if len(locs) == 1 and len(r.get("batches") or []) > 1:
            # one place, several deliveries: a line for each delivery, its own date and days
            for b in r["batches"]:
                rows.append({"Supplier": r["supplier"], "Material": r["name"], "Unit": r["unit"] or "",
                             "Quantity on rent": b["qty"], "Where": locs[0][0] or "Central store",
                             "Taken on": b["since"], "Days on rent": b["days"]})
            continue
        many = len(r.get("batches") or []) > 1
        for loc, qty in locs:
            rows.append({
                "Supplier": r["supplier"],
                "Material": r["name"],
                "Unit": r["unit"] or "",
                "Quantity on rent": qty,
                "Where": loc or "Central store",
                "Taken on": "\n".join(f'{b["qty"]:g} on {b["since"]}' for b in r["batches"]) if many else (r["since"] or "-"),
                "Days on rent": "\n".join(f'{b["qty"]:g}: {b["days"]} days' for b in r["batches"]) if many else (r["days"] or 0),
            })
    rows.sort(key=lambda x: (x["Supplier"].lower(), x["Material"].lower(), x["Where"]))
    return rows


@app.get("/store/hire")
def store_on_hire(supplier_id: int = None, location: str = None,
                   db: Session = Depends(get_db),
                   user: models.User = Depends(require_any_screen("store", "approvals"))):
    """Every rented material in hand, grouped by the supplier it is from.

    This is the exposure: what is held, from whom, where, and how long
    it has been held. A rental nobody has looked at for four months is
    the one that turns into an argument.

    Without a location it answers for everywhere; with one it answers
    for that place alone, so a figure can be checked against what is
    standing there.
    """
    rows = _on_rent(db, supplier_id=supplier_id, location=location)
    by_sup = {}
    for r in rows:
        g = by_sup.setdefault(r["supplier_id"], {
            "supplier_id": r["supplier_id"], "supplier": r["supplier"],
            "items": [], "lines": 0, "total_qty": 0.0, "longest_days": 0})
        g["items"].append(r)
        g["lines"] += 1
        g["total_qty"] += r["qty"]
        g["longest_days"] = max(g["longest_days"], r["days"])
    groups = sorted(by_sup.values(), key=lambda g: -g["longest_days"])
    for g in groups:
        g["total_qty"] = round(g["total_qty"], 2)
    return {"suppliers": groups,
            "lines": sum(g["lines"] for g in groups),
            "places": _rental_places(db),
            "location": location,
            "any": bool(groups)}


@app.post("/store/hire/in")
def store_hire_in(payload: schemas.HireInIn, db: Session = Depends(get_db),
                   user: models.User = Depends(require_screen("store"))):
    """Book hired material in, from a delivery note or against an order.

    Hired stock arrives exactly like bought stock, at a location, on a
    date - the one difference being that it stays the trader's, so it
    is booked under his name and has to leave again under a return
    note. Both routes in end at the same ledger entry; an order number
    simply travels with it as the reference.
    """
    if "storekeeper" not in effective_permissions(user):
        raise HTTPException(status_code=403,
            detail="Only the store keeper records stock in and out.")
    sup = _find_or_create_supplier(db, payload.supplier_name)
    if not sup:
        raise HTTPException(status_code=400, detail="Name the supplier it is rented from.")
    if not payload.lines:
        raise HTTPException(status_code=400, detail="Add at least one material.")
    if payload.received_on > _dubai_today():
        raise HTTPException(status_code=400, detail="Date is in the future.")
    reference = (payload.reference or "").strip()
    if payload.order_id:
        o = db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == payload.order_id).first()
        if not o:
            raise HTTPException(status_code=400, detail="That purchase order was not found.")
        reference = reference or o.ref
    booked, moves, moved_to = [], [], []
    for l in payload.lines:
        if (l.qty or 0) <= 0:
            continue
        item = db.query(models.StoreItem).filter(models.StoreItem.id == l.item_id).first()
        if not item:
            raise HTTPException(status_code=400, detail="One of those materials is not on file.")
        # Rental stock is booked on a Rental material: one of our own materials picked here goes onto its
        # Rental twin (found, or made 'Rental <name>'), so it never shows in Stock as ours.
        import purchasing as _pu
        picked = item
        item, how = _pu.rental_item_for(db, item, sup)
        if how in ("existing", "created", "retyped") and item is not picked:
            moved_to.append(f"{picked.name} -> {item.name}" + (" (new)" if how == "created" else ""))
        elif how == "retyped":
            moved_to.append(f"{item.name} is now a Rental material")
        m = models.StoreMovement(
            item_id=item.id, kind="in", qty=l.qty,
            location=payload.location or CENTRAL,
            owner_id=sup.id, supplier=sup.name,
            incharge=_person_name(payload.incharge or ""),
            reference=reference, notes=(l.notes or payload.notes or ""),
            moved_on=payload.received_on, created_by=user.id)
        db.add(m)
        booked.append(f"{l.qty} {item.unit} {item.code}")
        moves.append((m, item))
    if not booked:
        raise HTTPException(status_code=400, detail="Every line was blank.")
    db.flush()
    # The order it came on moves too: what arrived is taken off the request, so Order follow-up stops
    # showing it as still to arrive.
    met = _hire_to_requests(db, sup, payload.location or CENTRAL, moves,
                            o if payload.order_id else None)
    db.commit()
    log_action(db, user.id, "hire_in",
               f"rental in from {sup.name}: " + ", ".join(booked[:6])
               + (f" and {len(booked) - 6} more" if len(booked) > 6 else "")
               + (f"; booked as Rental: {'; '.join(moved_to)}" if moved_to else "")
               + (f"; received on {', '.join(sorted({r for r, _, _ in met}))}" if met else ""))
    return {"ok": True, "supplier": sup.name, "supplier_id": sup.id,
            "lines": len(booked), "requests": sorted({r for r, _, _ in met}), "rental_as": moved_to,
            "detail": f"{len(booked)} material(s) booked in on rental from {sup.name}."
                      + (f" Booked as Rental: {'; '.join(moved_to)}." if moved_to else "")
                      + (f" Received on {', '.join(sorted({r for r, _, _ in met}))}." if met else "")}


# ---- hired material booked in: the request it was ordered on is received too --------------------------------
_UNIT_WORDS = {"m", "mm", "cm", "mtr", "mtrs", "nos", "no", "pcs", "pc", "set", "sets", "rental", "hire", "hired", "x"}


def _name_key(name):
    """'Rental Aluminium Beam 3.5M' and 'ALUMINIUM BEAM 3.5m' -> ({aluminium, beam}, {3.5})."""
    t = re.sub(r"(\d)\s*(mm|cm|m|mtrs?)\b", r"\1 ", (name or "").lower())
    nums = set()
    for n in re.findall(r"\d+(?:\.\d+)?", t):
        try:
            nums.add(round(float(n), 3))
        except ValueError:
            pass
    words = {w for w in re.findall(r"[a-z]+", t) if w not in _UNIT_WORDS and len(w) > 0}
    return words, nums


def _same_material(a, b):
    (wa, na), (wb, nb) = _name_key(a), _name_key(b)
    if na != nb or not wa or not wb:
        return False
    return wa <= wb or wb <= wa or len(wa & wb) / len(wa | wb) >= 0.5


def _hire_to_requests(db, sup, location, moves, order=None):
    """Hired material just booked in (moves = [(movement, item)]): each line is received on the open request it
    was ordered on - same supplier, same material (by item or by name: 'Rental Ledger 1.2M' is the request's
    'Ledger 1.2m'), for this site or the store. The request whose materials match most of this delivery is
    taken first, so one delivery note lands on one order. Returns [(request ref, material, qty)]."""
    q = (db.query(models.MaterialRequestLine).join(models.MaterialRequest)
           .filter(models.MaterialRequest.status.in_(["approved", "ordered", "partial"]))
           .filter(or_(models.MaterialRequestLine.supplier_id == sup.id, models.MaterialRequest.supplier_id == sup.id)))
    ids = [int(x) for x in (getattr(order, "request_line_ids", "") or "").split(",") if x.strip().isdigit()] if order else []
    if ids:
        q = q.filter(models.MaterialRequestLine.id.in_(ids))
    elif order is not None:
        own = [m.id for m in _lpo_tracked_requests(db, order)] + ([order.request_id] if order.request_id else [])
        if own:
            q = q.filter(models.MaterialRequestLine.request_id.in_(own))
    loc = (location or "").strip().upper()
    cands = [l for l in q.all() if (l.status or "pending") not in ("rejected", "pending")
             and (l.qty_requested or 0) - (l.qty_received or 0) > 1e-9
             and ((l.request.site or "").strip().upper() in ("", "STORE", "CENTRAL", loc) or ids)]
    if not cands:
        return []
    name = lambda l: (l.item.name if l.item else "") or l.description or ""
    import purchasing as _pu
    _maps = _pu._Maps(db)        # the LPO name <-> Rentals name links (Purchasing > Rentals links)
    fits = lambda l, item: (l.item_id and l.item_id == item.id) or item.id in _maps.of(l, name(l)) \
        or _same_material(name(l), item.name) or _same_material(l.description or "", item.name)
    by_req = {}
    for l in cands:
        by_req.setdefault(l.request_id, []).append(l)
    due = lambda l: (l.qty_requested or 0) - (l.qty_received or 0)
    score = {r: sum(1 for m, it in moves if any(due(l) > 1e-9 and fits(l, it) for l in ls)) for r, ls in by_req.items()}
    # a tie: the order already arriving at this site, then the one whose quantities are exactly these
    here = {r: (db.query(models.StoreMovement).filter(models.StoreMovement.request_id == r,
                                                      func.upper(func.coalesce(models.StoreMovement.location, "")) == loc).count())
            for r in by_req}
    exact = {r: sum(1 for m, it in moves if any(fits(l, it) and abs(due(l) - float(m.qty or 0)) < 1e-9 for l in ls)) for r, ls in by_req.items()}
    order_reqs = sorted(by_req, key=lambda r: (-score[r], -here[r], -exact[r], by_req[r][0].request.created_at or datetime.min, r))
    met, touched = [], set()
    for m, it in moves:
        left = float(m.qty or 0)
        for r in order_reqs:
            if left <= 1e-9:
                break
            for l in by_req[r]:
                due = (l.qty_requested or 0) - (l.qty_received or 0)
                if due <= 1e-9 or not fits(l, it):
                    continue
                take = min(due, left)
                l.qty_received = (l.qty_received or 0) + take
                left -= take
                if not m.request_id:
                    m.request_id = l.request_id
                met.append((l.request.ref, l.description or name(l), take)); touched.add(l.request)
                if left <= 1e-9:
                    break
    for mr in touched:
        live = [x for x in mr.lines if (x.status or "pending") != "rejected"]
        done = all((x.qty_received or 0) >= (x.qty_requested or 0) - 1e-9 for x in live)
        mr.status = "delivered" if done else "partial"
        if done:
            mr.closed_on = _dubai_today()
    return met


def _hire_in_to_requests_once(db):
    """Hired material booked in before it reached the request (MR-0036 / MR-0037, 26-27 Oct 2026): still showed
    as 'to arrive' on Order follow-up. Every hire-in since 1 Oct not yet on a request is matched once, in date order,
    a delivery note at a time."""
    key = "hire_in_to_requests_once"
    if db.query(models.Setting).filter(models.Setting.key == key).first():
        return
    rows = (db.query(models.StoreMovement).filter(models.StoreMovement.kind == "in", models.StoreMovement.owner_id.isnot(None),
                                                  models.StoreMovement.request_id.is_(None),
                                                  models.StoreMovement.moved_on >= date(2026, 10, 1))
              .order_by(models.StoreMovement.moved_on, models.StoreMovement.id).all())
    groups = {}
    for m in rows:
        groups.setdefault((m.owner_id, m.reference or "", m.location or "", m.moved_on), []).append(m)
    n = 0
    for (owner, ref, loc, on), ms in groups.items():
        sup = db.get(models.Supplier, owner)
        if not sup:
            continue
        moves = [(m, db.get(models.StoreItem, m.item_id)) for m in ms]
        moves = [(m, it) for m, it in moves if it]
        n += len(_hire_to_requests(db, sup, loc, moves))
    put_setting(db, key, "done")
    db.commit()
    if n:
        print(f"hire-ins put on their requests: {n} line(s)")


SHORT_REASONS = ("lost", "damaged", "on site")


def _next_return_ref(db):
    """RN-0001 upward, read from the references themselves rather than
    from row ids - a cancelled note keeps its number and a cleared table
    starts again at one."""
    best = 0
    for (ref,) in db.query(models.HireReturn.ref).all():
        m = re.match(r"RN-(\d+)$", (ref or "").strip())
        if m:
            best = max(best, int(m.group(1)))
    return f"RN-{best + 1:04d}"


def _return_dict(r, db=None):
    return {
        "id": r.id, "ref": r.ref, "supplier_id": r.supplier_id,
        "supplier": r.supplier_name,
        "return_date": r.return_date.isoformat() if r.return_date else "",
        "from_location": r.from_location or "", "driver": r.driver or "",
        "vehicle": r.vehicle or "", "status": r.status, "notes": r.notes or "",
        "received_by": r.received_by or "",
        "confirmed_on": r.confirmed_on.isoformat() if r.confirmed_on else "",
        "lines": [{"id": l.id, "item_id": l.item_id, "description": l.description,
                   "unit": l.unit, "qty_on_hire": l.qty_on_hire,
                   "qty_returned": l.qty_returned, "qty_short": l.qty_short,
                   "short_reason": l.short_reason or "", "notes": l.notes or "",
                   "still_on_hire": round((l.qty_on_hire or 0) - (l.qty_returned or 0)
                                          - (l.qty_short or 0), 2)}
                  for l in r.lines],
        "total_returned": round(sum(l.qty_returned or 0 for l in r.lines), 2),
        "total_short": round(sum(l.qty_short or 0 for l in r.lines), 2),
    }


@app.get("/store/returns")
def list_hire_returns(status: str = "", db: Session = Depends(get_db),
                       user: models.User = Depends(require_any_screen("store", "approvals"))):
    """The return register - every note raised, newest first."""
    q = db.query(models.HireReturn).options(joinedload(models.HireReturn.lines))
    if status:
        q = q.filter(models.HireReturn.status == status)
    rows = q.order_by(models.HireReturn.id.desc()).limit(500).all()
    return [{"id": r.id, "ref": r.ref, "supplier": r.supplier_name,
             "return_date": r.return_date.isoformat() if r.return_date else "",
             "status": r.status, "driver": r.driver or "",
             "lines": len(r.lines),
             "total_returned": round(sum(l.qty_returned or 0 for l in r.lines), 2),
             "total_short": round(sum(l.qty_short or 0 for l in r.lines), 2),
             # where it came back from, and what - so the register can be read one site at a time
             "from_location": r.from_location or "",
             "materials": [{"name": l.description or "", "unit": l.unit or "", "returned": round(l.qty_returned or 0, 2),
                            "short": round(l.qty_short or 0, 2)} for l in r.lines if (l.qty_returned or 0) or (l.qty_short or 0)],
             "received_by": r.received_by or "",
             "confirmed_on": r.confirmed_on.isoformat() if r.confirmed_on else ""}
            for r in rows]


@app.get("/store/returns/{return_id}")
def get_hire_return(return_id: int, db: Session = Depends(get_db),
                     user: models.User = Depends(require_any_screen("store", "approvals"))):
    r = db.query(models.HireReturn).filter(models.HireReturn.id == return_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Return note not found.")
    return _return_dict(r, db)


def _fill_return_lines(db, r, lines, supplier_id):
    """Replace a note's lines, refusing to send back more than is on
    hire. The quantity on hire is read here rather than trusted from the
    screen - the position may have moved since the note was opened."""
    rows = _on_hire(db, supplier_id=supplier_id)
    held = {h["item_id"]: h["qty"] for h in rows}
    where = (r.from_location or "").strip()
    if where:           # going back from one site: no more than is standing at that site
        held = {h["item_id"]: (h.get("by_location") or {}).get(where, 0) for h in rows}
    for l in list(r.lines):
        db.delete(l)
    db.flush()
    kept = 0
    for l in lines:
        going = (l.qty_returned or 0) + (l.qty_short or 0)
        if going <= 0:
            continue
        item = db.query(models.StoreItem).filter(
            models.StoreItem.id == l.item_id).first() if l.item_id else None
        on_hire = held.get(l.item_id, 0) if l.item_id else (l.qty_on_hire or 0)
        if l.item_id and going > on_hire + 1e-9:
            name = item.name if item else "that material"
            raise HTTPException(status_code=400,
                detail=f"{name}: only {round(on_hire, 2)} on rental" + (f" at {where}" if where else "")
                       + f", but the note accounts for {round(going, 2)}.")
        if (l.qty_short or 0) > 0 and (l.short_reason or "").strip().lower() not in SHORT_REASONS:
            name = item.name if item else "a material"
            raise HTTPException(status_code=400,
                detail=f"{name}: say why {round(l.qty_short, 2)} are short "
                       f"- lost, damaged, or on site.")
        db.add(models.HireReturnLine(
            return_id=r.id, item_id=l.item_id,
            description=(l.description or (item.name if item else "")).strip(),
            unit=(l.unit or (item.unit if item else "pcs")),
            qty_on_hire=on_hire, qty_returned=l.qty_returned or 0,
            qty_short=l.qty_short or 0,
            short_reason=(l.short_reason or "").strip().lower(),
            notes=(l.notes or "").strip()))
        kept += 1
    if not kept:
        raise HTTPException(status_code=400,
            detail="Nothing on the note - enter what is going back, or what is short.")


@app.post("/store/returns")
def create_hire_return(payload: schemas.HireReturnIn, db: Session = Depends(get_db),
                        user: models.User = Depends(require_any_screen("store", "approvals"))):
    """Open a return note for one trader's material.

    Nothing moves yet. The note is the paper that travels with the
    lorry; the stock comes off our books only when it comes back
    signed, because until then we are still holding it.
    """
    sup = None
    if payload.supplier_id:
        sup = db.query(models.Supplier).filter(
            models.Supplier.id == payload.supplier_id).first()
    if not sup and (payload.supplier_name or "").strip():
        sup = _find_or_create_supplier(db, payload.supplier_name)
    if not sup:
        raise HTTPException(status_code=400, detail="Which trader is it going back to?")
    r = models.HireReturn(
        ref=_next_return_ref(db), supplier_id=sup.id, supplier_name=sup.name,
        return_date=payload.return_date or _dubai_today(),
        from_location=payload.from_location or "", driver=(payload.driver or "").strip(),
        vehicle=(payload.vehicle or "").strip(), notes=(payload.notes or "").strip(),
        status="draft", created_by=user.id)
    db.add(r)
    db.flush()
    _fill_return_lines(db, r, payload.lines, sup.id)
    db.commit()
    db.refresh(r)
    log_action(db, user.id, "hire_return_raised",
               f"{r.ref} to {sup.name} ({len(r.lines)} line(s))")
    return _return_dict(r, db)


@app.put("/store/returns/{return_id}")
def update_hire_return(return_id: int, payload: schemas.HireReturnIn,
                        db: Session = Depends(get_db),
                        user: models.User = Depends(require_any_screen("store", "approvals"))):
    """Correct a note before it is signed off. Once confirmed it is the
    record of what both sides agreed, so it stops being editable."""
    r = db.query(models.HireReturn).filter(models.HireReturn.id == return_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Return note not found.")
    if r.status == "confirmed":
        raise HTTPException(status_code=400,
            detail="This note is signed and settled - raise a new one for anything further.")
    if r.status == "cancelled":
        raise HTTPException(status_code=400, detail="This note was cancelled.")
    if payload.return_date:
        r.return_date = payload.return_date
    r.from_location = payload.from_location or ""
    r.driver = (payload.driver or "").strip()
    r.vehicle = (payload.vehicle or "").strip()
    r.notes = (payload.notes or "").strip()
    _fill_return_lines(db, r, payload.lines, r.supplier_id)
    db.commit()
    db.refresh(r)
    log_action(db, user.id, "hire_return_edited", f"{r.ref} ({len(r.lines)} line(s))")
    return _return_dict(r, db)


@app.post("/store/returns/{return_id}/issue")
def issue_hire_return(return_id: int, db: Session = Depends(get_db),
                       user: models.User = Depends(require_any_screen("store", "approvals"))):
    """Printed and gone with the driver. Still nothing off the books."""
    r = db.query(models.HireReturn).filter(models.HireReturn.id == return_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Return note not found.")
    if r.status != "draft":
        raise HTTPException(status_code=400, detail=f"{r.ref} is already {r.status}.")
    r.status = "issued"
    db.commit()
    log_action(db, user.id, "hire_return_issued", r.ref)
    return {"ok": True, "detail": f"{r.ref} is out with the driver."}


@app.post("/store/returns/{return_id}/confirm")
def confirm_hire_return(return_id: int, payload: schemas.HireReturnConfirmIn,
                         db: Session = Depends(get_db),
                         user: models.User = Depends(require_any_screen("store", "approvals"))):
    """The signed copy is back: now the stock moves.

    What went back leaves under 'hire_return'; what is short and not
    coming back is written off under 'lost'. Both take the material off
    our books, and both say whose it was, so the trader's position
    closes at the figure his own man signed for.
    """
    r = (db.query(models.HireReturn).options(joinedload(models.HireReturn.lines))
           .filter(models.HireReturn.id == return_id).first())
    if not r:
        raise HTTPException(status_code=404, detail="Return note not found.")
    if r.status == "confirmed":
        raise HTTPException(status_code=400, detail=f"{r.ref} is already settled.")
    if r.status == "cancelled":
        raise HTTPException(status_code=400, detail="This note was cancelled.")
    when = payload.confirmed_on or _dubai_today()
    if when > _dubai_today():
        raise HTTPException(status_code=400, detail="Date is in the future.")
    # Check the whole note before writing any of it: half a return
    # posted is worse than none, because nobody can see which half.
    held = {h["item_id"]: h["qty"] for h in _on_hire(db, supplier_id=r.supplier_id)}
    for l in r.lines:
        if not l.item_id:
            continue
        going = (l.qty_returned or 0) + (l.qty_short or 0)
        if going > held.get(l.item_id, 0) + 1e-9:
            raise HTTPException(status_code=400,
                detail=f"{l.description}: only {round(held.get(l.item_id, 0), 2)} still on rental, "
                       f"but this note settles {round(going, 2)}. Edit the note first.")
    # Taken off where it actually stands - the place the lorry loaded
    # from first, then anywhere else holding it. One movement per
    # location, so no location is driven negative to make a total agree.
    positions = _rental_positions(db, r.supplier_id)
    prefer = r.from_location or CENTRAL
    for l in r.lines:
        if not l.item_id:
            continue
        for qty, kind in (((l.qty_returned or 0), "hire_return"),
                          ((l.qty_short or 0), "lost")):
            if qty <= 0:
                continue
            draws, unmet = _draw_from(positions, l.item_id, qty, prefer)
            if unmet > 1e-9:
                raise HTTPException(status_code=400,
                    detail=f"{l.description}: {round(unmet, 2)} cannot be accounted for - "
                           "the position has moved since this note was written. Edit it first.")
            for loc, drew_owner, took in draws:
                db.add(models.StoreMovement(
                    item_id=l.item_id, kind=kind, qty=took,
                    from_location=loc, location=loc,
                    # Put back under the very name it went out under, or
                    # a location is driven negative to make a total agree.
                    owner_id=drew_owner, supplier=r.supplier_name,
                    incharge=_person_name(payload.received_by or r.driver or ""),
                    reference=r.ref,
                    notes=(f"{l.short_reason} on {r.ref}" if kind == "lost"
                           else f"returned on {r.ref}"),
                    moved_on=when, created_by=user.id))
    r.status = "confirmed"
    r.received_by = (payload.received_by or "").strip()
    r.confirmed_on = when
    if (payload.notes or "").strip():
        r.notes = ((r.notes or "") + "\n" + payload.notes.strip()).strip()
    db.commit()
    short = round(sum(l.qty_short or 0 for l in r.lines), 2)
    log_action(db, user.id, "hire_return_confirmed",
               f"{r.ref} to {r.supplier_name}: "
               f"{round(sum(l.qty_returned or 0 for l in r.lines), 2)} returned"
               + (f", {short} short" if short else ""))
    return {"ok": True, "detail": f"{r.ref} settled." +
            (f" {short} item(s) recorded short." if short else ""),
            "total_short": short}


@app.post("/store/returns/{return_id}/cancel")
def cancel_hire_return(return_id: int, db: Session = Depends(get_db),
                        user: models.User = Depends(require_any_screen("store", "approvals"))):
    """Cancelled, never deleted - the number stays used, like an order."""
    r = db.query(models.HireReturn).filter(models.HireReturn.id == return_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Return note not found.")
    if r.status == "confirmed":
        raise HTTPException(status_code=400,
            detail="This note is signed and settled - it cannot be cancelled.")
    r.status = "cancelled"
    db.commit()
    log_action(db, user.id, "hire_return_cancelled", r.ref)
    return {"ok": True, "detail": f"{r.ref} cancelled."}


@app.post("/store/hire/reassign")
def reassign_stock_owner(payload: dict = Body(...), db: Session = Depends(get_db),
                          user: models.User = Depends(require_screen("store"))):
    """Put stock under the right name when it went in under the wrong one.

    Material booked as ours that is really a trader's, or the reverse.
    Nothing physically moves, so nothing is received or issued: the
    quantity is taken off one name and put on the other at the same
    place, as two corrections that both say why. The ledger keeps the
    mistake and the fix rather than pretending neither happened.
    """
    if "storekeeper" not in effective_permissions(user) and user.role != "admin":
        raise HTTPException(status_code=403, detail="Only someone who records stock can do this.")
    try:
        item_id = int((payload or {}).get("item_id") or 0)
        qty = float((payload or {}).get("qty") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Check the material and quantity.")
    item = db.query(models.StoreItem).filter(models.StoreItem.id == item_id).first()
    if not item:
        raise HTTPException(status_code=400, detail="Pick a material.")
    if qty <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be more than zero.")

    where = ((payload or {}).get("location") or "").strip()
    if where:
        site = db.query(models.Site).filter(func.lower(models.Site.code) == where.lower()).first()
        if not site:
            raise HTTPException(status_code=400, detail=f'"{where}" is not a site on file.')
        where = site.code

    def _owner(key_id, key_name):
        oid = (payload or {}).get(key_id)
        if oid:
            o = db.query(models.Supplier).filter(models.Supplier.id == int(oid)).first()
            if not o:
                raise HTTPException(status_code=400, detail="That trader is not on file.")
            return o
        nm = ((payload or {}).get(key_name) or "").strip()
        return _find_or_create_supplier(db, nm) if nm else None

    frm = _owner("from_owner_id", "from_owner_name")     # None = ours
    to = _owner("to_owner_id", "to_owner_name")          # None = ours
    if (frm.id if frm else None) == (to.id if to else None):
        raise HTTPException(status_code=400, detail="It is already under that name.")

    have = _stock_map(db, by_owner=True).get((item.id, where, frm.id if frm else None), 0)
    if qty > have + 1e-9:
        whose = f"on rental from {frm.name}" if frm else "ours"
        place = where or "the central store"
        raise HTTPException(status_code=400,
            detail=f"Only {round(have, 2)} {item.unit} of {item.name} ({whose}) at {place}.")

    was = frm.name if frm else "ours"
    now = to.name if to else "ours"
    note = f"Owner corrected: {was} -> {now}"
    # One rule: our own stock is never on a Rental material, a supplier's never on one of ours - the part that
    # becomes ours goes onto the owned twin ('Rental Ledger 1.2M' -> 'Ledger 1.2M'), the part that becomes the
    # supplier's onto the Rental twin.
    import purchasing as _pu
    if to is None and (item.item_type or "") == "rental":
        dest, _h = _pu.owned_item_for(db, item)
    elif to is not None and (item.item_type or "") != "rental":
        dest, _h = _pu.rental_item_for(db, item, to)
    else:
        dest = item
    for signed, owner, it in ((-qty, frm, item), (qty, to, dest)):
        mv = models.StoreMovement(
            item_id=it.id, kind="adjust", qty=signed,
            location=where, from_location=where,
            owner_id=owner.id if owner else None,
            supplier=owner.name if owner else "",
            incharge=user.full_name or user.username,
            reference="Owner correction", notes=note,
            moved_on=_dubai_today(), created_by=user.id)
        mv._rental_rule_off = True
        db.add(mv)
    db.commit()
    log_action(db, user.id, "stock_owner_corrected",
               f"{qty:g} {item.unit} {item.code} at {where or 'central store'}: {was} -> {now}"
               + (f" (now {dest.code} {dest.name})" if dest is not item else ""))
    return {"ok": True,
            "detail": f"{qty:g} {item.unit or ''} {item.name} is now "
                      + (f"on rental from {now}" if to else "recorded as ours")
                      + (f", as {dest.name}." if dest is not item else ".")}


@app.get("/store/movements", response_model=list[schemas.StoreMovementOut])
def list_store_movements(item_id: int = None, location: str = None, kind: str = None,
                          date_from: str = None, date_to: str = None, limit: int = 500,
                          db: Session = Depends(get_db),
                          user: models.User = Depends(require_screen("store"))):
    q = db.query(models.StoreMovement)
    if item_id:
        q = q.filter(models.StoreMovement.item_id == item_id)
    if kind:
        q = q.filter(models.StoreMovement.kind == kind)
    if location:
        q = q.filter(or_(models.StoreMovement.location == location,
                          models.StoreMovement.from_location == location))
    if date_from:
        q = q.filter(models.StoreMovement.moved_on >= datetime.strptime(date_from, "%Y-%m-%d").date())
    if date_to:
        q = q.filter(models.StoreMovement.moved_on <= datetime.strptime(date_to, "%Y-%m-%d").date())
    rows = q.order_by(models.StoreMovement.moved_on.desc(), models.StoreMovement.id.desc()).limit(limit).all()
    out = []
    for m in rows:
        d = schemas.StoreMovementOut.model_validate(m).model_dump()
        d["item_code"] = m.item.code if m.item else ""
        d["item_name"] = m.item.name if m.item else ""
        d["unit"] = m.item.unit if m.item else ""
        out.append(d)
    return out


@app.post("/store/movements", response_model=schemas.StoreMovementOut)
def add_store_movement(payload: schemas.StoreMovementIn, db: Session = Depends(get_db),
                        user: models.User = Depends(require_screen("store"))):
    # Seeing stock and moving stock are different things. A site login
    # can look at what the store holds so it knows what to ask for, but
    # one central keeper records every receipt and issue - a site
    # engineer issuing to himself is exactly the record nobody can
    # later reconcile.
    if "storekeeper" not in effective_permissions(user):
        raise HTTPException(status_code=403,
            detail="Only the store keeper records stock in and out. "
                   "Ask an admin to tick 'Records stock in and out' on your login, "
                   "or raise a material request instead.")
    # One movement of a material at a time. Two taps on Save sent the same
    # return twice in the same instant; both read the site's stock before
    # either was written, both passed, and the site went to -1. Held until
    # this request commits (Postgres), and a thread lock for SQLite.
    if engine.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": 77000000 + int(payload.item_id or 0)})
    with _MOVE_LOCK:
        return _add_store_movement(payload, db, user)


_MOVE_LOCK = threading.Lock()


def _add_store_movement(payload, db, user):
    # The same movement saved again within seconds by the same login is
    # the double tap, not a second load: the first one is the answer.
    since = datetime.now(timezone.utc) - timedelta(seconds=15)
    twin = (db.query(models.StoreMovement)
              .filter(models.StoreMovement.created_by == user.id, models.StoreMovement.item_id == payload.item_id,
                      models.StoreMovement.kind == payload.kind, models.StoreMovement.qty == payload.qty,
                      models.StoreMovement.from_location == (payload.from_location or ""),
                      models.StoreMovement.location == (payload.location or ""),
                      models.StoreMovement.notes == (payload.notes or ""),
                      models.StoreMovement.moved_on == payload.moved_on)
              .order_by(models.StoreMovement.id.desc()).first())
    if twin and twin.created_at and (twin.created_at if twin.created_at.tzinfo else twin.created_at.replace(tzinfo=timezone.utc)) >= since:
        it = twin.item
        d = schemas.StoreMovementOut.model_validate(twin).model_dump()
        d["item_code"], d["item_name"], d["unit"] = (it.code, it.name, it.unit) if it else ("", "", "")
        return d
    item = db.query(models.StoreItem).filter(models.StoreItem.id == payload.item_id).first()
    if not item:
        raise HTTPException(status_code=400, detail="Item not found.")
    if payload.kind not in ("in", "out", "return", "adjust", "transfer", "lost", "hire_return"):
        raise HTTPException(status_code=400, detail="Unknown movement type.")
    if payload.owner_id is not None:
        owner = db.query(models.Supplier).filter(models.Supplier.id == payload.owner_id).first()
        if not owner:
            raise HTTPException(status_code=400, detail="That rental supplier is not on file.")
    if payload.qty <= 0 and payload.kind != "adjust":
        raise HTTPException(status_code=400, detail="Quantity must be more than zero.")
    if payload.moved_on > _dubai_today():
        raise HTTPException(status_code=400, detail="Date is in the future.")
    # Moving something from a place to the same place changes nothing but
    # leaves a confusing entry in the ledger, so reject it outright.
    if payload.kind in ("return", "transfer") and payload.from_location == payload.location:
        where = payload.location or "the central store"
        raise HTTPException(status_code=400,
            detail=f"'From' and 'To' are both {where} - pick different places.")

    # Don't allow issuing more than is actually held - a negative balance
    # means the ledger no longer describes anything real.
    draws = None
    if payload.kind in ("out", "return", "transfer", "lost", "hire_return"):
        at_place = {owner: q for (i, loc, owner), q in _stock_map(db, by_owner=True).items()
                    if i == item.id and loc == payload.from_location and q > 1e-9}
        if payload.owner_id is not None:
            # Named an owner, so it is asked of that owner's own pile.
            # Forty rented standards beside two hundred of ours cannot
            # be issued as if there were two hundred and forty of the
            # supplier's - the confusion that loses rented kit.
            have = at_place.get(payload.owner_id, 0)
            if payload.qty > have + 1e-9:
                nm = db.query(models.Supplier).filter(
                    models.Supplier.id == payload.owner_id).first()
                raise HTTPException(status_code=400,
                    detail=f"Only {round(have, 2)} {item.unit} of {item.name} rented from "
                           f"{nm.name if nm else 'that supplier'} available at "
                           f"{payload.from_location or 'the central store'}.")
            draws = [(payload.owner_id, payload.qty)]
        elif len(at_place) == 1:
            # Nobody named, and only one name holds it. The keeper
            # moving sixty ledgers to a site should not have to know
            # whose they are when there is only one answer - the store
            # holds them, so the store can issue them, and the ledger
            # records them under the name they really came off.
            only = next(iter(at_place))
            have = at_place[only]
            if payload.qty > have + 1e-9:
                raise HTTPException(status_code=400,
                    detail=f"Only {round(have, 2)} {item.unit} of {item.name} available at "
                           f"{payload.from_location or 'the central store'}.")
            draws = [(only, payload.qty)]
        elif not at_place:
            # None there at all. This fell through to the "whose is it"
            # branch below, which then listed no piles and asked which
            # of nothing it was coming out of - "Cement at the central
            # store is ." Say the plain thing instead.
            raise HTTPException(status_code=400,
                detail=f"There is no {item.name} at "
                       f"{payload.from_location or 'the central store'} to take out. "
                       "Book the delivery in first, or correct the stock if it is "
                       "standing there unrecorded.")
        else:
            # Ours and a supplier's standing side by side. Taking from
            # both without being told which is precisely the mix-up
            # that loses rented kit, so it asks rather than guesses.
            sups = {s.id: s.name for s in db.query(models.Supplier).all()}
            piles = ", ".join(
                f"{round(q, 2)} {'of ours' if o is None else 'rented from ' + sups.get(o, 'a supplier')}"
                for o, q in sorted(at_place.items(), key=lambda kv: (kv[0] is not None, kv[0] or 0)))
            raise HTTPException(status_code=400,
                detail=f"{item.name} at {payload.from_location or 'the central store'} is "
                       f"{piles}. Say which it is coming out of - ours or the supplier's - "
                       "so the rented ones are not lost in the owned pile.")

    # Written up late: the stock must also have been there on the day it went (a box first booked in on
    # 22 October cannot be issued on 5 September - stock "as at" that day would read below zero).
    if draws and payload.moved_on < _dubai_today():
        then = _stock_map(db, upto=payload.moved_on, by_owner=True)
        # opening stock is what was already held when it was counted - there from before, whatever day it was typed in
        later_opening = {}
        for om in db.query(models.StoreMovement).filter(models.StoreMovement.item_id == item.id, models.StoreMovement.kind == "in",
                                                        models.StoreMovement.moved_on > payload.moved_on,
                                                        or_(models.StoreMovement.reference.ilike("opening stock%"),
                                                            models.StoreMovement.reference.ilike("added by hand%"))).all():
            k = (om.location or "", om.owner_id)
            later_opening[k] = later_opening.get(k, 0) + (om.qty or 0)
        for owner, take in draws:
            had = then.get((item.id, payload.from_location, owner), 0) + later_opening.get((payload.from_location or "", owner), 0)
            if take > had + 1e-9:
                raise HTTPException(status_code=400,
                    detail=f"On {payload.moved_on:%d/%m/%Y} only {round(max(had, 0), 2)} {item.unit} of {item.name} "
                           f"was at {payload.from_location or 'the central store'} - check the date, or book in "
                           "the delivery with the day it really arrived first.")

    # One row per owner drawn from, so no name is driven negative to
    # make a total agree. The first is returned; the rest sit beside it
    # on the ledger with the same date and reference.
    made = []
    for owner, take in (draws or [(payload.owner_id, payload.qty)]):
        row = models.StoreMovement(**{**payload.dict(), "owner_id": owner, "qty": take},
                                   created_by=user.id)
        made.append(row)
    m = made[0]
    for extra in made[1:]:
        extra.incharge = _person_name(getattr(extra, "incharge", "") or "")
        db.add(extra)
    # Names are tidied wherever they enter the system, not only on the
    # screen that happened to be used - people type AKHIL, akhil and
    # Akhil, and all three are the same man.
    m.incharge = _person_name(getattr(m, "incharge", "") or "")
    if payload.kind == "in" and (payload.supplier or "").strip():
        sup = _find_or_create_supplier(db, payload.supplier)
        if sup:
            m.supplier = sup.name
    db.add(m)
    db.commit()
    db.refresh(m)
    _frm = payload.from_location or CENTRAL_LABEL
    _to = payload.location or CENTRAL_LABEL
    log_action(db, user.id, "store_movement",
               f"{payload.kind} {payload.qty:g} {item.unit} {item.code} - {item.name}"
               + (f" | from {_frm}" if payload.kind in ("out", "return", "transfer", "lost", "hire_return") else "")
               + (f" | to {_to}" if payload.kind in ("in", "out", "return", "transfer") else "")
               + (f" | reason: {m.notes.strip()}" if (getattr(m, "notes", "") or "").strip() else ""))

    # Writing stock off and correcting a count are the two movements
    # that change the books without anything arriving or leaving, so
    # the office is told by mail as well as by the ledger.
    if payload.kind in ("lost", "adjust"):
        # Whatever happens in there, the movement stands. A stock
        # write-off failing because a mail server misbehaved would be a
        # far worse fault than a missing email.
        try:
            _email_stock_writeoff(db, user, m, item)
        except Exception as e:
            try:
                log_action(db, user.id, "stock_alert_email_failed",
                           f"{item.code}: {type(e).__name__}: {e}")
            except Exception:
                pass

    d = schemas.StoreMovementOut.model_validate(m).model_dump()
    d["item_code"], d["item_name"], d["unit"] = item.code, item.name, item.unit
    return d


STOCK_ALERT_TO = os.environ.get("STOCK_ALERT_TO", "info@infinia.ae")


def _email_stock_writeoff(db, user, m, item):
    """Tell the office a quantity changed with nothing moving.

    Sent quietly: if mail is not configured, or the server refuses, the
    movement still stands and the reason is recorded in the activity
    log. A write-off must never fail because of a mail server.
    """
    held = _stock_map(db).get((item.id, m.location or ""), 0)
    what = "written off as lost or damaged" if m.kind == "lost" else "corrected after a count"
    where = m.location or m.from_location or "the central store"
    body = (
        f"{item.name} ({item.code}) was {what}.\n\n"
        f"Quantity : {m.qty:g} {item.unit}\n"
        f"Where    : {where}\n"
        f"Date     : {m.moved_on.isoformat() if m.moved_on else ''}\n"
        f"Entered  : {user.full_name or user.username}\n"
        f"Reason   : {(m.notes or '').strip() or 'none given'}\n\n"
        f"Stock now held at {where}: {held:g} {item.unit}\n\n"
        f"This message was sent by the Infinia store system."
    )
    subject = (f"Stock {'write-off' if m.kind == 'lost' else 'correction'}: "
               f"{item.name} - {m.qty:g} {item.unit}")
    sent, why = mailer.send(STOCK_ALERT_TO, subject, body)
    if not sent:
        log_action(db, user.id, "stock_alert_email_failed", f"{item.code}: {why}")


@app.put("/store/movements/{movement_id}")
def edit_store_movement(movement_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                         user: models.User = Depends(require_screen("store"))):
    """Correct a saved issue, site-to-site move or direct delivery: date, quantity, site, who took it,
    reference, remarks, rate. Refused when the change would leave a place holding less than nothing.
    Every change is written to the log with what it was before."""
    if "storekeeper" not in effective_permissions(user):
        raise HTTPException(status_code=403, detail="Only the store keeper can change a stock record.")
    m = db.query(models.StoreMovement).filter(models.StoreMovement.id == movement_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="That record is not there any more.")
    if m.kind not in ("out", "transfer", "in", "return"):
        raise HTTPException(status_code=400, detail="This kind of record cannot be changed here.")
    item = db.query(models.StoreItem).filter(models.StoreItem.id == m.item_id).first()
    before = {"date": str(m.moved_on), "qty": m.qty, "from": m.from_location or "", "site": m.location or "",
              "given_to": m.incharge or "", "ref": m.reference or "", "notes": m.notes or "", "rate": m.unit_cost or 0}
    old_item = m.item_id
    if payload.get("item_id") and int(payload["item_id"]) != m.item_id:     # the wrong material picked: put the right one
        new = db.query(models.StoreItem).filter(models.StoreItem.id == int(payload["item_id"])).first()
        if not new:
            raise HTTPException(status_code=400, detail="That material is not on the list.")
        before["material"] = item.name if item else ""
        m.item_id, item = new.id, new
    watch = {old_item, m.item_id}
    neg_before = {k for k, q in _stock_map(db, by_owner=True).items() if k[0] in watch and q < -1e-6}
    if "date" in payload and payload["date"]:
        try:
            d = datetime.strptime(str(payload["date"])[:10], "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="That date could not be read.")
        if d > _dubai_today():
            raise HTTPException(status_code=400, detail="The date is in the future.")
        m.moved_on = d
    if "qty" in payload:
        try:
            q = float(str(payload["qty"]).replace(",", ""))
        except ValueError:
            raise HTTPException(status_code=400, detail="Type the quantity as a number.")
        if q <= 0:
            raise HTTPException(status_code=400, detail="The quantity must be more than 0 - remove the line instead.")
        m.qty = q
    if "site" in payload:
        site = (payload.get("site") or "").strip()
        if m.kind in ("out", "transfer") and not site:
            raise HTTPException(status_code=400, detail="Pick the site it went to.")
        if m.kind == "transfer" and site == (m.from_location or ""):
            raise HTTPException(status_code=400, detail="It cannot be moved to the site it came from.")
        m.location = site
    if "given_to" in payload:
        m.incharge = _person_name(payload.get("given_to") or "")
    if "ref" in payload:
        m.reference = (payload.get("ref") or "").strip()[:100]
    if "notes" in payload:
        m.notes = (payload.get("notes") or "").strip()
    if "rate" in payload and m.kind == "in":
        try:
            m.unit_cost = max(0.0, float(str(payload.get("rate") or 0).replace(",", "")))
        except ValueError:
            raise HTTPException(status_code=400, detail="Type the rate as a number.")
    db.flush()
    for k, q in _stock_map(db, by_owner=True).items():
        if k[0] in watch and q < -1e-6 and k not in neg_before:
            it_ = db.query(models.StoreItem).filter(models.StoreItem.id == k[0]).first()
            db.rollback()
            where = _place_label(k[1])
            raise HTTPException(status_code=400,
                detail=f"{it_.name if it_ else 'That material'}: this change would leave {where} with {round(q, 2)} "
                       f"{it_.unit if it_ else ''} - more than is there. Check the material, quantity and site.")
    after = {"material": item.name if item else "", "date": str(m.moved_on), "qty": m.qty, "from": m.from_location or "", "site": m.location or "",
             "given_to": m.incharge or "", "ref": m.reference or "", "notes": m.notes or "", "rate": m.unit_cost or 0}
    changed = {k: f"{before[k]} -> {after[k]}" for k in before if k in after and before[k] != after[k]}
    db.commit()
    if changed:
        log_action(db, user.id, "store_edit_movement",
                   f"#{movement_id} {m.kind} {item.name if item else ''}: " + "; ".join(f"{k} {v}" for k, v in changed.items()))
    return {"ok": True, "changed": list(changed)}


@app.delete("/store/movements/{movement_id}")
def delete_store_movement(movement_id: int, db: Session = Depends(get_db),
                           user: models.User = Depends(require_screen("store"))):
    # Only whoever records stock may take a record of it away (a site login could delete issues before).
    if "storekeeper" not in effective_permissions(user):
        raise HTTPException(status_code=403, detail="Only the store keeper can remove a stock record.")
    m = db.query(models.StoreMovement).filter(models.StoreMovement.id == movement_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Movement not found")
    _it = db.query(models.StoreItem).filter(models.StoreItem.id == m.item_id).first()
    _what = (f"#{movement_id} {m.kind} {m.qty:g} {(_it.unit if _it else '')} {(_it.name if _it else '')}"
             f"{(' - ' + m.location) if m.location else ' - central store'} on {m.moved_on}")
    # Taking a wrong line away must not leave a place holding less than nothing (a delivery whose
    # material has already been issued on or sent back): say so instead.
    iid = m.item_id
    neg_before = {k for k, q in _stock_map(db, by_owner=True).items() if k[0] == iid and q < -1e-6}
    db.delete(m)
    db.flush()
    for k, q in _stock_map(db, by_owner=True).items():
        if k[0] == iid and q < -1e-6 and k not in neg_before:
                db.rollback()
                raise HTTPException(status_code=400,
                    detail=f"{_it.name if _it else 'That material'}: removing this line would leave {_place_label(k[1])} with {round(q, 2)} {(_it.unit if _it else '')} - "
                           f"some of it has already been issued on or sent back. Correct those lines first, or edit this one instead.")
    db.commit()
    log_action(db, user.id, "store_delete_movement", _what)
    return {"ok": True}


@app.get("/store/report")
def store_report(kind: str = "stock", date_from: str = None, date_to: str = None,
                  site: str = None, move: str = None,
                  db: Session = Depends(get_db),
                  user: models.User = Depends(require_screen("store"))):
    # NOTE: also called directly by the export endpoint, which passes
    # user=None after verifying a download token instead.
    """
    kind='stock'     - current stock, central vs out at sites
        ='low'       - items at or below reorder level
        ='by_site'   - what each site currently holds
        ='purchases' - what was received, with cost, over a period
        ='usage'     - what was issued out, per item, over a period
        ='returnable'- returnable items currently out, and where
    """
    d1 = datetime.strptime(date_from, "%Y-%m-%d").date() if date_from else None
    d2 = datetime.strptime(date_to, "%Y-%m-%d").date() if date_to else None
    items = {i.id: i for i in db.query(models.StoreItem).all()}
    stock = _stock_map(db)

    _lost_cache = {}

    def _lost_by_item(iid):
        # Every write-off summed once by the database, not one query per material.
        if not _lost_cache:
            _lost_cache[None] = 0
            for item_id, q in (db.query(models.StoreMovement.item_id, func.sum(models.StoreMovement.qty))
                               .filter(models.StoreMovement.kind == "lost").group_by(models.StoreMovement.item_id).all()):
                _lost_cache[item_id] = float(q or 0)
        return _lost_cache.get(iid, 0)

    _at_idx = {}

    def _at(iid):
        """Where one material stands {place: qty}, from an index built once."""
        if not _at_idx:
            _at_idx[None] = {}
            for (i2, loc), q in stock.items():
                if q:
                    _at_idx.setdefault(i2, {})[loc] = q
        return dict(_at_idx.get(iid, {}))

    def moves(kinds):
        q = db.query(models.StoreMovement).filter(models.StoreMovement.kind.in_(kinds))
        if d1: q = q.filter(models.StoreMovement.moved_on >= d1)
        if d2: q = q.filter(models.StoreMovement.moved_on <= d2)
        return q.all()

    if kind == "low":
        rows = []
        stocked = _ever_stocked(db)
        for i in items.values():
            if not i.active or not i.reorder_level or i.id not in stocked: continue
            have = stock.get((i.id, CENTRAL), 0)
            if have <= i.reorder_level:
                rows.append({"code": i.code, "name": i.name, "unit": i.unit,
                              "in_store": round(have, 2), "reorder_level": i.reorder_level,
                              "shortfall": round(i.reorder_level - have, 2)})
        return {"title": "Items to reorder", "rows": sorted(rows, key=lambda r: -r["shortfall"])}

    if kind == "by_site":
        rows = []
        rent_sup = None
        for (iid, loc), qty in stock.items():
            if loc == CENTRAL or not qty or iid not in items: continue
            i = items[iid]
            # Consumables are used where they are sent, so they are not
            # held at a site - see HELD_AT_SITE.
            if not _held_at_site(i): continue
            row = {"site": loc, "code": i.code, "name": i.name,
                   "unit": i.unit, "qty": round(qty, 2), "item_type": i.item_type}
            if i.item_type == "rental":
                # a Rental material says whose it is: 'Rental - Desarch' (on screen and paper)
                if rent_sup is None:
                    rent_sup = {(r["item_id"], loc2): r["supplier"] for r in _on_rent(db) for loc2 in r["by_location"]}
                row["_type_label"] = f"Rental – {rent_sup.get((iid, loc)) or i.rental_supplier or 'no supplier set'}"
            rows.append(row)
        # One site picked: only its holdings - on screen, preview, PDF and
        # Excel alike (the paper used to carry every site).
        if site:
            rows = [{k: v for k, v in r.items() if k != "site"} for r in rows if r["site"] == site]
            return {"title": f"What site {site} is holding", "rows": sorted(rows, key=lambda r: r["code"])}
        return {"title": "Stock held at sites", "rows": sorted(rows, key=lambda r: (r["site"], r["code"]))}

    if kind == "purchases":
        agg = {}
        for m in moves(["in"]):
            i = items.get(m.item_id)
            if not i: continue
            # scaffolding hired in is still the hire company's - not bought
            if m.owner_id:
                continue
            a = agg.setdefault(i.id, {"code": i.code, "name": i.name, "unit": i.unit,
                                       "qty": 0, "deliveries": 0, "last_arrived": None,
                                       "suppliers": set()})
            a["qty"] += m.qty
            a["deliveries"] += 1
            if m.moved_on and (not a["last_arrived"] or m.moved_on > a["last_arrived"]):
                a["last_arrived"] = m.moved_on
            if m.supplier: a["suppliers"].add(m.supplier)
            elif (m.reference or "").strip().lower().startswith(("opening stock", "added by hand")):
                a["suppliers"].add("Opening stock / counted")      # said plainly - a count, not a purchase
        rows = [{**v, "qty": round(v["qty"], 2),
                  "last_arrived": v["last_arrived"].isoformat() if v["last_arrived"] else "-",
                  "suppliers": ", ".join(sorted(v["suppliers"])) or "not recorded"}
                for v in agg.values()]
        return {"title": "Purchases received", "rows": sorted(rows, key=lambda r: -r["qty"])}

    if kind == "usage":
        # One line per issue, not a total per material. The date it went
        # and the man who took it are written down when the stock is
        # given out, and they are the whole point of the record - a
        # total says 40 bags went to 901 and answers nobody asking when,
        # or who signed for them. Totals are still there, on the
        # movement itself and at the foot of the report.
        # Issues from the store and moves between sites both count: the
        # question is where material went and who has it, and a site
        # that passed twenty boards to the site next door has moved them
        # just as surely as the store that sent them out.
        sent = []
        for m in moves(["out", "transfer"]):
            i = items.get(m.item_id)
            if not i:
                continue
            sent.append({"_id": m.id, "_item": i.id, "_qty": float(m.qty or 0), "_on": m.moved_on,
                          "_type": "transfer" if m.kind == "transfer" else "out",
                          "date": m.moved_on.isoformat() if m.moved_on else "",
                          "code": i.code, "name": i.name, "unit": i.unit,
                          "qty": round(m.qty, 2),
                          "from": _place_label(m.from_location),
                          "to": _place_label(m.location), "_loc": m.location or "",
                          "given_to": (m.incharge or "").strip() or "-",
                          "reference": (m.reference or "").strip() or "-",
                          "notes": (m.notes or "").strip()})
        # Delivered by the supplier straight to a site: it went there as
        # surely as anything the store sent, and is used there. Without
        # this a direct delivery showed on no report but the ledger.
        for m in moves(["in"]):
            if not (m.location or "").strip() or (m.location or "").strip() == CENTRAL:
                continue
            i_ = items.get(m.item_id)
            if not i_:
                continue
            sent.append({"_id": m.id, "_item": i_.id, "_qty": float(m.qty or 0), "_on": m.moved_on, "_type": "direct",
                          "_cost": float(m.unit_cost or 0),
                          "date": m.moved_on.isoformat() if m.moved_on else "",
                          "code": i_.code, "name": i_.name, "unit": i_.unit,
                          "qty": round(m.qty, 2),
                          "from": ((m.supplier or "").strip() or "Supplier") + " (direct)",
                          "to": _place_label(m.location), "_loc": m.location or "",
                          "given_to": (m.incharge or "").strip() or "-",
                          "reference": (m.reference or "").strip() or "-",
                          "notes": (m.notes or "").strip()})

        # What came back is not consumption. Material sent to the wrong
        # site and returned to the store never got used, so the issue
        # that sent it has to be cancelled out - otherwise a mistake and
        # its correction both sit on the report and the site looks like
        # it burned through twice what it had.
        #
        # A return is matched against that material's issues INTO the
        # place it came back from, newest first: the last lorry out is
        # the one that comes back. Whatever is left on a line is what
        # actually stayed there.
        for m in moves(["return"]):
            i = items.get(m.item_id)
            if not i:
                continue
            left = float(m.qty or 0)
            came_from = _place_label(m.from_location)
            candidates = sorted(
                (r for r in sent
                 if r["_item"] == i.id and r["to"] == came_from and r["_qty"] > 1e-9
                 and r["date"] <= (m.moved_on.isoformat() if m.moved_on else "9999")),
                key=lambda r: r["date"], reverse=True)
            for r in candidates:
                if left <= 1e-9:
                    break
                take = min(left, r["_qty"])
                r["_qty"] -= take
                left -= take

        # What it cost: the last price paid for that material on or
        # before the day it moved (LPO or receipt), times what stayed.
        # So 10 boards moved 913 -> 914 carry their value to 914 and the
        # accounts can book them there. No price on record: left blank.
        price = _price_book(db, items)
        rows = []
        for r in sent:
            if r["_qty"] <= 1e-9:
                continue          # sent and brought back: never consumed
            was = r["qty"]
            r["qty"] = round(r["_qty"], 2)
            if r["qty"] < was - 1e-9:
                back = _clean_export_qty(round(was - r["qty"], 2))
                r["notes"] = ((r["notes"] + " / ") if r["notes"] else "") \
                    + f"{back} {i_unit(r)} returned to the store"
            # The price: a receipt's cost, else the last LPO price, else the
            # price typed on the material list. Nothing is guessed.
            rate = r.get("_cost") or price(r["_item"], r["_on"])
            if not rate:
                it = items.get(r["_item"])
                if it is not None and (getattr(it, "est_price", 0) or 0) > 0:
                    rate = float(it.est_price)
            r["_move"] = MOVE_TYPES[r["_type"]]
            r["rate"] = round(rate, 2) if rate else None
            r["amount"] = round(rate * r["qty"], 2) if rate else None
            r["_t"] = r["_type"]
            r["_mid"] = r["_id"]                         # the record, for Edit on screen (never printed)
            for k in ("_id", "_item", "_qty", "_on", "_type", "_cost"):
                r.pop(k, None)
            rows.append(r)
        if site:
            want = _place_label(site)
            rows = [r for r in rows if r["to"] == want or r["from"] == want]
        if move in MOVE_TYPES:
            rows = [r for r in rows if r["_t"] == move]
        for r in rows:
            r.pop("_t", None)
            if r.get("reference") == "-":
                r["reference"] = ""
            if r.get("given_to") == "-":
                r["given_to"] = ""
            # Where it came from only matters when it was not the store.
            if r["_move"] == MOVE_TYPES["out"]:
                r["from"] = ""
        rows.sort(key=lambda r: (r["date"], r["to"], r["name"]), reverse=True)
        _drop_empty(rows, "reference", "notes", "from")
        order = ["date", "code", "name", "qty", "unit", "from", "to", "given_to", "rate", "amount", "reference", "notes", "_move", "_mid", "_loc"]
        rows = [{k: r[k] for k in order if k in r} for r in rows]
        priced = [r for r in rows if r.get("amount")]
        title = "Issued to sites" + (f" - {_place_label(site)}" if site else "")
        if not priced:
            # Nothing has a price yet: no empty Rate / Amount columns.
            for r in rows:
                r.pop("rate", None); r.pop("amount", None)
            return {"title": title, "rows": rows, "unpriced": len(rows), "money_cols": [], "total_cols": []}
        return {"title": title, "rows": rows, "total_value": round(sum(r["amount"] for r in priced), 2),
                "unpriced": len(rows) - len(priced),
                "money_cols": ["rate", "amount"], "total_cols": ["amount"]}

    if kind == "site_cost":
        # What each site has used, in dirhams: issued from the store,
        # delivered straight to it, plus what it received from another
        # site, less what it passed on. Only lines with a price count;
        # sites with nothing priced are one line at the foot.
        lines = store_report(kind="usage", date_from=date_from, date_to=date_to, db=db, user=None)["rows"]
        agg = {}
        def at(place):
            return agg.setdefault(place, {"site": place, "issued_from_store": 0.0, "delivered_direct": 0.0,
                                          "received_from_sites": 0.0, "sent_to_sites": 0.0, "net_cost": 0.0,
                                          "lines_without_price": 0})
        for r in lines:
            amt = r.get("amount") or 0.0
            dest = at(r["to"])
            if not r.get("amount"):
                dest["lines_without_price"] += 1
            if r["_move"] == MOVE_TYPES["transfer"]:
                dest["received_from_sites"] += amt
                at(r["from"])["sent_to_sites"] -= amt
            elif r["_move"] == MOVE_TYPES["direct"]:
                dest["delivered_direct"] += amt
            else:
                dest["issued_from_store"] += amt
        rows, unpriced_sites = [], []
        for a in sorted(agg.values(), key=lambda x: x["site"]):
            if a["site"] == CENTRAL_LABEL:
                continue
            a["net_cost"] = a["issued_from_store"] + a["delivered_direct"] + a["received_from_sites"] + a["sent_to_sites"]
            for k in ("issued_from_store", "delivered_direct", "received_from_sites", "sent_to_sites", "net_cost"):
                a[k] = round(a[k], 2)
            if not any(a[k] for k in ("issued_from_store", "delivered_direct", "received_from_sites", "sent_to_sites")):
                unpriced_sites.append((a["site"], a["lines_without_price"]))
                continue
            rows.append(a)
        if site:
            rows = [r for r in rows if r["site"] == _place_label(site)]
            unpriced_sites = [u for u in unpriced_sites if u[0] == _place_label(site)]
        money = ["issued_from_store", "delivered_direct", "received_from_sites", "sent_to_sites", "net_cost"]
        # Columns nobody has a figure in are left off.
        for k in ("delivered_direct", "received_from_sites", "sent_to_sites", "lines_without_price"):
            if not any(r[k] for r in rows):
                for r in rows:
                    r.pop(k)
                if k in money:
                    money.remove(k)
        return {"title": "Site costs", "rows": rows, "total_value": round(sum(r["net_cost"] for r in rows), 2),
                "unpriced": sum(1 for r in lines if not r.get("amount")),
                "unpriced_sites": [{"site": s_, "lines": n} for s_, n in unpriced_sites],
                "money_cols": money, "total_cols": money + (["lines_without_price"] if rows and "lines_without_price" in rows[0] else [])}

    if kind == "issues":
        # The issue-and-return register for tools and equipment: one line
        # for every time something went out to a site - who took it, when
        # - and against it what came back, when, from whom and in what
        # state. Returns are matched to the oldest open issue of that
        # material from that site, so a tape that went out in the morning
        # and came back in the evening is one line, closed.
        def tool(i):
            return i and i.item_type in TOOL_TYPES
        out = []
        for m in sorted(moves(["out"]), key=lambda m: (m.moved_on, m.id)):
            i = items.get(m.item_id)
            if not tool(i):
                continue
            out.append({"_item": i.id, "_site": m.location or "", "_left": float(m.qty or 0), "_back": 0.0,
                        "issued_on": m.moved_on.isoformat() if m.moved_on else "", "code": i.code, "name": i.name,
                        "unit": i.unit, "qty": round(m.qty, 2), "site": _place_label(m.location),
                        "given_to": (m.incharge or "").strip() or "-", "returned_on": "", "returned_by": "",
                        "qty_back": 0.0, "condition": "", "still_out": round(m.qty, 2), "days_out": 0,
                        "notes": (m.notes or "").strip()})
        for r in sorted(moves(["return"]), key=lambda m: (m.moved_on, m.id)):
            i = items.get(r.item_id)
            if not tool(i):
                continue
            left = float(r.qty or 0)
            for o in out:
                if left <= 1e-9:
                    break
                if o["_item"] != i.id or o["_site"] != (r.from_location or "") or o["_left"] <= 1e-9:
                    continue
                if r.moved_on and o["issued_on"] and r.moved_on.isoformat() < o["issued_on"]:
                    continue
                take = min(left, o["_left"])
                o["_left"] -= take; o["_back"] += take; left -= take
                o["returned_on"] = r.moved_on.isoformat() if r.moved_on else ""
                o["returned_by"] = (r.incharge or "").strip() or o["returned_by"] or "-"
                o["condition"] = (r.condition or "").strip() or o["condition"]
                if r.notes:
                    o["notes"] = ((o["notes"] + " / ") if o["notes"] else "") + "back: " + r.notes.strip()
        today = _dubai_today()
        rows = []
        for o in out:
            o["qty_back"] = round(o["_back"], 2)
            o["still_out"] = round(o["_left"], 2)
            end = date.fromisoformat(o["returned_on"]) if (o["returned_on"] and o["_left"] <= 1e-9) else today
            start = date.fromisoformat(o["issued_on"]) if o["issued_on"] else today
            o["days_out"] = max((end - start).days, 0)
            for k in ("_item", "_site", "_left", "_back"):
                o.pop(k, None)
            if o["given_to"] == "-":
                o["given_to"] = ""
            rows.append(o)
        if site:
            rows = [r for r in rows if r["site"] == _place_label(site)]
        # show: out (default) - what is still at the sites; returned - what
        # came back; all - both.
        want = (move or "out")
        if want == "out":
            rows = [r for r in rows if r["still_out"] > 0]
            for r in rows:
                r["qty"] = r["still_out"]
            rows.sort(key=lambda r: (r["site"], r["given_to"], r["issued_on"]), reverse=False)
            rows.sort(key=lambda r: r["issued_on"], reverse=True)
            rows.sort(key=lambda r: (r["site"], r["given_to"]))
            order = ["name", "qty", "unit", "site", "given_to", "issued_on", "days_out", "code", "notes"]
            title = "Tools & equipment out at sites"
        elif want == "returned":
            rows = [r for r in rows if r["qty_back"] > 0]
            rows.sort(key=lambda r: r["returned_on"], reverse=True)
            order = ["returned_on", "name", "qty_back", "unit", "site", "returned_by", "condition", "issued_on", "days_out", "code", "notes"]
            title = "Tools & equipment returned"
        else:
            rows.sort(key=lambda r: r["issued_on"], reverse=True)
            rows.sort(key=lambda r: r["still_out"] <= 0)
            order = ["issued_on", "name", "qty", "unit", "site", "given_to", "returned_on", "returned_by", "qty_back", "still_out", "days_out", "condition", "code", "notes"]
            title = "Tools & equipment - issued and returned"
        rows = [{k: r[k] for k in order if k in r} for r in rows]
        _drop_empty(rows, "notes", "condition", "given_to", "returned_by")
        return {"title": title, "rows": rows,
                "still_out": sum(1 for r in rows if r.get("still_out", r.get("qty", 0)) and want != "returned"),
                "over_30": sum(1 for r in rows if want == "out" and r["days_out"] > 30)}

    if kind == "returnable":
        rows = []
        for (iid, loc), qty in stock.items():
            i = items.get(iid)
            if not i or i.item_type not in ("returnable", "asset") or loc == CENTRAL or qty <= 0: continue
            last = (db.query(models.StoreMovement)
                      .filter(models.StoreMovement.item_id == iid,
                               models.StoreMovement.location == loc,
                               models.StoreMovement.kind == "out")
                      .order_by(models.StoreMovement.moved_on.desc()).first())
            rows.append({"code": i.code, "name": i.name, "unit": i.unit, "site": loc,
                          "qty": round(qty, 2),
                          "incharge": last.incharge if last else "",
                          "since": last.moved_on.isoformat() if last else ""})
        return {"title": "Returnable items still out", "rows": sorted(rows, key=lambda r: r["site"])}

    if kind == "rentals":
        # Hired-in equipment: where it is, what it costs, and whether it is overdue back - from the
        # rental ledger, so hired quantities of ordinary materials are counted too.
        today = _dubai_today()
        rows = []
        for r in _on_rent(db):
            i = items.get(r["item_id"])
            rate = (i.rental_rate if i else 0) or 0
            where = ", ".join(f"{loc or 'store'}: {q:g}" for loc, q in sorted(r["by_location"].items())) or "-"
            # a line for each delivery still out, each with its own start and days (one delivery: as before)
            parts = r.get("batches") if len(r.get("batches") or []) > 1 else [None]
            for n, b in enumerate(parts):
                start = date.fromisoformat(b["since"]) if b else ((i.rental_start if (i and i.rental_start) else None) or (date.fromisoformat(r["since"]) if r["since"] else None))
                days = (today - start).days if start else None
                qty = b["qty"] if b else r["qty"]
                est = round(days * rate * (qty if b else 1), 2) if (days is not None and i and i.rental_period == "day" and rate) else None
                rows.append({"code": r["code"], "name": r["name"], "supplier": r["supplier"],
                              "rate": rate or None, "period": (i.rental_period if i else "") or "",
                              "start": start.isoformat() if start else "",
                              "due": i.rental_due.isoformat() if (i and i.rental_due) else "",
                              "days_on_hire": days, "est_cost": est, "where": where if n == 0 else "", "qty": qty,
                              "overdue": bool(i and i.rental_due and i.rental_due < today)})
        return {"title": "Rented equipment", "rows": sorted(rows, key=lambda r: (not r["overdue"], r["due"] or ""))}


    if kind == "assets":
        # Owned only - hired equipment has its own register, so the two
        # never get added together and mistaken for company property.
        rows = []
        owned = {}
        for (i2, loc, owner), q in _stock_map(db, by_owner=True).items():
            if owner is None and q:
                owned.setdefault(i2, {})[loc] = owned.setdefault(i2, {}).get(loc, 0) + q
        for i in items.values():
            if not i.active or i.item_type not in ("asset", "returnable"): continue
            at = {loc: q for loc, q in owned.get(i.id, {}).items() if abs(q) > 1e-9}    # hired-in quantities left out
            lost = _lost_by_item(i.id)
            # A machine the company owns but has none of - never bought,
            # or all written off - is not a line on an asset register.
            if not at and not lost:
                continue
            # No "where" column: the store and site figures already say
            # where it is, and which site is the At Sites report's job.
            rows.append({"code": i.code, "name": i.name, "unit": i.unit,
                          "in_store": round(at.get("", 0), 2),
                          "at_sites": round(sum(q for loc, q in at.items() if loc), 2),
                          "total": round(sum(at.values()), 2),
                          "written_off": round(lost, 2) if lost else 0})
        if not any(r["written_off"] for r in rows):
            for r in rows:
                r.pop("written_off")          # a column of zeros says nothing
        return {"title": "Owned assets and equipment", "rows": sorted(rows, key=lambda r: r["code"])}

    if kind == "hired":
        # Everything on hire right now: what, from whom, where it stands, since when, and anything
        # already lost or damaged that the trader will charge for. Read from the same rental
        # ledger as Store > On rent - a material typed as Rental AND a quantity of anything that came
        # in hired from a trader (scaffolding delivered "hired from Desarch") - so the two always agree.
        lost_by = {}
        for item_id, owner, q in (db.query(models.StoreMovement.item_id, models.StoreMovement.owner_id, func.sum(models.StoreMovement.qty))
                                  .filter(models.StoreMovement.kind == "lost").group_by(models.StoreMovement.item_id, models.StoreMovement.owner_id).all()):
            lost_by[(item_id, owner)] = float(q or 0)
        rentals = _rental_supplier_map(db)
        rows = []
        for r in _on_rent(db):
            i = items.get(r["item_id"])
            whose = r["supplier_id"]
            lost = lost_by.get((r["item_id"], whose), 0) + (lost_by.get((r["item_id"], None), 0) if r["item_id"] in rentals else 0)
            at = r["by_location"]
            parts = r.get("batches") if len(r.get("batches") or []) > 1 else [None]
            for n, b in enumerate(parts):
                since = date.fromisoformat(b["since"]) if b else ((i.rental_start if (i and i.item_type == "rental" and i.rental_start) else None) or (date.fromisoformat(r["since"]) if r["since"] else None))
                first = n == 0
                rows.append({"code": r["code"], "name": r["name"], "unit": r["unit"],
                              "hired_from": r["supplier"] if whose else ((i.rental_supplier if i else "") or "not recorded"),
                              "on_hire": b["qty"] if b else r["qty"],
                              "in_store": round(at.get(CENTRAL_LABEL, 0) + at.get(CENTRAL, 0), 2) if first else "",
                              "by_site": {loc: q for loc, q in at.items() if loc not in (CENTRAL, CENTRAL_LABEL)} if first else "",
                              "lost_damaged": (round(lost, 2) if lost else 0) if first else "",
                              "since": since.isoformat() if since else "-",
                              "due_back": i.rental_due.isoformat() if (i and i.rental_due) else "no date set",
                              "days_out": (_dubai_today() - since).days if since else ""})
        return {"title": "Equipment on rental", "rows": sorted(rows, key=lambda r: (r["hired_from"], r["code"]))}

    if kind == "lost":
        rows = []
        q = db.query(models.StoreMovement).filter(models.StoreMovement.kind == "lost")
        if d1: q = q.filter(models.StoreMovement.moved_on >= d1)
        if d2: q = q.filter(models.StoreMovement.moved_on <= d2)
        for m in q.order_by(models.StoreMovement.moved_on.desc()).all():
            i = items.get(m.item_id)
            if not i: continue
            sup = ""
            if i.item_type == "rental":
                sup = i.rental_supplier or (db.query(models.StoreMovement)
                        .filter(models.StoreMovement.item_id == i.id,
                                models.StoreMovement.kind == "in",
                                models.StoreMovement.supplier != "")
                        .order_by(models.StoreMovement.moved_on.desc())
                        .with_entities(models.StoreMovement.supplier).scalar() or "")
            rows.append({"date": m.moved_on.isoformat(), "code": i.code, "name": i.name,
                          "type": i.item_type, "qty": round(m.qty, 2), "unit": i.unit,
                          "where": _place_label(m.from_location),
                          # Who was holding it when it went. A write-off
                          # with nobody's name against it is a number
                          # nobody can be asked about.
                          "reported_by": (m.incharge or "").strip() or "-",
                          "hired_from": sup or ("not recorded" if i.item_type == "rental" else "owned"),
                          "reason": m.notes or "not given"})
        _drop_empty(rows, "reported_by")
        return {"title": "Lost and damaged", "rows": rows}

    # default: full stock position
    # Only materials that actually hold stock, or that someone has set a
    if kind not in ("stock", "low", "by_site", "purchases", "usage", "assets",
                    "lost", "hired", "rentals"):
        raise HTTPException(status_code=400,
            detail=f"There is no report called '{kind}'.")
    # reorder level on (so a watched item shows even when it hits zero).
    # The catalogue can run to thousands of materials; listing every one
    # at zero makes the few real ones impossible to find.
    return _stock_rows(db, items)


TYPE_WORDS = {"consumable": "Consumable", "asset": "Asset", "returnable": "Asset", "rental": "Rental"}


def _stock_rows(db, items=None):
    """Current stock, one rule (01/11/2026): our own stock under its own type (Consumable / Asset), and every
    supplier's rental stock as Rental - 'Rental - Desarch' - with its quantity at each place. The Rental rows
    are read from the same ledger, by the same reading, as the Rentals screen (_on_rent), so the two always
    show the same figures; a material that is partly ours and partly rented is two rows, never one.
    Totals per type are kept apart: rental stock is never counted as ours."""
    items = items if items is not None else {i.id: i for i in db.query(models.StoreItem).all()}
    rentals = _rental_supplier_map(db)
    stocked = _ever_stocked(db)
    owned, places = {}, {}
    for (iid, loc, owner), v in _stock_map(db, by_owner=True).items():
        if owner is not None or iid in rentals:
            continue                                # the supplier's - on the Rental rows below
        owned[(iid, loc)] = owned.get((iid, loc), 0) + v
    for (iid, loc), v in owned.items():
        if loc != CENTRAL and abs(v) > 1e-9:
            places.setdefault(iid, {})[loc] = round(v, 2)
    rows = []
    for i in items.values():
        if not i.active or i.id in rentals:
            continue
        c = owned.get((i.id, CENTRAL), 0)
        per_site = dict(places.get(i.id, {})) if _held_at_site(i) else {}
        o = sum(per_site.values())
        if abs(c) < 1e-9 and abs(o) < 1e-9 and not i.reorder_level:
            continue
        rows.append({"code": i.code, "name": i.name, "unit": i.unit,
                     "item_type": i.item_type, "in_store": round(c, 2),
                     "at_sites": round(o, 2), "total": round(c + o, 2),
                     # Which site holds what, so a row can open into a
                     # proper breakdown instead of one crowded cell.
                     "by_site": per_site,
                     "low": bool(i.reorder_level and i.id in stocked and c <= i.reorder_level),
                     "_item_id": i.id, "_supplier_id": None, "_key": i.code})
    # Rental: exactly what Rentals shows - one row per material and supplier, its places
    seen = set()
    for r in _on_rent(db):
        i = items.get(r["item_id"])
        if i is not None and not i.active and not r["qty"]:
            continue
        seen.add(r["item_id"])
        at = r["by_location"]
        c = at.get(CENTRAL, 0)
        per_site = {loc: q for loc, q in at.items() if loc != CENTRAL}
        rows.append({"code": r["code"], "name": r["name"], "unit": r["unit"],
                     "item_type": "rental", "_type_label": f"Rental – {r['supplier']}",
                     "in_store": round(c, 2), "at_sites": round(sum(per_site.values()), 2), "total": round(r["qty"], 2),
                     "by_site": per_site, "low": False,
                     "_item_id": r["item_id"], "_supplier_id": r["supplier_id"], "_supplier": r["supplier"],
                     "_key": f"{r['code']}~{r['supplier_id'] or 0}"})
    # A Rental material with nothing on rental right now is not stock: it stays on the Material list, not here.
    # Stock on hand lists only what is held - no rows of 0 0 0 (owner, 01/11/2026).
    rows.sort(key=lambda r: (r["code"], r["item_type"] == "rental", r.get("_supplier") or ""))
    totals = {}
    for r in rows:
        k = "asset" if r["item_type"] == "returnable" else (r["item_type"] or "consumable")
        t = totals.setdefault(k, {"label": TYPE_WORDS.get(k, k.title()),
                                               "materials": 0, "in_store": 0.0, "at_sites": 0.0, "total": 0.0})
        t["materials"] += 1
        for k in ("in_store", "at_sites", "total"):
            t[k] = round(t[k] + (r[k] or 0), 2)
    order = ["consumable", "asset", "rental"]
    totals = {k: totals[k] for k in sorted(totals, key=lambda k: order.index(k) if k in order else 9)}
    text = " · ".join(f"{v['label']}{' (suppliers, not ours)' if k == 'rental' else ''}: {v['materials']:,} "
                      f"material{'s' if v['materials'] != 1 else ''}, {_clean_export_qty(v['total'])} held"
                      for k, v in totals.items())
    return {"title": "Current stock", "rows": rows, "type_totals": totals, "type_totals_text": text}


# ---------------------------------------------------------------------
# MATERIAL REQUESTS (store keeper -> office)
# ---------------------------------------------------------------------
def _next_mr_ref(db: Session) -> str:
    """MR-0001, MR-0002... counted from the highest reference already
    issued rather than from the row id.

    The database's own id counter does not go back when rows are
    deleted. Reading it would have numbered the first request after a
    store clearance MR-0001 and the very next one MR-0084. Reading the
    references themselves keeps them in step, and keeps numbering
    unbroken if a single request is ever deleted.
    """
    best = 0
    for (ref,) in db.query(models.MaterialRequest.ref).all():
        tail = (ref or "").rsplit("-", 1)[-1]
        if tail.isdigit():
            best = max(best, int(tail))
    return f"MR-{best + 1:04d}"


def _mr_out(mr: models.MaterialRequest) -> dict:
    d = schemas.MaterialRequestOut.model_validate(mr).model_dump()
    # Supplier travels with the request so the list can show who to
    # chase without a second call per row.
    sup = getattr(mr, "supplier", None)
    d["supplier"] = ({"id": sup.id, "name": sup.name,
                      "contact_person": sup.contact_person or "", "phone": sup.phone or ""}
                     if sup else None)
    d["expected_on"] = mr.expected_on.isoformat() if getattr(mr, "expected_on", None) else None
    # When it was raised, to the minute - the follow-up list shows it.
    ca = getattr(mr, "created_at", None)
    if ca and ca.tzinfo is None:
        ca = ca.replace(tzinfo=timezone.utc)      # the clock is UTC; the browser shows Dubai time
    d["created_at"] = ca.isoformat() if ca else None
    d["created_by"] = mr.created_by
    for i, ln in enumerate(mr.lines):
        d["lines"][i]["item_code"] = ln.item.code if ln.item else ""
        d["lines"][i]["item_name"] = ln.item.name if ln.item else (ln.description or "")
        ls = ln.supplier
        d["lines"][i]["status"] = ln.status or "pending"
        d["lines"][i]["reject_reason"] = ln.reject_reason or ""
        d["lines"][i]["source"] = getattr(ln, "source", "") or ""          # "petty" = bought with petty cash
        d["lines"][i]["supplier"] = ({"id": ls.id, "name": ls.name,
                                       "contact_person": ls.contact_person or "",
                                       "phone": ls.phone or ""} if ls else None)
    return d


def _mr_in_review(m, review):
    """Every ordered line of this request is on an LPO still under review."""
    live = [l for l in m.lines if (l.status or "pending") != "rejected" and l.supplier_id and not (l.qty_received or 0)]
    return bool(review) and bool(live) and all(l.id in review for l in live)


def _mr_freed_view(d, freed):
    """A line still marked ordered from a supplier whose every LPO is cancelled reads 'To order' - no supplier,
    waiting to be ordered, with the cancelled LPO named - and the request with it ('Office approved', not
    'Ordered'). Worked out when read, so cancellations from before this was kept show right too."""
    hit = False
    for l in d.get("lines") or []:
        ref = freed.get(l.get("id"))
        if ref:
            l["supplier"], l["supplier_id"], l["lpo_cancelled"] = None, None, ref
            hit = True
    if hit and d.get("status") in ("ordered", "arranging", "lpo_sent"):
        live = [l for l in d["lines"] if (l.get("status") or "pending") != "rejected"]
        if not any(l.get("supplier") for l in live):
            d["status"] = "approved"
        d["supplier"] = None
    return d


def _mr_review_view(d, review, office):
    """A line on an LPO still under review (raised, not yet marked approved - 27/11/2026) says so, and the request
    with it once every ordered line is. Whoever is not the office (the store, the site) is not shown the supplier
    or his number until it is approved - so nobody rings a supplier about an order that may still change."""
    hit = False
    for l in d.get("lines") or []:
        ref = review.get(l.get("id"))
        if ref and (l.get("status") or "pending") != "rejected" and not (l.get("qty_received") or 0):
            l["lpo_review"] = ref
            hit = True
            if not office:
                l["supplier"], l["supplier_id"] = None, None
    if hit:
        live = [l for l in d["lines"] if (l.get("status") or "pending") != "rejected" and (l.get("supplier") or l.get("lpo_review"))]
        d["lpo_review"] = bool(live) and all(l.get("lpo_review") for l in live)
        if d["lpo_review"] and not office:
            d["supplier"] = None
    return d


@app.get("/store/requests")
def list_material_requests(status: str = None, site: str = None,
                            date_from: str = None, date_to: str = None,
                            db: Session = Depends(get_db),
                            user: models.User = Depends(require_any_screen("requests", "approvals"))):
    q = db.query(models.MaterialRequest)
    if status:
        q = q.filter(models.MaterialRequest.status == status)
    if site:
        q = q.filter(models.MaterialRequest.site == site)
    if date_from:
        q = q.filter(models.MaterialRequest.requested_on >= datetime.strptime(date_from, "%Y-%m-%d").date())
    if date_to:
        q = q.filter(models.MaterialRequest.requested_on <= datetime.strptime(date_to, "%Y-%m-%d").date())
    rows = q.order_by(models.MaterialRequest.id.desc()).all()
    office = user.role == "admin" or "approvals" in effective_permissions(user)
    with_lpo = {rid for (rid,) in db.query(models.PurchaseOrder.request_id).filter(models.PurchaseOrder.request_id.isnot(None)).distinct()}
    import purchasing as _pu
    try:
        freed = _pu.freed_lines(db)
    except Exception as e:          # never keep the list from showing over this
        print("freed lines:", e); freed = {}
    try:
        review = _pu.review_lines(db)
    except Exception as e:
        print("review lines:", e); review = {}
    out = []
    for m in rows:
        d = _mr_out(m)
        _mr_freed_view(d, freed)
        _mr_review_view(d, review, office)
        # may the person looking correct or delete it (his own, or anyone's for the office, while untouched)
        untouched = ((m.status or "pending") == "pending" and m.id not in with_lpo
                     and all((l.status or "pending") == "pending" and not (l.qty_received or 0) and not l.supplier_id for l in m.lines))
        d["can_edit"] = untouched and (office or not m.created_by or m.created_by == user.id)
        d["mine"] = m.created_by == user.id
        out.append(d)
    return out


@app.get("/store/requests/{req_id}/deliveries")
def request_deliveries(req_id: int, db: Session = Depends(get_db),
                       user: models.User = Depends(require_any_screen("requests", "approvals", "store"))):
    """What has arrived against one request: day, material, quantity,
    supplier, DO number and who took it in. Deliveries recorded before the
    link was kept are found by the request number written on them."""
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    if not mr:
        raise HTTPException(status_code=404, detail="That request is not on file.")
    items = {l.item_id for l in mr.lines if l.item_id}
    q = db.query(models.StoreMovement).filter(models.StoreMovement.kind == "in")
    linked = q.filter(models.StoreMovement.request_id == mr.id).all()
    old = [] if not items else [m for m in q.filter(models.StoreMovement.request_id.is_(None),
                                                    models.StoreMovement.item_id.in_(items)).all()
                                if (m.reference or "") == mr.ref or mr.ref in (m.notes or "")]
    names = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    unit = {l.item_id: l.unit for l in mr.lines if l.item_id}
    rows = []
    for m in sorted(linked + old, key=lambda m: (m.moved_on, m.id)):
        it = m.item
        rows.append({"date": m.moved_on.isoformat(), "code": it.code if it else "", "name": it.name if it else "",
                     "qty": round(m.qty or 0, 3), "unit": unit.get(m.item_id) or (it.unit if it else ""),
                     "supplier": m.supplier or "", "reference": m.reference if (m.reference or "") != mr.ref else "",
                     "to": m.location or "", "by": names.get(m.created_by, "")})
    return {"ref": mr.ref, "rows": rows}


@app.post("/store/requests")
def create_material_request(payload: schemas.MaterialRequestIn, db: Session = Depends(get_db),
                             user: models.User = Depends(require_any_screen("requests", "approvals"))):
    lines = [l for l in payload.lines if l.qty_requested and l.qty_requested > 0]
    if not lines:
        raise HTTPException(status_code=400, detail="Add at least one material with a quantity.")
    for l in lines:
        if not l.item_id and not (l.description or "").strip():
            raise HTTPException(status_code=400, detail="Every line needs an item or a description.")

    # Repeat-click guard. A browser fault once let the save succeed while
    # the confirmation crashed, so the keeper kept clicking Send and one
    # request became thirty. If an identical request - same person, same
    # site, same materials and quantities - already exists from the last
    # few minutes, hand that one back instead of minting another.
    # Compared by what the material is called, not by its number: a
    # material typed by name has no number when the request is sent but
    # does once it is saved, so the second click of a double-click never
    # matched the first and one press still made two requests.
    item_names = {i.id: (i.name or "") for i in db.query(models.StoreItem).all()}
    def _line_key(item_id, description, qty):
        name = " ".join(((description or "") or item_names.get(item_id or 0, "")).lower().split())
        return (name, round(qty or 0, 3))
    sig = sorted(_line_key(l.item_id, l.description, l.qty_requested) for l in lines)
    recent = (db.query(models.MaterialRequest)
                .filter(models.MaterialRequest.requested_by == payload.requested_by,
                        models.MaterialRequest.site == (payload.site or ""),
                        models.MaterialRequest.status == "pending")
                .order_by(models.MaterialRequest.id.desc()).limit(5).all())
    now = datetime.now(timezone.utc)
    def _recent(ts):
        if not ts:
            return True   # a pending twin with no timestamp is still a twin
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (now - ts) <= timedelta(minutes=10)
    for prev in recent:
        if not _recent(prev.created_at):
            continue
        prev_sig = sorted(_line_key(pl.item_id, pl.description, pl.qty_requested) for pl in prev.lines)
        if prev_sig == sig:
            out = _mr_out(prev)
            out["duplicate_of"] = prev.ref
            return out

    mr = models.MaterialRequest(
        ref=_next_mr_ref(db), site=payload.site,
        requested_by=_person_name(payload.requested_by),
        needed_by=payload.needed_by, urgency=payload.urgency, notes=payload.notes,
        requested_on=payload.requested_on or _dubai_today(), created_by=user.id,
    )
    db.add(mr)
    db.flush()
    created = _mr_add_lines(db, mr, lines)
    db.commit()
    db.refresh(mr)
    log_action(db, user.id, "material_request", f"{mr.ref} - {len(lines)} item(s)")
    out = _mr_out(mr)
    if created:
        out["new_items"] = created
    return out


def _mr_add_lines(db, mr, lines):
    """The materials of a request, as asked for. Returns the materials that joined the item list."""
    created = []
    for l in lines:
        # The requester's own unit wins. Overwriting "tonne" with the
        # catalogue's "pcs" quietly changed what was being asked for -
        # the office read 25 pcs of rebar when 25 tonne was meant. The
        # catalogue unit is only a fallback for a line that has none.
        unit = (l.unit or "").strip()
        if not unit and l.item_id:
            it = db.query(models.StoreItem).filter(models.StoreItem.id == l.item_id).first()
            if it:
                unit = it.unit
        unit = unit or "pcs"
        item_id = l.item_id
        # A material typed by name joins the item list here and now, with
        # its own generated code, so it can be received into stock, given
        # out, reported on, and picked from the list next time.
        if not item_id:
            it = _find_or_create_item(db, l.description, unit, l.item_type)
            if it:
                item_id = it.id
                created.append(f"{it.code} - {it.name}")
        db.add(models.MaterialRequestLine(request_id=mr.id, item_id=item_id,
                                           description=_proper_name(l.description),
                                           qty_requested=l.qty_requested,
                                           qty_approved=l.qty_approved or 0, unit=unit,
                                           est_cost=l.est_cost or 0, notes=l.notes,
                                           purpose=l.purpose))
    return created


def _mr_untouched(db, mr):
    """Nothing has happened to the request yet: still waiting on the office, no material approved, ordered or
    received, no LPO raised from it. Until then the person who sent it may correct it or take it back."""
    if (mr.status or "pending") != "pending":
        return False
    for l in mr.lines:
        if (l.status or "pending") != "pending" or (l.qty_received or 0) > 0 or l.supplier_id:
            return False
    if db.query(models.PurchaseOrder.id).filter(models.PurchaseOrder.request_id == mr.id).first():
        return False
    return True


def _mr_may_change(db, mr, user):
    """The office (Approvals) may change any request; the person who raised it only his own, while untouched."""
    office = user.role == "admin" or "approvals" in effective_permissions(user)
    if not _mr_untouched(db, mr):
        raise HTTPException(status_code=400, detail=f"{mr.ref} has already been " +
                            ("approved or ordered" if (mr.status or "pending") != "pending" else "taken up by the office") +
                            " - ask the office to change it.")
    if not office and mr.created_by and mr.created_by != user.id:
        raise HTTPException(status_code=403, detail=f"{mr.ref} was sent by someone else - only they or the office can change it.")


@app.put("/store/requests/{req_id}")
def edit_material_request(req_id: int, payload: schemas.MaterialRequestIn, db: Session = Depends(get_db),
                          user: models.User = Depends(require_any_screen("requests", "approvals"))):
    """Correct a request already sent - a wrong quantity, a material missed, the wrong site - while the office
    has not acted on it. Same number, same date raised; the materials are replaced by the corrected list."""
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    if not mr:
        raise HTTPException(status_code=404, detail="Request not found")
    _mr_may_change(db, mr, user)
    lines = [l for l in payload.lines if l.qty_requested and l.qty_requested > 0]
    if not lines:
        raise HTTPException(status_code=400, detail="Add at least one material with a quantity - or delete the request.")
    for l in lines:
        if not l.item_id and not (l.description or "").strip():
            raise HTTPException(status_code=400, detail="Every line needs an item or a description.")
    mr.site = payload.site
    mr.requested_by = _person_name(payload.requested_by) or mr.requested_by
    mr.needed_by = payload.needed_by
    mr.urgency = payload.urgency
    mr.notes = payload.notes
    for old in list(mr.lines):
        db.delete(old)
    db.flush()
    created = _mr_add_lines(db, mr, lines)
    db.commit()
    db.refresh(mr)
    log_action(db, user.id, "material_request_edit", f"{mr.ref} - {len(lines)} item(s)")
    out = _mr_out(mr)
    if created:
        out["new_items"] = created
    return out


@app.post("/store/requests/{req_id}/status")
def set_material_request_status(req_id: int, payload: schemas.MaterialRequestStatusIn,
                                 db: Session = Depends(get_db),
                                 user: models.User = Depends(require_screen("approvals"))):
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    if not mr:
        raise HTTPException(status_code=404, detail="Request not found")
    # Four steps, not six: "arranging" and "lpo_sent" both just meant
    # "the office is dealing with it", which made the screen busier
    # without telling anyone anything they could act on. Old values are
    # still accepted so existing requests keep working.
    allowed = ("pending", "approved", "ordered", "partial", "delivered",
               "closed", "rejected", "arranging", "lpo_sent", "received")
    if payload.status not in allowed:
        raise HTTPException(status_code=400, detail=f"Status must be one of: {', '.join(allowed)}")
    mr.status = payload.status
    # Approving or rejecting the request settles every material that is
    # still waiting - otherwise the request reads "approved" while its
    # materials are all still pending, and the screen keeps asking to
    # approve something it already approved.
    if payload.status == "approved":
        for l in mr.lines:
            if (l.status or "pending") == "pending":
                l.status = "approved"
    elif payload.status == "rejected":
        for l in mr.lines:
            if (l.status or "pending") == "pending" and not (l.qty_received or 0):
                l.status = "rejected"
                l.reject_reason = (payload.office_remark or "").strip()
    if payload.office_remark:
        mr.office_remark = payload.office_remark
    # Ordering is when the supplier becomes known. Capturing it here
    # gives the keeper a name and number to chase, instead of a request
    # that says "ordered" and nothing else.
    if getattr(payload, "supplier", None) and payload.supplier.strip():
        sup = _find_or_create_supplier(db, payload.supplier,
                                        getattr(payload, "contact_person", "") or "",
                                        getattr(payload, "phone", "") or "")
        if sup:
            # A request can be split across traders on price - cement
            # from one, rebar from another. If specific lines were named,
            # only those go to this supplier; otherwise the whole request
            # does. The request-level supplier is kept as a shortcut only
            # while every line agrees.
            line_ids = getattr(payload, "line_ids", None) or []
            targets = [l for l in mr.lines
                       if (not line_ids or l.id in line_ids)
                       and (l.status or "pending") != "rejected"]
            for l in targets:
                l.supplier_id = sup.id
                # Buying something is approving it. Leaving the line
                # "pending" made the screen contradict itself: ordered
                # from Newstar, yet still asking Approve or Reject.
                l.status = "approved"
            sup_ids = {l.supplier_id for l in mr.lines}
            mr.supplier_id = sup.id if len(sup_ids) == 1 and None not in sup_ids else None
    if getattr(payload, "expected_on", None):
        mr.expected_on = payload.expected_on
    mr.closed_on = _dubai_today() if payload.status in ("delivered", "received", "closed", "rejected") else None
    db.commit()
    log_action(db, user.id, "material_request_status", f"{mr.ref} -> {payload.status}")
    return {"ok": True, "status": mr.status}


@app.delete("/store/requests/{req_id}")
def delete_material_request(req_id: int, db: Session = Depends(get_db),
                             user: models.User = Depends(require_any_screen("requests", "approvals"))):
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    if not mr:
        raise HTTPException(status_code=404, detail="Request not found")
    # The office may delete any request (as before); the keeper who sent it may take back his own until the
    # office has acted on it.
    if not (user.role == "admin" or "approvals" in effective_permissions(user)):
        _mr_may_change(db, mr, user)
    ref = mr.ref
    db.delete(mr)
    db.commit()
    log_action(db, user.id, "material_request_delete", ref)
    return {"ok": True}


@app.post("/store/requests/{req_id}/receive")
def receive_against_request(req_id: int, line_id: int, qty: float, supplier: str = "",
                             unit_cost: float = 0.0, reference: str = "",
                             db: Session = Depends(get_db),
                             user: models.User = Depends(require_any_screen("requests", "approvals"))):
    """
    Record a delivery against one line of a request. This both files a
    normal 'in' stock movement AND advances the request, so outstanding
    quantities stay honest instead of the two drifting apart.
    """
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    if not mr:
        raise HTTPException(status_code=404, detail="Request not found")
    line = db.query(models.MaterialRequestLine).filter(
        models.MaterialRequestLine.id == line_id,
        models.MaterialRequestLine.request_id == req_id).first()
    if not line:
        raise HTTPException(status_code=404, detail="Request line not found")
    if qty <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be more than zero.")
    outstanding = line.qty_requested - (line.qty_received or 0)
    if qty > outstanding + 1e-9:
        raise HTTPException(status_code=400,
            detail=f"Only {round(outstanding, 2)} {line.unit} still outstanding on this line.")
    if not line.item_id:
        raise HTTPException(status_code=400,
            detail="This line isn't linked to a store item, so it can't be received into stock. "
                   "Create the item first, then edit the request.")
    if (line.status or "pending") == "rejected":
        raise HTTPException(status_code=400, detail="The office rejected this material - it cannot be received.")
    if (line.status or "pending") == "pending" and (mr.status or "pending") not in ("pending", "rejected", "cancelled"):
        raise HTTPException(status_code=400, detail="This part is still waiting on the office - approve it before booking a delivery.")
    if (mr.status or "pending") in ("pending", "rejected", "cancelled"):
        raise HTTPException(status_code=400, detail="This request is not approved yet - approve it before booking a delivery.")

    db.add(models.StoreMovement(item_id=line.item_id, kind="in", qty=qty, location="",
                                 supplier=supplier, unit_cost=unit_cost,
                                 reference=reference or mr.ref, moved_on=_dubai_today(),
                                 notes=f"Against {mr.ref}", created_by=user.id, request_id=mr.id))
    line.qty_received = (line.qty_received or 0) + qty
    live = [l for l in mr.lines if (l.status or "pending") != "rejected"]      # rejected lines are not owed
    all_done = all((l.qty_received or 0) >= l.qty_requested - 1e-9 for l in live)
    any_done = any((l.qty_received or 0) > 0 for l in live)
    mr.status = "delivered" if all_done else ("partial" if any_done else mr.status)
    if all_done:
        mr.closed_on = _dubai_today()
    db.commit()
    log_action(db, user.id, "material_request_receive", f"{mr.ref} line {line_id}: {qty}")
    return {"ok": True, "status": mr.status, "qty_received": line.qty_received}


@app.post("/store/requests/{req_id}/lines/{line_id}/arrived")
def mark_line_arrived(req_id: int, line_id: int, payload: dict = Body(default={}), db: Session = Depends(get_db),
                      user: models.User = Depends(require_any_screen("requests", "approvals", "store"))):
    """Arrived, and already booked in another way (on Rentals, on a site's delivery): the request line is marked
    received - no stock moved, so nothing is counted twice. Off Order follow-up."""
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    line = db.query(models.MaterialRequestLine).filter(models.MaterialRequestLine.id == line_id,
                                                      models.MaterialRequestLine.request_id == req_id).first()
    if not mr or not line:
        raise HTTPException(status_code=404, detail="Request line not found.")
    due = (line.qty_requested or 0) - (line.qty_received or 0)
    if due <= 1e-9:
        return {"ok": True, "status": mr.status}
    line.qty_received = line.qty_requested
    note = " ".join(str((payload or {}).get("note") or "").split())[:200]
    live = [x for x in mr.lines if (x.status or "pending") != "rejected"]
    done = all((x.qty_received or 0) >= (x.qty_requested or 0) - 1e-9 for x in live)
    mr.status = "delivered" if done else "partial"
    if done:
        mr.closed_on = _dubai_today()
    db.commit()
    log_action(db, user.id, "material_request_receive",
               f"{mr.ref}: {line.description or (line.item.name if line.item else '')} {due:g} {line.unit or ''} marked arrived "
               f"(booked in already{' - ' + note if note else ''})")
    return {"ok": True, "status": mr.status}


MR_WORDS = {"pending": "Waiting on office", "approved": "Office approved", "ordered": "Ordered from supplier",
            "partial": "Part delivered", "delivered": "Delivered to store", "closed": "Closed",
            "rejected": "Rejected by office", "arranging": "Ordered from supplier", "lpo_sent": "Ordered from supplier",
            "received": "Delivered to store"}


_WORD_RE = re.compile(r"[a-z]+|\d+(?:\.\d+)?")
_WORD_SKIP = {"for", "the", "and", "with", "of", "to", "in", "on", "a", "an", "pcs", "nos", "no", "size", "make", "type"}


def _lpo_request_pairs(db, lpos):
    """Which LPO line each request line on an LPO became - {(lpo id, request line id): (LPO line, shared)}.
    The LPO does not record it line by line, so: same store item or same name first; then, for what is left (the
    purchaser renamed it on the LPO - 'Hollow 250MM' ordered as 'Hollow Block 10"'), the LPO line sharing the most
    words, then the nearest quantity, then the same place in the list. When the LPO has fewer lines left than
    requests (one 'Survey team' line for two sites), a line may serve several requests - it is then shared."""
    ids = {int(x) for o in lpos for x in (o.request_line_ids or "").split(",") if x.strip().isdigit()}
    if not ids:
        return {}
    rl = {l.id: l for l in db.query(models.MaterialRequestLine).filter(models.MaterialRequestLine.id.in_(ids)).all()}

    def name(l):
        return (l.asked_name if l.asked_name and l.asked_name != RENAMED_UNKNOWN else None) \
            or l.description or (l.item.name if l.item else "") or ""

    def words(t):
        return {w for w in _WORD_RE.findall((t or "").lower()) if w not in _WORD_SKIP and (len(w) > 2 or w[0].isdigit())}

    out = {}
    for o in lpos:
        req = [rl[int(x)] for x in (o.request_line_ids or "").split(",") if x.strip().isdigit() and int(x) in rl]
        req = list(dict.fromkeys(req))
        lines = sorted(o.lines, key=lambda x: x.id)
        if not req or not lines:
            continue
        left, free = [], list(lines)
        for l in req:
            nm = name(l).strip().lower()
            pl = next((x for x in lines if l.item_id and x.item_id == l.item_id), None) \
                or next((x for x in lines if nm and (x.description or "").strip().lower() == nm), None)
            if pl:
                out[(o.id, l.id)] = pl
                if pl in free:
                    free.remove(pl)
            else:
                left.append(l)
        if not left or not free:
            continue
        reuse = len(left) > len(free)
        scored = []
        for i, l in enumerate(left):
            lw, q = words(name(l)), float(l.qty_approved or l.qty_requested or 0)
            for j, x in enumerate(free):
                common = len(lw & words(x.description))
                near = -abs(float(x.qty or 0) - q) / max(q, float(x.qty or 0), 1)
                scored.append((common, near, -abs(i - j), i, j))
        scored.sort(reverse=True)
        taken_l, taken_x = set(), set()
        for common, near, _p, i, j in scored:
            if i in taken_l or (j in taken_x and not reuse):
                continue
            # words in common, or nothing else it could be (one request left, one LPO line left)
            if common == 0 and not (len(left) == 1 and len(free) == 1) and not (len(left) == len(free)):
                continue
            out[(o.id, left[i].id)] = free[j]
            taken_l.add(i); taken_x.add(j)
    count = {}
    for (oid, _lid), pl in out.items():
        count[pl.id] = count.get(pl.id, 0) + 1
    return {k: (pl, count[pl.id] > 1) for k, pl in out.items()}


@app.get("/store/requests/report")
def material_request_report(kind: str = "open", status: str = "", q: str = "",
                            db: Session = Depends(get_db),
                            user: models.User = Depends(auth.get_current_user)):
    # Also called directly by the export endpoint with user=None.
    """kind='open' | 'overdue' | 'outstanding' | 'history'"""
    today = _dubai_today()
    reqs = db.query(models.MaterialRequest).order_by(models.MaterialRequest.id.desc()).all()

    if kind == "overdue":
        rows = [{"ref": m.ref, "site": m.site, "requested_on": m.requested_on.isoformat(),
                  "needed_by": m.needed_by.isoformat() if m.needed_by else "",
                  "days_late": (today - m.needed_by).days if m.needed_by else 0,
                  "status": m.status, "urgency": m.urgency, "items": len(m.lines)}
                 for m in reqs
                 if m.needed_by and m.needed_by < today and m.status not in ("delivered", "received", "closed", "rejected")]
        return {"title": "Overdue material requests", "rows": sorted(rows, key=lambda r: -r["days_late"])}

    if kind == "outstanding":
        rows = []
        for m in reqs:
            if m.status in ("delivered", "received", "closed", "rejected"):
                continue
            for l in m.lines:
                out = (l.qty_requested or 0) - (l.qty_received or 0)
                if out <= 0:
                    continue
                rows.append({"ref": m.ref, "site": m.site, "status": m.status,
                              "item": (l.item.code + " - " + l.item.name) if l.item else l.description,
                              "unit": l.unit, "requested": l.qty_requested,
                              "received": l.qty_received or 0, "outstanding": round(out, 2),
                              "needed_by": m.needed_by.isoformat() if m.needed_by else ""})
        return {"title": "Outstanding materials", "rows": rows}

    if kind in ("asked", "asked_open", "asked_late", "asked_done", "asked_changed"):
        # The Requests register (Purchasing > Requests register, 12 Nov 2026): every material the store asked for,
        # one line each, ordered or not - what was asked, against what went on the LPO and what came. Requests the
        # LPO made itself ("Ordered direct", stock for the store) are not the store's asking and are left out.
        if user is not None and "approvals" not in effective_permissions(user):
            raise HTTPException(403, "The Requests register is for the purchasing office.")
        DONE = ("delivered", "received", "closed", "rejected")
        needle = (q or "").strip().lower()
        today = _dubai_today()
        lpos = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.request_line_ids.isnot(None),
                                                     models.PurchaseOrder.status != "cancelled").all()
        line_item = dict(db.query(models.MaterialRequestLine.id, models.MaterialRequestLine.item_id).all())
        on_lpo = {}
        for o in lpos:
            for x in (o.request_line_ids or "").split(","):
                if x.strip().isdigit():
                    on_lpo.setdefault(int(x), []).append(o)
        lpo_pairs = _lpo_request_pairs(db, lpos)
        rows = []
        for m in reqs:
            if m.lpo_id:
                continue
            for l in m.lines:
                st = (l.status or "pending")
                # a line still to decide reads so, even on a request already approved in part (the rest of an
                # 'approve less', 14/11/2026)
                word = "Rejected" if st == "rejected" else "Waiting on office" if st == "pending" else MR_WORDS.get(m.status, m.status or "")
                done = st == "rejected" or m.status in DONE
                # late: still open and past the date the site needed it by (the Order tracker's Late, line by line)
                late = (today - m.needed_by).days if (not done and m.needed_by and m.needed_by < today) else 0
                if kind == "asked_open" and done or kind == "asked_done" and not done or kind == "asked_late" and not late:
                    continue
                asked = (l.asked_name or l.description or (l.item.name if l.item else "") or "").strip()
                asked_q = l.asked_qty if l.asked_qty is not None else l.qty_requested
                os_ = on_lpo.get(l.id, [])
                ordered, shared = [], False
                for o in os_:
                    pl, many = lpo_pairs.get((o.id, l.id), (None, False))
                    if pl:
                        ordered.append((o.ref, (pl.description or "").strip(), float(pl.qty or 0), pl.unit or l.unit or ""))
                        # one LPO line for the same material of several requests: its quantity is theirs together
                        others = [int(x) for x in (o.request_line_ids or "").split(",") if x.strip().isdigit() and int(x) != l.id]
                        shared = shared or many or any(pl.item_id and line_item.get(x) == pl.item_id for x in others)
                    else:
                        ordered.append((o.ref, "", None, ""))
                if l.source == "petty" and not os_:
                    ordered_txt = "Petty cash (no LPO)"
                else:
                    ordered_txt = "; ".join(f"{d or '(on the LPO)'}" + (f" · {_clean_export_qty(qq)} {u}" if qq is not None else "")
                                            for _, d, qq, u in ordered)
                # changed: ordered under another name, or a different quantity in all (a line split over two LPOs is
                # added up; an LPO line shared with other requests is not compared on quantity)
                qs = [qq for _, _d, qq, _u in ordered if qq is not None]
                changed = asked == RENAMED_UNKNOWN or any(d and d.strip().lower() != asked.lower() for _, d, _q, _u in ordered) \
                    or (bool(qs) and not shared and abs(sum(qs) - (asked_q or 0)) > 1e-6)
                if kind == "asked_changed" and not changed:
                    continue
                row = {"ref": m.ref, "asked_on": m.requested_on.isoformat() if m.requested_on else "", "site": m.site or "",
                       "asked_by": m.requested_by or "", "asked": asked, "asked_qty": round(asked_q or 0, 3), "unit": l.unit or "",
                       "what_for": ((f"{(l.notes or '').split('|')[0].split(':', 1)[-1].strip()} - " if l.source == "rest" else "")
                                    + (l.purpose or "").strip()).strip(" -"), "needed_by": m.needed_by.isoformat() if m.needed_by else "",
                       # approved as asked leaves qty_approved at 0 - the line then asks for qty_requested
                       "approved": "" if st == "pending" else 0 if st == "rejected" else round((l.qty_approved or l.qty_requested or 0), 3),
                       "status": word, "lpo": ", ".join(dict.fromkeys(r for r, *_ in ordered)) or "",
                       "ordered_as": ordered_txt, "received": round(l.qty_received or 0, 3),
                       "changed": "Yes" if changed else "", "days_late": late or "", "_done": done}
                if needle and needle not in " ".join(str(v) for k, v in row.items() if not k.startswith("_")).lower():
                    continue
                rows.append(row)
        return {"title": "Requests register - what the store asked for", "rows": rows}

    if kind in ("history", "history_open", "history_done"):
        # One line per request, the materials by name, the way the screen
        # reads it. Open: still moving; done: delivered, closed or rejected.
        DONE = ("delivered", "received", "closed", "rejected")
        rows = []
        needle = (q or "").strip().lower()
        live = lambda m: m.status not in DONE
        is_late = lambda m: bool(m.needed_by and m.needed_by < today and live(m))
        if status:
            # The Approvals screen's Show box (or the count tapped above
            # it) and its order: late, then urgent, then newest.
            reqs = sorted(reqs, key=lambda m: (not is_late(m), not (m.urgency == "urgent" and live(m)), -m.id))
        for m in reqs:
            done = m.status in DONE
            if kind == "history_open" and done or kind == "history_done" and not done:
                continue
            if status == "open" and not live(m): continue
            if status == "late" and not is_late(m): continue
            if status not in ("", "all", "open", "late") and m.status != status: continue
            if needle and needle not in " ".join(
                    [m.ref or "", m.site or "", m.requested_by or "", MR_WORDS.get(m.status, m.status or ""),
                     m.requested_on.isoformat() if m.requested_on else "", m.needed_by.isoformat() if m.needed_by else ""]
                    + [f"{l.item.code if l.item else ''} {l.item.name if l.item else ''} {l.description or ''}" for l in m.lines]).lower():
                continue
            late = m.needed_by and m.needed_by < today and not done
            mats = []
            for l in m.lines:
                got = l.qty_received or 0
                mats.append(f"{(l.item.name if l.item else l.description)} · {_clean_export_qty(l.qty_requested)} {l.unit}"
                            + (f" ({_clean_export_qty(got)} arrived)" if got and got < (l.qty_requested or 0) else ""))
            rows.append({"ref": m.ref, "site": m.site or "-",
                          "requested_on": m.requested_on.isoformat(),
                          "needed_by": (m.needed_by.isoformat() if m.needed_by else ""),
                          "status": MR_WORDS.get(m.status, m.status)
                                    + (" - urgent" if m.urgency == "urgent" and not done else "") + (" - LATE" if late else ""),
                          "materials": "\n".join(mats) or "-"})
        title = {"history_open": "Material requests - open", "history_done": "Material requests - done"}.get(kind, "Material requests")
        word = {"open": "still open", "pending": "waiting on office", "approved": "approved", "ordered": "ordered",
                "partial": "part delivered", "late": "late", "delivered": "delivered", "rejected": "rejected"}.get(status)
        if word:
            title = f"Material requests - {word}"
        return {"title": title, "rows": rows, "searched": bool(needle)}

    rows = [{"ref": m.ref, "site": m.site, "requested_on": m.requested_on.isoformat(),
              "needed_by": m.needed_by.isoformat() if m.needed_by else "",
              "urgency": m.urgency, "status": m.status, "items": len(m.lines),
              "requested_by": m.requested_by}
            for m in reqs if m.status in ("pending", "approved", "ordered", "arranging", "lpo_sent", "partial")]
    return {"title": "Open material requests", "rows": rows}


@app.get("/export/{month_year}/attendance-needed")
def export_attendance_needed(month_year: str, token: str, emp_nos: str = "",
                              format: str = "pdf", note: str = "",
                              db: Session = Depends(get_db)):
    """A reminder sheet listing the workers whose cards are unfinished.

    Built from the same missing-day check the Error Check screen shows,
    narrowed to whichever workers were ticked, so a foreman gets one
    page naming only his men and the exact days each is short.

    Under /export/, a prefix nginx already forwards.
    """
    auth.get_download_user_from_token(token, db)
    wanted = {n.strip() for n in emp_nos.split(",") if n.strip()}

    cycle_start, cycle_end, _ = pcyc.cycle_bounds_for(
        datetime.strptime(f"25 {month_year}", "%d %B %Y").date())
    last_day = min(cycle_end, _dubai_today() - timedelta(days=1))
    all_dates = []
    d = cycle_start
    while d <= last_day:
        all_dates.append(d)
        d += timedelta(days=1)

    rows = db.query(models.DailyRow).filter(models.DailyRow.month_year == month_year).all()
    dates_by_emp = {}
    for r in rows:
        dates_by_emp.setdefault(r.emp_no, set()).add(r.full_date)

    employees = [e for e in _labour(db.query(models.Employee)).filter(models.Employee.active == True).all()
                 if employed_during(e, cycle_start, cycle_end)]
    workers = []
    for emp in sorted(employees, key=lambda e: e.emp_no):
        if wanted and emp.emp_no not in wanted:
            continue
        entered_days = dates_by_emp.get(emp.emp_no, set())
        missing = [d for d in all_dates
                   if (emp.terminated_on is None or d <= emp.terminated_on) and d not in entered_days]
        if not missing:
            continue
        workers.append({"emp_no": emp.emp_no, "name": emp.name, "trade": emp.trade or "",
                        "days": ", ".join(d.strftime("%d/%m/%Y") for d in missing)})
    if not workers:
        raise HTTPException(status_code=404, detail="Nothing missing for those workers.")

    cycle_label = f"{cycle_start.strftime('%d/%m/%Y')} - {cycle_end.strftime('%d/%m/%Y')}"
    safe = "".join(c if c.isalnum() else "_" for c in month_year)
    # Through the same builders as every other report, so the reminder a
    # foreman is handed is letterheaded and reads like the rest.
    rows = [{"emp_no": w["emp_no"], "name": w["name"], "trade": w["trade"] or "-",
              "days_missing": len([d for d in w["days"].split(",") if d.strip()]),
              "which_days": w["days"]} for w in workers]
    title = "Attendance Still Needed"
    sub = cycle_label + (f"  |  {note.strip()}" if note.strip() else "")
    if format == "rows":
        return {"rows": rows, "title": title, "subtitle": sub}
    if format == "excel":
        buf = export_web.build_store_report_excel(title, rows, sub)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=Attendance_Needed_{safe}.xlsx"})
    buf = export_web.build_store_report_pdf(title, rows, sub)
    return StreamingResponse(buf, media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=Attendance_Needed_{safe}.pdf"})


@app.get("/export/{month_year}/attendance-needed/view")
def view_attendance_needed(month_year: str, token: str, emp_nos: str = "", note: str = "",
                            db: Session = Depends(get_db)):
    """The reminder sheet as the page that prints."""
    user = auth.get_download_user_from_token(token, db)
    t = quote(auth.create_view_token(user.username), safe="")
    d = export_attendance_needed(month_year=month_year, token=token, emp_nos=emp_nos,
                                  format="rows", note=note, db=db)
    extra = ""
    for k, v in (("emp_nos", emp_nos), ("note", note)):
        if v:
            extra += f"&{k}={quote(str(v), safe='')}"
    url = f"/export/{quote(month_year, safe='')}/attendance-needed?token={t}{extra}"
    return _preview_page(d["title"], d["subtitle"], d["rows"], url, url)


# ---- Purchase orders -------------------------------------------------
LPO_START_NO = 20260100          # the first number this system issues

DEFAULT_LPO_TERMS = (
    "1. We reserve rights to terminate this order without prior notice and reject any items "
    "delivered based on this order\n"
    "2. The Purchase Order shall become invalid if the materials/ services are not supplied "
    "within the delivery date or if the supplier fails to comply with the Quantity and "
    "Specifications in this order."
)
# The set used for materials bought against a confirmed sample - the
# two clauses the newer sheets carry, ahead of the standard two.
MATERIAL_LPO_TERMS = (
    "1. Material should supply as per the sample confirmed by site engineer\n"
    "2. Any damage or broken of material due to quality issue need to be replaced by the "
    "supplier immediately\n"
    "3. We reserve rights to terminate this order without prior notice and reject any items "
    "delivered based on this order\n"
    "4. The Purchase Order shall become invalid if the materials/ services are not supplied "
    "within the delivery date or if the supplier fails to comply with the Quantity and "
    "Specifications in this order."
)

RENTAL_LPO_TERMS = DEFAULT_LPO_TERMS + (
    "\n3.Lost Price/Damage of materials will be calculated as per the Return Note confirmed "
    "by the Project Engineer\n"
    "4. Weekly release of Invoice Mandatory\n"
    "5. Mail confirmation on Returning of materials & closing of LPO from supplier side Mandatory"
)


def _lpo_number(db, typed, current=None):
    """The LPO number for an order: the next one in the series, or the one
    typed over it. A typed number must not be on another order; one of the
    usual shape (IC/LPO/123) also takes that place in the series."""
    typed = re.sub(r"\s+", "", (typed or "")).upper()
    if not typed:
        if current is not None:
            return current.po_no, current.ref
        n = _next_lpo_no(db)
        return n, f"IC/LPO/{n}"
    if len(typed) > 40:
        raise HTTPException(status_code=400, detail="The LPO number is too long.")
    q = db.query(models.PurchaseOrder).filter(func.upper(models.PurchaseOrder.ref) == typed)
    if current is not None:
        q = q.filter(models.PurchaseOrder.id != current.id)
    other = q.first()
    if other:
        raise HTTPException(status_code=400,
            detail=f"{typed} is already used by the order to {other.supplier_name or 'another supplier'} - type a different number.")
    m = re.fullmatch(r"IC/LPO/(\d{1,9})", typed)
    n = int(m.group(1)) if m else None
    if n is not None:
        q = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.po_no == n)
        if current is not None:
            q = q.filter(models.PurchaseOrder.id != current.id)
        if q.first():
            n = None
    if n is None:
        n = current.po_no if current is not None else _next_lpo_no(db)
    return n, typed


def _next_lpo_no(db):
    """The next order number. Carries on from the highest already issued,
    so numbering is unbroken even if a record is deleted, and starts at
    the number the company asked for."""
    last = db.query(func.max(models.PurchaseOrder.po_no)).scalar()
    return max(int(last or 0) + 1, LPO_START_NO)


SUPPLIER_HEADERS = ["Name", "Contact Person", "Phone", "TRN", "Email", "Payment Terms", "Notes"]


# ---------------------------------------------------------------------
# OPENING STOCK - what the store already held on the day it went live
# ---------------------------------------------------------------------
# The store started on paper with shelves already full. Typing each
# material in through "Material arrived" would take a day and invite
# mistakes, so the whole count goes in from one sheet: every material
# listed, a quantity typed against each one held, imported once.
#
# Each quantity lands in the ledger as a receipt marked "Opening stock",
# so it is traceable like everything else. A material that has already
# been received is skipped - the count is for the day the store starts,
# and importing the sheet twice must not double it.
OPENING_HEADERS = ["Code", "Material", "Unit", "Type", "Quantity in store"]


@app.get("/export/store/opening-template")
def download_opening_template(token: str, db: Session = Depends(get_db)):
    auth.get_download_user_from_token(token, db)
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    items = (db.query(models.StoreItem).filter(models.StoreItem.active == True)  # noqa: E712
               .order_by(models.StoreItem.name).all())
    received = _ever_stocked(db)
    wb = Workbook(); ws = wb.active; ws.title = "Opening stock"
    ws.append(OPENING_HEADERS)
    for i, h in enumerate(OPENING_HEADERS, start=1):
        c = ws.cell(row=1, column=i)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=export_web.BRAND_RED)
        c.alignment = Alignment(horizontal="center")
    for it in items:
        # A material already received shows what it holds and is left
        # alone by the import; the column to fill is blank for the rest.
        ws.append([it.code, it.name, it.unit or "", (it.item_type or "consumable").title(),
                   None if it.id not in received else "already received"])
    for col, w in zip("ABCDE", (12, 48, 10, 14, 20)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Opening_stock.xlsx"'})


@app.post("/store/items/opening")
def record_opening_stock(payload: dict = Body(...), db: Session = Depends(get_db),
                         user: models.User = Depends(require_screen("store"))):
    """A few materials put into the store by hand, any time.

    The shelves on day one, or something that came in without a delivery
    note. Each quantity is a receipt in the ledger like any delivery, so
    it is traceable. The type chosen on the line is saved on the
    material, so a hired generator added here does not sit among the
    consumables.

    It goes where it actually is - the yard or a site - and under whose
    name it actually stands. Marking a line 'rental' only says what kind
    of thing it is; it does not say whose, and without a trader named
    the quantity was quietly booked as ours and never appeared on hire.
    """
    if "storekeeper" not in effective_permissions(user) and user.role != "admin":
        raise HTTPException(status_code=403, detail="Only someone who records stock can count opening stock.")
    lines = (payload or {}).get("lines") or []
    if not lines:
        raise HTTPException(status_code=400, detail="Add at least one material with a quantity.")

    # A place per line, so one go can put cement in the yard and
    # scaffolding straight onto a site. A line without one falls back to
    # whatever the whole entry named, and then to the central store.
    sites = {s.code.lower(): s.code for s in db.query(models.Site).all()}

    def _place(raw, where_from):
        name = (raw or "").strip()
        if not name:
            return ""
        if name.lower() not in sites:
            raise HTTPException(status_code=400,
                detail=f'"{name}" is not a site on file{where_from}. Pick one from the list, '
                       "or leave it empty for the central store.")
        return sites[name.lower()]

    where = _place((payload or {}).get("location"), "")

    owner = None
    owner_id = (payload or {}).get("owner_id")
    owner_name = ((payload or {}).get("owner_name") or "").strip()
    if owner_id:
        owner = db.query(models.Supplier).filter(models.Supplier.id == int(owner_id)).first()
        if not owner:
            raise HTTPException(status_code=400, detail="That rental supplier is not on file.")
    elif owner_name:
        owner = _find_or_create_supplier(db, owner_name)

    today = _dubai_today()
    added, skipped = [], []
    places, rented = set(), set()
    for l in lines:
        try:
            item_id, qty = int(l.get("item_id") or 0), float(l.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if not item_id or qty <= 0:
            continue
        it = db.query(models.StoreItem).filter(models.StoreItem.id == item_id).first()
        if not it:
            continue
        kind = (l.get("item_type") or "").strip()
        if kind in ("consumable", "asset", "rental") and it.item_type != kind:
            it.item_type = kind
        # The unit picked on the line is the material's unit from here on.
        unit = (l.get("unit") or "").strip()
        if unit and unit != (it.unit or ""):
            it.unit = unit
        # Rented material has to go back to somebody, so a rental line
        # carries the name. Given on the line it is used and remembered
        # on the material; not given, the material's own name stands in;
        # neither, and it is refused rather than landing under nobody.
        line_owner = owner
        named = (l.get("rental_supplier") or "").strip()
        if kind == "rental" or it.item_type == "rental":
            if named:
                line_owner = _find_or_create_supplier(db, named)
                if line_owner:
                    it.rental_supplier = line_owner.name
            elif line_owner is None and (it.rental_supplier or "").strip():
                line_owner = _find_or_create_supplier(db, it.rental_supplier)
            if line_owner is None:
                raise HTTPException(status_code=400,
                    detail=f"{it.name} is rented - say who it is rented from, so it can go "
                           "back to them. Set the type to Asset instead if the company owns it.")
        spot = _place(l.get("location"), f" (on the {it.name} line)") or where
        db.add(models.StoreMovement(item_id=it.id, kind="in", qty=qty,
                                    location=spot or CENTRAL, from_location="",
                                    owner_id=line_owner.id if line_owner else None,
                                    moved_on=today,
                                    supplier=line_owner.name if line_owner else "",
                                    incharge=user.full_name or user.username,
                                    reference="Added by hand",
                                    notes=(f"Booked in as rented from {line_owner.name}" if line_owner
                                           else "Put into the store from the Materials panel"),
                                    created_by=user.id))
        added.append(f"{qty:g} {it.unit or ''} {it.name}".strip())
        places.add(spot)
        if line_owner:
            rented.add(line_owner.name)
    db.commit()
    # Say where it went. One place is named; several are counted, since
    # listing five sites in a banner reads worse than saying five.
    if len(places) == 1:
        one = next(iter(places))
        place = f"site {one}" if one else "the central store"
    else:
        place = f"{len(places)} places"
    whose = f", on rent from {', '.join(sorted(rented))}" if rented else ""
    log_action(db, user.id, "stock_added",
               f"at {place}{whose}: " + "; ".join(added)[:180])
    detail = ((f"Added to {place}{whose}: "
               + ", ".join(added[:6]) + (" ..." if len(added) > 6 else ""))
              if added else "Nothing added.")
    return {"added": added, "skipped": skipped, "detail": detail,
            "locations": sorted(places), "rented_from": sorted(rented)}


@app.post("/store/items/opening-import")
async def import_opening_stock(file: UploadFile = File(...), db: Session = Depends(get_db),
                               user: models.User = Depends(require_screen("store"))):
    from openpyxl import load_workbook
    if "storekeeper" not in effective_permissions(user) and user.role != "admin":
        raise HTTPException(status_code=403, detail="Only someone who records stock can import an opening count.")
    data = await file.read()
    try:
        ws = load_workbook(io.BytesIO(data), data_only=True).active
    except Exception:
        raise HTTPException(status_code=400, detail="That file could not be read as a spreadsheet.")
    rows = list(ws.iter_rows(values_only=True))
    head_i = next((i for i, r in enumerate(rows[:10])
                   if any(str(c or "").strip().lower() == "code" for c in r)), None)
    if head_i is None:
        raise HTTPException(status_code=400, detail="The sheet needs the Code column from the opening stock template.")
    header = [str(c or "").strip().lower() for c in rows[head_i]]
    def col(*names):
        for n in names:
            if n in header:
                return header.index(n)
        return None
    i_code, i_name, i_qty = col("code"), col("material", "name"), col("quantity in store", "quantity", "qty")
    if i_qty is None:
        raise HTTPException(status_code=400, detail="The sheet needs a 'Quantity in store' column.")
    by_code = {it.code.lower(): it for it in db.query(models.StoreItem).all()}
    by_name = {" ".join(it.name.lower().split()): it for it in by_code.values()}
    received = _ever_stocked(db)
    today = _dubai_today()
    added, skipped_received, unknown, blank = 0, [], [], 0
    for r in rows[head_i + 1:]:
        raw = r[i_qty] if i_qty < len(r) else None
        if raw in (None, "") or isinstance(raw, str) and not raw.strip().replace(".", "", 1).isdigit():
            blank += 1
            continue
        qty = float(raw)
        if qty <= 0:
            blank += 1
            continue
        code = str(r[i_code] or "").strip().lower() if i_code is not None and i_code < len(r) else ""
        name = " ".join(str(r[i_name] or "").lower().split()) if i_name is not None and i_name < len(r) else ""
        it = by_code.get(code) or by_name.get(name)
        if not it:
            unknown.append(code or name or "?")
            continue
        if it.id in received:
            skipped_received.append(it.code)
            continue
        db.add(models.StoreMovement(item_id=it.id, kind="in", qty=qty, location=CENTRAL, from_location="",
                                    moved_on=today, supplier="", incharge=user.full_name or user.username,
                                    reference="Opening stock", notes="Opening stock - held when the store went live",
                                    created_by=user.id))
        received.add(it.id)
        added += 1
    db.commit()
    log_action(db, user.id, "opening_stock", f"{added} material(s) counted in")
    parts = [f"{added} material(s) counted into the store."]
    if skipped_received:
        parts.append(f"{len(skipped_received)} skipped because they had already been received "
                     f"(record any extra through Material arrived): {', '.join(skipped_received[:8])}"
                     + (" ..." if len(skipped_received) > 8 else ""))
    if unknown:
        parts.append(f"{len(unknown)} not found in the material list: {', '.join(unknown[:8])}"
                     + (" ..." if len(unknown) > 8 else ""))
    return {"added": added, "skipped_received": skipped_received, "unknown": unknown,
            "blank": blank, "detail": " ".join(parts)}


@app.get("/export/store/suppliers/template")
def download_supplier_template(token: str, db: Session = Depends(get_db)):
    """Blank sheet with the columns the supplier import expects, and one
    sample row showing what goes where."""
    auth.get_download_user_from_token(token, db)
    from openpyxl import Workbook
    from openpyxl.styles import Font as F, PatternFill as PF, Alignment as A
    wb = Workbook(); ws = wb.active; ws.title = "Suppliers"
    for i, head in enumerate(SUPPLIER_HEADERS, start=1):
        c = ws.cell(row=1, column=i, value=head)
        c.font = F(bold=True, color="FFFFFF")
        c.fill = PF("solid", fgColor="7B1F1A")
        c.alignment = A(horizontal="center")
        ws.column_dimensions[chr(64 + i)].width = 30 if head == "Name" else 20
    ws.append(["SAMPLE TRADING LLC", "Contact name", "0501234567", "100000000000003",
               "sales@example.ae", "Net 60", "Delete this row before importing"])
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf); buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=Infinia_Supplier_Template.xlsx"})


@app.get("/export/store/suppliers")
def export_suppliers(token: str, db: Session = Depends(get_db)):
    """The supplier list as a spreadsheet - the same columns the import
    expects, so it can be edited and brought back."""
    auth.get_download_user_from_token(token, db)
    from openpyxl import Workbook
    from openpyxl.styles import Font as F, PatternFill as PF, Alignment as A
    wb = Workbook(); ws = wb.active; ws.title = "Suppliers"
    for i, head in enumerate(SUPPLIER_HEADERS, start=1):
        c = ws.cell(row=1, column=i, value=head)
        c.font = F(bold=True, color="FFFFFF"); c.fill = PF("solid", fgColor="7B1F1A")
        c.alignment = A(horizontal="center")
        ws.column_dimensions[chr(64 + i)].width = 30 if head in ("Name", "Address") else 18
    for s in db.query(models.Supplier).filter(models.Supplier.deleted_at.is_(None)).order_by(models.Supplier.name).all():
        ws.append([s.name, s.contact_person or "", s.phone or "", s.trn or "",
                   s.email or "", s.payment_terms or "", s.notes or ""])
    ws.freeze_panes = "A2"
    export_web.print_ready(ws, "landscape", header_row=1)      # prints on A4, one page wide
    buf = io.BytesIO()
    # No logo header here: it inserts rows at the top, which pushes the
    # column headings down - and this sheet is meant to be edited and
    # imported straight back, so the first row has to be the headings.
    wb.save(buf); buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=Infinia_Suppliers.xlsx"})


def _employee_report_rows(db):
    """The workforce as a list to read and hand over.

    The Export Master Data sheet beside it is the round-trip file the
    importer reads back, so it keeps its bare headings; this is the one
    to print."""
    rows = []
    for e in _labour(db.query(models.Employee)).order_by(models.Employee.emp_no).all():
        if not e.active:
            continue
        rows.append({"emp_no": e.emp_no, "worker_name": e.name,
                      "trade": e.trade or "-",
                      "company": e.company or "Infinia",
                      "pay_type": (e.pay_type or "daily").title(),
                      "total_salary": float(e.total_salary or 0),
                      "joined": e.joined_on.isoformat() if getattr(e, "joined_on", None) else "-"})
    return rows


@app.get("/export/employees/report")
def export_employee_report(token: str, format: str = "pdf", db: Session = Depends(get_db)):
    auth.get_download_user_from_token(token, db)
    rows = _employee_report_rows(db)
    title = "Workforce List"
    sub = f"{len(rows)} worker(s)  |  As at {_dubai_today():%d/%m/%Y}"
    money = ["total_salary"]
    if format == "excel":
        buf = export_web.build_store_report_excel(title, rows, sub, money_cols=money)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=Infinia_Workforce.xlsx"})
    buf = export_web.build_store_report_pdf(title, rows, sub, money_cols=money)
    return StreamingResponse(buf, media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=Infinia_Workforce.pdf"})


@app.get("/export/employees/report/view")
def view_employee_report(token: str, db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    t = quote(auth.create_view_token(user.username), safe="")
    rows = _employee_report_rows(db)
    url = f"/export/employees/report?token={t}"
    return _preview_page("Workforce List",
                         f"{len(rows)} worker(s)  |  As at {_dubai_today():%d/%m/%Y}",
                         rows, url, url, money_cols=["total_salary"])


def _supplier_report_rows(db):
    """The trader list as a report to read, rather than the bare sheet
    that goes back in through the importer."""
    return [{"name": s.name,
              "contact_person": s.contact_person or "-",
              "phone": s.phone or "-",
              "email": s.email or "-",
              "trn": s.trn or "-",
              "payment_terms": s.payment_terms or "-"}
            for s in db.query(models.Supplier).filter(models.Supplier.deleted_at.is_(None)).order_by(models.Supplier.name).all()]


@app.get("/export/store/suppliers/report")
def export_supplier_report(token: str, format: str = "pdf", db: Session = Depends(get_db)):
    """The supplier list as paper - letterheaded, unlike the round-trip
    sheet beside it, which has to keep its bare headings for import."""
    auth.get_download_user_from_token(token, db)
    rows = _supplier_report_rows(db)
    title = "Supplier List"
    sub = f"{len(rows)} supplier(s)  |  As at {_dubai_today():%d/%m/%Y}"
    if format == "excel":
        buf = export_web.build_store_report_excel(title, rows, sub)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=Infinia_Supplier_List.xlsx"})
    buf = export_web.build_store_report_pdf(title, rows, sub)
    return StreamingResponse(buf, media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=Infinia_Supplier_List.pdf"})


@app.get("/export/store/suppliers/report/view")
def view_supplier_report(token: str, db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    t = quote(auth.create_view_token(user.username), safe="")
    rows = _supplier_report_rows(db)
    url = f"/export/store/suppliers/report?token={t}"
    return _preview_page("Supplier List",
                         f"{len(rows)} supplier(s)  |  As at {_dubai_today():%d/%m/%Y}",
                         rows, url, url)


@app.post("/store/suppliers/import")
async def import_suppliers(file: UploadFile = File(...), db: Session = Depends(get_db),
                            user: models.User = Depends(require_screen("approvals"))):
    """Bring a supplier list in from a spreadsheet.

    Matched on the name, so running it twice updates rather than
    duplicates. A blank cell leaves what is on record alone - the same
    rule as the worker import, so a partly-filled sheet cannot wipe a
    TRN somebody typed."""
    from openpyxl import load_workbook
    data = await file.read()
    try:
        ws = load_workbook(io.BytesIO(data), data_only=True).active
    except Exception:
        raise HTTPException(status_code=400, detail="That file could not be read as a spreadsheet.")
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise HTTPException(status_code=400, detail="The sheet is empty.")
    # Find the heading row rather than assuming it is the first: a sheet
    # that has been through Excel may carry a title or a logo above it.
    head_i = 0
    for i, row in enumerate(rows[:10]):
        if any(str(c or "").strip().lower() == "name" for c in row):
            head_i = i
            break
    header = [str(c or "").strip().lower() for c in rows[head_i]]
    def col(name):
        try:
            return header.index(name.lower())
        except ValueError:
            return None
    idx = {k: col(k) for k in ("name", "contact person", "phone", "trn", "email", "payment terms", "notes")}
    if idx["name"] is None:
        raise HTTPException(status_code=400, detail="The sheet needs a Name column.")
    created = updated = skipped = 0
    incomplete = []
    for r in rows[head_i + 1:]:
        def get(k):
            i = idx.get(k)
            return str(r[i]).strip() if i is not None and i < len(r) and r[i] not in (None, "") else ""
        name = get("name")
        if not name:
            skipped += 1
            continue
        # A sheet cannot put a half-filled trader on the master either -
        # the same rule the screen enforces, or the quickest way round
        # it would be to import the row instead of typing it.
        short = [label for column, label in (("contact person", "contact person"),
                                             ("phone", "phone"), ("trn", "TRN"),
                                             ("email", "email"), ("payment terms", "payment terms"))
                 if not get(column)]
        if short:
            incomplete.append(f"{name} (no {', '.join(short)})")
            skipped += 1
            continue
        # Whether this trader was already on file has to be asked BEFORE
        # the find-or-create, which gives a new record its id straight
        # away - so every import reported nothing added and everything
        # updated, even a sheet of names never seen before.
        key = _supplier_key(name)
        was_new = not db.query(models.Supplier).filter(models.Supplier.name_key == key).first()
        sup = _find_or_create_supplier(db, name, get("contact person"), get("phone"))
        if not sup:
            skipped += 1
            continue
        if sup.deleted_at:                     # imported again by name: back on the list, the same record
            sup.deleted_at, sup.active = None, True
        for field, key in (("trn", "trn"), ("email", "email"),
                           ("payment_terms", "payment terms"), ("notes", "notes"),
                           ("contact_person", "contact person"), ("phone", "phone")):
            v = get(key)
            if v:
                setattr(sup, field, v)
        created += 1 if was_new else 0
        updated += 0 if was_new else 1
    db.commit()
    log_action(db, user.id, "import_suppliers", f"{created} created, {updated} updated, {skipped} skipped")
    # Naming the rows that were left out, rather than only counting them,
    # so the sheet can be fixed without hunting for which ones fell short.
    note = ""
    if incomplete:
        note = " Left out, needing every column filled: " + "; ".join(incomplete[:8])
        if len(incomplete) > 8:
            note += f"; and {len(incomplete) - 8} more"
        note += "."
    return {"ok": True, "created": created, "updated": updated, "skipped": skipped,
            "incomplete": incomplete,
            "detail": f"{created} added, {updated} updated"
                      + (f", {skipped} row(s) skipped" if skipped else "") + "." + note}


@app.get("/store/requests/{request_id}/summary")
def request_summary(request_id: int, db: Session = Depends(get_db),
                     user: models.User = Depends(auth.get_current_user)):
    """Enough of a request to read it without opening the screen - what
    was asked for, how much, for where, by whom, and where it has got
    to. A notification that says only 'MR-0082 is now ordered' makes
    somebody go and look; this lets them read it where they are."""
    mr = (db.query(models.MaterialRequest)
            .options(joinedload(models.MaterialRequest.lines))
            .filter(models.MaterialRequest.id == request_id).first())
    if not mr:
        raise HTTPException(status_code=404, detail="Request not found.")
    items = {i.id: i for i in db.query(models.StoreItem).all()}
    sups = {s.id: s.name for s in db.query(models.Supplier).all()}
    lines = []
    for l in mr.lines:
        it = items.get(l.item_id)
        lines.append({
            "material": (it.name if it else "") or l.description or "",
            "qty": l.qty_approved or l.qty_requested or 0,
            "unit": l.unit or (it.unit if it else ""),
            "status": l.status or "pending",
            "purpose": l.purpose or "",
            "received": l.qty_received or 0,
            "supplier": sups.get(l.supplier_id, ""),
        })
    return {
        "id": mr.id, "ref": mr.ref, "site": mr.site or "",
        "requested_by": mr.requested_by or "", "status": mr.status or "",
        "urgency": mr.urgency or "normal",
        "needed_by": mr.needed_by.isoformat() if mr.needed_by else "",
        "expected_on": mr.expected_on.isoformat() if mr.expected_on else "",
        "notes": mr.notes or "", "lines": lines,
    }


@app.get("/store/at-site")
def stock_at_site(site: str, db: Session = Depends(get_db),
                   user: models.User = Depends(require_screen("store"))):
    """What a site is already holding.

    Asked when a site is chosen on the give-out screen, so the keeper
    can see what is already there before sending more - the commonest
    way a store ends up with forty bags at a site that needed ten.
    """
    loc = (site or "").strip()
    if not loc:
        return {"site": "", "rows": [], "recent": [], "total_lines": 0}
    stock = _stock_map(db)
    items = {i.id: i for i in db.query(models.StoreItem).all()}
    rows = []
    for (iid, where), qty in stock.items():
        if where != loc or not qty or iid not in items:
            continue
        i = items[iid]
        # Only the things that stay - see HELD_AT_SITE. A consumable
        # sent here has been used, and belongs in "recent" below.
        if not _held_at_site(i):
            continue
        rows.append({"item_id": i.id, "code": i.code, "name": i.name,
                     "unit": i.unit or "", "qty": round(qty, 2),
                     "item_type": i.item_type})
    rows.sort(key=lambda r: r["name"].lower())

    # When a consumable last came here, and how much of it. This is the
    # question the keeper is really asking before sending more cement to
    # 901 - not "how much is standing there", which is none, but "when
    # did they last get some, and how much". Newest first.
    M = models.StoreMovement
    sent = (db.query(M)
              .filter(M.location == loc, M.kind.in_(("in", "out", "transfer")))
              .order_by(M.moved_on.desc(), M.id.desc())
              .limit(600).all())
    recent, seen = [], set()
    for m in sent:
        i = items.get(m.item_id)
        if not i or i.item_type != "consumable" or i.id in seen or not m.qty:
            continue
        seen.add(i.id)
        recent.append({"item_id": i.id, "code": i.code, "name": i.name,
                       "unit": i.unit or "", "qty": round(m.qty, 2),
                       "on": m.moved_on.isoformat() if m.moved_on else None,
                       "item_type": i.item_type})
    return {"site": loc, "rows": rows, "recent": recent, "total_lines": len(rows)}


@app.get("/store/purchase/pending")
def lpo_pending_lines(db: Session = Depends(get_db),
                       user: models.User = Depends(require_screen("approvals"))):
    """Everything the office has approved and nobody has ordered yet.

    This is the purchase officer's queue: approved lines, still owed,
    with the site and job that asked for them, so an order is raised by
    ticking rather than by typing the whole thing again.
    """
    reqs = (db.query(models.MaterialRequest)
              .options(joinedload(models.MaterialRequest.lines))
              .filter(models.MaterialRequest.status.notin_(["rejected", "closed"]))
              .order_by(models.MaterialRequest.needed_by.asc()).all())
    items = {i.id: i for i in db.query(models.StoreItem).all()}
    # The site's own record carries the plot number and the man in
    # charge, so an order raised from a request needs neither typed.
    # The man who raised the request is the man the supplier should ring
    # about it, so his number travels with the line.
    eng_mobile = _lpo_people(db)["phones"]
    site_info = {s.code: {"plot_no": s.plot_no or "", "project_name": s.project_name or "",
                          "incharge": s.incharge or "", "incharge_mobile": s.incharge_mobile or "",
                          "address": s.address or "", "map_url": s.map_url or ""}
                 for s in db.query(models.Site).all()}
    out = []
    import purchasing as _pu
    try:
        freed = _pu.freed_lines(db)               # placed only on LPOs since cancelled: to be ordered again
    except Exception as e:
        print("freed lines:", e); freed = {}
    for mr in reqs:
        for l in mr.lines:
            if (l.status or "pending") != "approved":
                continue
            if l.supplier_id and l.id not in freed:  # already placed with somebody
                continue
            outstanding = (l.qty_approved or l.qty_requested or 0) - (l.qty_received or 0)
            if outstanding <= 0:
                continue
            it = items.get(l.item_id)
            out.append({
                "line_id": l.id, "request_id": mr.id, "ref": mr.ref,
                "site": mr.site or "", "requested_by": mr.requested_by or "",
            "plot_no": site_info.get(mr.site, {}).get("plot_no", ""),
            "project_name": site_info.get(mr.site, {}).get("project_name", ""),
            "incharge": site_info.get(mr.site, {}).get("incharge", ""),
            "incharge_mobile": site_info.get(mr.site, {}).get("incharge_mobile", ""),
            "address": site_info.get(mr.site, {}).get("address", ""),
            "map_url": site_info.get(mr.site, {}).get("map_url", ""),
            "requested_by_mobile": eng_mobile.get((mr.requested_by or "").strip().lower(), ""),
                "needed_by": mr.needed_by.isoformat() if mr.needed_by else "",
                "urgency": mr.urgency or "normal", "purpose": l.purpose or "",
                "item_id": l.item_id,
                "description": (it.name if it else "") or l.description or "",
                "qty": outstanding, "unit": l.unit or (it.unit if it else ""),
            })
    return out


def get_setting(db, key, default=""):
    row = db.query(models.Setting).filter(models.Setting.key == key).first()
    return (row.value if row else "") or default


def put_setting(db, key, value):
    row = db.query(models.Setting).filter(models.Setting.key == key).first()
    if row:
        row.value = value or ""
    else:
        db.add(models.Setting(key=key, value=value or ""))
    db.commit()


@app.get("/settings/company")
def read_company_settings(db: Session = Depends(get_db),
                           user: models.User = Depends(auth.get_current_user)):
    return {"store_incharge": get_setting(db, "store_incharge"),
            "store_incharge_mobile": get_setting(db, "store_incharge_mobile")}


@app.post("/settings/company")
def save_company_settings(payload: dict = Body(...), db: Session = Depends(get_db),
                           user: models.User = Depends(require_screen("settings_company"))):
    for k in ("store_incharge", "store_incharge_mobile"):
        if k in payload:
            put_setting(db, k, str(payload.get(k) or "").strip())
    log_action(db, user.id, "save_company_settings", "")
    return read_company_settings(db=db, user=user)


# ---- LPO clause sets: the purchaser's library of terms, each brought onto an order by the materials on it ----
def _clause_lines(text):
    return [re.sub(r"^\s*\d+\s*[.)]\s*", "", x).strip() for x in (text or "").splitlines() if x.strip()]


def _default_clause_sets():
    std = _clause_lines(DEFAULT_LPO_TERMS)
    return [
        {"id": "standard", "name": "Standard", "always": True, "words": [], "items": [], "clauses": std},
        {"id": "material", "name": "Material with sample", "always": False, "words": ["sample"], "items": [],
         "clauses": [c for c in _clause_lines(MATERIAL_LPO_TERMS) if c not in std]},
        {"id": "rental", "name": "Rental", "always": False, "words": ["rental", "rent", "hire"], "items": [],
         "clauses": [c for c in _clause_lines(RENTAL_LPO_TERMS) if c not in std]},
    ]


def lpo_clause_sets(db):
    raw = get_setting(db, "lpo_clause_sets")
    if raw:
        try:
            v = json.loads(raw)
            if isinstance(v, list):
                return v
        except ValueError:
            pass
    return _default_clause_sets()


@app.get("/store/purchase/clauses")
def get_clause_sets(db: Session = Depends(get_db), user: models.User = Depends(require_screen("approvals"))):
    sets = lpo_clause_sets(db)
    # how many orders carry each set (its first clause in their terms)
    for x in sets:
        first = (x.get("clauses") or [""])[0][:60]
        x["used"] = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.terms_text.contains(first)).count() if first else 0
    return {"sets": sets}


@app.put("/store/purchase/clauses")
def save_clause_sets(payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = Depends(require_screen("approvals"))):
    out, seen = [], set()
    for x in payload.get("sets") or []:
        name = str(x.get("name") or "").strip()[:80]
        clauses = [str(c).strip()[:600] for c in (x.get("clauses") or []) if str(c).strip()][:30]
        if not name or not clauses:
            continue
        sid = re.sub(r"[^a-z0-9]+", "-", str(x.get("id") or name).lower()).strip("-")[:40] or "set"
        while sid in seen:
            sid += "-2"
        seen.add(sid)
        out.append({"id": sid, "name": name, "always": bool(x.get("always")),
                    "words": [str(w).strip().lower()[:40] for w in (x.get("words") or []) if str(w).strip()][:20],
                    "items": [int(i) for i in (x.get("items") or []) if str(i).isdigit()][:50], "clauses": clauses})
    if not out:
        raise HTTPException(400, "Keep at least one clause set.")
    put_setting(db, "lpo_clause_sets", json.dumps(out))
    log_action(db, user.id, "lpo_clause_sets", f"{len(out)} clause sets: " + ", ".join(x["name"] for x in out))
    return {"sets": out}


@app.get("/store/purchase/next-no")
def next_lpo_number(db: Session = Depends(get_db),
                     user: models.User = Depends(require_screen("approvals"))):
    n = _next_lpo_no(db)
    return {"po_no": n, "ref": f"IC/LPO/{n}",
            "store_incharge": get_setting(db, "store_incharge"),
            "store_incharge_mobile": get_setting(db, "store_incharge_mobile"),
            "terms_default": DEFAULT_LPO_TERMS,
            "terms_rental": RENTAL_LPO_TERMS, "terms_material": MATERIAL_LPO_TERMS,
            "clause_sets": lpo_clause_sets(db),
            **_lpo_people(db)}


@app.get("/store/purchase/orders/{oid}/next-revision")
def next_lpo_revision(oid: int, db: Session = Depends(get_db), user: models.User = Depends(require_screen("approvals"))):
    """Revise an LPO (24/11/2026, purchaser): the number its revision takes - IC/LPO/20260219 -> IC/LPO/20260219R1,
    ...R1 -> ...R2, always one above the highest revision already raised. Saving it replaces the order before it."""
    o = db.get(models.PurchaseOrder, oid)
    if not o:
        raise HTTPException(404, "That LPO is not there any more.")
    if (o.status or "") == "cancelled":
        raise HTTPException(400, f"{o.ref} is cancelled" + (f" - replaced by {o.superseded_by}; revise that one instead." if o.superseded_by else " - it can't be revised."))
    m = re.match(r"^(.*?\d)\s*R(\d+)$", (o.ref or "").strip(), re.I)
    base = re.sub(r"\s+", "", (m.group(1) if m else (o.ref or "")))
    if not base or not base[-1].isdigit():
        raise HTTPException(400, f"{o.ref} does not end in a number, so a revision can't replace it - cancel it and raise a new LPO instead.")
    top = 0
    for (ref,) in db.query(models.PurchaseOrder.ref).filter(models.PurchaseOrder.ref.ilike(base + "%")).all():
        mm = re.fullmatch(re.escape(base) + r"R(\d+)", re.sub(r"\s+", "", ref or ""), re.I)
        if mm:
            top = max(top, int(mm.group(1)))
    return {"ref": f"{base}R{top + 1}", "replaces": o.ref, "base": base}


def _lpo_people(db):
    """Everyone an order can name as our contact, each with his number, and
    every site with its plot and its man - sent with the form so it fills
    itself whatever the login may otherwise open. A number is taken from
    the engineer list, else the site record, else the person's own file."""
    phone = {}
    def good(m):                       # a real UAE mobile (05x xxx xxxx / +971 5x ...), not an old or short number
        d = re.sub(r"\D", "", m or "")
        return (len(d) == 10 and d.startswith("05")) or (len(d) == 12 and d.startswith("9715")) or (len(d) == 9 and d.startswith("5"))
    def put(name, mob):
        # one number per person: the first proper mobile found wins; a short / old number gives way to a proper one
        k = (name or "").strip().lower()
        m = (mob or "").strip()
        if k and m and (not phone.get(k) or (not good(phone[k]) and good(m))):
            phone[k] = m
    for e in db.query(models.Engineer).all():
        put(e.name, e.mobile)
    sites = db.query(models.Site).all()
    for st in sites:
        put(st.incharge, st.incharge_mobile)
    for e, p in (db.query(models.Employee, models.PeopleProfile)
                   .join(models.PeopleProfile, models.PeopleProfile.employee_id == models.Employee.id)
                   .filter(models.Employee.active == True).all()):  # noqa: E712
        put(e.name, p.mobile)
    names = []
    for n in [e.name for e in db.query(models.Engineer).all()] + [st.incharge for st in sites]:
        n = (n or "").strip()
        if n and n.lower() not in {x["name"].lower() for x in names}:
            names.append({"name": n, "mobile": phone.get(n.lower(), "")})
    return {"contacts": names, "phones": phone,
            "sites": [{"code": st.code, "plot_no": st.plot_no or "", "project_name": st.project_name or "",
                       "incharge": st.incharge or "", "incharge_mobile": phone.get((st.incharge or "").strip().lower(), "")}
                      for st in sites]}


@app.get("/store/purchase/rate-history")
def lpo_rate_history(item_id: int = None, description: str = "", limit: int = 8,
                      db: Session = Depends(get_db),
                      user: models.User = Depends(require_screen("approvals"))):
    """What this material has cost before, most recent first.

    Matched on the catalogue item where there is one, otherwise on the
    printed description - so a free-text material still builds a
    history. The point is to see the last rate before typing a new one.
    """
    q = (db.query(models.PurchaseOrderLine, models.PurchaseOrder)
           .join(models.PurchaseOrder, models.PurchaseOrderLine.order_id == models.PurchaseOrder.id)
           .filter(models.PurchaseOrder.status != "cancelled"))
    # Match on the catalogue item OR the printed name, not one or the
    # other: the same material gets ordered once as a catalogue item and
    # once as free text, and either way it is the same thing being
    # bought. Matching on only one meant a material plainly ordered
    # before came back as "first time".
    conds = []
    if item_id:
        conds.append(models.PurchaseOrderLine.item_id == item_id)
    if description.strip():
        conds.append(func.lower(func.trim(models.PurchaseOrderLine.description))
                     == description.strip().lower())
    if not conds:
        return {"count": 0, "last": None, "history": []}
    q = q.filter(or_(*conds))
    rows = q.order_by(models.PurchaseOrder.order_date.desc(),
                      models.PurchaseOrder.po_no.desc()).all()
    history = [{"ref": o.ref, "date": o.order_date.isoformat(), "supplier": o.supplier_name,
                "qty": l.qty, "unit": l.unit, "rate": l.rate,
                "site": o.project_location} for l, o in rows[:limit]]
    return {"count": len(rows), "last": history[0] if history else None, "history": history}



def lpo_qty(q):
    """An LPO quantity as it was typed - never rounded (9.091 TON stays 9.091): at least 2 decimals, more when typed."""
    try:
        q = float(q or 0)
    except (TypeError, ValueError):
        return str(q or "")
    t = f"{q:,.6f}".rstrip("0")
    whole, _, dec = t.partition(".")
    return f"{whole}.{dec.ljust(2, '0')}"


def lpo_open(o):
    """An open LPO: rates for the whole project, no amount - every amount and the total are 0."""
    return bool(o.get("open_lpo") if isinstance(o, dict) else getattr(o, "open_lpo", None))


def lpo_amt(o, l):
    """A line's amount before discount and VAT: qty x rate - 0 on an open LPO."""
    if lpo_open(o):
        return 0.0
    g = (lambda k: l.get(k)) if isinstance(l, dict) else (lambda k: getattr(l, k, None))
    return float(g("qty") or 0) * float(g("rate") or 0)


def _lpo_net_vat(o):
    """An order's amount after discount, and its VAT: each line's own VAT rate on that line's discounted
    amount - the one rule the register, the report, the printed order, the PDF, the Excel and Zoho all use
    (a 0% line - authority fees - carries no VAT, discount or not). An open LPO comes to 0."""
    if lpo_open(o):
        return 0.0, 0.0
    keep = 1 - (o.discount_pct or 0) / 100.0
    net = sum((l.qty or 0) * (l.rate or 0) for l in o.lines) * keep
    vat = sum((l.qty or 0) * (l.rate or 0) * keep * (l.tax_pct or 0) / 100.0 for l in o.lines)
    return net, vat


def lpo_round_off(o):
    """The order's round off (Zoho's "Adjustment"): 2 decimals, 0 when none. No VAT is charged on it."""
    try:
        return 0.0 if lpo_open(o) else round(float(getattr(o, "round_off", 0) or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def lpo_rate_only(l, o=None):
    """A line with a rate but no quantity (15/12/2026): an agreed rate for work to be ordered later - printed with
    its rate, quantity "-" and "Rate only" for the amount, and (quantity 0) counted in no total, no VAT, no Zoho."""
    g = (lambda k: l.get(k)) if isinstance(l, dict) else (lambda k: getattr(l, k, None))
    is_open = (o.get("open_lpo") if isinstance(o, dict) else lpo_open(o)) if o is not None else False
    return not is_open and not float(g("qty") or 0) and float(g("rate") or 0) > 0


def lpo_total(o):
    """What the order comes to: net after discount + VAT + round off - every place an LPO total is shown."""
    net, vat = _lpo_net_vat(o)
    return round(net + vat + lpo_round_off(o), 2)


def split_round_off(ro, weights):
    """A round off shared out in proportion to the weights, in whole fils, the parts adding up to it exactly:
    each part rounded down to the fils, the largest share takes what is left over."""
    ro = round(float(ro or 0), 2)
    n = len(weights)
    if not n:
        return []
    cents = int(round(ro * 100))
    w = [abs(float(x or 0)) for x in weights]
    tot = sum(w)
    if not cents:
        return [0.0] * n
    big = max(range(n), key=lambda i: w[i])
    if tot <= 0:
        parts = [0] * n
    else:
        sign = 1 if cents > 0 else -1
        parts = [sign * int(abs(cents) * w[i] / tot) for i in range(n)]
    parts[big] += cents - sum(parts)
    return [p / 100.0 for p in parts]


def check_round_off(v):
    """The round off as typed: blank = 0; else a number from -0.99 to +0.99 with at most 2 decimals."""
    import math
    if v is None or (isinstance(v, str) and not v.strip()):
        return 0.0
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Round off must be a number from -0.99 to 0.99.")
    if math.isnan(f) or math.isinf(f) or abs(f) >= 1:
        raise HTTPException(status_code=400, detail="Round off must be less than 1.00 either way (-0.99 to 0.99) - "
                                                    "it only squares the LPO with the supplier's invoice.")
    if abs(f * 100 - round(f * 100)) > 1e-6:
        raise HTTPException(status_code=400, detail="Round off takes 2 decimals at most (for example 0.50 or -0.40).")
    return round(f, 2)

@app.get("/store/purchase/orders")
def list_purchase_orders(q: str = "", limit: int = 200, db: Session = Depends(get_db),
                          user: models.User = Depends(require_screen("approvals"))):
    """The purchase register - every order raised, newest first."""
    query = db.query(models.PurchaseOrder).options(joinedload(models.PurchaseOrder.lines))
    rows = query.order_by(models.PurchaseOrder.po_no.desc()).limit(2000).all()
    needle = q.strip().lower()
    out = []
    for o in rows:
        blob = " ".join([o.ref, o.supplier_name or "", o.project_location or "",
                         o.job_scope or "", o.supplier_ref or ""] +
                        [l.description or "" for l in o.lines]).lower()
        if needle and needle not in blob:
            continue
        out.append({"id": o.id, "ref": o.ref, "po_no": o.po_no,
                    "date": o.order_date.isoformat(),
                    "supplier": o.supplier_name, "site": o.project_location,
                    "job_scope": o.job_scope, "status": o.status,
                    "under_review": bool(getattr(o, "under_review", None)) and o.status != "cancelled",
                    "lines": len(o.lines),
                    "total": lpo_total(o), "round_off": lpo_round_off(o),
                    "request_id": o.request_id})
        if len(out) >= limit:
            break
    return out


LPO_GROUPS = {
    "order": "Each order", "supplier": "Supplier", "site": "Project location",
    "material": "Material", "month": "Month", "job": "Job scope",
}
LPO_MEASURES = {
    "orders": "Orders", "lines": "Materials", "qty": "Quantity",
    "sub_total": "Sub Total (AED)", "vat": "VAT (AED)", "total": "Total (AED)",
}


@app.get("/store/purchase/price-search")
def lpo_price_search(q: str = "", limit: int = 12, db: Session = Depends(get_db),
                      user: models.User = Depends(require_screen("approvals"))):
    """What a material has cost, every time it was bought.

    Typed a few letters at a time - 'cem', 'rebar 16' - and answered
    with one entry per material: how often it was bought, the lowest,
    highest and last rate paid, from whom and when, and the purchases
    themselves underneath. This is the question the purchase officer
    actually asks, and the register could only answer it by reading
    order after order.
    """
    needle = q.strip().lower()
    if len(needle) < 2:
        return {"query": q, "materials": []}
    rows = (db.query(models.PurchaseOrderLine, models.PurchaseOrder)
              .join(models.PurchaseOrder, models.PurchaseOrderLine.order_id == models.PurchaseOrder.id)
              .filter(models.PurchaseOrder.status != "cancelled")
              .filter(func.lower(models.PurchaseOrderLine.description).like(f"%{needle}%"))
              .order_by(models.PurchaseOrder.order_date.desc(),
                        models.PurchaseOrder.po_no.desc())
              .limit(600).all())

    grouped = {}
    for l, o in rows:
        key = (l.description or "").strip().lower()
        g = grouped.setdefault(key, {"material": (l.description or "").strip(),
                                     "unit": l.unit or "", "buys": []})
        if not g["unit"] and l.unit:
            g["unit"] = l.unit
        g["buys"].append({
            "ref": o.ref, "id": o.id,
            "date": o.order_date.isoformat() if o.order_date else "",
            "supplier": o.supplier_name or "", "site": o.project_location or "",
            "qty": l.qty or 0, "rate": l.rate or 0,
        })

    out = []
    for g in grouped.values():
        rates = [b["rate"] for b in g["buys"] if b["rate"]]
        if not rates:
            continue
        last = g["buys"][0]
        out.append({
            "material": g["material"], "unit": g["unit"],
            "times": len(g["buys"]),
            "last_rate": last["rate"], "last_date": last["date"],
            "last_supplier": last["supplier"],
            "low": min(rates), "high": max(rates),
            "average": round(sum(rates) / len(rates), 2),
            "total_qty": round(sum(b["qty"] for b in g["buys"]), 2),
            "buys": g["buys"][:10],
        })
    out.sort(key=lambda x: -x["times"])
    return {"query": q, "materials": out[:limit]}


def _lpo_family(ref):
    """(base, revision) of an LPO number: IC/LPO/20260219R2 -> ("IC/LPO/20260219", 2); no revision -> (ref, 0)."""
    t = re.sub(r"\s+", "", ref or "")
    m = re.fullmatch(r"(.*\d)R(\d+)", t, re.I)
    return (m.group(1), int(m.group(2))) if m else (t, 0)


def _lpo_sort(base):
    """The order LPO numbers are listed in: by the number in them (IC/LPO/20260219 before IC/LPO/9103374), then as text."""
    d = re.findall(r"\d+", base or "")
    return (int(d[-1]) if d else -1, base or "")


@app.get("/store/purchase/report")
def lpo_report(group_by: str = "order", measures: str = "orders,sub_total,vat,total",
                date_from: str = "", date_to: str = "", supplier: str = "", site: str = "",
                material: str = "", status: str = "issued", lpo: str = "",
                db: Session = Depends(get_db),
                user: models.User = Depends(require_screen("approvals"))):
    """The purchase register, asked whatever question is put to it.

    One order per row, or totalled by supplier, site, material, month or
    job - with the same filters either way, so 'what did we spend with
    Metrabar this month' and 'every order for cement' are the same
    screen rather than two reports nobody built.
    """
    q = (db.query(models.PurchaseOrder)
           .options(joinedload(models.PurchaseOrder.lines)))
    # "all" (the default): one order per row shows the cancelled ones too, struck through, never in the totals;
    # totalled by supplier / site / material they are left out.
    if status == "all" and group_by != "order":
        status = "issued"
    if status and status != "all":
        q = q.filter(models.PurchaseOrder.status == status)
    try:
        if date_from:
            q = q.filter(models.PurchaseOrder.order_date >= date.fromisoformat(date_from))
        if date_to:
            q = q.filter(models.PurchaseOrder.order_date <= date.fromisoformat(date_to))
    except ValueError:
        raise HTTPException(status_code=400, detail="Check the dates.")
    orders = q.order_by(models.PurchaseOrder.po_no.desc()).all()

    sup_q, site_q, mat_q = supplier.strip().lower(), site.strip().lower(), material.strip().lower()
    # LPO no (24/11/2026, purchaser): "20260219" finds IC/LPO/20260219 and every revision of it (R1, R2 ...)
    lpo_q = re.sub(r"\s+", "", lpo or "").upper()
    if lpo_q:
        orders = [o for o in orders if lpo_q in re.sub(r"\s+", "", o.ref or "").upper()]
    wanted = [m for m in measures.split(",") if m in LPO_MEASURES] or ["total"]
    group_by = group_by if group_by in LPO_GROUPS else "order"

    rows = {}
    counted_orders = set()
    for o in orders:
        if sup_q and sup_q not in (o.supplier_name or "").lower():
            continue
        if site_q and site_q not in (o.project_location or "").lower():
            continue
        lines = o.lines
        # The order's round off goes on its total (no VAT on it), shared over its lines in proportion to each
        # line's amount incl. VAT - so totalled by material the parts still add up to it exactly.
        _keep = 1 - (o.discount_pct or 0) / 100.0
        ro_part = dict(zip((id(l) for l in o.lines), split_round_off(lpo_round_off(o), [
            lpo_amt(o, l) * _keep * (1 + (l.tax_pct or 0) / 100.0) for l in o.lines])))
        if mat_q:
            lines = [l for l in lines if mat_q in (l.description or "").lower()]
            if not lines:
                continue
        for l in lines:
            counted_orders.add(o.po_no)
            amount = lpo_amt(o, l) * (1 - (o.discount_pct or 0) / 100.0)
            vat = amount * (l.tax_pct or 0) / 100.0
            ro = ro_part.get(id(l), 0.0)
            key = {
                "order": o.ref,
                "supplier": o.supplier_name or "(not named)",
                "site": o.project_location or "(none given)",
                "material": l.description or "(none)",
                "month": o.order_date.strftime("%B %Y") if o.order_date else "-",
                "job": o.job_scope or "(none given)",
            }[group_by]
            r = rows.setdefault(key, {"label": key, "orders": set(), "lines": 0, "qty": 0.0,
                                      "sub_total": 0.0, "vat": 0.0, "round_off": 0.0, "total": 0.0,
                                      "date": o.order_date.isoformat() if o.order_date else "",
                                      "supplier": o.supplier_name or "", "site": o.project_location or "",
                                      "job": o.job_scope or "", "status": o.status, "id": o.id,
                                      # Corrected since it was first raised, so the
                                      # register shows the change on the order itself
                                      # rather than leaving it to look untouched.
                                      "under_review": bool(getattr(o, "under_review", None)) and o.status != "cancelled",
                                      "edited": bool(o.updated_at),
                                      "edited_on": o.updated_at.strftime("%d/%m/%Y") if o.updated_at else "",
                                      "cancel_reason": o.cancel_reason or "",
                                      "cancelled_on": o.cancelled_at.strftime("%d/%m/%Y") if o.cancelled_at else ""})
            r["orders"].add(o.po_no)
            r["lines"] += 1
            r["qty"] += (l.qty or 0)
            r["sub_total"] += amount
            r["vat"] += vat
            r["round_off"] += ro
            r["total"] += amount + vat + ro

    out = []
    deliv, by_id = {}, {o.id: o for o in orders}
    if group_by == "order":
        try:
            import purchasing as _pu
            deliv = _pu.lpo_status_map(db)          # Ordered / Part delivered / Delivered, from the deliveries
        except Exception as e:
            print("lpo delivery status:", e)
    for r in rows.values():
        r["orders"] = len(r["orders"])
        for k in ("qty", "sub_total", "vat", "round_off", "total"):
            r[k] = round(r[k], 2)
        if group_by == "order" and r["id"] in by_id:
            o = by_id[r["id"]]
            r["delivery"] = deliv.get(o.id, "")
            r["superseded_by"] = getattr(o, "superseded_by", "") or ""
            r["bill_no"], r["bill_checked"] = (o.bill_no or ""), bool(o.bill_checked)
            base, rev = _lpo_family(o.ref)
            r["revision"], r["base_ref"] = rev, base
        out.append(r)
    # A round off on any order shown gets its own column just before Total, so Sub Total + VAT + Round off
    # = Total reads across the row. Not a box to tick: there only when it is needed.
    if "total" in wanted and "round_off" not in wanted and \
            any(r["round_off"] for r in out if r["status"] != "cancelled" or status == "cancelled"):
        wanted.insert(wanted.index("total"), "round_off")
    if group_by == "order":
        # An LPO and its revisions next to each other, newest revision on top (R2, R1, the original) - whatever their
        # dates or numbers in the series. Families in LPO-number order, newest first, as before.
        fam = {}
        for r in out:
            fam.setdefault(r.get("base_ref") or r["label"], []).append(r)
        for b, rs in fam.items():
            if len(rs) > 1 or rs[0].get("revision"):
                for x in rs:
                    x["family"] = len(rs)
        out.sort(key=lambda x: (_lpo_sort(x.get("base_ref") or x["label"]), x.get("revision") or 0), reverse=True)
    else:
        out.sort(key=lambda x: -x["total"])

    counts = [r for r in out if r["status"] != "cancelled" or status == "cancelled"]
    totals = {m: round(sum(r[m] for r in counts), 2) for m in wanted}
    counted_orders = {o.po_no for o in orders if o.ref in {r["label"] for r in counts}} if group_by == "order" else counted_orders
    if "orders" in totals:
        # Count the orders actually behind the rows shown. Counting every
        # order that passed the supplier filter ignored the rest of them,
        # so a report filtered to one material claimed more orders than
        # it listed.
        totals["orders"] = len(counted_orders)
    return {
        "group_by": group_by, "group_label": LPO_GROUPS[group_by],
        "measures": [{"key": m, "label": LPO_MEASURES.get(m) or "Round off (AED)"} for m in wanted],
        "rows": out, "totals": totals,
        "catalog": {"groups": [{"key": k, "label": v} for k, v in LPO_GROUPS.items()],
                    "measures": [{"key": k, "label": v} for k, v in LPO_MEASURES.items()]},
    }


@app.get("/export/store/purchase-report")
def export_lpo_report(token: str, format: str = "excel", group_by: str = "order",
                       measures: str = "orders,sub_total,vat,total",
                       date_from: str = "", date_to: str = "", supplier: str = "",
                       site: str = "", material: str = "", status: str = "issued", lpo: str = "",
                       inline: bool = False, db: Session = Depends(get_db)):
    auth.get_download_user_from_token(token, db)
    data = lpo_report(group_by=group_by, measures=measures, date_from=date_from, date_to=date_to,
                      supplier=supplier, site=site, material=material, status=status, lpo=lpo,
                      db=db, user=_SystemUser())
    rows = []
    for r in data["rows"]:
        row = {data["group_label"]: r["label"]}
        if group_by == "order":
            if r.get("status") == "cancelled":
                row[data["group_label"]] = f"{r['label']} - CANCELLED" + (f" ({r['cancel_reason']})" if r.get("cancel_reason") else "")
            row["Date"] = r["date"]
            row["Supplier"] = r["supplier"]
            row["Project location"] = r["site"]
        for m in data["measures"]:
            row[m["label"]] = r[m["key"]] if r.get("status") != "cancelled" or status == "cancelled" else 0
        rows.append(row)
    bits = []
    if date_from or date_to:
        bits.append(f"{date_from or 'the start'} to {date_to or 'today'}")
    if supplier: bits.append(f"supplier: {supplier}")
    if site: bits.append(f"site: {site}")
    if material: bits.append(f"material: {material}")
    if status in ("all", "cancelled"):
        bits.append({"all": "including cancelled", "cancelled": "cancelled only"}[status])
    subtitle = " · ".join(bits)
    title = f"Purchase orders by {data['group_label'].lower()}"
    if format == "pdf":
        buf = export_web.build_store_report_pdf(title, rows, subtitle)
        return StreamingResponse(buf, media_type="application/pdf",
            headers={"Content-Disposition":
                     f"{'inline' if inline else 'attachment'}; filename=Purchase_Report.pdf"})
    buf = export_web.build_store_report_excel(title, rows, subtitle)
    return StreamingResponse(
        buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=Purchase_Report.xlsx"})


class _SystemUser:
    """Stands in for the signed-in user when one endpoint calls another
    that has already checked the caller's token."""
    id = None
    role = "admin"
    permissions = ""


def _link_request_lines(db, o, pairs, user):
    """Put request lines on an LPO, each as the LPO line it was ordered as (see /store/purchase/link-lines)."""
    ids = [int(x) for x in (o.request_line_ids or "").split(",") if x.strip().isdigit()]
    done = []
    for l, pl in pairs:
        asked = ((l.description or "").strip() or (l.item.name if l.item else "") or (l.asked_name or "")).strip()
        l.supplier_id = o.supplier_id
        if pl.item_id and pl.item_id != l.item_id:
            l.item_id = pl.item_id
            l.description = (pl.description or "").strip() or l.description
            l.notes = ((l.notes or "") + ("; " if l.notes else "") + f"Asked as '{asked}', ordered as '{l.description}' on {o.ref}")[:500]
        if l.id not in ids:
            ids.append(l.id)
        mr = l.request
        if mr:
            mr.expected_on = o.delivery_date or mr.expected_on
            if mr.status in ("pending", "approved"):
                mr.status = "ordered"
            sup_ids = {x.supplier_id for x in mr.lines if (x.status or "") != "rejected"}
            mr.supplier_id = o.supplier_id if sup_ids == {o.supplier_id} else None
        done.append((mr.ref if mr else "", asked, pl.description or ""))
    o.request_line_ids = "," + ",".join(map(str, ids)) + ","
    _track_lpo(db, o, user)
    return done


RENAMED_UNKNOWN = "(renamed on the LPO - the name asked was not kept)"


def _backfill_asked(db):
    """Request lines made before 12/11/2026 get what was asked: the name a rename on an LPO recorded in the note
    ("Asked as '...'"), else the line as it stands; the quantity as it stands (the first figure was not kept)."""
    import re as _re
    todo = db.query(models.MaterialRequestLine).filter(models.MaterialRequestLine.asked_name.is_(None)).all()
    for l in todo:
        m = _re.search(r"Asked as '(.*?)', ordered as '", l.notes or "")      # the first rename: what the store asked
        if m and m.group(1).strip():
            l.asked_name = m.group(1).strip()
        elif m:
            # renamed before 12/11/2026 from a line picked from the list: the note kept no name and the line took
            # the LPO's material - what was asked is not known any more; said so, and shown as ordered differently
            l.asked_name = RENAMED_UNKNOWN
        else:
            l.asked_name = (l.description or "").strip() or (l.item.name if l.item else "")
        if l.asked_qty is None:
            l.asked_qty = l.qty_requested
    if todo:
        db.commit()
        print(f"Requests register: what was asked filled for {len(todo)} older request line(s)")


def _fix_rest_mr0134(db):
    """MR-0134 Black Sand: 6 m3 asked, 3 approved on 14/11/2026 to split between two suppliers - the other 3 m3 had
    gone. Put it back, waiting on the office (as every 'approve less' now does). Once; only that line, only if the
    request is still open and nothing has been put back already."""
    if db.query(models.Setting).filter(models.Setting.key == "rest_mr0134").first():
        return
    import purchtrack
    m = db.query(models.MaterialRequest).filter(models.MaterialRequest.ref == "MR-0134").first()
    if m and m.status not in ("delivered", "received", "closed", "rejected") and not any(l.source == "rest" for l in m.lines):
        for l in m.lines:
            if "sand" in (l.asked_name or l.description or "").lower() and "Asked for 6, approved 3" in (l.notes or "") \
                    and abs(float(l.asked_qty or 0) - 6) < 1e-9 and abs(float(l.qty_requested or 0) - 3) < 1e-9:
                r = purchtrack.rest_line(db, l, 3.0)
                log_action(db, None, "request_line_rest", f"MR-0134 line {l.id}: the other 3 m3 back, waiting on the office (line {r.id})")
                break
        else:
            print("MR-0134 rest: no 'approved 3 of 6' sand line found - nothing put back")
    db.add(models.Setting(key="rest_mr0134", value="1"))
    db.commit()


def _fix_manzel_work(db):
    """M/s. Manzel Al Rabhee Technical Services & Cleaning, LPO IC/LPO/20260201: Work = "Deep Cleaning Works" and its
    Trade, Cleaning (asked 13/11/2026). Once; only while its Work is still blank."""
    if db.query(models.Setting).filter(models.Setting.key == "manzel_work_set").first():
        return
    import estimation as E
    for sb in db.query(E.EstSub).filter(E.EstSub.name.ilike("%manzel al rabhee%"), E.EstSub.lpo.ilike("%IC/LPO/20260201%")).all():
        if not (sb.scope or "").strip():
            was = sb.trade
            sb.scope, sb.trade = "Deep Cleaning Works", "Cleaning"
            log_action(db, None, "est_sub_work", f"{sb.name} ({(sb.lpo or '').strip(': ')}): Work blank -> Deep Cleaning Works; Trade {was or '-'} -> Cleaning")
    db.add(models.Setting(key="manzel_work_set", value="1"))
    db.commit()


def _fix_asked_mr0110(db):
    """MR-0110's tyre line (for trolleys) lost the name the store asked when it was renamed on IC/LPO/20260199 on
    10/11/2026. The office confirmed on 12/11/2026 it was 'Wheel for Wheel Barrow'. Once; only the line still
    showing 'name not kept'."""
    if db.query(models.Setting).filter(models.Setting.key == "asked_mr0110_fixed").first():
        return
    m = db.query(models.MaterialRequest).filter(models.MaterialRequest.ref == "MR-0110").first()
    for l in (m.lines if m else []):
        if l.asked_name == RENAMED_UNKNOWN and "tyre" in (l.description or (l.item.name if l.item else "")).lower():
            l.asked_name = "Wheel for Wheel Barrow"
            log_action(db, None, "asked_name_fix", f"MR-0110 line {l.id}: asked as 'Wheel for Wheel Barrow' (confirmed by the office)")
    db.add(models.Setting(key="asked_mr0110_fixed", value="1"))
    db.commit()


def _fix_lpo_0199(db):
    """IC/LPO/20260199 (10 Nov 2026): MR-0109's two pipes were ticked and ordered, then renamed on an edit to the
    supplier's names - the edit sent them back to 'LPO not raised' and made 'Ordered direct' MR-0112 for the same
    pipes. Put right once: MR-0109's lines go back on the LPO as the renamed pipes, MR-0112 is taken off."""
    key = "fix_lpo_0199_rename"
    if db.query(models.Setting).filter(models.Setting.key == key).first():
        return
    o = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.ref == "IC/LPO/20260199").first()
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.ref == "MR-0109").first()
    if o and mr and (o.status or "") != "cancelled":
        waiting = sorted([l for l in mr.lines if (l.status or "") == "approved" and not l.supplier_id and (l.qty_received or 0) <= 0], key=lambda l: l.id)
        direct = [x for r in _lpo_tracked_requests(db, o) if r.site == mr.site for x in sorted(r.lines, key=lambda x: x.id)]
        lpo_by_item = {l.item_id: l for l in o.lines if l.item_id}
        pairs = [(w, lpo_by_item[d.item_id]) for w, d in zip(waiting, direct) if d.item_id in lpo_by_item]
        if pairs and len(pairs) == len(waiting):
            done = _link_request_lines(db, o, pairs, None)
            log_action(db, None, "lpo_link_lines", f"{o.ref} (put right once): " + "; ".join(f"{r} '{a}' = '{b}'" for r, a, b in done))
    db.add(models.Setting(key=key, value="done"))
    db.commit()


@app.post("/store/purchase/link-lines")
def lpo_link_lines(payload: dict = Body(...), db: Session = Depends(get_db),
                   user: models.User = Depends(require_screen("approvals"))):
    """Request lines that were ordered on an LPO already raised - typed in by hand, often under the supplier's
    own name - put on that LPO: {"order_id", "links": [{"line_id", "lpo_line_id"}]}. The request line is marked
    ordered and takes the LPO line's material (what was asked is kept in its note), so the request follows that
    LPO; the 'Ordered direct' request the LPO made for the same material is taken off (unless some of it came)."""
    o = db.get(models.PurchaseOrder, int(payload.get("order_id") or 0))
    if not o:
        raise HTTPException(404, "LPO not found.")
    if (o.status or "") == "cancelled":
        raise HTTPException(400, f"{o.ref} is cancelled.")
    links = payload.get("links") or []
    if not links:
        raise HTTPException(400, "Tick the materials, then choose the LPO line for each.")
    import purchasing as _pu
    try:
        freed = _pu.freed_lines(db)
    except Exception:
        freed = {}
    by_line = {l.id: l for l in o.lines}
    pairs = []
    for k in links:
        l = db.get(models.MaterialRequestLine, int(k.get("line_id") or 0))
        pl = by_line.get(int(k.get("lpo_line_id") or 0))
        if not l or not pl:
            raise HTTPException(400, "Choose the LPO line for every ticked material.")
        if (l.status or "pending") != "approved" or (l.request and (l.request.status or "") in ("rejected", "cancelled", "closed")):
            raise HTTPException(400, f"{l.description} is not an approved request line.")
        if l.supplier_id and l.id not in freed:
            raise HTTPException(400, f"{l.description} is already on another LPO.")
        pairs.append((l, pl))
    done = _link_request_lines(db, o, pairs, user)
    db.commit()
    log_action(db, user.id, "lpo_link_lines", f"{o.ref}: " + "; ".join(f"{r} '{a}' = '{b}'" for r, a, b in done))
    return {"ok": True, "ref": o.ref, "linked": len(done)}


@app.get("/store/purchase/orders/{order_id}")
def get_purchase_order(order_id: int, db: Session = Depends(get_db),
                        user: models.User = Depends(require_screen("approvals"))):
    o = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == order_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    return _lpo_dict(o)


def lpo_delivery_text(o):
    """What the LPO prints for delivery: the words typed ("As per site requirement") or else the date."""
    note = (getattr(o, "delivery_note", "") or "").strip()
    return note or (o.delivery_date.strftime("%d/%m/%Y") if o.delivery_date else "")


def lpo_long_note(t):
    t = (t or "").strip()
    return "\n" in t or len(t) > 70


# The look of words on an LPO (5 Nov 2026), typed with the Aa button on the form:
#   **bold**   //italic//   __underline__   [red]colour[/red]  ([blue] [green])
LPO_COLOURS = {"red": "#C0392B", "blue": "#1F4E99", "green": "#1E7B34"}


def lpo_fmt(escaped, pdf=False):
    """An already-escaped text with its marks turned into the look (HTML, or the PDF's own tags)."""
    t = escaped or ""
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?<!:)//(.+?)(?<!:)//", r"<i>\1</i>", t)
    t = re.sub(r"__(.+?)__", r"<u>\1</u>", t)
    for c, hx in LPO_COLOURS.items():
        t = re.sub(r"\[" + c + r"\](.+?)\[/" + c + r"\]", (r'<font color="' + hx + r'">\1</font>') if pdf else (r'<span class="ink-keep" style="color:' + hx + r'">\1</span>'), t)
    return t


lpo_bold = lpo_fmt                     # (the name it had first)


def lpo_plain(t):
    """The words without the marks (Excel, lists)."""
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t or "")
    t = re.sub(r"(?<!:)//(.+?)(?<!:)//", r"\1", t)
    t = re.sub(r"__(.+?)__", r"\1", t)
    return re.sub(r"\[/?(?:" + "|".join(LPO_COLOURS) + r")\]", "", t)


def lpo_banner(notes, open_lpo=False):
    """'OPEN LPO' written on its own line in the notes -> (["OPEN LPO"], the other notes). It prints as a row of its
    own under the items, centred and bold, not in the notes (6 Nov 2026, purchaser)."""
    ban, rest = [], []
    for ln in (notes or "").splitlines():
        if re.fullmatch(r"\s*open\s+lpo\s*[.!]*\s*", lpo_plain(ln), re.I):
            if "OPEN LPO" not in ban:
                ban.append("OPEN LPO")
        else:
            rest.append(ln)
    if open_lpo and "OPEN LPO" not in ban:                   # ticked Open LPO: the band prints by itself
        ban.append("OPEN LPO")
    return ban, "\n".join(rest)


def lpo_runs(t):
    """The text in runs of one look: [(words, {"b", "i", "u", "red"} ...)] - for Excel, which colours by run."""
    out, st = [], set()
    tok = re.compile(r"\*\*|(?<!:)//|__|\[/?(?:" + "|".join(LPO_COLOURS) + r")\]")
    pos, buf = 0, ""
    marks = {"**": "b", "//": "i", "__": "u"}
    for m in tok.finditer(t or ""):
        buf = (t or "")[pos:m.start()]
        if buf:
            out.append((buf, set(st)))
        k = m.group(0)
        if k in marks:
            st ^= {marks[k]}
        elif k.startswith("[/"):
            st.discard(k[2:-1])
        else:
            st -= set(LPO_COLOURS)
            st.add(k[1:-1])
        pos = m.end()
    if pos < len(t or ""):
        out.append(((t or "")[pos:], set(st)))
    return out


def lpo_name_style(l):
    """The material name's look: a set of b / i / u and a colour name."""
    st = set((getattr(l, "style", "") or "").split()) if not isinstance(l, dict) else set((l.get("style") or "").split())
    if (l.get("bold") if isinstance(l, dict) else getattr(l, "bold", False)):
        st.add("b")
    return st


def _lpo_fmt_in(fmt, name):
    """The formatted name is kept only while it is this name with marks (the name typed again = marks dropped)."""
    fmt = str(fmt or "").strip()
    return fmt[:2000] if fmt and lpo_plain(fmt).strip() == (name or "").strip() and fmt != (name or "").strip() else ""


def lpo_name_of(l, esc_fn, pdf=False):
    """The material name as printed: the words picked out in it, then the look of the whole name."""
    get = (lambda k: l.get(k)) if isinstance(l, dict) else (lambda k: getattr(l, k, None))
    name, fmt = get("description") or "", get("description_fmt") or ""
    base = lpo_fmt(esc_fn(fmt), pdf=pdf) if fmt and lpo_plain(fmt).strip() == name.strip() else esc_fn(name)
    return lpo_name(base, lpo_name_style(l), pdf=pdf)


def lpo_name(escaped, st, pdf=False):
    t = escaped
    if "b" in st:
        t = f"<b>{t}</b>"
    if "i" in st:
        t = f"<i>{t}</i>"
    if "u" in st:
        t = f"<u>{t}</u>"
    c = next((LPO_COLOURS[x] for x in st if x in LPO_COLOURS), None)
    if c:
        t = f'<font color="{c}">{t}</font>' if pdf else f'<span class="ink-keep" style="color:{c}">{t}</span>'
    return t


def _lpo_style_in(v):
    ok = {"b", "i", "u"} | set(LPO_COLOURS)
    words = [w for w in str(v or "").lower().split() if w in ok]
    col = [w for w in words if w in LPO_COLOURS][-1:]
    return " ".join(sorted({w for w in words if w not in LPO_COLOURS}) ) + (" " + col[0] if col else "") if words else ""


def lpo_rich(escaped, br):
    """An already-escaped line description as typed: each line kept, an empty line kept as a gap,
    **words** in bold."""
    t = escaped.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    t = lpo_fmt(t, pdf=(br == "<br/>"))
    return t.replace("\n", br)


def _lpo_dict(o):
    return {
        "id": o.id, "po_no": o.po_no, "ref": o.ref,
        "order_date": o.order_date.isoformat() if o.order_date else "",
        "terms": o.terms, "delivery_date": o.delivery_date.isoformat() if o.delivery_date else "",
        "delivery_note": getattr(o, "delivery_note", "") or "",
        "supplier_ref": o.supplier_ref, "supplier_name": o.supplier_name,
        "supplier_address": o.supplier_address, "supplier_trn": o.supplier_trn,
        "supplier_email": getattr(o, "supplier_email", "") or "",
        "supplier_contact": getattr(o, "supplier_contact", "") or "",
        "supplier_phone": getattr(o, "supplier_phone", "") or "",
        "request_id": o.request_id, "plot_no": o.plot_no, "contact_person": o.contact_person,
        "mobile": o.mobile, "email": o.email, "job_scope": o.job_scope,
        "project_location": o.project_location, "discount_pct": o.discount_pct,
        "round_off": lpo_round_off(o), "total": lpo_total(o),
        "tax_pct": o.tax_pct, "notes": o.notes, "terms_text": o.terms_text, "status": o.status,
        "cancel_reason": getattr(o, "cancel_reason", "") or "",
        "cancelled_on": o.cancelled_at.strftime("%d/%m/%Y") if getattr(o, "cancelled_at", None) else "",
        "combined": bool(getattr(o, "combined", False)),
        "under_review": bool(getattr(o, "under_review", None)) and o.status != "cancelled",
        "approved_on": o.approved_at.strftime("%d/%m/%Y") if getattr(o, "approved_at", None) else "",
        "superseded_by": getattr(o, "superseded_by", "") or "",
        # Rental LPO: rental_set = what was ticked by hand (None = by itself); rental = what it is now
        "rental_set": getattr(o, "rental", None), "rental": _lpo_is_rental(o),
        "open_lpo": lpo_open(o),
        "lines": [{"id": l.id, "item_id": l.item_id, "description": l.description,
                   "description2": l.description2, "qty": l.qty, "unit": l.unit,
                   "rate": l.rate, "tax_pct": l.tax_pct, "cost_to": getattr(l, "cost_to", "") or "",
                   "service": getattr(l, "service", None), "bold": bool(getattr(l, "bold", False)), "style": getattr(l, "style", "") or "", "description_fmt": getattr(l, "description_fmt", "") or "",
                   "service_now": _is_service_line(l)} for l in o.lines],
    }


def _lpo_is_rental(o, sups=None):
    import purchasing as _pu
    if getattr(o, "rental", None) is not None:
        return bool(o.rental)
    if sups is None:
        from sqlalchemy.orm import object_session
        db = object_session(o)
        if db is None:
            return False
        sups = _pu.rental_suppliers(db)
    return _pu.is_rental_lpo(o, sups)


def _is_service_line(l):
    import purchasing as _pu
    return _pu.is_service(l, getattr(l, "item", None))


def _cost_to(payload, l):
    """Combined LPO only: who pays for this line - "STORE" or a site code. Off: nothing."""
    if not getattr(payload, "combined", False):
        return ""
    v = (getattr(l, "cost_to", "") or "").strip()
    return "STORE" if v.lower() in ("store", "central store") else v[:40]


def _check_combined(payload):
    if getattr(payload, "combined", False):
        missing = [(l.description or "").strip() or "a line" for l in payload.lines
                   if ((l.description or "").strip() or l.item_id) and not (l.cost_to or "").strip()]
        if missing:
            raise HTTPException(status_code=400, detail="Combined LPO: say which site (or Store) pays for "
                                + ", ".join(missing[:3]) + (" ..." if len(missing) > 3 else ""))


@app.post("/store/purchase/orders")
def create_purchase_order(payload: schemas.PurchaseOrderIn, db: Session = Depends(get_db),
                           user: models.User = Depends(require_screen("approvals"))):
    """Raise an order. From an approved request, or on its own."""
    if not (payload.supplier_name or "").strip():
        raise HTTPException(status_code=400, detail="Enter the supplier.")
    if not payload.lines:
        raise HTTPException(status_code=400, detail="An order needs at least one line.")
    _check_combined(payload)
    round_off = check_round_off(payload.round_off)

    # Contact Person and Mobile on the order are OURS - the man on site
    # the supplier should call. Passing them in here wrote them onto the
    # supplier's record, so his own contact was overwritten with ours
    # and the vendor block named the wrong person.
    supplier = _find_or_create_supplier(db, payload.supplier_name)
    _refuse_deleted_supplier(supplier)
    # Anything typed here that the supplier record did not have is kept,
    # so the next order for the same trader needs none of it.
    sup_changed = _supplier_from_lpo(db, supplier, payload)
    n, ref = _lpo_number(db, payload.ref)
    o = models.PurchaseOrder(
        po_no=n, ref=ref,
        order_date=payload.order_date or _dubai_today(),
        terms=payload.terms or "Due on Receipt",
        delivery_date=payload.delivery_date,
        delivery_note=(payload.delivery_note or "").strip()[:120],
        supplier_ref=payload.supplier_ref or "",
        supplier_id=supplier.id if supplier else None,
        supplier_name=(supplier.name if supplier else payload.supplier_name).strip(),
        supplier_address=(payload.supplier_address or (getattr(supplier, "address", "") if supplier else "") or ""),
        supplier_trn=(payload.supplier_trn or (supplier.trn if supplier else "") or ""),
        supplier_email=(payload.supplier_email or (supplier.email if supplier else "") or ""),
        supplier_contact=(payload.supplier_contact
                          or (supplier.contact_person if supplier else "") or ""),
        supplier_phone=(payload.supplier_phone or (supplier.phone if supplier else "") or ""),
        request_id=payload.request_id,
        plot_no=payload.plot_no or "", contact_person=payload.contact_person or "",
        mobile=payload.mobile or "", email=payload.email or "purchase@infinia.ae",
        job_scope=payload.job_scope or "", project_location=payload.project_location or "",
        discount_pct=payload.discount_pct or 0.0,
        round_off=round_off,
        notes=payload.notes or "",
        terms_text=(payload.terms_text or DEFAULT_LPO_TERMS),
        combined=bool(payload.combined),
        rental=getattr(payload, "rental", None),
        open_lpo=bool(getattr(payload, "open_lpo", None)) or None,
        under_review=True,                    # until the purchaser marks it approved (27/11/2026)
        created_by=user.id,
    )
    db.add(o)
    db.flush()
    for l in payload.lines:
        if not (l.description or "").strip() and not l.item_id:
            continue
        db.add(models.PurchaseOrderLine(
            order_id=o.id, item_id=l.item_id, description=(l.description or "").strip(),
            description2=(l.description2 or "").strip(), qty=l.qty or 0, unit=l.unit or "",
            rate=l.rate or 0, tax_pct=l.tax_pct if l.tax_pct is not None else 5.0,
            cost_to=_cost_to(payload, l), service=getattr(l, "service", None), bold=bool(getattr(l, "bold", False)), style=_lpo_style_in(getattr(l, "style", "")), description_fmt=_lpo_fmt_in(getattr(l, "description_fmt", ""), l.description)))
    db.flush()
    new_items = []
    _lpo_lines_to_materials(db, o, new_items)
    # Raising the order IS placing it. The request lines it came from are
    # marked ordered against this supplier, so the request moves on and
    # the keeper sees it on Order Follow-up - rather than the office
    # having to say "ordered" a second time somewhere else.
    placed = []
    if payload.request_line_ids:
        lines = (db.query(models.MaterialRequestLine)
                   .filter(models.MaterialRequestLine.id.in_(payload.request_line_ids)).all())
        refused = [l for l in lines if (l.status or "pending") == "rejected"
                   or (l.request and (l.request.status or "") in ("rejected", "cancelled"))]
        if refused:
            db.rollback()
            raise HTTPException(status_code=400,
                detail="The office rejected " + ", ".join((l.item.name if l.item else l.description) for l in refused[:3])
                       + " - take it off the order, or approve it again first.")
        for l in lines:
            l.supplier_id = supplier.id if supplier else None
            l.status = "approved"
            placed.append(l)
        o.request_line_ids = "," + ",".join(str(l.id) for l in lines) + "," if lines else ""
        for mr in {l.request for l in lines if l.request}:
            if payload.delivery_date:
                mr.expected_on = payload.delivery_date
            if mr.status in ("pending", "approved"):
                mr.status = "ordered"
            sup_ids = {x.supplier_id for x in mr.lines if (x.status or "") != "rejected"}
            mr.supplier_id = supplier.id if (supplier and sup_ids == {supplier.id}) else None
    # What the LPO orders beyond the requests it was raised from (all of it, when it was raised straight away)
    # is still chased and booked in when it comes: a request of its own per site, already ordered from this
    # supplier, on Order follow-up and Material arrived like every other order.
    # A revision (IC/LPO/20260150R1) takes over the order it replaces - its requests and what came on it - and
    # the older one is cancelled everywhere.
    import purchasing as _pu
    replaced = _pu.apply_revision(db, o, user)
    if replaced:
        # a revision of an order that was already approved stays approved (27/11/2026): the store has been chasing
        # it for days and keeps seeing the supplier; only a revision of one still under review waits with it
        olds = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.ref.in_(replaced)).order_by(models.PurchaseOrder.id).all()
        if olds and not any(getattr(x, "under_review", None) for x in olds):
            o.under_review, o.approved_at, o.approved_by = False, olds[-1].approved_at, olds[-1].approved_by
    _track_lpo(db, o, user, creating=not replaced)
    db.commit()
    db.refresh(o)
    log_action(db, user.id, "create_lpo",
               f"{o.ref} to {o.supplier_name} ({len(o.lines)} line(s))"
               + (f"; replaces {', '.join(replaced)} (cancelled - superseded)" if replaced else "")
               + (f", round off {round_off:+.2f}, total AED {lpo_total(o):,.2f}" if round_off else "")
               + (f", {len(placed)} request line(s) marked ordered" if placed else "")
               + (f"; supplier list updated: {', '.join(sup_changed)}" if sup_changed else "")
               + (f"; added to the material list: {', '.join(new_items)}" if new_items else ""))
    return {**_lpo_dict(o), "supplier_updated": sup_changed, "materials_added": new_items}


def _lpo_site_key(o, l=None):
    """Where a line of this LPO is for: its own 'cost to' on a combined LPO, else the LPO's project location -
    a site on the list, or the store."""
    text = ((getattr(l, "cost_to", "") or "") if (l is not None and getattr(o, "combined", False)) else "") or (o.project_location or "")
    if text.strip().upper() in ("STORE", "CENTRAL STORE", ""):
        return "STORE"
    codes = {x.lower(): x for (x,) in object_session(o).query(models.Site.code).all() if x}
    toks = [t.strip() for t in re.split(r"[,/;&]+|\s+", text) if t.strip()]
    for tok in toks:
        if tok.lower() in codes:
            return codes[tok.lower()]
    # not on the site list yet (a site is often ordered for before it is added): as typed, like a delivery to it
    return toks[0][:40] if len(toks) == 1 else "STORE"


def _lpo_tracked_requests(db, o):
    """The requests this LPO made for itself (and, for older LPOs, the store top-up it made)."""
    rs = db.query(models.MaterialRequest).filter(models.MaterialRequest.lpo_id == o.id).all()
    if not rs and o.request_id:
        mr = db.get(models.MaterialRequest, o.request_id)
        if mr and (mr.notes or "").startswith("Stock for the store, ordered on"):
            mr.lpo_id = o.id
            rs = [mr]
    return rs


def _settle_status(mr):
    live = [x for x in mr.lines if (x.status or "pending") != "rejected"]
    got = any((x.qty_received or 0) > 0 for x in mr.lines)
    if not live:
        mr.status = "delivered" if got else "closed"
    elif all((x.qty_received or 0) >= (x.qty_requested or 0) - 1e-9 for x in live):
        mr.status = "delivered"
    elif got:
        mr.status = "partial"
    else:
        mr.status = "ordered"
    mr.closed_on = _dubai_today() if mr.status in ("delivered", "closed") else None


def _track_lpo(db, o, user, creating=False):
    """Keep the LPO's own requests in step with it: one per site, a line per material it orders that no site
    request covers - added, changed and taken off as the LPO is raised and edited. What already arrived stays."""
    db.flush()
    covered = set()
    ticked = []
    ids = [int(x) for x in (o.request_line_ids or "").split(",") if x.strip().isdigit()]
    if ids:
        ticked = db.query(models.MaterialRequestLine).filter(models.MaterialRequestLine.id.in_(ids)).all()
        covered = {l.item_id for l in ticked if l.item_id}
    elif o.request_id:
        mr0 = db.get(models.MaterialRequest, o.request_id)
        if mr0 and not (mr0.notes or "").startswith("Stock for the store, ordered on") and mr0.lpo_id != o.id:
            covered = {l.item_id for l in mr0.lines if l.item_id}
    if not creating and not ids and not _lpo_tracked_requests(db, o) and o.supplier_id:
        # an LPO raised before the request lines were kept with it: what a site asked for from this supplier is
        # that site's request - not to be made a second time
        covered |= {l.item_id for l in db.query(models.MaterialRequestLine).join(models.MaterialRequest)
                    .filter(models.MaterialRequestLine.supplier_id == o.supplier_id, models.MaterialRequest.lpo_id.is_(None),
                            models.MaterialRequest.status.in_(["approved", "ordered", "partial", "delivered"])).all() if l.item_id}
    want = {}                                   # site -> {item_id: [qty, description, unit]}
    import purchasing as _pu
    def _ticked_for(l):
        # the site's request line it was raised from, ordered under the supplier's own name ('Black Sand' asked,
        # 'Black Sand 3M3' ordered): that request is followed - no second request is made for it
        it = l.item
        return any(_pu._fits(l, it, t, t.item) or any(_pu._words_in(x, y) for x in (t.description or "", t.item.name if t.item else "") if x
                                                     for y in (l.description or "", it.name if it else "") if y) for t in ticked)
    for l in o.lines:
        if not l.item_id or (l.qty or 0) <= 0 or l.item_id in covered or (ticked and _ticked_for(l)):
            continue
        w = want.setdefault(_lpo_site_key(o, l), {}).setdefault(l.item_id, [0.0, (l.description or "").strip(), l.unit or ""])
        w[0] += float(l.qty or 0)
    have = {mr.site: mr for mr in _lpo_tracked_requests(db, o) if mr.status != "closed" or any((x.qty_received or 0) > 0 for x in mr.lines)}
    for site in set(want) | set(have):
        mr = have.get(site)
        items = want.get(site, {})
        if mr is None:
            if not items:
                continue
            mr = models.MaterialRequest(
                ref=_next_mr_ref(db), site=site, lpo_id=o.id,
                requested_by=((user.full_name or user.username or "").strip() if user else ""),
                urgency="normal", status="ordered", requested_on=o.order_date or _dubai_today(),
                needed_by=o.delivery_date, expected_on=o.delivery_date, supplier_id=o.supplier_id,
                notes=(f"Stock for the store, ordered on {o.ref}" if site == "STORE" else f"Ordered direct on {o.ref}"),
                created_by=user.id if user else None)
            db.add(mr); db.flush()
        mr.supplier_id, mr.expected_on = o.supplier_id, o.delivery_date or mr.expected_on
        by_item = {x.item_id: x for x in mr.lines}
        for item_id, (qty, desc, unit) in items.items():
            x = by_item.get(item_id)
            if x is None:
                it = db.get(models.StoreItem, item_id)
                db.add(models.MaterialRequestLine(
                    request_id=mr.id, item_id=item_id, description=desc or (it.name if it else ""),
                    qty_requested=qty, qty_approved=qty, unit=unit or (it.unit if it else "pcs"),
                    status="approved", supplier_id=o.supplier_id,
                    purpose=(f"Store stock - {o.ref}" if site == "STORE" else f"Direct order - {o.ref}")))
            else:
                q = max(qty, float(x.qty_received or 0))
                x.qty_requested = x.qty_approved = q
                x.status, x.supplier_id = "approved", o.supplier_id
                x.description = desc or x.description
        for x in list(mr.lines):
            if x.item_id in items:
                continue
            if (x.qty_received or 0) > 0:           # taken off the LPO after some came: what came is what was had
                x.qty_requested = x.qty_approved = x.qty_received
            else:
                mr.lines.remove(x); db.delete(x)
        db.flush(); db.expire(mr, ["lines"])
        if not mr.lines:
            mr.status, mr.closed_on = "closed", _dubai_today()
            mr.office_remark = f"{o.ref} no longer orders anything for {'the store' if site == 'STORE' else site}"
        else:
            _settle_status(mr)


def _lpo_snap(o):
    """What an LPO says, for telling accounts what an edit changed."""
    lines = [{"desc": " - ".join(x for x in ((l.description or "").strip(), (l.description2 or "").strip()) if x) or "(no description)",
              "qty": round(l.qty or 0, 3), "unit": l.unit or "", "rate": round(l.rate or 0, 2), "tax": round(l.tax_pct or 0, 2),
              "to": (getattr(l, "cost_to", "") or "") if getattr(o, "combined", False) else ""}
             for l in o.lines]
    return {"supplier": o.supplier_name or "", "date": o.order_date.strftime("%d/%m/%Y") if o.order_date else "",
            "delivery": o.delivery_date.strftime("%d/%m/%Y") if o.delivery_date else (getattr(o, "delivery_note", "") or ""),
            "discount": round(o.discount_pct or 0, 2), "supplier_ref": o.supplier_ref or "", "site": o.project_location or "",
            "terms": o.terms or "", "lines": lines,
            "round_off": lpo_round_off(o), "total": lpo_total(o),   # 24/11/2026: the real total - a rate of 5.0389 rounded to 5.04 here gave 22,113.00 for 22,111.27
            "combined": bool(getattr(o, "combined", False)), "rental": getattr(o, "rental", None), "open_lpo": lpo_open(o)}


def _to_word(v):
    v = (v or "").strip()
    return "-" if not v else ("Store" if v.upper() == "STORE" else v)


def lpo_split(o, with_ro=False):
    """Combined LPO: [(cost_to, net, vat)] - each line's share, discount applied. [] for an ordinary LPO.
    with_ro: [(cost_to, net, vat, round_off)] - the order's round off shared over the sites in proportion to
    each one's amount incl. VAT, the parts adding up to it exactly (the largest share takes the odd fils)."""
    if not getattr(o, "combined", False):
        return []
    disc, acc = float(o.discount_pct or 0), {}
    for l in o.lines:
        k = (getattr(l, "cost_to", "") or "").strip() or "?"
        net = lpo_amt(o, l) * (1 - disc / 100.0)
        a = acc.setdefault(k, [0.0, 0.0]); a[0] += net; a[1] += net * float(l.tax_pct or 0) / 100.0
    out = [(k, round(v[0], 2), round(v[1], 2)) for k, v in sorted(acc.items(), key=lambda kv: (kv[0] != "STORE", kv[0]))]
    if not with_ro:
        return out
    parts = split_round_off(lpo_round_off(o), [n_ + v_ for _, n_, v_ in out])
    return [(k, n_, v_, p) for (k, n_, v_), p in zip(out, parts)]


def _lpo_changes(a, b):
    """Before -> after, said the way accounts read it: 'Line 2 Ledger 2.0M: qty 50 -> 40'."""
    out = []
    n = lambda v: f"{v:g}" if isinstance(v, (int, float)) else str(v)
    m = lambda v: f"{v:,.2f}"
    for k, lab in (("supplier", "Supplier"), ("date", "LPO date"), ("delivery", "Delivery"), ("supplier_ref", "Supplier's quote ref"),
                   ("site", "Project location"), ("terms", "Payment terms")):
        if (a[k] or "") != (b[k] or ""):
            out.append(f"{lab}: {a[k] or '-'} -> {b[k] or '-'}")
    if a["discount"] != b["discount"]:
        out.append(f"Discount: {n(a['discount'])}% -> {n(b['discount'])}%")
    if bool(a.get("open_lpo")) != bool(b.get("open_lpo")):
        out.append("Open LPO (amounts 0): " + ("yes" if b.get("open_lpo") else "no") + " (was " + ("yes" if a.get("open_lpo") else "no") + ")")
    if (a.get("round_off") or 0) != (b.get("round_off") or 0):
        ro = lambda v: f"{v:+.2f}" if v else "none"
        out.append(f"Round off: {ro(a.get('round_off') or 0)} -> {ro(b.get('round_off') or 0)}")
    if a.get("combined") != b.get("combined"):
        out.append("Made a combined LPO (items for different sites)" if b.get("combined") else "No longer a combined LPO")
    left = list(enumerate(a["lines"], 1))
    used = set()
    for j, lb in enumerate(b["lines"], 1):
        hit = next((i for i, la in left if i not in used and la["desc"].lower() == lb["desc"].lower()), None)
        if hit is None:
            hit = next((i for i, la in left if i not in used and i == j and not any(lb2["desc"].lower() == la["desc"].lower() for lb2 in b["lines"])), None)
        if hit is None:
            out.append(f"Added line {j}: {lb['desc']} - {n(lb['qty'])} {lb['unit']} @ {m(lb['rate'])}" + (f" (VAT {n(lb['tax'])}%)" if lb["tax"] != 5 else ""))
            continue
        used.add(hit)
        la = a["lines"][hit - 1]
        bits = []
        if la["desc"] != lb["desc"]:
            bits.append(f'description "{la["desc"]}" -> "{lb["desc"]}"')
        if la["qty"] != lb["qty"] or la["unit"] != lb["unit"]:
            bits.append(f"qty {n(la['qty'])} {la['unit']} -> {n(lb['qty'])} {lb['unit']}".replace("  ", " "))
        if la["rate"] != lb["rate"]:
            bits.append(f"rate {m(la['rate'])} -> {m(lb['rate'])}")
        if la["tax"] != lb["tax"]:
            bits.append(f"VAT {n(la['tax'])}% -> {n(lb['tax'])}%")
        if la.get("to", "") != lb.get("to", "") and (la.get("to") or lb.get("to")):
            bits.append(f"cost to {_to_word(la.get('to'))} -> {_to_word(lb.get('to'))}")
        if bits:
            out.append(f"Line {j} {lb['desc']}: " + ", ".join(bits))
    for i, la in left:
        if i not in used:
            out.append(f"Removed: {la['desc']} - {n(la['qty'])} {la['unit']} @ {m(la['rate'])}")
    if out or a["total"] != b["total"]:
        if a["total"] != b["total"]:
            out.append(f"Total incl. VAT: AED {m(a['total'])} -> AED {m(b['total'])}")
    return out


def _tell_accounts(db, o, kind, changes, zoho, user):
    """Accounts hear of every edit and every cancel of an LPO: what changed, and whether Zoho was kept in step."""
    try:
        import pozoho
        pozoho.add_note(db, o, kind, changes, zoho, (user.full_name or user.username) if user else "")
    except Exception as e:
        print("lpo note:", e)


@app.put("/store/purchase/orders/{order_id}")
def update_purchase_order(order_id: int, payload: schemas.PurchaseOrderIn, db: Session = Depends(get_db),
                           user: models.User = Depends(require_screen("approvals"))):
    """Correct an order already raised - a line missed, a rate wrong, a
    save made before it was ready. The number and the date first raised
    stay put; everything else is replaced, the way editing a document
    replaces its own content rather than starting a new one.

    A cancelled order keeps the paper it was cancelled with - reissue by
    raising a fresh one instead."""
    o = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == order_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    if o.status == "cancelled":
        raise HTTPException(status_code=400, detail="This order is cancelled - raise a new one instead.")
    if not (payload.supplier_name or "").strip():
        raise HTTPException(status_code=400, detail="Enter the supplier.")
    if not payload.lines:
        raise HTTPException(status_code=400, detail="An order needs at least one line.")
    _check_combined(payload)
    # Not sent (an older screen): the round off already on the order stays.
    round_off = lpo_round_off(o) if payload.round_off is None else check_round_off(payload.round_off)
    _lpo_amt = lambda lines: round(sum((l.qty or 0) * (l.rate or 0) for l in lines), 2)
    amount_was = _lpo_amt(o.lines)
    before = _lpo_snap(o)
    items_before = {l.item_id for l in o.lines if l.item_id}
    order_before = [l.item_id for l in o.lines if l.item_id]          # in the LPO's own order, for a line renamed in place

    supplier = _find_or_create_supplier(db, payload.supplier_name)
    if not (supplier is not None and supplier.id == o.supplier_id):    # the order's own supplier stays, deleted or not
        _refuse_deleted_supplier(supplier)
    sup_changed = _supplier_from_lpo(db, supplier, payload)

    o.po_no, o.ref = _lpo_number(db, payload.ref, current=o)
    o.order_date = payload.order_date or o.order_date
    o.terms = payload.terms or "Due on Receipt"
    o.delivery_date = payload.delivery_date
    o.delivery_note = (payload.delivery_note or "").strip()[:120]
    o.supplier_ref = payload.supplier_ref or ""
    o.supplier_id = supplier.id if supplier else None
    o.supplier_name = (supplier.name if supplier else payload.supplier_name).strip()
    o.supplier_address = payload.supplier_address or ""
    o.supplier_trn = payload.supplier_trn or ""
    o.supplier_email = payload.supplier_email or ""
    o.supplier_contact = payload.supplier_contact or ""
    o.supplier_phone = payload.supplier_phone or ""
    o.plot_no = payload.plot_no or ""
    o.contact_person = payload.contact_person or ""
    o.mobile = payload.mobile or ""
    o.email = payload.email or "purchase@infinia.ae"
    o.job_scope = payload.job_scope or ""
    o.project_location = payload.project_location or ""
    o.discount_pct = payload.discount_pct or 0.0
    o.round_off = round_off
    o.notes = payload.notes or ""
    o.terms_text = payload.terms_text or DEFAULT_LPO_TERMS
    o.combined = bool(payload.combined)
    o.rental = getattr(payload, "rental", None)
    if getattr(payload, "open_lpo", None) is not None:
        o.open_lpo = bool(payload.open_lpo) or None

    # Lines are replaced wholesale rather than matched and patched - the
    # same as any other document correction, and simpler than reconciling
    # which of them the person meant to keep, change or drop.
    for l in list(o.lines):
        db.delete(l)
    db.flush()
    for l in payload.lines:
        if not (l.description or "").strip() and not l.item_id:
            continue
        db.add(models.PurchaseOrderLine(
            order_id=o.id, item_id=l.item_id, description=(l.description or "").strip(),
            description2=(l.description2 or "").strip(), qty=l.qty or 0, unit=l.unit or "",
            rate=l.rate or 0, tax_pct=l.tax_pct if l.tax_pct is not None else 5.0,
            cost_to=_cost_to(payload, l), service=getattr(l, "service", None), bold=bool(getattr(l, "bold", False)), style=_lpo_style_in(getattr(l, "style", "")), description_fmt=_lpo_fmt_in(getattr(l, "description_fmt", ""), l.description)))
    db.flush()
    db.expire(o, ["lines"])          # the collection still held the lines just deleted
    new_items = []
    _lpo_lines_to_materials(db, o, new_items)
    db.flush(); db.expire(o, ["lines"])
    # The requests follow the edit: a site's material taken off the LPO goes back to waiting to be ordered;
    # what the LPO orders for itself is kept in step (added, changed, taken off).
    on_lpo = {l.item_id for l in o.lines if l.item_id}
    ids = [int(x) for x in (o.request_line_ids or "").split(",") if x.strip().isdigit()]
    if ids:
        # A site's material counts as taken off only when this edit took its material off the LPO - not when the
        # LPO orders it under another name ('Black Sand' asked, 'Black Sand 3M3' ordered): that released MR-0065
        # back to 'to order' on every edit of IC/LPO/20260172 (2 Nov 2026).
        import purchasing as _pu0
        fits = lambda l: any(_pu0._fits(x, x.item, l, l.item) for x in o.lines)
        gone = [l for l in db.query(models.MaterialRequestLine).filter(models.MaterialRequestLine.id.in_(ids)).all()
                if l.item_id not in on_lpo and l.item_id in items_before and not fits(l)
                and (l.qty_received or 0) <= 0 and (l.status or "pending") != "rejected"]
        if gone:
            # Renamed, not taken off (11 Nov 2026, IC/LPO/20260199: MR-0109's '2" U PVC CLASS E PIPE' renamed to the
            # supplier's 'PVC Pipe 2"X 6mtr Grey H/P Cosmoplast' went back to 'LPO not raised'): a material that
            # came onto the LPO in this edit takes the place of the one that left it, in the LPO's order - the
            # request line follows it as that material; only what has no new line in its place is taken off.
            fresh = [i for i in dict.fromkeys(l.item_id for l in o.lines if l.item_id)
                     if i not in items_before and not any(r.item_id == i for r in db.query(models.MaterialRequestLine)
                                                           .filter(models.MaterialRequestLine.id.in_(ids)).all())]
            pos = {i: k for k, i in enumerate(order_before)}
            renamed = []
            for g in sorted(gone, key=lambda g: pos.get(g.item_id, 999)):
                if not fresh:
                    break
                ni = fresh.pop(0)
                nl = next((x for x in o.lines if x.item_id == ni), None)
                asked = ((g.description or "").strip() or (g.item.name if g.item else "") or (g.asked_name or "")).strip()
                g.item_id = ni
                g.description = ((nl.description if nl else "") or "").strip() or g.description
                g.notes = ((g.notes or "") + ("; " if g.notes else "") + f"Asked as '{asked}', ordered as '{g.description}' on {o.ref}")[:500]
                renamed.append(g)
            gone = [g for g in gone if g not in renamed]
        if gone:
            _settle_request_lines(db, o, gone, False, "")
            keep = [i for i in ids if i not in {g.id for g in gone}]
            o.request_line_ids = ("," + ",".join(map(str, keep)) + ",") if keep else ""
    import purchasing as _pu
    replaced = _pu.apply_revision(db, o, user)      # renumbered to a revision (R1): the older order is replaced
    _track_lpo(db, o, user)
    _pu.rekey_receipts(db, o)                       # what came against it finds its (rewritten) line again
    changes = _lpo_changes(before, _lpo_snap(o))
    if replaced:
        changes.append(f"Replaces {', '.join(replaced)} (cancelled - superseded)")
    zoho = ""
    if changes and (o.zoho_status or "") in ("sent", "changed"):
        # Already a purchase order in Zoho: updated there to match; if Zoho refuses, flagged for accounts.
        import pozoho
        zoho = pozoho.zoho_edit(db, o)
    if changes:
        _tell_accounts(db, o, "edit", changes, zoho, user)
    db.commit()
    db.refresh(o)
    log_action(db, user.id, "edit_lpo", f"{o.ref} to {o.supplier_name} ({len(o.lines)} line(s)), "
               f"amount before tax {amount_was:,.2f} -> {_lpo_amt(o.lines):,.2f}"
               + (f"; changed: {'; '.join(changes)}" if changes else "; nothing changed")
               + ((f"; Rental: {'ticked' if o.rental else 'unticked' if o.rental is False else 'by the supplier'}")
                  if before.get("rental") != o.rental else "")
               + (f"; {zoho}" if zoho else "")
               + (f"; supplier list updated: {', '.join(sup_changed)}" if sup_changed else "")
               + (f"; added to the material list: {', '.join(new_items)}" if new_items else ""))
    return {**_lpo_dict(o), "supplier_updated": sup_changed, "materials_added": new_items}


@app.post("/store/purchase/orders/{order_id}/approve")
def approve_purchase_order(order_id: int, payload: dict = Body(default={}), db: Session = Depends(get_db),
                            user: models.User = Depends(require_screen("approvals"))):
    """Under review -> approved (27/11/2026). The approval itself is given outside the portal (WhatsApp); the
    purchaser records it here, and only now is the store told the material is ordered and from whom.
    {"undo": true} puts it back under review (pressed by mistake) - not once anything has come on it."""
    o = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == order_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    if o.status == "cancelled":
        raise HTTPException(status_code=400, detail=f"{o.ref} is cancelled.")
    undo = bool((payload or {}).get("undo"))
    was = bool(getattr(o, "under_review", None))
    if undo:
        if was:
            return {**_lpo_dict(o), "detail": f"{o.ref} is under review."}
        import purchasing as _pu0
        _ids0 = _pu0._ids(o.request_line_ids)
        came = (db.query(models.LpoReceipt).filter(models.LpoReceipt.order_id == o.id).first() is not None
                or (bool(_ids0) and db.query(models.MaterialRequestLine).filter(models.MaterialRequestLine.id.in_(_ids0),
                                                                              models.MaterialRequestLine.qty_received > 0).first() is not None))
        if came:
            raise HTTPException(status_code=400, detail=f"Material has already come on {o.ref} - it stays approved.")
        if o.bill_no or (o.zoho_status or "") in ("sent", "changed", "sending"):
            raise HTTPException(status_code=400, detail=f"{o.ref} already has its bill or is in Zoho - it stays approved.")
        o.under_review, o.approved_at, o.approved_by = True, None, None
    else:
        if not was:
            return {**_lpo_dict(o), "detail": f"{o.ref} was already approved."}
        o.under_review, o.approved_at, o.approved_by = False, datetime.now(timezone.utc), user.id
    # the requests behind it are touched, so the store's notification ("ordered, from ...") is today's
    import purchasing as _pu
    ids = _pu._ids(o.request_line_ids)
    reqs = {l.request for l in db.query(models.MaterialRequestLine).filter(models.MaterialRequestLine.id.in_(ids)).all()} if ids else set()
    reqs |= set(db.query(models.MaterialRequest).filter(models.MaterialRequest.lpo_id == o.id).all())
    for mr in reqs:
        if mr is not None:
            mr.updated_at = datetime.now(timezone.utc)
    # marking it approved is not a correction: the register's "edited" mark (any change stamps it) stays as it was
    from sqlalchemy.orm.attributes import flag_modified as _keep
    _keep(o, "updated_at")
    db.commit()
    db.refresh(o)
    log_action(db, user.id, "approve_lpo", f"{o.ref} ({o.supplier_name}) - " + ("put back under review" if undo else "marked approved - the store is told"))
    return {**_lpo_dict(o), "detail": f"{o.ref} is back under review." if undo
            else f"{o.ref} approved - the store now sees it as ordered from {o.supplier_name}."}


@app.post("/store/purchase/orders/{order_id}/cancel")
def cancel_purchase_order(order_id: int, payload: dict = Body(default={}), db: Session = Depends(get_db),
                           user: models.User = Depends(require_screen("approvals"))):
    """Cancelled, never deleted - the number stays used and the paper
    that went out is still on the register, struck through, with the reason.
    In Zoho it is marked cancelled too; accounts are told either way."""
    o = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == order_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    if o.status == "cancelled":
        return {"ok": True, "detail": f"{o.ref} was already cancelled."}
    reason = " ".join(str((payload or {}).get("reason") or "").split())[:200]
    if not reason:
        raise HTTPException(status_code=400, detail="Say why it is cancelled - for example: site says the material is no longer needed.")
    not_needed = bool((payload or {}).get("not_needed"))
    zoho, freed = _cancel_lpo_core(db, o, reason, not_needed=not_needed, user=user)
    db.commit()
    what = ("request line(s) closed - not needed" if not_needed else "request line(s) back to waiting for an order")
    log_action(db, user.id, "cancel_lpo", f"{o.ref} ({o.supplier_name}) - {reason}"
               + (f" - {freed} {what}" if freed else "") + (f"; {zoho}" if zoho else ""))
    return {"ok": True, "zoho": zoho, "freed": freed,
            "detail": f"{o.ref} cancelled."
                      + ((f" {freed} material(s) taken off the request - no longer on Approvals or Order follow-up." if not_needed
                          else f" {freed} material(s) are back on the list waiting to be ordered.") if freed else "")
                      + (f" {zoho}." if zoho else "") + " Accounts have been told."}


def _cancel_lpo_core(db, o, reason, not_needed=False, user=None, release=True, superseded_by=None, call_zoho=True):
    """Cancel an LPO everywhere (nothing committed here): struck through with the reason; in Zoho too (or
    accounts told to do it); what it ordered for itself closes; the request lines it was for are taken off
    (not needed) or go back to waiting to be ordered. A revision's older order (superseded_by) hands its
    requests to the revision instead (release=False). Returns (what Zoho said, request lines freed)."""
    o.status = "cancelled"
    o.cancel_reason, o.cancelled_at, o.cancelled_by = reason, datetime.now(timezone.utc), (user.id if user else None)
    if superseded_by:
        o.superseded_by = superseded_by
    zoho = ""
    if (o.zoho_status or "") in ("sent", "changed"):
        if call_zoho:
            import pozoho
            zoho = pozoho.zoho_cancel(db, o)
        else:
            o.zoho_err = "Cancelled here - cancel the PO in Zoho too"
            zoho = "Not cancelled in Zoho from here - cancel the PO in Zoho by hand, then press Done"
    total = _lpo_snap(o)["total"]
    _tell_accounts(db, o, "cancel", [f"Cancelled - {reason}", f"Total was AED {total:,.2f}"], zoho, user)
    if not release:
        return zoho, 0
    # What the LPO ordered for itself (nobody's request) closes with it - it is not put back to be ordered.
    for mr in _lpo_tracked_requests(db, o):
        live = [x for x in mr.lines if (x.status or "pending") != "rejected" and (x.qty_received or 0) < (x.qty_requested or 0) - 1e-9]
        for x in live:
            if (x.qty_received or 0) > 0:
                x.qty_requested = x.qty_approved = x.qty_received
            else:
                x.status, x.reject_reason = "rejected", f"{o.ref} cancelled: {reason}"[:300]
        _settle_status(mr)
        mr.office_remark = ((mr.office_remark + " | ") if (mr.office_remark or "").strip() else "") + f"{o.ref} cancelled - {reason}"
    # The materials: no longer needed (the request closes - off Approvals and Order follow-up), or still
    # needed (back to waiting to be ordered from someone else).
    freed = _release_lpo_lines(db, o, not_needed=not_needed, why=reason)
    return zoho, freed


def _release_lpo_lines(db, o, not_needed=False, why=""):
    """A cancelled order gives its request lines back: still approved, no supplier, waiting to be ordered again
    (they were left 'ordered' from the cancelled supplier - off the to-order list, and a delivery could still be
    booked against them). A line already part-received, or also on another live order from the same supplier,
    is left as it is."""
    ids = [int(x) for x in (getattr(o, "request_line_ids", "") or "").split(",") if x.strip().isdigit()]
    if ids:
        # The lines this LPO was raised for - known for sure (LPOs raised from 29 Oct 2026)
        found = (db.query(models.MaterialRequestLine).filter(models.MaterialRequestLine.id.in_(ids)).all())
        found = [l for l in found if (l.qty_received or 0) <= 0 and (l.status or "pending") != "rejected"
                 and (not o.supplier_id or l.supplier_id in (o.supplier_id, None))]
        return _settle_request_lines(db, o, found, not_needed, why)
    if not o.supplier_id:
        return 0
    keys = {(l.item_id or 0, (l.description or "").strip().lower()) for l in o.lines}
    items = {k[0] for k in keys if k[0]}
    descs = {k[1] for k in keys if k[1]}
    others = (db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id != o.id,
                                                     models.PurchaseOrder.supplier_id == o.supplier_id,
                                                     models.PurchaseOrder.status != "cancelled").all())
    def covered(line):
        """Another live order from this supplier that could be the one this line is waiting on: one for the
        same request, or one not tied to any request (raised from several), with the same material."""
        for x in others:
            if x.request_id and x.request_id != line.request_id:
                continue
            for y in x.lines:
                if (line.item_id and y.item_id == line.item_id) or \
                   (not line.item_id and (y.description or "").strip().lower() == (line.description or "").strip().lower()):
                    return True
        return False
    q = db.query(models.MaterialRequestLine).join(models.MaterialRequest).filter(
        models.MaterialRequestLine.supplier_id == o.supplier_id,
        models.MaterialRequest.status.in_(["ordered", "partial", "approved"]))
    freed, touched = 0, set()
    import purchasing as _pu
    _items = {}
    def _it(i):
        if i and i not in _items:
            _items[i] = db.get(models.StoreItem, i)
        return _items.get(i)
    for l in q.all():
        mine = (o.request_id and l.request_id == o.request_id) or (l.item_id and l.item_id in items) or \
               (not l.item_id and (l.description or "").strip().lower() in descs)
        if not mine and l.request and l.request.requested_on and o.order_date \
                and o.order_date - timedelta(days=21) <= l.request.requested_on <= o.order_date + timedelta(days=1):
            # the same material by another name ('Cement 50KG cemex' on the LPO, 'Cement 50KG' on the request)
            mine = any(_pu._fits(y, _it(y.item_id), l, _it(l.item_id)) for y in o.lines)
        if not mine or (l.qty_received or 0) > 0:
            continue
        if covered(l):
            continue
        touched.add(l)
    return _settle_request_lines(db, o, list(touched), not_needed, why)


def _fix_lpo_0153(db):
    """IC/LPO/20260153 (Black sand + 3/4 aggregate, site said not needed) was cancelled on 29 Oct 2026 before a
    cancel could find the request it came from: MR-0038 stayed 'ordered' on Approvals and Order follow-up.
    Its lines from that supplier are taken off the request now, once."""
    key = "fix_lpo_0153_requests"
    if db.query(models.Setting).filter(models.Setting.key == key).first():
        return
    o = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.ref == "IC/LPO/20260153").first()
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.ref == "MR-0038").first()
    if o and mr and o.status == "cancelled" and o.supplier_id:
        lines = [l for l in mr.lines if l.supplier_id == o.supplier_id and (l.qty_received or 0) <= 0
                 and (l.status or "pending") != "rejected"]
        if lines:
            o.request_line_ids = "," + ",".join(str(l.id) for l in lines) + ","
            _settle_request_lines(db, o, lines, True, o.cancel_reason or "")
            print(f"{o.ref}: {len(lines)} line(s) of {mr.ref} taken off - not needed")
    put_setting(db, key, "done")
    db.commit()


def _settle_request_lines(db, o, lines, not_needed, why):
    """What a cancelled LPO does to the request lines it was for: taken off the request (not needed any more -
    shown as such, the request closes when nothing is left), or back to waiting to be ordered."""
    touched = set()
    for l in lines:
        l.supplier_id = None
        if not_needed:
            l.status = "rejected"
            l.reject_reason = (f"Not needed - {o.ref} cancelled" + (f": {why}" if why else ""))[:300]
        touched.add(l.request)
    for mr in [m for m in touched if m]:
        live = [x for x in mr.lines if (x.status or "pending") != "rejected"]
        got = any((x.qty_received or 0) > 0 for x in mr.lines)
        if not live:
            # nothing left to come: closed, said why - off Approvals and Order follow-up
            mr.status = "delivered" if got else "closed"
            mr.closed_on = _dubai_today()
            note = f"{o.ref} cancelled" + (f" - {why}" if why else "")
            mr.office_remark = ((mr.office_remark + " | ") if (mr.office_remark or "").strip() else "") + note
        elif mr.status == "ordered" and not any(x.supplier_id for x in live):
            mr.status = "approved"
        sup_ids = {x.supplier_id for x in live}
        mr.supplier_id = next(iter(sup_ids)) if len(sup_ids) == 1 and None not in sup_ids else None
    return len(lines)


def db_session_site(code):
    """The site record behind an order's project location, if there is
    one - orders can name a location that was never added as a site."""
    from database import SessionLocal
    s = SessionLocal()
    try:
        return s.query(models.Site).filter(func.lower(models.Site.code) == code.lower()).first()
    except Exception:
        return None
    finally:
        s.close()


def lpo_print_lines(o):
    """The lines as the supplier's copy shows them (27/11/2026). On a combined LPO the same material for several
    sites is kept as one line per site - that is what tells accounts and the store whose it is - but the supplier
    is ordering one thing: lines alike in everything he sees (material, description, unit, rate, tax, look) print
    as ONE line with the quantities added. Nothing stored changes; an ordinary LPO prints line for line as before."""
    from types import SimpleNamespace as _NS
    keys = ("id", "item_id", "description", "description2", "qty", "unit", "rate", "tax_pct", "cost_to", "service",
            "bold", "style", "description_fmt")
    rows = [_NS(**{k: getattr(l, k, None) for k in keys}) for l in o.lines]
    if not getattr(o, "combined", False):
        return rows
    norm = lambda t: " ".join(str(t or "").split()).lower()
    out, seen = [], {}
    for r in rows:
        k = (r.item_id or 0, norm(r.description), norm(r.description2), norm(r.unit), round(float(r.rate or 0), 6),
             round(float(r.tax_pct or 0), 4), bool(r.service) if r.service is not None else None,
             bool(r.bold), norm(r.style), norm(r.description_fmt))
        if k in seen:
            seen[k].qty = float(seen[k].qty or 0) + float(r.qty or 0)
        else:
            seen[k] = r
            out.append(r)
    return out


def _lpo_for_print(o):
    d = _lpo_dict(o)
    d["lines"] = [{"id": l.id, "item_id": l.item_id, "description": l.description, "description2": l.description2,
                   "qty": l.qty, "unit": l.unit, "rate": l.rate, "tax_pct": l.tax_pct, "cost_to": "",
                   "service": l.service, "bold": bool(l.bold), "style": l.style or "", "description_fmt": l.description_fmt or "",
                   "service_now": _is_service_line(l)} for l in lpo_print_lines(o)] if d.get("combined") else d["lines"]
    d["sig_at"] = o.created_at or datetime.utcnow()      # signed with the signature in force when it was made
    # The supplier's own contact details, from his record, so the order
    # says who to chase without anyone typing it again.
    sup = o.supplier
    d["supplier_email"] = (getattr(o, "supplier_email", "") or (sup.email if sup else "") or "")
    d["supplier_contact"] = (getattr(o, "supplier_contact", "")
                             or (sup.contact_person if sup else "") or "")
    d["supplier_mobile"] = (getattr(o, "supplier_phone", "") or (sup.phone if sup else "") or "")
    # Where to deliver, from the site record (every site's, on an order for two or more).
    site = None
    if o.project_location:
        code = o.project_location.split(",")[0].strip()
        site = db_session_site(code)
    d["site_address"] = lpo_address_text(o)
    d["plot_no"] = lpo_plot_text(o)
    d["project_location"] = lpo_location_text(o)
    d["site_map"] = (site.map_url if site else "") or ""
    d["date_text"] = o.order_date.strftime("%d/%m/%Y") if o.order_date else ""
    d["delivery_text"] = lpo_delivery_text(o)
    return d


# Under /export/, a prefix nginx already forwards. A new /view/ prefix
# fell through to the frontend, so clicking an order number loaded the
# app again instead of the order - the fourth time an invented prefix
# has cost a round trip.
@app.get("/export/purchase/{order_id}/view")
def view_purchase_order(order_id: int, token: str, db: Session = Depends(get_db)):
    """The order on screen, in its own tab, with the two downloads above
    it - so opening an LPO shows it rather than dropping a file in
    Downloads every time somebody checks a number."""
    user = auth.get_download_user_from_token(token, db)
    o = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == order_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    # A download token lasts a minute - long enough to fetch a file, far
    # too short for links on a page somebody is reading. The buttons
    # therefore go through /download, which checks this page's own token
    # and mints a fresh one, so they work for as long as the tab is
    # useful instead of dying sixty seconds after it opened.
    t = quote(auth.create_view_token(user.username), safe="")

    safe = o.ref.replace("/", "")
    _map = _site_field(o, "map_url")
    map_btn = (f'<a class="btn" href="{_map}" target="_blank" rel="noopener">Open the site on a map</a>'
               if _map.startswith("http") else "")
    page = f"""<!doctype html><html><head><meta charset="utf-8">
<title>{o.ref}</title>
<meta name="viewport" content="width=820, minimum-scale=0.3, maximum-scale=4, user-scalable=yes">
<!-- a landscape page keeps its width on a phone (scaled to fit), never squeezed into a portrait one --><script>(function(){{function fit(){{var m=document.querySelector('meta[name=viewport]'),el=document.querySelector('.page,.pg,.paper');if(!m||!el)return;var o=el.style.maxWidth;el.style.maxWidth='none';var w=el.offsetWidth;el.style.maxWidth=o;if(w>800)m.setAttribute('content','width='+(w+24)+', minimum-scale=0.2, maximum-scale=4, user-scalable=yes');}}if(document.readyState!=='loading')fit();else document.addEventListener('DOMContentLoaded',fit);}})();</script>
<style>
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
         background:#F1EFEA; color:#1F2429; }}
  .bar {{ display:flex; align-items:center; gap:12px; flex-wrap:wrap;
          padding:10px 16px; background:white; border-bottom:1px solid #E2E0DC; }}
  .bar h1 {{ font-size:16px; margin:0 12px 0 0; }}
  .bar .who {{ font-size:13px; color:#666; }}
  a.btn {{ display:inline-block; text-decoration:none; font-size:13px; font-weight:600;
           padding:7px 14px; border-radius:6px; border:1px solid #D9B8B3;
           background:#FDF4F3; color:#8C2F26; }}
  a.btn.dark {{ background:#C0392B; border-color:#C0392B; color:white; }}
  a.btn.wa {{ background:#25D366; border-color:#1DA851; color:#06331A; }}
  .hint {{ font-size:11.5px; color:#888; padding:0 16px 8px; background:white;
           border-bottom:1px solid #E2E0DC; }}
  .cancelled {{ background:#FBE0DE; color:#C0392B; font-size:12px; font-weight:700;
                padding:3px 8px; border-radius:4px; }}
  /* The order prints on a portrait A4, so it is shown on one - what is
     checked on screen is the sheet that comes out of the printer. */
  .sheet {{ width:210mm; max-width:calc(100% - 24px); min-height:297mm;
            margin:16px auto; background:white; padding:12mm 12mm;
            box-sizing:border-box; box-shadow:0 1px 6px rgba(0,0,0,.14);
            font-size:12.5px; display:flex; flex-direction:column; }}
  /* The line table runs down the sheet, its columns ruled to the bottom,
     so one item or twenty the order fills the A4 page - as the PDF does. */
  .lines-wrap {{ flex:1; display:flex; flex-direction:column; min-height:0; }}
  .lines-wrap table.lines {{ flex:1; height:100%; }}
  table.lines tbody tr {{ height:1px; }}
  table.lines tbody tr.fill {{ height:auto; }}
  .head {{ display:flex; justify-content:space-between; align-items:flex-start;
           border:1px solid #999; padding:10px 12px; }}
  .co {{ display:flex; align-items:center; gap:16px; }}
  .co .addr div {{ color:#444; font-size:11.5px; }}
  .po {{ font-size:21px; letter-spacing:.5px; }}
  .two {{ display:flex; gap:10px; margin-top:10px; align-items:stretch; }}
  .half {{ flex:1; border:1px solid #999; display:flex; flex-direction:column; }}
  .boxhead {{ background:#2E3238; color:white; font-size:11px; font-weight:700;
              letter-spacing:.3px; padding:4px 7px; }}
  .half table {{ width:100%; border-collapse:collapse; flex:1; }}
  .half td {{ vertical-align:top; }}
  .pairs td {{ padding:3px 8px; vertical-align:top; }}
  .pairs .k {{ color:#444; width:1%; white-space:nowrap; padding-right:4px; }}
  .pairs .v {{ font-weight:600; overflow-wrap:anywhere; }}
  /* the same column widths as the PDF: a long description wraps inside its column (40%), the figures keep theirs */
  table.lines {{ width:100%; border-collapse:collapse; margin-top:14px; table-layout:fixed; }}
  table.lines td {{ overflow-wrap:anywhere; }}
  table.lines tr.banrow {{ height:1px; }}
  table.lines td.ban {{ font-weight:700; font-size:13px; letter-spacing:.5px; text-align:center; background:#E4E4E4; padding:8px; }}
  table.lines th {{ background:#7B1F1A; color:white; padding:6px; font-size:11.5px; }}
  table.lines td {{ border:1px solid #B0B0B0; padding:6px; }}
  table.lines th.r, td.r {{ text-align:right; }} th.c, td.c {{ text-align:center; }}
  .sub {{ color:#666; font-size:11px; }}
  .det {{ color:#1F2429; margin-top:6px; line-height:1.45; }}
  .foot {{ display:flex; gap:26px; margin-top:14px; }}
  .terms {{ flex:1.2; color:#333; font-size:11.5px; line-height:1.5; }}
  .lbl {{ color:#555; font-size:11px; margin-top:8px; }}
  table.money {{ width:100%; border-collapse:collapse; }}
  table.money td {{ padding:4px 6px; }}
  table.money .tot td {{ border-top:1px solid #999; font-size:14px; font-weight:700; }}
  .sig {{ border:1px solid #999; margin-top:10px; padding:8px; text-align:center;
          font-size:11.5px; color:#333; }}
  .sigbox {{ height:52px; }}
  @media print {{
    body {{ background:white; }} .bar {{ display:none; }}
    .sheet {{ width:auto; margin:0; padding:0; box-shadow:none; min-height:262mm; }}
    @page {{ size:A4 portrait; margin:10mm; }}
  }}
</style></head><body>
  <div class="bar">
    <h1>{o.ref}</h1>
    {'<span class="cancelled">CANCELLED</span>' if o.status == "cancelled" else ''}
    <span class="who">{o.supplier_name or ''}{' &middot; ' + o.project_location if o.project_location else ''}
      {' &middot; ' + o.order_date.strftime('%d/%m/%Y') if o.order_date else ''}</span>
    <span style="margin-left:auto;"></span>
    <a class="btn dark" href="/export/purchase/{o.id}?token={t}&amp;format=pdf">Download PDF</a>
    <a class="btn" href="/export/purchase/{o.id}?token={t}&amp;format=excel">Download Excel</a>
    <a class="btn" href="#" onclick="window.print();return false;">Print</a>
    <a class="btn wa" id="wa-share" href="https://web.whatsapp.com/" target="_blank" rel="noopener" title="Send the PDF - WhatsApp, mail or any app">Share</a>
    {map_btn}
  </div>
  <div class="hint" id="wa-hint"></div>
  <div class="sheet" style="position:relative;">{_lpo_html(o)}{_cx_stamp(o)}</div>
<script>
  // Share the file itself. The browser's share sheet takes a PDF and
  // hands it straight to WhatsApp - no message to delete, just the
  // order as an attachment. Where the browser cannot do that, which
  // is most desktops, the file is downloaded and WhatsApp opened, so
  // there is one thing left to do rather than nothing working.
  var PDF_URL = "/export/purchase/{o.id}?token={t}&format=pdf";
  var FILE_NAME = "{safe}.pdf";
  var hint = document.getElementById("wa-hint");
  // Ask the browser properly: does it take FILES? Desktop Chrome has
  // navigator.canShare but refuses files, so checking only that the
  // function exists sent it down the sharing path, where it threw and
  // the fallback tab was pop-up blocked - the button did nothing at
  // all. Tested here with a real file, before anything is clicked.
  var canShareFiles = false;
  try {{
    var probe = new File([new Blob(["x"], {{ type: "application/pdf" }})],
                         "probe.pdf", {{ type: "application/pdf" }});
    canShareFiles = !!(navigator.canShare && navigator.share
                       && navigator.canShare({{ files: [probe] }}));
  }} catch (e) {{ canShareFiles = false; }}
  hint.textContent = canShareFiles
    ? "Opens your share sheet - WhatsApp, mail or any app."
    : "Opens WhatsApp Web and downloads the order - pick the chat there and attach it.";

  document.getElementById("wa-share").addEventListener("click", async function (ev) {{
    var btn = this;
    // Where the browser can hand a file to another app - a phone, and
    // desktop Safari - the share sheet takes the PDF itself and there
    // is nothing to open. Everywhere else the link does its ordinary
    // job of opening WhatsApp, and the file is downloaded to attach.
    if (!canShareFiles) {{
      var a = document.createElement("a");
      a.href = PDF_URL; a.download = FILE_NAME;
      document.body.appendChild(a); a.click(); a.remove();
      return;                      // the link opens WhatsApp by itself
    }}
    ev.preventDefault();
    var was = btn.textContent;
    btn.textContent = "Preparing...";
    try {{
      var res = await fetch(PDF_URL);
      if (!res.ok) throw new Error("could not fetch");
      var blob = await res.blob();
      var file = new File([blob], FILE_NAME, {{ type: "application/pdf" }});
      if (navigator.canShare({{ files: [file] }})) {{
        await navigator.share({{ files: [file] }});
      }} else {{
        throw new Error("no file sharing");
      }}
    }} catch (e) {{
      if (!e || e.name !== "AbortError") {{
        var a2 = document.createElement("a");
        a2.href = PDF_URL; a2.download = FILE_NAME;
        document.body.appendChild(a2); a2.click(); a2.remove();
        window.open("https://web.whatsapp.com/", "_blank", "noopener");
      }}
    }} finally {{
      btn.textContent = was;
    }}
  }});
</script>
</body></html>"""
    return HTMLResponse(page)


def _site_field(o, field):
    """A detail from the site behind this order's project location."""
    if not o.project_location:
        return ""
    s = db_session_site(o.project_location.split(",")[0].strip())
    return (getattr(s, field, "") if s else "") or ""


def lpo_site_codes(location):
    """The site codes an order's Project location names - '912,925', '912 / 925', '912 & 925'."""
    import re as _re
    return [c for c in (x.strip() for x in _re.split(r"[,/&;]+", location or "")) if c]


def lpo_site_plot(code):
    """A site's plot no for the order: the Sites list's, else the one typed on its own last order (10/12/2026: 907 has
    none in Sites - "3471003 (VE228)" was typed on its order of 28/11 - so 907 & 909 printed 909's plot alone)."""
    st = db_session_site(code)
    if st and (st.plot_no or "").strip():
        p = st.plot_no.strip()
        # the villa no. with it, as typed on the others ("3471003 (VE228)"): 909's Sites entry has only 3470997,
        # its address says SOBHA HARTLAND-VE233 -> "3470997 (VE233)" (10/12/2026)
        import re as _re
        ve = _re.search(r"\b((?:VE|WS)\s*-?\s*\d{1,4})\b", " ".join([st.address or "", getattr(st, "name", "") or ""]), _re.I)
        if ve and not _re.search(r"(VE|WS)\s*-?\s*\d", p, _re.I):
            code = _re.sub(r"[\s-]", "", ve.group(1)).upper()
            p = f"{p} ({code})"
        return p
    from database import SessionLocal
    s = SessionLocal()
    try:
        o = (s.query(models.PurchaseOrder).filter(func.trim(models.PurchaseOrder.project_location) == code,
                                                  func.coalesce(models.PurchaseOrder.plot_no, "") != "")
             .order_by(models.PurchaseOrder.id.desc()).first())
        return (o.plot_no or "").strip() if o else ""
    except Exception:
        return ""
    finally:
        s.close()


def lpo_plot_text(o):
    """Project & Plot No for the printed order (16 Nov 2026). An order for two or more sites shows every site's plot,
    each with its site: '912: 3473253 / 925: 3471006'. What was typed in the box wins - unless it is only the first
    site's own plot, which is what the form used to fill in by itself for a two-site order."""
    typed = (o.plot_no or "").strip()
    codes = lpo_site_codes(o.project_location)
    if len(codes) < 2:
        return typed
    plots = [(c, p) for c, p in ((c, lpo_site_plot(c)) for c in codes) if p]
    # what the form fills in by itself ("912: 3473253 / 925: 3471006", or one site's plot alone) prints site by site;
    # anything else typed by hand prints as typed
    base = [(c, p.split(" (")[0]) for c, p in plots]          # the plot no. alone, without "(VE233)"
    auto = (not typed or any(typed in (p, b) for (_, p), (_, b) in zip(plots, base))) if len(plots) >= 2 else False
    if len(plots) >= 2 and typed and not auto:
        import re as _re
        rest = typed
        for (c, pl), (_, b) in zip(plots, base):
            rest = rest.replace(pl, "").replace(b, "").replace(c, "")
        rest = _re.sub(r"\((VE|WS)\s*-?\s*\d+\)", "", rest, flags=_re.I)
        auto = all(b in typed for _, b in base) and not _re.search(r"[A-Za-z0-9]", _re.sub(r"(?i)plot|no\.?|nos", "", rest))
    if len(plots) < 2 or not auto:
        return typed
    return "\n".join(f"{c} \u2013 {p}" for c, p in plots)      # each site on its own line (Arun, 17/11/2026)


def lpo_location_text(o):
    """Project location as printed: '912 & 925' for an order for two or more sites, as typed for one."""
    codes = lpo_site_codes(o.project_location)
    return " & ".join(codes) if len(codes) >= 2 else (o.project_location or "")


def lpo_address_text(o):
    """Delivery Address: every site's address on an order for two or more sites (each once, with its site)."""
    codes = lpo_site_codes(o.project_location)
    if not codes:
        return ""
    found = [(c, db_session_site(c)) for c in codes]
    addr = [(c, (s.address or "").strip()) for c, s in found if s and (s.address or "").strip()]
    if len({a.lower() for _, a in addr}) <= 1:
        return addr[0][1] if addr else ""
    return "\n".join(f"{c} \u2013 {a}" for c, a in addr)


def _logo_img():
    """The company logo, inline, for the order shown on screen. The
    printed order has carried it all along; the preview had only the
    name in text."""
    try:
        if not os.path.exists(export_web.LOGO_PATH):
            return "<strong>INFINIA CONTRACTING LLC</strong>"
        import base64
        with open(export_web.LOGO_PATH, "rb") as f:
            data = base64.b64encode(f.read()).decode("ascii")
        return (f'<img src="data:image/png;base64,{data}" alt="Infinia Contracting" '
                f'style="height:40px; display:block; flex:none;">')
    except Exception:
        return "<strong>INFINIA CONTRACTING LLC</strong>"


def _sig_img(at=None):
    """The signature, inline, for the order shown on screen.

    The PDF embeds it; the preview was drawing an empty box, so an order
    looked unsigned until it was downloaded. Sent as data in the page
    itself rather than a second request, which would need its own token.
    """
    try:
        _sig = export_web.signature_file(at or datetime.utcnow()) if at is not False else export_web.signature_file()
        if not _sig:
            return ""
        import base64
        with open(_sig, "rb") as f:
            data = base64.b64encode(f.read()).decode("ascii")
        kind = "jpeg" if _sig.lower().endswith((".jpg", ".jpeg")) else "png"
        return (f'<img src="data:image/{kind};base64,{data}" alt="" '
                f'style="max-height:48px; max-width:150px; display:block; margin:2px auto;">')
    except Exception:
        return ""


def _cx_stamp(o):
    if o.status != "cancelled":
        return ""
    import html as _h
    why = _h.escape(((o.cancelled_at.strftime("%d/%m/%Y") + " - ") if o.cancelled_at else "") + (o.cancel_reason or ""))
    return ('<div style="position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none;">'
            '<div style="transform:rotate(-35deg);text-align:center;color:rgba(192,33,28,.28);font-weight:800;">'
            '<div style="font-size:110px;letter-spacing:6px;border:8px solid rgba(192,33,28,.25);padding:0 26px;border-radius:14px;">CANCELLED</div>'
            f'<div style="font-size:18px;margin-top:10px;color:rgba(192,33,28,.55);">{why}</div></div></div>')


def _lpo_html(o):
    """The order drawn as a page, not an embedded PDF.

    A browser that has no PDF viewer - and a phone is often one - shows
    an empty grey frame instead of the order. Drawing it here means it
    is readable anywhere, and the two buttons above still give the real
    files.
    """
    def esc(v):
        return (str(v or "")
                .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

    rows, sub, vat = [], 0.0, 0.0
    for i, l in enumerate(lpo_print_lines(o), start=1):       # a combined LPO: one line per material, quantities added
        amount = lpo_amt(o, l)
        tax = amount * (l.tax_pct or 0) / 100.0
        sub += amount
        vat += tax
        d2 = (l.description2 or "").strip()
        # a long or several-line description prints as typed - its lines, gaps and **bold** - at the
        # material's own size; a short note keeps the small grey line under the material name
        second = (f'<div class="{"det" if lpo_long_note(d2) else "sub"}">{lpo_rich(esc(d2), "<br>")}</div>' if d2 else "")
        name = lpo_name_of(l, esc)
        rows.append(
            f'<tr><td class="c">{i}</td><td>{name}{second}</td>'
            f'<td class="r">{lpo_qty(l.qty)}</td><td class="c">{esc(l.unit)}</td><td class="r">{l.rate:,.2f}</td>'
            f'<td class="r">{(l.tax_pct or 0):,.2f}</td>'
            f'<td class="r">{amount:,.2f}</td></tr>')
    discount = sub * (o.discount_pct or 0) / 100.0
    net, vat = _lpo_net_vat(o)
    ro = lpo_round_off(o)
    total = net + vat + ro

    money = [f'<tr><td>Sub Total</td><td class="r">{sub:,.2f}</td></tr>']
    if o.discount_pct:
        money.append(f'<tr><td>Discount({o.discount_pct:,.2f}%)</td>'
                     f'<td class="r">(-) {discount:,.2f}</td></tr>')
    money.append(f'<tr><td>Standard Rate ({(o.tax_pct or 5):g}%)</td><td class="r">{vat:,.2f}</td></tr>')
    if ro:
        money.append(f'<tr><td>Round off</td><td class="r">{ro:,.2f}</td></tr>')
    money.append(f'<tr class="tot"><td>Total</td><td class="r">AED {total:,.2f}</td></tr>')

    def pair(k, v):
        # A padding row keeps the height without printing a stray colon.
        if not k:
            return '<tr><td class="k">&nbsp;</td><td class="v"></td></tr>'
        if "\n" in str(v or ""):      # several lines: each starts right under the first (912 above 925)
            return (f'<tr><td class="k">{k}</td><td class="v">: <span style="display:inline-block;vertical-align:top;max-width:calc(100% - 1em)">'
                    f'{esc(v).replace(chr(10), "<br>")}</span></td></tr>')
        return f'<tr><td class="k">{k}</td><td class="v">: {esc(v)}</td></tr>'

    # The same two boxes the printed order has: ours on the left, the
    # vendor's on the right. The preview used to carry the older layout,
    # so what was on screen did not match what came out of the printer.
    sup = o.supplier
    def level(a, b):
        n = max(len(a), len(b))
        return a + [("", "")] * (n - len(a)), b + [("", "")] * (n - len(b))

    left_rows = [("Purchase Order No", o.ref),
                 ("Delivery Date", esc(lpo_delivery_text(o))),
                 ("Project Location", lpo_location_text(o)),
                 ("Project &amp; Plot No", lpo_plot_text(o)),
                 ("Delivery Address", lpo_address_text(o)),
                 ("Job Scope", o.job_scope),
                 ("Contact Person", o.contact_person),
                 ("Mobile", o.mobile)]
    right_rows = [("Supplier", o.supplier_name),
                  ("TRN", o.supplier_trn),
                  ("Email", getattr(o, "supplier_email", "") or (sup.email if sup else "")),
                  ("Contact Person", getattr(o, "supplier_contact", "")
                   or (sup.contact_person if sup else "")),
                  ("Mobile", getattr(o, "supplier_phone", "") or (sup.phone if sup else "")),
                  ("Payment Terms", o.terms),
                  ("Date", o.order_date.strftime("%d/%m/%Y") if o.order_date else ""),
                  ("Reference No", o.supplier_ref)]
    left_rows, right_rows = level(left_rows, right_rows)
    left = "".join(pair(k, v) for k, v in left_rows)
    right = "".join(pair(k, v) for k, v in right_rows)
    addr = ""          # the address is no longer printed on an order
    terms = "".join(f"<div>{esc(x)}</div>" for x in (o.terms_text or "").splitlines() if x.strip())
    banner, notes_left = lpo_banner(o.notes, lpo_open(o))
    notes = ("".join(f"<div>{lpo_bold(esc(x))}</div>" for x in notes_left.splitlines() if x.strip()))
    ban_html = "".join(f'<tr class="banrow"><td colspan="7" class="ban">{b}</td></tr>' for b in banner)

    return f"""
      <div class="head">
        <div class="co">{_logo_img()}
          <div class="addr"><div>M09 Bin Bishr Building</div>
            <div>Abu Hail,  Dubai , United Arab Emirates</div>
            <div>TRN 100602393900003</div></div></div>
        <div class="po">PURCHASE ORDER</div>
      </div>
      <div class="two">
        <div class="half"><div class="boxhead">PURCHASE ORDER DETAILS</div>
          <table class="pairs">{left}</table></div>
        <div class="half"><div class="boxhead">VENDOR DETAILS</div>
          <table class="pairs">{right}</table></div>
      </div>
      <div class="lines-wrap"><table class="lines"><colgroup><col style="width:5%"><col style="width:40%"><col style="width:10%"><col style="width:8%">
        <col style="width:12%"><col style="width:8%"><col style="width:17%"></colgroup><thead><tr><th class="c">#</th><th style="text-align:left">Item &amp; Description</th>
        <th class="r">Qty</th><th class="c">Unit</th><th class="r">Rate</th><th class="r">Tax %</th>
        <th class="r">Amount</th></tr></thead>
        <tbody>{''.join(rows)}<tr class="fill"><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>{ban_html}</tbody></table></div>
      <div class="foot">
        <div class="terms">
          {f'<div class="lbl">Notes</div>{notes}' if notes else ''}
          <div class="lbl">Terms &amp; Conditions</div>{terms}
        </div>
        <div>
          <table class="money">{''.join(money)}</table>
          <div class="sig">For Infinia Contracting LLC<div class="sigbox">{_sig_img(o.created_at)}</div>Authorized Signature</div>
        </div>
      </div>"""


def _return_note_html(note: dict, pdf_url: str, excel_url: str):
    """The return note preview: the printed page itself, not a summary.

    A preview that shows a different document from the one that prints
    is worse than useless - it is checked, approved, and then something
    else comes out of the printer. So this draws the same sheet the PDF
    builder draws: the same letterhead, the same two header boxes, the
    same eight columns with their totals row, the same warning lines,
    and the same two empty signature boxes for the driver and the
    supplier to sign by hand.
    """
    def n(v):
        v = float(v or 0)
        return str(int(v)) if abs(v - int(v)) < 1e-9 else f"{v:,.2f}"

    def e(v):
        return escape("" if v is None else str(v))

    lines = note.get("lines") or []
    tot_hire = sum(float(l.get("qty_on_hire") or 0) for l in lines)
    tot_ret = sum(float(l.get("qty_returned") or 0) for l in lines)
    tot_short = sum(float(l.get("qty_short") or 0) for l in lines)
    tot_bal = tot_hire - tot_ret - tot_short

    body = []
    for i, l in enumerate(lines, 1):
        short = float(l.get("qty_short") or 0)
        bal = (float(l.get("qty_on_hire") or 0) - float(l.get("qty_returned") or 0) - short)
        remark = " / ".join(x for x in (
            (l.get("short_reason") or "").title() if short else "", l.get("notes") or "") if x)
        body.append(
            f'<tr><td>{i}</td><td>{e(l.get("description"))}</td><td>{e(l.get("unit"))}</td>'
            f'<td class="r">{n(l.get("qty_on_hire"))}</td>'
            f'<td class="r b">{n(l.get("qty_returned"))}</td>'
            f'<td class="r{" short" if short else ""}">{n(short) if short else "-"}</td>'
            f'<td class="r">{n(bal) if bal > 1e-9 else "-"}</td>'
            f'<td class="sm">{e(remark)}</td></tr>')
    if not lines:
        body.append('<tr><td colspan="8" class="none">No materials on this note.</td></tr>')

    warn = ""
    if tot_short:
        warn += (f'<p class="warn">{n(tot_short)} item(s) recorded as not returned. '
                 "Signing below confirms this quantity as agreed by both parties.</p>")
    if tot_bal > 1e-9:
        warn += (f'<p class="rest">{n(tot_bal)} item(s) remain on rental and are not '
                 "part of this return.</p>")
    notes_html = ""
    if (note.get("notes") or "").strip():
        notes_html = ('<div class="notes"><div class="lbl">Notes</div>'
                      + "".join(f"<div>{e(ln.strip())}</div>"
                                for ln in str(note["notes"]).splitlines() if ln.strip())
                      + "</div>")

    def pair(k, v):
        return (f'<tr><th>{e(k)}</th><td>{e(v) if str(v or "").strip() else "-"}</td></tr>')

    date_txt = note.get("return_date") or ""
    try:
        date_txt = datetime.strptime(date_txt[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except Exception:
        pass
    left = "".join([pair("Supplier", note.get("supplier")),
                    pair("Attention", note.get("received_by")),
                    pair("Returned from", note.get("from_location") or "Central store")])
    right = "".join([pair("Note No", note.get("ref")), pair("Date", date_txt),
                     pair("Driver", note.get("driver")), pair("Vehicle", note.get("vehicle"))])
    logo = export_web.logo_data_uri()
    logo_html = f'<img src="{logo}" alt="Infinia">' if logo else "<b>INFINIA CONTRACTING L.L.C</b>"

    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8">
<title>{e(note.get('ref') or 'Return Note')}</title>
<meta name="viewport" content="width=820, minimum-scale=0.3, maximum-scale=4, user-scalable=yes">
<!-- a landscape page keeps its width on a phone (scaled to fit), never squeezed into a portrait one --><script>(function(){{function fit(){{var m=document.querySelector('meta[name=viewport]'),el=document.querySelector('.page,.pg,.paper');if(!m||!el)return;var o=el.style.maxWidth;el.style.maxWidth='none';var w=el.offsetWidth;el.style.maxWidth=o;if(w>800)m.setAttribute('content','width='+(w+24)+', minimum-scale=0.2, maximum-scale=4, user-scalable=yes');}}if(document.readyState!=='loading')fit();else document.addEventListener('DOMContentLoaded',fit);}})();</script>
<style>
  @page {{ size:A4 portrait; margin:10mm; }}
  body {{ margin:0; background:#F1EFEA; color:#1F2429;
          font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif; }}
  .bar {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; position:sticky; top:0;
          padding:10px 16px; background:white; border-bottom:1px solid #E2E0DC; z-index:2; }}
  .bar h1 {{ font-size:16px; margin:0 6px 0 0; }}
  .bar .who {{ font-size:12.5px; color:#666; }}
  a.btn {{ display:inline-block; text-decoration:none; font-size:13px; font-weight:600;
           padding:7px 14px; border-radius:6px; border:1px solid #D9B8B3;
           background:#FDF4F3; color:#8C2F26; }}
  a.btn.dark {{ background:#C0392B; border-color:#C0392B; color:white; }}
  a.btn.wa {{ background:#25D366; border-color:#25D366; color:#fff; }}
  .sheet {{ width:210mm; max-width:calc(100% - 24px); margin:16px auto;
            background:white; padding:10mm 12mm; box-sizing:border-box;
            box-shadow:0 1px 6px rgba(0,0,0,.14); font-size:8.5pt; }}
  .band {{ display:flex; align-items:center; border:0.6px solid #8C8C8C; }}
  .band > div {{ padding:6px 8px; }}
  .band .lg {{ width:32%; }} .band .lg img {{ width:58mm; max-width:100%; display:block; }}
  .band .ad {{ width:30%; font-size:8pt; line-height:1.35; }}
  .band .ti {{ width:38%; text-align:right; font-size:13pt; }}
  .hdr {{ display:flex; gap:9px; margin-top:7px; }}
  .hdr > div {{ flex:1 1 0; min-width:0; }}
  .cap {{ background:#2E3238; color:white; font-size:8pt; font-weight:bold; padding:3px 6px; }}
  .kv {{ width:100%; border-collapse:collapse; border:0.5px solid #8C8C8C; }}
  .kv th {{ text-align:left; font-weight:normal; color:#3B3F44; font-size:8pt;
            padding:2px 4px 2px 6px; width:1%; white-space:nowrap; vertical-align:top; }}
  .kv td {{ font-weight:bold; font-size:8pt; padding:2px 6px 2px 2px; vertical-align:top; overflow-wrap:anywhere; }}
  table.items {{ width:100%; border-collapse:collapse; margin-top:9px; }}
  table.items th {{ background:#2E3238; color:white; font-size:7.5pt; padding:3.5px 4px;
                    border:0.4px solid #8C8C8C; text-align:left; }}
  table.items td {{ border:0.4px solid #8C8C8C; padding:3.5px 4px; vertical-align:top;
                    font-size:8.5pt; }}
  table.items th.r, table.items td.r {{ text-align:right; }}
  td.b {{ font-weight:bold; }} td.short {{ font-weight:bold; color:#C0392B; }}
  td.sm {{ font-size:8pt; color:#3B3F44; }}
  td.none {{ text-align:center; color:#777; padding:16px; }}
  tr.tot td {{ background:#EFEBE6; font-weight:bold; font-size:9pt; }}
  tr.tot td.short {{ color:#C0392B; }}
  p.warn {{ font-weight:bold; color:#C0392B; font-size:8.5pt; margin:6px 0 0; }}
  p.rest {{ color:#3B3F44; font-size:8.5pt; margin:6px 0 0; }}
  .notes {{ margin-top:8px; font-size:8.5pt; }}
  .notes .lbl {{ color:#3B3F44; font-size:8pt; }}
  .sigs {{ display:flex; gap:4%; margin-top:12px; }}
  .sigs > div {{ width:48%; border:0.5px solid #8C8C8C; padding:6px; text-align:center; }}
  .sigs .gap {{ height:15mm; }}
  .sigs .cap2 {{ font-size:8pt; color:#3B3F44; }}
  @media print {{
    body {{ background:white; }} .bar {{ display:none; }}
    .sheet {{ width:auto; margin:0; padding:0; box-shadow:none; }}
  }}
</style></head><body>
  <div class="bar">
    <h1>{e(note.get('ref') or 'Return Note')}</h1>
    <span class="who">{e(note.get('supplier') or '')} &middot; {e(date_txt)}
      &middot; {e(note.get('status') or '')}</span>
    <span style="margin-left:auto;"></span>
    <a class="btn dark" href="{pdf_url}&amp;format=pdf">Download PDF</a>
    <a class="btn" href="{excel_url}&amp;format=excel">Download Excel</a>
    <a class="btn" href="#" onclick="window.print();return false;">Print</a>
    {export_web.share_button(pdf_url + "&format=pdf", note.get('ref') or 'Return Note')}
  </div>
  {export_web.SHARE_JS}
  <div class="sheet">
    <div class="band">
      <div class="lg">{logo_html}</div>
      <div class="ad">M09 Bin Bishr Building<br>Abu Hail,  Dubai , United Arab Emirates<br>
        TRN 100602393900003</div>
      <div class="ti">MATERIAL RETURN NOTE</div>
    </div>
    <div class="hdr">
      <div><div class="cap">RETURNED TO</div><table class="kv">{left}</table></div>
      <div><div class="cap">RETURN DETAILS</div><table class="kv">{right}</table></div>
    </div>
    <table class="items">
      <thead><tr><th>#</th><th>Material</th><th>Unit</th><th class="r">On rental</th>
        <th class="r">Returned</th><th class="r">Short</th><th class="r">Still on rental</th>
        <th>Reason / remarks</th></tr></thead>
      <tbody>{''.join(body)}
        <tr class="tot"><td></td><td>TOTAL</td><td></td>
          <td class="r">{n(tot_hire)}</td><td class="r">{n(tot_ret)}</td>
          <td class="r{' short' if tot_short else ''}">{n(tot_short) if tot_short else '-'}</td>
          <td class="r">{n(tot_bal) if tot_bal > 1e-9 else '-'}</td><td></td></tr>
      </tbody>
    </table>
    {warn}{notes_html}
    <div class="sigs">
      <div>For Infinia Contracting LLC<div class="gap"></div>
        <div class="cap2">Name, signature &amp; date</div></div>
      <div>For {e(note.get('supplier') or 'the supplier')}<div class="gap"></div>
        <div class="cap2">Name, signature &amp; stamp</div>
        <div class="cap2">Date: ______________</div></div>
    </div>
  </div>
</body></html>""")


_PREVIEW_JS = r"""
<script>
// Click a heading to sort by it (again to reverse); drag a heading to
// move the column. The downloads follow: the PDF and the Excel copy
// come out in the order and sort on screen. Remembered per report.
(function () {
  const table = document.querySelector(".page table"); if (!table) return;
  const key = "rep-view:" + document.title;
  const pdf = document.getElementById("dl-pdf"), xls = document.getElementById("dl-xls");
  const base = { pdf: pdf.getAttribute("href"), xls: xls.getAttribute("href") };
  let sort = { col: "", dir: "asc" };
  const ths = () => [...table.querySelectorAll("thead th")];
  const order = () => ths().map(th => th.dataset.col);
  function links() {
    const q = "&cols=" + encodeURIComponent(order().join(",")) + (sort.col ? "&sort=" + encodeURIComponent(sort.col + ":" + sort.dir) : "");
    pdf.setAttribute("href", base.pdf + q); xls.setAttribute("href", base.xls + q);
    try { localStorage.setItem(key, JSON.stringify({ cols: order(), sort })); } catch (e) {}
  }
  function moveCol(from, to) {
    if (from === to) return;
    for (const tr of table.querySelectorAll("tr")) {
      const cells = [...tr.children]; if (cells.length <= Math.max(from, to)) continue;
      const cell = cells[from]; cell.remove();
      tr.insertBefore(cell, cells[to + (to > from ? 1 : 0)] || null);
    }
    const cg = table.querySelector("colgroup");
    if (cg) { const cols = [...cg.children]; const c = cols[from]; c.remove(); cg.insertBefore(c, cols[to + (to > from ? 1 : 0)] || null); }
  }
  function applySort() {
    const idx = order().indexOf(sort.col); ths().forEach(th => th.querySelector(".arr").textContent = "");
    if (idx < 0) return;
    ths()[idx].querySelector(".arr").textContent = sort.dir === "asc" ? "▲" : "▼";
    const tb = table.tBodies[0]; const rows = [...tb.rows]; const tot = rows.filter(r => r.classList.contains("tot"));
    const body = rows.filter(r => !r.classList.contains("tot"));
    const val = r => { const v = r.cells[idx].dataset.s; if (v === "") return null; const n = Number(v); return isNaN(n) ? v.toLowerCase() : n; };
    body.sort((a, b) => { const x = val(a), y = val(b); if (x === null && y === null) return 0; if (x === null) return 1; if (y === null) return -1;
      const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true }); return sort.dir === "asc" ? c : -c; });
    body.forEach(r => tb.appendChild(r)); tot.forEach(r => tb.appendChild(r));
    once();
    // A serial number counts the order on screen.
    const sr = order().findIndex(c => /^(sr|sr no|s no|sl|sl no|no|#)$/i.test(c.trim().replace(/\./g, "")));
    if (sr >= 0) body.forEach((r, i) => { r.cells[sr].textContent = i + 1; r.cells[sr].dataset.s = i + 1; });
  }
  // Bill, Section, Site ...: written once at the top of its run, not on every line.
  function once() {
    const g = []; for (const [i, th] of ths().entries()) { if (th.dataset.grp) g.push(i); else break; }
    let prev = null;
    for (const r of table.tBodies[0].rows) {
      if (r.classList.contains("tot")) continue;
      let same = !!prev; r.classList.remove("gstart");
      for (const td of r.cells) if (td.dataset.v !== undefined) { td.textContent = td.dataset.v; td.classList.remove("g"); }
      g.forEach((i, n) => { const td = r.cells[i], v = td.dataset.v;
        same = same && prev.cells[i].dataset.v === v;
        if (same || v === "-" || v === "") td.textContent = ""; else td.classList.add("g");
        if (n === 0 && prev && prev.cells[i].dataset.v !== v) r.classList.add("gstart"); });
      prev = r;
    }
  }
  once();
  let drag = null;
  ths().forEach(th => {
    th.addEventListener("click", () => { if (drag && drag.moved) return; sort = { col: th.dataset.col, dir: sort.col === th.dataset.col && sort.dir === "asc" ? "desc" : "asc" }; applySort(); links(); });
    th.addEventListener("dragstart", e => { drag = { from: order().indexOf(th.dataset.col), moved: false }; th.classList.add("dragging"); e.dataTransfer.effectAllowed = "move"; try { e.dataTransfer.setData("text/plain", th.dataset.col); } catch (x) {} });
    th.addEventListener("dragend", () => { th.classList.remove("dragging"); ths().forEach(t => t.classList.remove("drop-l", "drop-r")); setTimeout(() => { drag = null; }, 0); });
    th.addEventListener("dragover", e => { if (!drag) return; e.preventDefault(); const r = th.getBoundingClientRect(); const right = e.clientX > r.left + r.width / 2; ths().forEach(t => t.classList.remove("drop-l", "drop-r")); th.classList.add(right ? "drop-r" : "drop-l"); });
    th.addEventListener("drop", e => { if (!drag) return; e.preventDefault(); const r = th.getBoundingClientRect(); const right = e.clientX > r.left + r.width / 2;
      let to = order().indexOf(th.dataset.col); if (right) to += 1; if (to > drag.from) to -= 1; moveCol(drag.from, to); drag.moved = true; once(); links(); });
  });
  try {
    const saved = JSON.parse(localStorage.getItem(key) || "null");
    if (saved && Array.isArray(saved.cols)) {
      saved.cols.forEach((c, i) => { const at = order().indexOf(c); if (at >= 0 && at !== i && i < order().length) moveCol(at, i); });
      if (saved.sort && saved.sort.col) { sort = saved.sort; applySort(); }
      once(); links();
    }
  } catch (e) {}
})();
</script>
"""


def _preview_page(title: str, subtitle: str, rows: list, pdf_url: str, excel_url: str,
                   money_cols=None, orientation=None, total_cols=None):
    """A report on screen, drawn as the sheet that prints.

    The same landscape page, the same Infinia letterhead, the same red
    heading band, the same banding down the rows and the same totals
    line - so what is checked here is what comes out of the printer,
    rather than a plainer table that happens to hold the same figures.

    Written out in HTML rather than embedding the PDF itself: a phone,
    and a browser with no PDF plugin, both show a blank frame, and a
    preview that shows nothing is worse than no preview at all.
    """
    rows = export_web._paper_rows(rows)
    cols = list(rows[0].keys()) if rows else []
    # The same column rule the PDF and the Excel copy use, so the sheet
    # checked on screen is laid out like the one that prints - and the
    # headings read as headings rather than as the field names behind
    # them ("Given to", not "given_to").
    aligns = {c: export_web.col_align(c, rows) for c in cols}
    money_set = (set(money_cols) if money_cols is not None
                 else {c for c in cols if export_web._is_money(c)})
    klass = {"L": "l", "C": "c", "R": "r"}
    # The same column widths the printed copy uses, so a material name
    # is not crushed beside an inch of white space under "Unit".
    fracs = export_web.col_fractions(rows, cols, money_cols, total_cols)
    cgroup = "".join(f'<col style="width:{f * 100:.2f}%">' for f in fracs)
    gset = set(export_web.repeat_cols(rows, cols, money_cols))
    grp_attr = ' data-grp="1"'
    head = "".join(f'<th class="{klass[aligns[c]]}" data-col="{escape(c)}"{grp_attr if c in gset else ""} draggable="true" title="Click to sort, drag to move">'
                   f'<span class="lbl">{escape(export_web._store_label(c))}</span><span class="arr"></span></th>' for c in cols)

    def raw(v):
        # What a column sorts by: the number behind a figure, the date
        # behind a day, the text otherwise.
        if v is None or v == "" or isinstance(v, dict):
            return ""
        if isinstance(v, bool):
            return "1" if v else "0"
        if isinstance(v, (int, float)):
            return repr(float(v))
        # A day written dd/mm/yyyy sorts by the date behind it, not as text.
        return export_web.dmy_iso(v) or str(v)

    def show(c, v):
        if v is None or v == "":
            return "-"
        if isinstance(v, bool):
            return "Yes" if v else "-"
        if isinstance(v, (int, float)):
            return export_web.money_text(c, v) if c in money_set else export_web._clean_qty(v)
        if isinstance(v, str) and export_web._looks_like_date(v):
            return export_web._day(v)
        if isinstance(v, dict):
            return ", ".join(f"{a}: {export_web._clean_qty(b)}" for a, b in v.items()) or "-"
        return str(v)

    body = "".join(
        "<tr>" + "".join(
            f'<td class="{klass[aligns[c]]}" data-s="{escape(raw(r.get(c)))}"'
            + (f' data-v="{escape(show(c, r.get(c)))}"' if c in gset else "") + '>'
            + escape(show(c, r.get(c))).replace("\n", "<br>")
            + "</td>" for c in cols) + "</tr>"
        for r in rows)

    # The totals line the PDF prints, on the same columns: money adds
    # up, everything else stays blank rather than showing a sum of
    # quantities in different units.
    foot = ""
    total_set = set(total_cols) if total_cols is not None else money_set
    if rows and total_set:
        sums = {c: sum(r.get(c) or 0 for r in rows
                       if isinstance(r.get(c), (int, float))) for c in cols if c in total_set}
        def tot(c):
            return export_web.money_text(c, sums[c]) if c in money_set else export_web._clean_qty(sums[c])
        foot = ('<tr class="tot">' + "".join(
            f'<td class="{klass[aligns[c]]}">'
            + (tot(c) if c in sums else ("TOTAL" if i == 0 else ""))
            + "</td>" for i, c in enumerate(cols)) + "</tr>")

    empty = '<p class="none">Nothing to show.</p>' if not rows else ""
    # The page stands up or lies on its side exactly as the printed copy
    # will, decided from the same data by the same rule - so the preview
    # is not portrait while the file that comes out is landscape.
    # Usually decided from the shape of the report; a document that
    # prints to a fixed page says which, so the two cannot disagree.
    facing = orientation or export_web.choose_orientation(rows, cols)
    page_w = "297mm" if facing == "landscape" else "210mm"
    logo = export_web.logo_data_uri()
    logo_html = (f'<img src="{logo}" alt="Infinia">' if logo else "")
    sheet = (empty or
             f'<table><colgroup>{cgroup}</colgroup>'
             f'<thead><tr>{head}</tr></thead><tbody>{body}{foot}</tbody></table>')
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8">
<title>{escape(title)}</title>
<meta name="viewport" content="width=820, minimum-scale=0.3, maximum-scale=4, user-scalable=yes">
<!-- a landscape page keeps its width on a phone (scaled to fit), never squeezed into a portrait one --><script>(function(){{function fit(){{var m=document.querySelector('meta[name=viewport]'),el=document.querySelector('.page,.pg,.paper');if(!m||!el)return;var o=el.style.maxWidth;el.style.maxWidth='none';var w=el.offsetWidth;el.style.maxWidth=o;if(w>800)m.setAttribute('content','width='+(w+24)+', minimum-scale=0.2, maximum-scale=4, user-scalable=yes');}}if(document.readyState!=='loading')fit();else document.addEventListener('DOMContentLoaded',fit);}})();</script>
<style>
  body {{ margin:0; background:#F1EFEA; color:#1F2429;
          font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif; }}
  .bar {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; position:sticky; top:0;
          padding:10px 16px; background:white; border-bottom:1px solid #E2E0DC; z-index:5; }}
  .bar h1 {{ font-size:16px; margin:0 6px 0 0; }}
  .bar .who {{ font-size:12.5px; color:#666; }}
  a.btn {{ display:inline-block; text-decoration:none; font-size:13px; font-weight:600;
           padding:7px 14px; border-radius:6px; border:1px solid #D9B8B3;
           background:#FDF4F3; color:#8C2F26; }}
  a.btn.dark {{ background:#C0392B; border-color:#C0392B; color:white; }}
  a.btn.wa {{ background:#25D366; border-color:#25D366; color:#fff; }}
  /* A4 the way round this report prints. */
  .page {{ width:{page_w}; max-width:calc(100% - 24px); margin:16px auto;
           background:white; padding:10mm 8mm 12mm; box-sizing:border-box;
           box-shadow:0 1px 6px rgba(0,0,0,.14); }}
  .mark img {{ width:42mm; display:block; }}
  .mark {{ min-height:12mm; }}
  .head {{ text-align:center; margin-top:-6mm; }}
  .head .co {{ font-size:13pt; font-weight:bold; }}
  .head .ti {{ font-size:10pt; font-weight:bold; margin-top:2px; }}
  .head .sub {{ font-size:8pt; color:#777; margin-top:2px; }}
  .sheet {{ margin-top:8px; overflow-x:auto; }}
  table {{ width:100%; border-collapse:collapse; font-size:8.5pt;
           table-layout:fixed; }}
  th {{ background:#{export_web.BRAND_RED}; color:white; font-weight:bold;
        font-size:8pt; padding:3px 4px; border:0.4px solid #CCCCCC;
        word-wrap:break-word; cursor:pointer; user-select:none; position:relative; }}
  th .arr {{ font-size:7pt; margin-left:3px; opacity:.9; }}
  th.drop-l {{ box-shadow: inset 3px 0 0 #FFD54F; }} th.drop-r {{ box-shadow: inset -3px 0 0 #FFD54F; }}
  th.dragging {{ opacity:.55; }}
  .hint {{ font-size:11.5px; color:#999; margin-right:6px; flex:1 1 220px; min-width:0; text-align:right; }}
  @media (max-width:1180px) {{ .hint {{ display:none; }} }}
  @media print {{ .hint {{ display:none; }} th .arr {{ display:none; }} }}
  /* A word only breaks if it cannot fit its column at all - never a
     code or a date split in the middle because it could. */
  td {{ padding:3px 4px; border:0.4px solid #CCCCCC; vertical-align:middle;
        overflow-wrap:break-word; }}
  th {{ hyphens:none; }}
  th.l, td.l {{ text-align:left; }}
  th.c, td.c {{ text-align:center; }}
  th.r, td.r {{ text-align:right; }}
  tbody tr:nth-child(even) td {{ background:#F7F7F7; }}
  tr.tot td {{ background:#{export_web.GREEN_FILL} !important; font-weight:bold; }}
  td.g {{ font-weight:bold; }}
  tr.gstart td {{ border-top:1.2px solid #999999; }}
  .none {{ padding:26px; color:#777; font-size:13px; text-align:center; }}
  @media print {{
    body {{ background:white; }} .bar {{ display:none; }}
    .page {{ width:auto; margin:0; padding:0; box-shadow:none; }}
    @page {{ size:A4 {facing}; margin:10mm; }}
  }}
</style></head><body>
  <div class="bar">
    <h1>{escape(title)}</h1>
    <span class="who">{subtitle}</span>
    <span class="hint">Click a heading to sort, drag it to move a column - the PDF and Excel follow.</span>
    <a class="btn dark" id="dl-pdf" href="{pdf_url}&amp;format=pdf">Download PDF</a>
    <a class="btn" id="dl-xls" href="{excel_url}&amp;format=excel">Download Excel</a>
    <a class="btn" href="#" onclick="window.print();return false;">Print</a>
    {export_web.share_button(pdf_url + "&format=pdf", title)}
  </div>
  {export_web.SHARE_JS}
  <div class="page">
    <div class="mark">{logo_html}</div>
    <div class="head">
      <div class="co">INFINIA CONTRACTING LLC</div>
      <div class="ti">{escape(title)}</div>
      {f'<div class="sub">{subtitle}</div>' if subtitle else ''}
    </div>
    <div class="sheet">{sheet}</div>
  </div>
  </div>""" + _PREVIEW_JS + """

</body></html>""")


@app.get("/export/store/report/view")
def view_store_report(kind: str = "stock", date_from: str = None, date_to: str = None,
                       q: str = "", token: str = None, site: str = None, move: str = None,
                       status: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    t = quote(auth.create_view_token(user.username), safe="")
    extra = f"&kind={quote(kind, safe='')}"
    for k, v in (("date_from", date_from), ("date_to", date_to), ("q", q), ("site", site), ("move", move), ("status", status)):
        if v:
            extra += f"&{k}={quote(str(v), safe='')}"
    if kind.startswith("mr_"):
        data = material_request_report(kind=kind[3:], status=status, q=q, db=db, user=user if kind.startswith("mr_asked") else None)
    else:
        data = store_report(kind=kind, date_from=date_from, date_to=date_to, site=site, move=move, db=db, user=None)
    rows = []
    for r in data["rows"]:
        r = {k: v for k, v in r.items() if k not in ("low", "overdue", "_done")}
        if r.get("_type_label"):
            r["item_type"] = r["_type_label"]          # 'Rental - Desarch', 'Asset', 'Consumable'
        if isinstance(r.get("by_site"), dict):
            per = r.pop("by_site")
            r["at_which_sites"] = "\n".join(f"{loc}: {_clean_export_qty(q)}"
                                             for loc, q in sorted(per.items())) or "-"
        rows.append(r)
    if q.strip() and not data.get("searched"):
        needle = q.strip().lower()
        rows = [r for r in rows if needle in " ".join(str(v) for v in r.values()).lower()]
    url = f"/export/store/report?token={t}{extra}"
    # The report's own title, the one the PDF prints - not "Usage
    # report" built back out of the url. A preview headed differently
    # from the file it previews is a different document.
    title = data.get("title") or kind.replace("mr_", "").replace("_", " ").title()
    sub = (f"{export_web._day(date_from) if date_from else 'the start'} to "
           f"{export_web._day(date_to) if date_to else 'today'}") \
        if (date_from or date_to) else f"As at {_dubai_today():%d/%m/%Y}"
    if move in MOVE_TYPES and kind == "usage":
        sub = f"{sub} · {MOVE_TYPES[move]}"
    if data.get("type_totals_text"):
        sub = f"{sub} · {data['type_totals_text']}"
    if data.get("unpriced"):
        sub = f"{sub} · {data['unpriced']} line(s) with no price yet"
    if data.get("unpriced_sites"):
        sub = f"{sub} · nothing priced yet at {', '.join(u['site'] for u in data['unpriced_sites'])}"
    if kind == "issues":
        sub = f"{sub} · " + {"returned": "what came back", "all": "issued and returned"}.get(move or "out", "still at the sites")
    if q.strip():
        sub = f'{sub} · matching "{q.strip()}"'
    return _preview_page(title, sub, rows, url, url, money_cols=data.get("money_cols"), total_cols=data.get("total_cols"))


@app.get("/export/store/purchase-report/view")
def view_lpo_report(token: str, group_by: str = "order",
                     measures: str = "orders,sub_total,vat,total",
                     date_from: str = "", date_to: str = "", supplier: str = "",
                     site: str = "", material: str = "", status: str = "issued", lpo: str = "",
                     db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    t = quote(auth.create_view_token(user.username), safe="")
    extra = f"&group_by={quote(group_by, safe='')}&measures={quote(measures, safe='')}" \
            f"&status={quote(status, safe='')}"
    for k, v in (("date_from", date_from), ("date_to", date_to), ("supplier", supplier),
                 ("site", site), ("material", material), ("lpo", lpo)):
        if v:
            extra += f"&{k}={quote(str(v), safe='')}"
    bits = []
    if date_from or date_to:
        bits.append(f"{date_from or 'the start'} to {date_to or 'today'}")
    for label, v in (("supplier", supplier), ("site", site), ("material", material), ("LPO no", lpo)):
        if v:
            bits.append(f"{label}: {v}")
    if status in ("all", "cancelled"):
        bits.append({"all": "including cancelled", "cancelled": "cancelled only"}[status])
    data = lpo_report(group_by=group_by, measures=measures, date_from=date_from,
                      date_to=date_to, supplier=supplier, site=site, material=material,
                      status=status, lpo=lpo, db=db, user=_SystemUser())
    rows = []
    for r in data["rows"]:
        row = {data["group_label"]: r["label"]}
        if group_by == "order":
            row["Date"] = r["date"]
            row["Supplier"] = r["supplier"]
            row["Project location"] = r["site"]
        for m in data["measures"]:
            row[m["label"]] = r[m["key"]]
        rows.append(row)
    url = f"/export/store/purchase-report?token={t}{extra}"
    return _preview_page(f"Purchase orders by {LPO_GROUPS.get(group_by, 'order').lower()}",
                         " &middot; ".join(bits), rows, url, url)


@app.get("/export/store/rental/view")
def view_rental_report(token: str, location: str = None, supplier: str = "",
                        db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    # A download token lasts a minute, far too short for buttons on a
    # page somebody is reading, so the page carries one of its own.
    t = quote(auth.create_view_token(user.username), safe="")
    extra = ""
    if location is not None:
        extra += f"&location={quote(location, safe='')}"
    if supplier.strip():
        extra += f"&supplier={quote(supplier.strip(), safe='')}"
    where = ("Central store" if location == CENTRAL else location) if location is not None else "Everywhere"
    rows = _rental_report_rows(db, location=location, supplier=supplier)
    total = sum(r["Quantity on rent"] for r in rows)
    url = f"/export/store/rental?token={t}{extra}"
    return _preview_page("Rental Materials On Rent",
                         f"{where} &middot; {len(rows)} line(s), {total:g} item(s) on rent",
                         rows, url, url)


@app.get("/export/store/return/{return_id}/view")
def view_hire_return(return_id: int, token: str, db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    r = db.query(models.HireReturn).filter(models.HireReturn.id == return_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="Return note not found.")
    t = quote(auth.create_view_token(user.username), safe="")
    url = f"/export/store/return/{r.id}?token={t}"
    return _return_note_html(_return_dict(r, db), url, url)


@app.get("/export/store/rental")
def export_rental_report(token: str, format: str = "pdf", location: str = None,
                          supplier: str = "", inline: bool = False,
                          db: Session = Depends(get_db)):
    """The rental picture as paper: what is on rent, from whom, standing
    where, taken on what date, and how many days it has been out."""
    auth.get_download_user_from_token(token, db)
    rows = _rental_report_rows(db, location=location, supplier=supplier)
    where = ("Central store" if location == CENTRAL
             else location if location else "everywhere")
    total = sum(r["Quantity on rent"] for r in rows)
    # a line with several deliveries carries its days as text ('120: 34 days\n30: 2 days') - read the numbers
    def _days(v):
        if isinstance(v, (int, float)):
            return v
        return max([int(x) for x in re.findall(r":\s*(\d+) days", str(v or ""))] or [0])
    oldest = max((_days(r["Days on rent"]) for r in rows), default=0)
    sub = (f"{where.capitalize() if where == 'everywhere' else where}"
           f"  |  {len(rows)} line(s), {total:g} item(s) on rent"
           + (f"  |  longest out {oldest} day(s)" if oldest else "")
           + f"  |  as at {_dubai_today().strftime('%d/%m/%Y')}")
    if supplier.strip():
        sub = f"{supplier.strip()}  |  " + sub
    title = "Rental Materials On Rent"
    if format == "excel":
        buf = export_web.build_store_report_excel(title, rows, sub)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=rental-materials.xlsx"})
    buf = export_web.build_store_report_pdf(title, rows, sub)
    disp = "inline" if inline else "attachment"
    return StreamingResponse(buf, media_type="application/pdf",
                             headers={"Content-Disposition": f"{disp}; filename=rental-materials.pdf"})


@app.get("/export/store/return/{return_id}")
def export_hire_return(return_id: int, token: str, format: str = "pdf",
                        inline: bool = False, db: Session = Depends(get_db)):
    """The return note as paper. Kept under /export/store/ because the
    proxy forwards only prefixes it already knows - an invented one has
    cost a round trip more than once."""
    auth.get_download_user_from_token(token, db)
    r = (db.query(models.HireReturn).options(joinedload(models.HireReturn.lines))
           .filter(models.HireReturn.id == return_id).first())
    if not r:
        raise HTTPException(status_code=404, detail="Return note not found.")
    note = _return_dict(r, db)
    safe = r.ref.replace("/", "")
    if format == "excel":
        buf = export_web.build_hire_return_excel(note)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={safe}.xlsx"})
    buf = export_web.build_hire_return_pdf(note)
    disp = "inline" if inline else "attachment"
    return StreamingResponse(buf, media_type="application/pdf",
                             headers={"Content-Disposition": f"{disp}; filename={safe}.pdf"})


@app.get("/export/purchase/{order_id}")
def export_purchase_order(order_id: int, token: str, format: str = "pdf",
                           inline: bool = False, db: Session = Depends(get_db)):
    auth.get_download_user_from_token(token, db)
    o = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == order_id).first()
    if not o:
        raise HTTPException(status_code=404, detail="Purchase order not found.")
    d = _lpo_for_print(o)
    safe = o.ref.replace("/", "")
    if format == "excel":
        buf = export_web.build_lpo_excel(d)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={safe}.xlsx"})
    buf = export_web.build_lpo_pdf(d)
    # inline shows it in the browser instead of dropping a file in
    # Downloads - so an order can be read before deciding to keep it.
    how = "inline" if inline else "attachment"
    return StreamingResponse(buf, media_type="application/pdf",
        headers={"Content-Disposition": f"{how}; filename={safe}.pdf"})


# An order prints the signature at 34mm by 13mm. A phone photo of one
# runs to several megabytes and thirty times the pixels that size can
# show, and every PDF then pays to scale it down again - and it rides
# along in every backup. Brought to a size the paper can actually use.
SIGNATURE_MAX_PX = 800


def _tidy_signature(data: bytes, filename: str = "") -> tuple:
    """(bytes, extension) for a signature at a size the paper can use.

    Returns the original untouched if the imaging library is missing -
    an upload must never fail because a picture could not be shrunk.
    """
    fallback = "jpg" if (filename or "").lower().endswith((".jpg", ".jpeg")) else "png"
    try:
        from PIL import Image, ImageOps
    except Exception:
        return data, fallback
    try:
        img = Image.open(io.BytesIO(data))
        # A photo taken sideways carries its rotation as metadata that a
        # PDF ignores, so the signature printed on its side.
        img = ImageOps.exif_transpose(img)
        if max(img.size) > SIGNATURE_MAX_PX:
            img.thumbnail((SIGNATURE_MAX_PX, SIGNATURE_MAX_PX), Image.LANCZOS)
        transparent = img.mode in ("RGBA", "LA", "P") and (
            "transparency" in img.info or img.mode in ("RGBA", "LA"))
        out = io.BytesIO()
        if transparent:
            # A signature cut out of its background: the transparency is
            # the valuable part, so it stays a PNG.
            img.convert("RGBA").save(out, format="PNG", optimize=True)
            ext = "png"
        else:
            # A photograph of a signature on paper. Ink is grey on white,
            # so colour carries nothing, and JPEG holds a photograph in a
            # fraction of what a lossless format needs. Saved without the
            # camera's metadata, which also records where it was taken.
            img.convert("L").save(out, format="JPEG", quality=85, optimize=True)
            ext = "jpg"
        shrunk = out.getvalue()
        return (shrunk, ext) if len(shrunk) < len(data) else (data, fallback)
    except Exception:
        return data, fallback     # an unreadable image is the upload's problem


@app.post("/store/purchase/signature")
async def upload_signature(file: UploadFile = File(...), kind: str = "lpo", earlier: int = 0, name: str = "",
                            db: Session = Depends(get_db),
                            user: models.User = Depends(require_screen("settings_company"))):
    """The authorised signature, printed on every order (kind=lpo) or on
    every tax / proforma invoice (kind=invoice). Uploaded once each."""
    if kind not in export_web.SIGNATURE_KINDS:
        raise HTTPException(status_code=400, detail="Which signature: lpo or invoice?")
    label, paths = export_web.SIGNATURE_KINDS[kind]
    data = await file.read()
    if len(data) > 8_000_000:
        raise HTTPException(status_code=400, detail="Signature image must be under 8 MB.")
    if not (file.filename or "").lower().endswith((".png", ".jpg", ".jpeg")):
        raise HTTPException(status_code=400, detail="Use a PNG or JPG image.")
    data, ext = _tidy_signature(data, file.filename or "")
    if kind == "lpo" and earlier:
        # the signature the orders before the current one went out with - kept on record, the current one stays
        tmp = os.path.join(export_web.DATA_DIR, f"_sig_upload.{ext}")
        with open(tmp, "wb") as f:
            f.write(data)
        export_web.sig_record("lpo", tmp, "", (name or "").strip()[:60])
        os.remove(tmp)
        log_action(db, user.id, "upload_signature", f"LPO signature for the earlier orders: {file.filename or ''}")
        return {"ok": True, "detail": "Saved - the orders sent before the current signature print with this one."}
    target = os.path.join(export_web.DATA_DIR, os.path.basename(paths[0]).rsplit(".", 1)[0] + "." + ext)
    try:
        # Only one signature of each kind is ever held, so the other spelling goes.
        for other in paths:
            if other != target and os.path.exists(other):
                try:
                    os.remove(other)
                except OSError:
                    pass
        with open(target, "wb") as f:
            f.write(data)
    except Exception as e:
        # Said out loud rather than swallowed: an upload that fails
        # quietly means orders go out unsigned and nobody knows why.
        raise HTTPException(status_code=500,
                            detail=f"Could not save the signature to {target}: {e}")
    if not os.path.exists(target):
        raise HTTPException(status_code=500, detail="The signature did not save - check the server's disk.")
    if kind == "lpo":                  # from now on: orders made from this moment print with it; earlier ones keep theirs
        try:
            export_web.sig_record("lpo", target, datetime.utcnow().isoformat(timespec="seconds"), (name or "").strip()[:60])
        except Exception as e:
            print("signature history:", e)
    log_action(db, user.id, "upload_signature",
               f"{label}: {file.filename or ''} -> {os.path.basename(target)}, {len(data)/1024:.0f} KB")
    return {"ok": True, "detail": f"Signature saved - it prints on every {'invoice' if kind == 'invoice' else 'purchase order'}.",
            "path": target, "bytes": len(data)}


@app.get("/store/purchase/signature-status")
def signature_status(kind: str = "lpo", user: models.User = Depends(require_any_screen("approvals", "accounts_invoices"))):
    # The path comes back too, so where it went can be checked on the
    # server without guessing.
    if kind not in export_web.SIGNATURE_KINDS:
        raise HTTPException(status_code=400, detail="Which signature: lpo or invoice?")
    path = export_web.invoice_signature_file() if kind == "invoice" else export_web.signature_file()
    out = {"present": bool(path), "path": path or export_web.SIGNATURE_KINDS[kind][1][0],
           "bytes": os.path.getsize(path) if path else 0}
    if kind == "lpo":
        out["history"] = [{"from": e.get("from") or "", "name": e.get("name") or ""} for e in export_web.sig_history("lpo")]
    if kind == "invoice" and not path:
        out["fallback"] = bool(export_web.signature_file())      # invoices print the LPO one meanwhile
    return out


@app.get("/export/store/report")
def export_store_report(kind: str = "stock", format: str = "excel",
                         date_from: str = None, date_to: str = None,
                         q: str = "", token: str = None, inline: bool = False,
                         site: str = None, move: str = None, status: str = "",
                         db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    # Material-request reports live under a different builder to the
    # stock ones, but both export through the same formatter.
    if kind.startswith("mr_"):
        data = material_request_report(kind=kind[3:], status=status, q=q, db=db, user=user if kind.startswith("mr_asked") else None)
    else:
        data = store_report(kind=kind, date_from=date_from, date_to=date_to, site=site, move=move, db=db, user=None)
    # Dates read the way they are said, here as on the rows themselves.
    sub = ""
    if date_from or date_to:
        sub = (f"{export_web._day(date_from) if date_from else 'the start'} to "
               f"{export_web._day(date_to) if date_to else 'today'}")
    else:
        sub = f"As at {_dubai_today():%d/%m/%Y}"
    # On screen the site split opens as its own panel; on paper there is
    # nowhere to expand, so it becomes a readable column instead of a
    # raw mapping.
    rows = []
    for r in data["rows"]:
        r = {k: v for k, v in r.items() if k not in ("low", "overdue", "_done")}
        if r.get("_type_label"):
            r["item_type"] = r["_type_label"]          # 'Rental - Desarch', 'Asset', 'Consumable'
        if isinstance(r.get("by_site"), dict):
            per = r.pop("by_site")
            # One site per line. Twenty sites on one line read as a
            # number soup; stacked, the cell reads top to bottom.
            r["at_which_sites"] = "\n".join(f"{loc}: {_clean_export_qty(q)}"
                                             for loc, q in sorted(per.items())) or "-"
        rows.append(r)
    # What was typed in "Search within this report" narrows the download
    # too. Typing "asset" and getting the whole store on paper was the
    # complaint; the file now holds what the screen showed.
    q = (q or "").strip().lower()
    if q:
        if not data.get("searched"):      # the request builder has already searched its own way
            rows = [r for r in rows if q in " ".join(str(v) for v in r.values()).lower()]
        sub = f'{sub} · matching "{q}"'
    if move in MOVE_TYPES and kind == "usage":
        sub = f"{sub} · {MOVE_TYPES[move]}"
    if data.get("type_totals_text"):
        sub = f"{sub} · {data['type_totals_text']}"
    if data.get("unpriced"):
        sub = f"{sub} · {data['unpriced']} line(s) with no price yet"
    if data.get("unpriced_sites"):
        sub = f"{sub} · nothing priced yet at {', '.join(u['site'] for u in data['unpriced_sites'])}"
    if kind == "issues":
        sub = f"{sub} · " + {"returned": "what came back", "all": "issued and returned"}.get(move or "out", "still at the sites")
    data = {**data, "rows": rows}
    cols_kw = {k: data[k] for k in ("money_cols", "total_cols") if data.get(k)}
    if format == "pdf":
        buf = export_web.build_store_report_pdf(data["title"], data["rows"], sub, **cols_kw)
        media, ext = "application/pdf", "pdf"
    else:
        buf = export_web.build_store_report_excel(data["title"], data["rows"], sub, **cols_kw)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
    name = f"{kind}_{_dubai_today().isoformat()}.{ext}"
    how = "inline" if (inline and format == "pdf") else "attachment"
    return StreamingResponse(buf, media_type=media,
                              headers={"Content-Disposition": f'{how}; filename="{name}"'})


@app.get("/export/store/request/{req_id}")
def export_material_request(req_id: int, token: str = None, format: str = "pdf",
                             db: Session = Depends(get_db)):
    auth.get_download_user_from_token(token, db)
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    if not mr:
        raise HTTPException(status_code=404, detail="Request not found")
    if format == "excel":
        rows, sub = _mr_report_rows(mr)
        buf = export_web.build_store_report_excel(mr.ref, rows, sub)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{mr.ref}.xlsx"'})
    buf = export_web.build_material_request_pdf(_mr_out(mr))
    return StreamingResponse(buf, media_type="application/pdf",
                              headers={"Content-Disposition": f'attachment; filename="{mr.ref}.pdf"'})


def _mr_report_rows(mr):
    """One request's lines as a report, for the preview and the sheet."""
    d = _mr_out(mr)
    rows = [{"material": l.get("description") or l.get("item_name") or "-",
              "qty_requested": l.get("qty_requested") or 0,
              "unit": l.get("unit") or "-",
              "qty_approved": l.get("qty_approved") or 0,
              "qty_received": l.get("qty_received") or 0,
              "purpose": l.get("purpose") or "-",
              "status": (l.get("status") or "-").title()}
            for l in (d.get("lines") or [])]
    bits = [f"Site {d.get('site') or '-'}", f"Asked by {d.get('requested_by') or '-'}"]
    if d.get("requested_on"):
        bits.append(export_web._day(d["requested_on"]))
    if d.get("needed_by"):
        bits.append("needed by " + export_web._day(d["needed_by"]))
    bits.append((d.get("status") or "").title())
    return rows, "  |  ".join(b for b in bits if b)


@app.get("/export/store/request/{req_id}/view")
def view_material_request(req_id: int, token: str = None, db: Session = Depends(get_db)):
    """A request as the sheet that prints."""
    user = auth.get_download_user_from_token(token, db)
    t = quote(auth.create_view_token(user.username), safe="")
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    if not mr:
        raise HTTPException(status_code=404, detail="Request not found")
    rows, sub = _mr_report_rows(mr)
    url = f"/export/store/request/{mr.id}?token={t}"
    # The request prints on a portrait page, so it previews on one.
    return _preview_page(mr.ref, sub, rows, url, url, orientation="portrait")


# ======================================================================
# OFFICE HR & PAYROLL
# ======================================================================
# Everything here lives under /employees/ deliberately. nginx forwards a
# fixed list of prefixes to this application and anything outside it
# never arrives - a new /hr/ prefix would work in testing and 404 the
# moment it went live. /employees is already on that list.
#
# Office staff are paid a monthly figure with only the exceptions
# entered. Twenty people and twelve leave events in a month: recording
# attendance for each of them daily would be six hundred entries to
# capture those twelve, which nobody sustains and which becomes fiction
# within two cycles.

HR = Depends(require_screen("hrpayroll"))
# The expiry lists show no pay, so a login can be given them on their own.
DOCS = Depends(require_any_screen("expiry", "hrpayroll"))


def _require_docs_reader(user):
    if not any(s in effective_permissions(user) for s in ("expiry", "hrpayroll")):
        raise HTTPException(status_code=403, detail="Ask an admin for Expiry Reminder.")

# Gratuity: 21 days' basic wage per year for the first five years, 30
# days a year after that, on completion of one year. The figures the
# app shows are indicative until Infinia's PRO has confirmed them
# against current law - which is why the rule sits here, in one place,
# rather than being spelled out wherever a number is needed.
GRATUITY_DAYS_FIRST_5 = 21
GRATUITY_DAYS_AFTER_5 = 30
GRATUITY_MIN_YEARS = 1


def _hr_company(db, company_id=None, name=None):
    q = db.query(models.Company)
    if company_id:
        return q.filter(models.Company.id == company_id).first()
    if name:
        return q.filter(func.lower(models.Company.name) == str(name).strip().lower()).first()
    return None


def _company_dict(c):
    return {"id": c.id, "name": c.name, "short_name": c.short_name,
            "code_prefix": c.code_prefix, "trn": c.trn, "wps_id": c.wps_id,
            "address": c.address or "", "active": c.active}


@app.get("/employees/companies")
def list_companies(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    # The names of the companies are on every card and order; any login
    # may read them. Changing one is still HR business (below).
    rows = db.query(models.Company).order_by(models.Company.name).all()
    return [_company_dict(c) for c in rows]


@app.post("/employees/companies")
def save_company(payload: dict = Body(...), db: Session = Depends(get_db),
                  user: models.User = Depends(require_any_screen("hrpayroll", "settings_companies"))):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="A company needs a name.")
    c = None
    if payload.get("id"):
        c = db.query(models.Company).filter(models.Company.id == payload["id"]).first()
    if not c:
        c = _hr_company(db, name=name)
    if not c:
        c = models.Company(name=name)
        db.add(c)
    c.name = name
    for f in ("short_name", "code_prefix", "trn", "wps_id", "address"):
        if f in payload:
            setattr(c, f, (payload.get(f) or "").strip())
    db.commit(); db.refresh(c)
    log_action(db, user.id, "company_saved", c.name)
    return _company_dict(c)


# ---- The staff record -------------------------------------------------

def _gross(e):
    return round((e.basic_salary or 0) + (e.allowance or 0), 2)


def _service_years(e, upto=None):
    if not e.joined_on:
        return 0.0
    end = upto or _dubai_today()
    if e.terminated_on and e.terminated_on < end:
        end = e.terminated_on
    return max((end - e.joined_on).days / 365.25, 0.0)


def _unpaid_days(db, e, upto, split=False):
    """Days that do not count as service, up to a date: unpaid absence and
    unpaid leave, and - company rule (11 Oct 2026) - annual vacation days
    too. split=True gives (unpaid, vacation) separately for display."""
    if db is None or not e.joined_on:
        return (0.0, 0.0) if split else 0.0
    rows = (db.query(models.StaffLeave)
              .filter(models.StaffLeave.employee_id == e.id,
                      models.StaffLeave.on_date >= e.joined_on,
                      models.StaffLeave.on_date <= upto).all())
    by_month = {}
    for l in rows:
        by_month.setdefault((l.on_date.year, l.on_date.month), []).append(l)
    total = vac = 0.0
    for (y, m), ls in by_month.items():
        # The whole month is judged, so the paid sick day is counted the
        # way the salary counted it.
        a = date(y, m, 1)
        b = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
        for l, _, unpaid, _ in _judge_days([x for x in ls]):   # as entered: the run-on Sunday is a salary rule, not service
            if l.on_date > upto:
                continue
            if _leave_kind(l) == "vacation":
                vac += l.portion or 1.0          # company rule: vacation is not service
            else:
                total += unpaid
    if split:
        return round(total, 2), round(vac, 2)
    return round(total + vac, 2)


def _labour_not_service(db, e, upto):
    """A labourer's days that are not service, from the attendance grid:
    Absent (unpaid) and Leave (his vacation - company rule), half days by
    the half. Returns (unpaid, vacation)."""
    if db is None or not e.joined_on:
        return 0.0, 0.0
    unpaid = vac = 0.0
    for am, pm in (db.query(models.DailyRow.am, models.DailyRow.pm)
                     .filter(models.DailyRow.emp_no == e.emp_no,
                             models.DailyRow.full_date >= e.joined_on,
                             models.DailyRow.full_date <= upto,
                             or_(func.lower(models.DailyRow.am).in_(("absent", "leave")),
                                 func.lower(models.DailyRow.pm).in_(("absent", "leave")))).all()):
        for half in (am, pm):
            h = (half or "").strip().lower()
            if h == "absent":
                unpaid += 0.5
            elif h == "leave":
                vac += 0.5
    return round(unpaid, 2), round(vac, 2)


DAY_BASIC_PER_30_FROM = date(2026, 12, 8)   # owner, 08/12/2026: a day's basic = basic / 30 (was basic x 12 / 365)


def day_basic_rule(e, end=None):
    """(numerator, denominator, words) of a day's basic for gratuity and unused leave: basic / 30 for everyone
    working on or after 08/12/2026 and everyone after them; someone whose service ended before then (his last
    working day, `end`, or his leaving date) keeps basic x 12 / 365, as he was paid - the same in the preview, the
    payment and any reprint."""
    left = end or getattr(e, "terminated_on", None)
    if left and left < DAY_BASIC_PER_30_FROM:
        return 12, 365, "basic x 12 / 365"
    return 1, 30, "basic / 30"


LEAVE_IS_SERVICE_FROM = date(2026, 12, 19)   # owner, 19/12/2026: annual leave counts as service again (UAE law)


ALL_DAYS_SERVICE_FROM = date(2026, 12, 26)   # owner, 25/12/2026: F category's gratuity matches MOHRE - every service day counts
ALL_DAYS_SERVICE_CODES = ("F-",)               # only the F category (codes F-...); D and every other category: not


def all_days_are_service(e, end=None):
    """F CATEGORY only (codes F-...): every day of service counts for gratuity, as MOHRE's calculation - anyone whose last working day is on or after
    26/12/2026 (or still working). Leavers before then keep the figure they were settled on (F-742 was settled
    25/12/2026 with an adjustment line to MOHRE's figure)."""
    if getattr(e, "staff", False) or not str(getattr(e, "emp_no", "") or "").strip().upper().startswith(ALL_DAYS_SERVICE_CODES):
        return False                  # every other category (D, office, local staff): absences are unpaid leave, out of service
    left = end or getattr(e, "terminated_on", None)
    return not (left and left < ALL_DAYS_SERVICE_FROM)


def leave_is_service(e, end=None):
    """Annual leave counted as gratuity service - everyone working on or after 19/12/2026. Someone whose service
    ended before then keeps the 11/10/2026 rule (vacation not service), as he was settled."""
    left = end or getattr(e, "terminated_on", None)
    return not (left and left < LEAVE_IS_SERVICE_FROM)


def _earned_by(e, d):
    """Annual leave earned by law by a date: none before 6 full months, then 2 days for each full month served,
    30 a year from the first year on."""
    j = e.joined_on
    months = (d.year - j.year) * 12 + (d.month - j.month) - (1 if d.day < j.day else 0)
    if months < 6:
        return 0.0
    return 2.0 * months if months < 12 else 24.0 + 2.5 * (months - 12) + 6.0


def _first_year_leave(db, e, upto):
    """Leave taken before one year of service, for gratuity (owner, 19/12/2026): the days within the leave earned by
    law at the time count as service, the rest stay out. Returns (unpaid days that count, vacation days that stay out).
    Office staff: a vacation started before the first year is kept as unpaid leave in the pay (since 17/11/2026 - no
    leave salary then, balance kept) - found by its reason or its annual-leave spell, and only the days the payroll
    left unpaid; an older one entered as vacation is limited the same way. Labour: the Leave halves on the grid."""
    if db is None or not e.joined_on:
        return 0.0, 0.0
    try:
        anniversary = e.joined_on.replace(year=e.joined_on.year + 1)
    except ValueError:
        anniversary = e.joined_on.replace(year=e.joined_on.year + 1, day=28)
    days = []                                    # (date, portion, "unpaid" | "vacation")
    if e.staff:
        annual = {_lr_batch(rid) for rid, in db.query(models.LeaveRecord.id).filter(
            models.LeaveRecord.employee_id == e.id, models.LeaveRecord.leave_type == "annual",
            models.LeaveRecord.status.in_(("approved", "returned"))).all()}
        rows = (db.query(models.StaffLeave)
                  .filter(models.StaffLeave.employee_id == e.id, models.StaffLeave.on_date >= e.joined_on,
                          models.StaffLeave.on_date <= upto)
                  .order_by(models.StaffLeave.on_date).all())
        for l in rows:
            k = _leave_kind(l)
            if k == "unpaid" and ("before one year of service" in (l.reason or "") or (l.batch or "") in annual):
                if (l.pay_rule or "") == "paid":
                    continue                     # paid after all: not among the unpaid days in the first place
                days.append((l.on_date, l.portion or 1.0, "unpaid"))
            elif k == "vacation" and l.on_date < anniversary:
                days.append((l.on_date, l.portion or 1.0, "vacation"))
    else:
        for d, am, pm in (db.query(models.DailyRow.full_date, models.DailyRow.am, models.DailyRow.pm)
                            .filter(models.DailyRow.emp_no == e.emp_no, models.DailyRow.full_date >= e.joined_on,
                                    models.DailyRow.full_date < anniversary, models.DailyRow.full_date <= upto,
                                    or_(func.lower(models.DailyRow.am) == "leave", func.lower(models.DailyRow.pm) == "leave"))
                            .order_by(models.DailyRow.full_date).all()):
            n = sum(0.5 for h in (am, pm) if (h or "").strip().lower() == "leave")
            days.append((d, n, "vacation"))
    used = counted_unpaid = out_vac = 0.0
    for d, n, kind in days:
        # office and local staff: no annual leave before one year (owner, 31/12/2026) - leave taken then is unpaid
        # leave, out of service (IC024, IC023, IC025); labour keeps the earned-leave limit of 19/12/2026
        ok = 0.0 if (e.staff and STAFF_FIRST_YEAR_OUT) else max(min(n, _earned_by(e, d) - used), 0.0)
        used += ok
        if kind == "unpaid":
            counted_unpaid += ok
        else:
            out_vac += n - ok
    return round(counted_unpaid, 2), round(out_vac, 2)


def gratuity_detail(e, db=None, upto=None):
    """End-of-service gratuity to date, and how it is worked out.

    UAE Federal Decree-Law 33 of 2021, article 51, for a full-time
    employee who has served at least a year: 21 days' basic wage for each
    of the first five years, 30 days for each year after, in proportion
    for part of a year, never more than two years' wage in total.

    How it is worked out:
      * a day's wage is the basic / 30 (owner, 08/12/2026; basic x 12 / 365
        before - kept for those who left before then, see day_basic_rule);
      * days of unpaid absence are not service and are taken out;
      * the two-year cap is two years of the basic.
    Gratuity is on the basic wage only, which is why a rise put on the
    allowance leaves it where it is. Nationals on GPSSA, and anyone
    marked as not entitled (staff paid in cash), accrue none.
    """
    scheme = e.scheme or "gratuity"
    out = {"amount": 0.0, "entitled": scheme == "gratuity", "scheme": scheme,
           "service_days": 0, "unpaid_days": 0.0, "years": 0.0, "daily": 0.0,
           "days": 0.0, "capped": False, "why": ""}
    if scheme != "gratuity":
        out["why"] = "GPSSA pension instead" if scheme == "pension" else "Not entitled"
        return out
    if not e.joined_on:
        out["why"] = "No joining date on file"
        return out
    end = upto or _dubai_today()
    if e.terminated_on and e.terminated_on < end:
        end = e.terminated_on
    service = max((end - e.joined_on).days + 1, 0)
    unpaid_only, vacation = (_unpaid_days(db, e, end, split=True) if e.staff
                             else _labour_not_service(db, e, end))
    past = round(float(getattr(e, "past_not_service", 0) or 0), 2)
    out["first_year_counted"] = 0.0
    if leave_is_service(e, end):
        # annual leave is service (UAE law); leave taken in the first year only as far as it was earned by then -
        # genuine unpaid leave, absence and first-year leave beyond what was earned stay out
        fy_unpaid, fy_out = _first_year_leave(db, e, end)
        fy_unpaid = min(fy_unpaid, unpaid_only)
        unpaid_only = round(unpaid_only - fy_unpaid, 2)
        vacation = fy_out
        out["first_year_counted"] = fy_unpaid
    out["mohre"] = False
    if all_days_are_service(e, end):
        # owner, 25/12/2026: labour's gratuity as MOHRE works it out - every day from joining to the last working day counts,
        # absences, unpaid leave and days entered before the app included (F-742: MOHRE 1,408 against 1,336.71)
        unpaid_only = vacation = past = 0.0
        out["first_year_counted"] = 0.0
        out["mohre"] = True
    unpaid = round(unpaid_only + vacation + past, 2)
    out["vacation_days"] = vacation
    out["unpaid_only_days"] = unpaid_only
    out["past_days"] = past
    out["past_note"] = getattr(e, "past_not_service_note", "") or ""
    years = max(service - unpaid, 0) / 365.0
    basic = e.basic_salary or 0
    dn, dd, dhow = day_basic_rule(e, end)
    daily = basic * dn / dd
    out.update(service_days=service, unpaid_days=unpaid, years=round(years, 3),
               daily=round(daily, 2), daily_how=dhow)
    if years < GRATUITY_MIN_YEARS:
        out["why"] = "Under one year's service"
        return out
    days = min(years, 5) * GRATUITY_DAYS_FIRST_5 + max(years - 5, 0) * GRATUITY_DAYS_AFTER_5
    amount = days * daily
    cap = basic * 24
    out["days"] = round(days, 2)
    if amount > cap:
        amount, out["capped"] = cap, True
    # Exact - no rounded day rate - and cut DOWN to the fils (owner, 31/10/2026: never a fraction of a fils extra),
    # for office and labour alike, so the Gratuity screens agree with the final settlement paper.
    from fractions import Fraction as _Fr
    _yx = _Fr(str(max(service - unpaid, 0))) / 365
    _bx = _Fr(str(basic))
    amount = min((min(_yx, 5) * GRATUITY_DAYS_FIRST_5 + max(_yx - 5, 0) * GRATUITY_DAYS_AFTER_5) * _bx * dn / dd, _bx * 24)
    out["amount"] = pcyc.fils_down(amount) + 0.0
    out["why"] = (f"{years:.2f} yrs x {'21' if years <= 5 else '21/30'} days = {days:.1f} days"
                  f" x {daily:,.2f} a day ({dhow.replace('basic', f'basic {basic:,.0f}')})"
                  + (f", {unpaid:g} absent / leave day(s) not counted" if unpaid else "")
                  + (", capped at two years' basic" if out["capped"] else ""))
    return out


def gratuity_for(e, upto=None, db=None):
    return gratuity_detail(e, db, upto)["amount"]


def _staff_dict(e, db=None):
    return {
        "id": e.id, "emp_no": e.emp_no, "name": e.name,
        "designation": e.designation or e.trade or "",
        "company_id": e.company_id, "company": e.company or "",
        "joined_on": e.joined_on.isoformat() if e.joined_on else "",
        "basic": round(e.basic_salary or 0, 2),
        "allowance": round(e.allowance or 0, 2),
        "gross": _gross(e),
        "contract_basic": round(e.contract_basic or 0, 2),
        "basic_pct": round((e.basic_salary or 0) / _gross(e) * 100, 1) if _gross(e) else 0,
        "pay_route": e.pay_route or "wps", "iban": e.iban or "",
        "scheme": e.scheme or "gratuity", "pension": round(e.pension or 0, 2),
        "pay_group": e.pay_group or "staff",
        "probation_end": e.probation_end.isoformat() if e.probation_end else "",
        "notice_days": e.notice_days or 30,
        "terminated_on": e.terminated_on.isoformat() if e.terminated_on else "",
        "years": round(_service_years(e), 2),
        "gratuity": (g := gratuity_detail(e, db))["amount"],
        "gratuity_why": g["why"], "gratuity_entitled": g["entitled"],
        "gratuity_daily": g["daily"], "gratuity_days": g["days"], "gratuity_daily_how": g.get("daily_how", ""),
        "active": e.active,
    }


@app.get("/employees/staff")
def list_staff(company_id: int = None, include_left: bool = False,
                db: Session = Depends(get_db), user: models.User = HR):
    """The office staff list - everyone paid a monthly figure."""
    q = db.query(models.Employee).filter(models.Employee.staff == True)  # noqa: E712
    if company_id:
        q = q.filter(models.Employee.company_id == company_id)
    if not include_left:
        q = q.filter(models.Employee.active == True)  # noqa: E712
    rows = q.order_by(models.Employee.emp_no).all()
    # Each person's gratuity is worked out once and the total added from
    # those - working it out a second time for the total doubled the
    # database trips on the busiest office screen.
    out = [_staff_dict(e, db) for e in rows]
    return {"rows": out, "total_gratuity": round(sum(r["gratuity"] or 0 for r in out), 2)}


@app.post("/employees/staff")
def add_staff(payload: dict = Body(...), db: Session = Depends(get_db),
               user: models.User = HR):
    """A new member of the office staff.

    Created here rather than in Master Data, which is the labour list:
    office staff never appear on the attendance grid or the salary
    cards, and a new accountant should not have to be added as a
    labourer first and converted afterwards.
    """
    emp_no = norm_emp_no(payload.get("emp_no"))
    name = str(payload.get("name") or "").strip().upper()
    if not emp_no or not name:
        raise HTTPException(status_code=400, detail="A staff code and a name are both needed.")
    if find_by_code(db, emp_no):
        raise HTTPException(status_code=400,
            detail=f"{emp_no} is already in use. Pick the next free code.")
    if not payload.get("company_id"):
        raise HTTPException(status_code=400, detail="Which company is he employed by?")
    if not _as_date(payload.get("joined_on")):
        raise HTTPException(status_code=400,
            detail="A joining date is needed - service and gratuity run from it.")
    # Staff paid in cash are not given gratuity - the house rule.
    if not payload.get("scheme"):
        payload["scheme"] = "none" if (payload.get("pay_route") or "") == "cash" else "gratuity"
    e = models.Employee(emp_no=emp_no, name=name,
                         trade=(payload.get("designation") or "").strip(),
                         pay_type="fixed", staff=True, active=True)
    db.add(e); db.commit()
    return save_staff(emp_no, payload, db=db, user=user)


@app.get("/employees/staff/{emp_no}/file")
def staff_file(emp_no: str, db: Session = Depends(get_db), user: models.User = HR):
    """Everything on file for one person, on one page: salary and its
    history, loans, absence, and the gratuity working."""
    e = _staff_by_code(db, emp_no)
    loans = [l for l in list_loans(db=db, user=user)["rows"] if l["emp_no"] == e.emp_no]
    leave = [r for r in list_leave(month_year="", emp_no=e.emp_no, db=db, user=user)["rows"]]
    hist = sorted(list_increments(emp_no=e.emp_no, db=db, user=user)["rows"],
                  key=lambda r: r["effective_on"])
    return {"staff": _staff_dict(e, db), "gratuity": gratuity_detail(e, db),
            "loans": loans, "loan_total": round(sum(l["amount"] for l in loans), 2),
            "loan_repaid": round(sum(l["repaid"] for l in loans), 2),
            "loan_balance": round(sum(l["balance"] for l in loans if not l["closed"]), 2),
            "leave": leave, "leave_days": round(sum(r["days_total"] for r in leave), 2),
            "unpaid_days": round(sum(r["unpaid_days"] for r in leave), 2),
            "history": hist}


@app.get("/employees/staff/{emp_no}/leave")
def staff_leave_balance(emp_no: str, db: Session = Depends(get_db), user: models.User = HR):
    """His leave on the staff record (10/12/2026): earned - taken - paid as leave salary = unused."""
    import people
    e = _staff_by_code(db, emp_no)
    p = db.query(models.PeopleProfile).filter(models.PeopleProfile.employee_id == e.id).first()
    g = "labour" if not e.staff else ("local" if (e.pay_group or "") == "local" else "office")
    return people.leave_state(db, e, p, g)


@app.put("/employees/staff/{emp_no}")
def save_staff(emp_no: str, payload: dict = Body(...), db: Session = Depends(get_db),
                user: models.User = HR):
    """The office side of one person's record.

    Basic and allowance are set here only when a record is first put on
    file or corrected. A rise goes through the increment screen instead,
    so the reason and the date are kept rather than a figure quietly
    changing.
    """
    e = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
    if not e:
        raise HTTPException(status_code=404, detail=f"No worker with number {emp_no}.")
    e.staff = True
    if payload.get("company_id"):
        c = _hr_company(db, company_id=payload["company_id"])
        if not c:
            raise HTTPException(status_code=400, detail="That company is not on file.")
        e.company_id = c.id
        e.company = c.short_name or c.name
    e._iban_before = (e.iban or "").strip()
    for f in ("designation", "pay_route", "iban", "scheme", "pay_group"):
        if f in payload:
            setattr(e, f, (payload.get(f) or "").strip())
    if (e.pay_group or "staff") not in ("staff", "local"):
        e.pay_group = "staff"
    if e.pay_group == "local" and (e.scheme or "gratuity") != "pension":
        # The local statement is the nationals on GPSSA. Household and
        # everyone else are paid on the office statement.
        raise HTTPException(status_code=400, detail="The local staff statement is for UAE nationals on GPSSA "
                            "pension. Household and other staff are paid on the office staff statement.")
    # The People register follows the statement he is paid on.
    prof = db.query(models.PeopleProfile).filter(models.PeopleProfile.employee_id == e.id).first()
    if "leave_paid_before" in payload:
        # leave days paid as leave salary before the app (10/12/2026) - off the leave balance and the final settlement
        try:
            lpb = max(float(str(payload.get("leave_paid_before") or 0).replace(",", "")), 0.0)
        except ValueError:
            raise HTTPException(status_code=400, detail="Leave days paid before the app: a number of days, e.g. 30.")
        if not prof:
            prof = models.PeopleProfile(employee_id=e.id, group="local" if e.pay_group == "local" else "office")
            db.add(prof)
        if round(prof.leave_paid_before or 0, 1) != round(lpb, 1):
            log_action(db, user.id, "leave_paid_before", f"{e.emp_no} {e.name}: leave days paid before the app "
                       f"{prof.leave_paid_before or 0:g} -> {lpb:g}")
        prof.leave_paid_before = lpb
    if prof and prof.group in ("office", "local"):
        prof.group = "local" if e.pay_group == "local" else "office"
    was = (round(e.basic_salary or 0, 2), round(e.allowance or 0, 2))
    iban_was = (getattr(e, "_iban_before", None))
    for f, col in (("joined_on", "joined_on"), ("probation_end", "probation_end")):
        if f in payload:
            setattr(e, col, _as_date(payload.get(f)))
    for f, col in (("basic", "basic_salary"), ("allowance", "allowance"),
                   ("contract_basic", "contract_basic"), ("pension", "pension")):
        if f in payload and payload.get(f) not in (None, ""):
            setattr(e, col, float(payload[f] or 0))
    if "notice_days" in payload:
        e.notice_days = int(payload.get("notice_days") or 30)
    e.total_salary = _gross(e)
    # A salary changed here, once there is a history, is a correction and
    # is written into the history as one. Otherwise the next cycle opened
    # would bring back the last figure the history holds and quietly undo
    # the edit.
    now = (round(e.basic_salary or 0, 2), round(e.allowance or 0, 2))
    history = db.query(models.SalaryChange).filter(
        models.SalaryChange.employee_id == e.id).all()
    if history and now != was:
        only_joining = all(h.kind == "joining" for h in history)
        if only_joining:
            # Nothing has happened since he joined: the joining figure
            # itself was wrong, so it is put right rather than stacked on.
            for h in history:
                h.basic, h.allowance = now
        else:
            db.add(models.SalaryChange(
                employee_id=e.id, effective_on=_dubai_today().replace(day=1),
                kind="correction", basic=now[0], allowance=now[1],
                amount=round(sum(now) - sum(was), 2),
                reason=(payload.get("reason") or "Corrected on the staff record").strip(),
                created_by=user.id))
    # A joining figure, so the salary history starts from something.
    if e.joined_on and not history:
        db.add(models.SalaryChange(
            employee_id=e.id, effective_on=e.joined_on, kind="joining",
            basic=e.basic_salary or 0, allowance=e.allowance or 0, amount=0,
            reason="On joining", created_by=user.id))
    db.commit(); db.refresh(e)
    log_action(db, user.id, "staff_saved", f"{e.emp_no} {e.name}")
    try:
        if iban_was is not None and iban_was != (e.iban or "").strip():
            watch.alert(db, models, user, "iban_changed", "Bank account (IBAN) changed",
                        f"{e.emp_no} {e.name}: {iban_was or '(none)'} -> {e.iban or '(none)'}")
        if history and now != was:
            watch.alert(db, models, user, "staff_pay_changed", "Office salary corrected on the staff record",
                        f"{e.emp_no} {e.name}: basic {was[0]:,.2f} -> {now[0]:,.2f}, allowance {was[1]:,.2f} -> {now[1]:,.2f}")
    except Exception:
        db.rollback()
    return _staff_dict(e, db)


def _as_date(v):
    if not v:
        return None
    if isinstance(v, date):
        return v
    for f in ("%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%y", "%d-%b-%Y"):
        try:
            return datetime.strptime(str(v).strip(), f).date()
        except ValueError:
            continue
    return None


# ---- Documents that expire -------------------------------------------
# Seventy-odd labourers and twenty office staff, three or four documents
# each. A missed renewal is a fine and a man who cannot work, so this
# covers everyone rather than only the office - the exposure is mostly
# on the labour side, by weight of numbers.

# Visa and Emirates ID are one document, one expiry, one reminder (owner 15/12/2026): "Visa / EID" (kind "visa").
# Records saved earlier as "eid" read the same and count as it; the labour card is its own, with its own expiry.
DOC_KINDS = {"visa": "Visa / EID", "eid": "Visa / EID",
             "passport": "Passport", "labour_card": "Labour card",
             "insurance": "Insurance", "contract": "Labour contract",
             "medical": "Medical fitness", "driving": "Driving licence",
             "certificate": "Certificate", "other": "Other document"}
DOC_OFFER = {k: v for k, v in DOC_KINDS.items() if k != "eid"}     # the kinds a new document is picked from


def _doc_dict(d, emp):
    days = (d.expires_on - _dubai_today()).days if d.expires_on else None
    return {"id": d.id, "employee_id": d.employee_id,
            "emp_no": emp.emp_no if emp else "", "name": emp.name if emp else "",
            "staff": bool(emp.staff) if emp else False,
            "company": (emp.company or "") if emp else "",
            "kind": d.kind, "kind_label": DOC_KINDS.get(d.kind, d.kind.replace("_", " ").capitalize()),
            "number": d.number or "",
            "issued_on": d.issued_on.isoformat() if d.issued_on else "",
            "expires_on": d.expires_on.isoformat() if d.expires_on else "",
            "days_left": days,
            "status": ("expired" if days is not None and days < 0 else
                       "urgent" if days is not None and days <= 30 else
                       "soon" if days is not None and days <= 90 else "valid"),
            "notes": d.notes or ""}



def doc_tracked(emp, today=None):
    """Still followed by Expiry Reminder? A man who has left stays only
    until the end of the pay cycle he left in (his last pay and settlement
    may still need his papers); from the next cycle he is off every
    reminder, list, count and the bell."""
    if not emp or not emp.active:
        return False
    if emp.terminated_on:
        from payroll_cycle import cycle_bounds_for
        today = today or _dubai_today()
        if cycle_bounds_for(emp.terminated_on)[1] < today:
            return False
    return True


@app.get("/employees/documents")
def list_documents(within: int = None, kind: str = "", q: str = "",
                    group: str = "", db: Session = Depends(get_db),
                    user: models.User = DOCS):
    """Every document on file, newest expiry first.

    `within` narrows to what expires in that many days - and always
    includes anything already expired, because a lapsed document is
    more urgent than one expiring next week, not less.
    """
    emps = {e.id: e for e in db.query(models.Employee).all()}
    rows = []
    today = _dubai_today()
    for d in db.query(models.EmployeeDocument).all():
        emp = emps.get(d.employee_id)
        if not doc_tracked(emp, today):
            continue
        if kind and d.kind != kind:
            continue
        if group == "staff" and not emp.staff:
            continue
        if group == "labour" and emp.staff:
            continue
        r = _doc_dict(d, emp)
        if within is not None and (r["days_left"] is None or r["days_left"] > within):
            continue
        if q.strip() and q.strip().lower() not in f"{emp.emp_no} {emp.name}".lower():
            continue
        rows.append(r)
    rows.sort(key=lambda r: (r["days_left"] if r["days_left"] is not None else 99999))
    counts = {k: sum(1 for r in rows if r["status"] == k)
              for k in ("expired", "urgent", "soon", "valid")}
    return {"rows": rows, "counts": counts, "kinds": DOC_KINDS}


@app.post("/employees/documents")
def save_document(payload: dict = Body(...), db: Session = Depends(get_db),
                   user: models.User = DOCS):
    """Record or renew a document.

    Renewing is changing the expiry date here. The spreadsheet this
    replaces had three visas reading expired with RENEWED written in the
    remarks and the date never touched - so the file said one thing and
    the truth was another, and neither could be trusted.
    """
    emp_no = str(payload.get("emp_no") or "").strip()
    e = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
    if not e:
        raise HTTPException(status_code=404, detail=f"No worker with number {emp_no}.")
    kind = (payload.get("kind") or "").strip().lower()
    if kind in ("custom", "") and str(payload.get("kind_label") or "").strip():
        # Any other document, named as it is typed - "Tool licence",
        # "Safety card" - kept under that name from then on.
        kind = re.sub(r"[^a-z0-9]+", "_", str(payload["kind_label"]).strip().lower()).strip("_")[:40]
    if not kind or kind == "custom":
        raise HTTPException(status_code=400, detail="Which document is it? Pick one or type its name.")
    expires = _as_date(payload.get("expires_on"))
    if not expires:
        raise HTTPException(status_code=400,
            detail="An expiry date is the point of the record - it cannot be left empty.")
    d = None
    if payload.get("id"):
        d = db.query(models.EmployeeDocument).filter(
            models.EmployeeDocument.id == payload["id"]).first()
    if not d:
        d = db.query(models.EmployeeDocument).filter(
            models.EmployeeDocument.employee_id == e.id,
            models.EmployeeDocument.kind == kind).first()
    if not d:
        d = models.EmployeeDocument(employee_id=e.id, kind=kind)
        db.add(d)
    was = d.expires_on
    d.number = (payload.get("number") or "").strip()
    d.issued_on = _as_date(payload.get("issued_on"))
    d.expires_on = expires
    d.notes = (payload.get("notes") or "").strip()
    if kind == "contract":
        # The same contract the People file shows - its number and expiry follow.
        prof = db.query(models.PeopleProfile).filter(models.PeopleProfile.employee_id == e.id).first()
        if not prof:
            prof = models.PeopleProfile(employee_id=e.id)
            db.add(prof)
        prof.contract_expiry = expires
        if d.number:
            prof.contract_no = d.number
    db.commit(); db.refresh(d)
    log_action(db, user.id, "document_saved",
               f"{e.emp_no} {DOC_KINDS.get(kind, kind.replace('_', ' ').title())} -> {expires.isoformat()}"
               + (f" (was {was.isoformat()})" if was and was != expires else ""))
    return _doc_dict(d, e)


@app.delete("/employees/documents/{doc_id}")
def delete_document(doc_id: int, db: Session = Depends(get_db), user: models.User = DOCS):
    d = db.query(models.EmployeeDocument).filter(
        models.EmployeeDocument.id == doc_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="That document is not on file.")
    emp = db.query(models.Employee).filter(models.Employee.id == d.employee_id).first()
    db.delete(d); db.commit()
    log_action(db, user.id, "document_deleted",
               f"{emp.emp_no if emp else '?'} {DOC_KINDS.get(d.kind, d.kind)}")
    return {"ok": True}


# ---- Company expiries: vehicles, licences, anything else --------------

EXPIRY_CATEGORIES = ["Vehicle", "Trade licence", "Establishment card", "Insurance", "NOC", "Permit",
                     "Site / project", "Tenancy / Ejari", "Equipment", "Certificate / approval", "Other"]


def _expiry_dict(x):
    days = (x.expires_on - _dubai_today()).days if x.expires_on else None
    return {"id": x.id, "category": x.category or "", "item": x.item or "", "kind": x.kind or "",
            "number": x.number or "", "issued_on": x.issued_on.isoformat() if x.issued_on else "",
            "expires_on": x.expires_on.isoformat() if x.expires_on else "", "days_left": days,
            "status": ("expired" if days is not None and days < 0 else
                       "urgent" if days is not None and days <= 30 else
                       "soon" if days is not None and days <= 90 else "valid"),
            "notes": x.notes or ""}


@app.get("/employees/expiries")
def list_expiries(db: Session = Depends(get_db), user: models.User = DOCS):
    rows = sorted((_expiry_dict(x) for x in db.query(models.CompanyExpiry).all()),
                  key=lambda r: (r["days_left"] if r["days_left"] is not None else 99999))
    used = sorted({r["category"] for r in rows if r["category"]} | set(EXPIRY_CATEGORIES))
    kinds = sorted({r["kind"] for r in rows if r["kind"]} | {"Registration (Mulkiya)", "Insurance", "Trade licence",
                "Salik / road permit", "Tenancy contract", "Inspection certificate", "NOC", "Developer NOC",
                "DEWA NOC", "Civil Defence NOC", "Building permit", "Work permit", "Municipality permit",
                "Road closure permit", "Access pass", "Chamber of Commerce", "Contractor classification"})
    return {"rows": rows, "categories": used, "kinds": kinds,
            "counts": {k: sum(1 for r in rows if r["status"] == k) for k in ("expired", "urgent", "soon", "valid")}}


@app.post("/employees/expiries")
def save_expiry(payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = DOCS):
    item = str(payload.get("item") or "").strip()
    kind = str(payload.get("kind") or "").strip()
    if not item:
        raise HTTPException(status_code=400, detail="What is it? e.g. Toyota Hilux - Dubai P 12345, or the trade licence.")
    if not kind:
        raise HTTPException(status_code=400, detail="Which document or renewal? e.g. Registration, Insurance.")
    expires = _as_date(payload.get("expires_on"))
    if not expires:
        raise HTTPException(status_code=400, detail="An expiry date is the point of the record - it cannot be left empty.")
    x = db.get(models.CompanyExpiry, int(payload["id"])) if payload.get("id") else None
    if not x:
        x = models.CompanyExpiry(created_by=user.id); db.add(x)
    was = x.expires_on
    x.category = str(payload.get("category") or "").strip()[:60] or "Other"
    x.item, x.kind = item[:160], kind[:80]
    x.number = str(payload.get("number") or "").strip()[:80]
    x.issued_on = _as_date(payload.get("issued_on"))
    x.expires_on = expires
    x.notes = str(payload.get("notes") or "").strip()
    db.commit(); db.refresh(x)
    log_action(db, user.id, "expiry_saved", f"{x.category}: {x.item} {x.kind} -> {expires.isoformat()}"
               + (f" (was {was.isoformat()})" if was and was != expires else ""))
    return _expiry_dict(x)


@app.delete("/employees/expiries/{xid}")
def delete_expiry(xid: int, db: Session = Depends(get_db), user: models.User = DOCS):
    x = db.get(models.CompanyExpiry, xid)
    if not x:
        raise HTTPException(status_code=404, detail="That item is not on file.")
    log_action(db, user.id, "expiry_deleted", f"{x.category}: {x.item} {x.kind}")
    db.delete(x); db.commit()
    return {"ok": True}


# ---- Increments -------------------------------------------------------

@app.get("/employees/increments")
def list_increments(emp_no: str = "", db: Session = Depends(get_db),
                     user: models.User = HR, labour: bool = False):
    """The salary history. Office payroll sees office (and local) staff
    only; a labourer's rate changes belong to Labour payroll
    (labour=True, from /employees/labour-increments)."""
    emps = {e.id: e for e in db.query(models.Employee).all()
            if bool(e.staff) != bool(labour)}
    q = db.query(models.SalaryChange)
    if emp_no.strip():
        e = db.query(models.Employee).filter(
            models.Employee.emp_no == emp_no.strip()).first()
        q = q.filter(models.SalaryChange.employee_id == (e.id if e else -1))
    rows = []
    for c in q.order_by(models.SalaryChange.effective_on.desc()).all():
        e = emps.get(c.employee_id)
        if not e:
            continue
        rows.append({"id": c.id, "emp_no": e.emp_no, "name": e.name, "trade": e.trade or e.designation or "",
                      "effective_on": c.effective_on.isoformat(),
                      "kind": c.kind, "amount": round(c.amount or 0, 2),
                      "basic": round(c.basic or 0, 2),
                      "allowance": round(c.allowance or 0, 2),
                      "gross": round((c.basic or 0) + (c.allowance or 0), 2),
                      "reason": c.reason or "",
                      "future": c.effective_on > _dubai_today()})
    return {"rows": rows}


@app.post("/employees/increments")
def add_increment(payload: dict = Body(...), db: Session = Depends(get_db),
                   user: models.User = HR):
    """A rise, and where it lands.

    By default the whole of it goes to the allowance and the basic stays
    where it is. Gratuity is calculated on the basic in force at the
    end, so raising basic revalues every year already served - an
    increment of 1,000 on basic costs far more than the 1,000. Moving
    part of it to basic is allowed, and asked for explicitly.

    Dated ahead, it sits here until its cycle arrives rather than being
    remembered and typed in on the day.
    """
    emp_no = str(payload.get("emp_no") or "").strip()
    e = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
    if not e:
        raise HTTPException(status_code=404, detail=f"No worker with number {emp_no}.")
    when = _as_date(payload.get("effective_on"))
    if not when:
        raise HTTPException(status_code=400, detail="When does the increment start?")
    amount = float(payload.get("amount") or 0)
    if amount == 0:
        raise HTTPException(status_code=400, detail="How much is the increment?")
    to_basic = float(payload.get("to_basic") or 0)
    if e.staff:
        # House rule (from 11 Oct 2026): an office employee joins on basic
        # 40% of the salary, and every increment after that goes onto the
        # allowance - never the basic. Increments recorded before stay as they were.
        to_basic = 0.0
    if to_basic > amount + 1e-9:
        raise HTTPException(status_code=400,
            detail=f"Only {amount:,.2f} is being given - {to_basic:,.2f} cannot go to basic.")
    to_allow = round(amount - to_basic, 2)
    new_basic = round((e.basic_salary or 0) + to_basic, 2)
    new_allow = round((e.allowance or 0) + to_allow, 2)
    # Someone with no salary history yet: what he is paid now goes in first
    # as the starting point, so the rise can be undone back to it (removing
    # it used to leave the raised figure in place, with nothing to fall
    # back to).
    if not db.query(models.SalaryChange).filter(models.SalaryChange.employee_id == e.id).first():
        db.add(models.SalaryChange(employee_id=e.id, effective_on=min(e.joined_on or when, when) - timedelta(days=0 if e.joined_on and e.joined_on < when else 1),
                                   kind="opening", basic=round(e.basic_salary or 0, 2), allowance=round(e.allowance or 0, 2),
                                   amount=0.0, reason="Salary on file before the first recorded change", created_by=user.id))
        db.flush()
    c = models.SalaryChange(
        employee_id=e.id, effective_on=when, kind="increment",
        basic=new_basic, allowance=new_allow, amount=amount,
        reason=(payload.get("reason") or "").strip(), created_by=user.id)
    db.add(c)
    # Only a rise that has actually arrived changes what he is paid. One
    # dated ahead is recorded and applied when its cycle comes round.
    applied = when <= _dubai_today()
    if applied:
        e.basic_salary, e.allowance = new_basic, new_allow
        e.total_salary = _gross(e)
    db.commit(); db.refresh(c)
    log_action(db, user.id, "increment_added",
               f"{e.emp_no} {amount:,.2f} from {when.isoformat()}"
               + (f" ({to_basic:,.2f} to basic)" if to_basic else " (all to allowance)"))
    return {"ok": True, "applied": applied, "basic": new_basic, "allowance": new_allow,
            "detail": (f"{e.name}: {amount:,.2f} from {when.strftime('%d/%m/%Y')}."
                       + ("" if applied else " Dated ahead - it applies when that cycle comes."))}


def _record_labour_rate(db, e, new_basic, new_total, when, reason, user_id):
    """A labourer's rate, dated. The first change also records what he was
    on before it, from his joining date, so cycles before the change keep
    being worked out at the old rate - a rise never repaints wages already
    paid."""
    old_basic, old_total = float(e.basic_salary or 0), float(e.total_salary or 0)
    new_basic, new_total = round(float(new_basic), 2), round(float(new_total), 2)
    if abs(new_basic - old_basic) < 0.005 and abs(new_total - old_total) < 0.005:
        return False
    has = (db.query(models.SalaryChange)
             .filter(models.SalaryChange.employee_id == e.id,
                     models.SalaryChange.kind.in_(("rate", "opening"))).count())
    if not has:
        db.add(models.SalaryChange(employee_id=e.id, effective_on=e.joined_on or date(2000, 1, 1),
                                   kind="opening", basic=old_basic, allowance=round(old_total - old_basic, 2),
                                   amount=0, reason="Rate before the first recorded change", created_by=user_id))
    when = when or _dubai_today()
    # A second change in the same cycle replaces the first: dated no
    # earlier than one already recorded later in that cycle, so the rate
    # entered last is the one the cycle is paid at (Staff page on the 2nd,
    # then Master Data the same week, used to leave the first standing).
    _ce = pcyc.cycle_bounds_for(when)[1]
    later = (db.query(func.max(models.SalaryChange.effective_on))
               .filter(models.SalaryChange.employee_id == e.id, models.SalaryChange.kind == "rate",
                       models.SalaryChange.effective_on > when, models.SalaryChange.effective_on <= _ce).scalar())
    if later:
        when = later
    db.add(models.SalaryChange(employee_id=e.id, effective_on=when, kind="rate",
                               basic=new_basic, allowance=round(new_total - new_basic, 2),
                               amount=round(new_total - old_total, 2), reason=(reason or "").strip(),
                               created_by=user_id))
    return True


def apply_due_increments(db, upto=None):
    """Bring in any increment whose date has now passed.

    Runs when a payroll cycle is opened, so a rise agreed in September
    for January is simply there in January without anyone remembering.
    """
    upto = upto or _dubai_today()
    brought = []
    for e in db.query(models.Employee).filter(models.Employee.staff == True).all():  # noqa: E712
        due = (db.query(models.SalaryChange)
                 .filter(models.SalaryChange.employee_id == e.id,
                          models.SalaryChange.effective_on <= upto)
                 .order_by(models.SalaryChange.effective_on.desc(),
                            models.SalaryChange.id.desc()).first())
        if not due:
            continue
        if abs((e.basic_salary or 0) - (due.basic or 0)) > 0.005 or \
           abs((e.allowance or 0) - (due.allowance or 0)) > 0.005:
            e.basic_salary, e.allowance = due.basic, due.allowance
            e.total_salary = _gross(e)
            brought.append(f"{e.emp_no} {e.name}")
    if brought:
        db.commit()
    return brought


# ---- Loans ------------------------------------------------------------

def _loan_dict(l, emp=None):
    paid = round(sum(r.amount or 0 for r in l.repayments), 2)
    return {"id": l.id, "employee_id": l.employee_id,
            "emp_no": emp.emp_no if emp else "", "name": emp.name if emp else "",
            "amount": round(l.amount or 0, 2), "taken_on": l.taken_on.isoformat(),
            "terms": tidy_text(l.terms), "instalment": round(l.instalment or 0, 2),
            "repaid": paid, "balance": round((l.amount or 0) - paid, 2),
            "closed": bool(l.closed) or (l.amount or 0) - paid <= 0.005,
            "notes": l.notes or "", "paid_from": l.paid_from or "", "zoho": l.zoho_status or "", "zoho_err": l.zoho_err or "",
            "repayments": [{"id": r.id, "amount": round(r.amount or 0, 2),
                             "paid_on": r.paid_on.isoformat(),
                             "month_year": r.month_year or "", "source": r.source or "",
                             "notes": r.notes or ""}
                            for r in sorted(l.repayments, key=lambda r: r.paid_on)]}


@app.get("/employees/vocab")
def app_vocabulary(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """The words this company actually uses - people, suppliers, sites,
    materials, and anything typed often in petty cash - so the spelling
    hint never questions a name or a trade word it has seen before."""
    import collections
    count = collections.Counter()
    names = set()
    def take(text, always=False):
        for w in re.findall(r"[A-Za-z]{3,}", str(text or "")):
            w = w.lower()
            count[w] += 1
            if always:
                names.add(w)
    for e in db.query(models.Employee.name).all():
        take(e[0], True)
    for e in db.query(models.Engineer.name).all():
        take(e[0], True)
    for x in db.query(models.Supplier.name).all():
        take(x[0], True)
    for x in db.query(models.StoreItem.name).all():
        take(x[0], True)
    for x in db.query(models.Site.project_name, models.Site.address).all():
        take(x[0], True); take(x[1], True)
    for x in db.query(models.PettyCash.description, models.PettyCash.supplier).order_by(models.PettyCash.id.desc()).limit(6000).all():
        take(x[0]); take(x[1])
    words = names | {w for w, n in count.items() if n >= 3}
    return {"words": sorted(words)[:12000]}


def tidy_text(v):
    """Typed in capitals (or all small letters), shown as a sentence:
    "SAME MONTH DEDUCTION" -> "Same month deduction". Text already mixed
    is the person's own and is left as it is."""
    v = " ".join(str(v or "").split())
    letters = [ch for ch in v if ch.isalpha()]
    if len(letters) >= 4 and (all(ch.isupper() for ch in letters) or all(ch.islower() for ch in letters)):
        v = v.lower()
        v = v[:1].upper() + v[1:]
    return v


@app.get("/employees/loans")
def list_loans(open_only: bool = False, db: Session = Depends(get_db),
                user: models.User = HR):
    """Every loan and what is left of it.

    The balance is the amount lent less everything recovered, worked out
    each time rather than stored - so the ledger and the balance cannot
    disagree, which is the failure a spreadsheet of running totals
    invites.
    """
    emps = {e.id: e for e in db.query(models.Employee).all()}
    rows = [_loan_dict(l, emps.get(l.employee_id))
            for l in db.query(models.StaffLoan)
                       .options(joinedload(models.StaffLoan.repayments))
                       .order_by(models.StaffLoan.taken_on.desc()).all()]
    if open_only:
        rows = [r for r in rows if not r["closed"]]
    return {"rows": rows,
            "total_lent": round(sum(r["amount"] for r in rows), 2),
            "total_outstanding": round(sum(r["balance"] for r in rows if not r["closed"]), 2)}


@app.post("/employees/loans")
def add_loan(payload: dict = Body(...), db: Session = Depends(get_db),
              user: models.User = HR):
    emp_no = str(payload.get("emp_no") or "").strip()
    e = db.query(models.Employee).filter(models.Employee.emp_no == emp_no).first()
    if not e:
        raise HTTPException(status_code=404, detail=f"No worker with number {emp_no}.")
    amount = float(payload.get("amount") or 0)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="How much was lent?")
    when = _as_date(payload.get("taken_on")) or _dubai_today()
    l = models.StaffLoan(employee_id=e.id, amount=amount, taken_on=when, paid_from=_loan_paid_from(payload.get("paid_from")),
                          terms=tidy_text(payload.get("terms")),
                          instalment=float(payload.get("instalment") or 0),
                          notes=(payload.get("notes") or "").strip(),
                          created_by=user.id)
    db.add(l); db.commit(); db.refresh(l)
    log_action(db, user.id, "loan_added", f"{e.emp_no} {amount:,.2f}")
    return _loan_dict(l, e)


@app.post("/employees/loans/{loan_id}/repay")
def repay_loan(loan_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                user: models.User = HR):
    """Money recovered outside payroll - cash back, or a settlement."""
    l = db.query(models.StaffLoan).options(
        joinedload(models.StaffLoan.repayments)).filter(
        models.StaffLoan.id == loan_id).first()
    if not l:
        raise HTTPException(status_code=404, detail="That loan is not on file.")
    amount = float(payload.get("amount") or 0)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="How much came back?")
    paid = sum(r.amount or 0 for r in l.repayments)
    left = (l.amount or 0) - paid
    if amount > left + 0.005:
        raise HTTPException(status_code=400,
            detail=f"Only {left:,.2f} is outstanding on this loan.")
    db.add(models.LoanRepayment(
        loan_id=l.id, amount=amount, paid_on=_as_date(payload.get("paid_on")) or _dubai_today(),
        month_year=(payload.get("month_year") or "").strip(),
        source=(payload.get("source") or "cash").strip(),
        notes=(payload.get("notes") or "").strip()))
    if amount >= left - 0.005:
        l.closed = True
    db.commit(); db.refresh(l)
    log_action(db, user.id, "loan_repaid", f"loan #{l.id} {amount:,.2f}")
    return _loan_dict(l, db.query(models.Employee).filter(
        models.Employee.id == l.employee_id).first())


def _loan_outstanding(db, employee_id):
    """What this man still owes across every open loan."""
    total = 0.0
    for l in (db.query(models.StaffLoan)
                .options(joinedload(models.StaffLoan.repayments))
                .filter(models.StaffLoan.employee_id == employee_id,
                         models.StaffLoan.closed == False).all()):  # noqa: E712
        total += max((l.amount or 0) - sum(r.amount or 0 for r in l.repayments), 0)
    return round(total, 2)


def _loan_due(db, employee_id, month_end=None):
    """What the run should propose deducting from this man this month - only loans taken by the end of the
    month (a loan given on 5 October is never recovered in September's run)."""
    total = 0.0
    q = (db.query(models.StaffLoan)
           .options(joinedload(models.StaffLoan.repayments))
           .filter(models.StaffLoan.employee_id == employee_id,
                   models.StaffLoan.closed == False))  # noqa: E712
    if month_end is not None:
        q = q.filter(models.StaffLoan.taken_on <= month_end)
    for l in q.all():
        left = (l.amount or 0) - sum(r.amount or 0 for r in l.repayments)
        if left <= 0.005:
            continue
        total += min(l.instalment or 0, left)
    return round(total, 2)


# ---- Changing what is on file ------------------------------------------

def _num(v):
    try:
        return round(float(str(v if v is not None else 0).replace(",", "")), 2)
    except ValueError:
        return 0.0


LOAN_PAID_FROM = ("ADCB", "Cash", "petty")


def _loan_paid_from(v):
    v = str(v or "").strip()
    if v and v not in LOAN_PAID_FROM:
        raise HTTPException(status_code=400, detail="Paid from ADCB, Cash, or a petty cash book.")
    return v


@app.put("/employees/loans/{loan_id}")
def edit_loan(loan_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
               user: models.User = HR):
    l = db.query(models.StaffLoan).options(joinedload(models.StaffLoan.repayments)).filter(
        models.StaffLoan.id == loan_id).first()
    if not l:
        raise HTTPException(status_code=404, detail="That loan is not on file.")
    before = (round(l.amount or 0, 2), round(l.instalment or 0, 2))
    moved = ("amount" in payload and abs(_num(payload["amount"]) - (l.amount or 0)) > 0.005) or \
            (payload.get("taken_on") and _as_date(payload["taken_on"]) != l.taken_on) or \
            ("paid_from" in payload and _loan_paid_from(payload.get("paid_from")) != (l.paid_from or ""))
    if moved and (l.zoho_err or "").startswith(("No answer", "Could not check")):
        raise HTTPException(status_code=400, detail="Zoho did not answer when this loan was sent - press Send on Send to Zoho first (Zoho is checked), then change it.")
    if (l.zoho_status or "") in ("sent", "sending"):
        if moved:
            raise HTTPException(status_code=400, detail="This loan is in Zoho - its amount, date and where it was paid from are changed in Zoho.")
    if "paid_from" in payload:
        l.paid_from = _loan_paid_from(payload.get("paid_from"))
    if "amount" in payload:
        amt = _num(payload["amount"])
        got = round(sum(r.amount or 0 for r in l.repayments), 2)
        if amt <= 0:
            raise HTTPException(status_code=400, detail="How much was lent?")
        if amt < got - 0.005:
            raise HTTPException(status_code=400,
                detail=f"{got:,.2f} has already been recovered - the loan cannot be less than that.")
        l.amount = amt
    if payload.get("taken_on"):
        l.taken_on = _as_date(payload["taken_on"]) or l.taken_on
    for f in ("terms", "notes"):
        if f in payload:
            setattr(l, f, tidy_text(payload.get(f)))
    if "instalment" in payload:
        l.instalment = _num(payload["instalment"])
    left = (l.amount or 0) - sum(r.amount or 0 for r in l.repayments)
    l.closed = left <= 0.005
    db.commit(); db.refresh(l)
    _who = db.query(models.Employee).filter(models.Employee.id == l.employee_id).first()
    log_action(db, user.id, "loan_changed", f"loan #{l.id} {(_who.emp_no + ' ' + _who.name) if _who else ''}: "
               f"amount {before[0]:,.2f} -> {l.amount or 0:,.2f}, instalment {before[1]:,.2f} -> {l.instalment or 0:,.2f}")
    return _loan_dict(l, db.query(models.Employee).filter(models.Employee.id == l.employee_id).first())


@app.delete("/employees/loans/{loan_id}")
def delete_loan(loan_id: int, db: Session = Depends(get_db), user: models.User = HR):
    l = db.query(models.StaffLoan).options(joinedload(models.StaffLoan.repayments)).filter(
        models.StaffLoan.id == loan_id).first()
    if not l:
        raise HTTPException(status_code=404, detail="That loan is not on file.")
    if any(r.source == "payroll" for r in l.repayments):
        raise HTTPException(status_code=400,
            detail="Instalments from approved salary cycles have been taken against this loan, "
                   "so it cannot be removed. Correct it instead.")
    if (l.zoho_status or "") in ("sent", "sending") or (l.zoho_err or "").startswith(("No answer", "Could not check")):
        raise HTTPException(status_code=400, detail="This loan is in Zoho (or Zoho did not answer when it was sent) - check Zoho first.")
    _who = db.query(models.Employee).filter(models.Employee.id == l.employee_id).first()
    _what = f"loan #{loan_id} {(_who.emp_no + ' ' + _who.name) if _who else ''}: {l.amount or 0:,.2f} lent"
    for r in list(l.repayments):
        db.delete(r)
    db.delete(l); db.commit()
    log_action(db, user.id, "loan_removed", _what)
    return {"ok": True}


def _repayment_or_404(db, rep_id):
    r = db.query(models.LoanRepayment).filter(models.LoanRepayment.id == rep_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="That repayment is not on file.")
    if r.source == "payroll":
        raise HTTPException(status_code=400,
            detail=f"This instalment came off the {r.month_year} salary. Reopen that cycle "
                   "to change it - it is part of what was paid.")
    return r


@app.put("/employees/loans/repayments/{rep_id}")
def edit_repayment(rep_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                    user: models.User = HR):
    r = _repayment_or_404(db, rep_id)
    l = db.query(models.StaffLoan).options(joinedload(models.StaffLoan.repayments)).filter(
        models.StaffLoan.id == r.loan_id).first()
    amt_was = round(r.amount or 0, 2)
    if "amount" in payload:
        amt = _num(payload["amount"])
        others = sum(x.amount or 0 for x in l.repayments if x.id != r.id)
        if amt <= 0:
            raise HTTPException(status_code=400, detail="How much came back?")
        if others + amt > (l.amount or 0) + 0.005:
            raise HTTPException(status_code=400,
                detail=f"Only {(l.amount or 0) - others:,.2f} was outstanding.")
        r.amount = amt
    if payload.get("paid_on"):
        r.paid_on = _as_date(payload["paid_on"]) or r.paid_on
    for f in ("source", "notes"):
        if f in payload:
            setattr(r, f, (payload.get(f) or "").strip() or ("cash" if f == "source" else ""))
    db.flush(); db.refresh(l)
    l.closed = (l.amount or 0) - sum(x.amount or 0 for x in l.repayments) <= 0.005
    db.commit()
    log_action(db, user.id, "repayment_changed", f"loan #{l.id} repayment #{r.id}: {amt_was:,.2f} -> {r.amount or 0:,.2f}")
    return {"ok": True}


@app.delete("/employees/loans/repayments/{rep_id}")
def delete_repayment(rep_id: int, db: Session = Depends(get_db), user: models.User = HR):
    r = _repayment_or_404(db, rep_id)
    l = db.query(models.StaffLoan).filter(models.StaffLoan.id == r.loan_id).first()
    _amt = r.amount or 0
    db.delete(r); db.flush()
    l.closed = False
    db.commit()
    log_action(db, user.id, "repayment_removed", f"loan #{l.id}: {_amt:,.2f} repayment removed")
    return {"ok": True}


def _resync_salary(db, e):
    """The record's salary is whatever the history says is in force today."""
    ch = (db.query(models.SalaryChange)
            .filter(models.SalaryChange.employee_id == e.id,
                    models.SalaryChange.effective_on <= _dubai_today())
            .order_by(models.SalaryChange.effective_on.desc(),
                      models.SalaryChange.id.desc()).first())
    if ch:
        e.basic_salary, e.allowance = ch.basic, ch.allowance
        e.total_salary = _gross(e)


@app.put("/employees/increments/{change_id}")
def edit_increment(change_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                    user: models.User = HR):
    """Correct a step in the salary history - its date, what it came to,
    the reason. The figures are given as they should read; nothing is
    worked out from the step before, so a correction cannot ripple."""
    c = db.query(models.SalaryChange).filter(models.SalaryChange.id == change_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="That entry is not on file.")
    e = db.query(models.Employee).filter(models.Employee.id == c.employee_id).first()
    if payload.get("effective_on"):
        c.effective_on = _as_date(payload["effective_on"]) or c.effective_on
    if "basic" in payload:
        c.basic = _num(payload["basic"])
    if "allowance" in payload:
        c.allowance = _num(payload["allowance"])
    if "reason" in payload:
        c.reason = (payload.get("reason") or "").strip()
    # The rise is what this step added to the one before it.
    prev = (db.query(models.SalaryChange)
              .filter(models.SalaryChange.employee_id == e.id,
                      models.SalaryChange.id != c.id,
                      models.SalaryChange.effective_on <= c.effective_on)
              .order_by(models.SalaryChange.effective_on.desc(),
                        models.SalaryChange.id.desc()).first())
    if c.kind != "joining":
        c.amount = round((c.basic + c.allowance) - ((prev.basic + prev.allowance) if prev else 0), 2)
    _resync_salary(db, e)
    db.commit()
    log_action(db, user.id, "salary_history_changed", f"{e.emp_no} {c.effective_on}")
    return {"ok": True}


@app.delete("/employees/increments/{change_id}")
def delete_increment(change_id: int, db: Session = Depends(get_db), user: models.User = HR):
    c = db.query(models.SalaryChange).filter(models.SalaryChange.id == change_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="That entry is not on file.")
    if c.kind == "joining":
        raise HTTPException(status_code=400,
            detail="The joining salary is where the history starts - correct it instead.")
    e = db.query(models.Employee).filter(models.Employee.id == c.employee_id).first()
    db.delete(c); db.flush()
    _resync_salary(db, e)
    db.commit()
    log_action(db, user.id, "salary_history_removed", f"{e.emp_no}")
    return {"ok": True}


# ---- Absence and leave ------------------------------------------------
#
# Everyone is at work unless something is recorded here, so only the
# exceptions are entered - a day, a half day, or a run of days entered
# once. What each costs is decided by its kind, by the rules the office
# already pays by:
#
#   absent, unpaid leave, vacation    the day is deducted
#   company holiday, other paid leave the day is paid
#   sick                              one day a month is paid; any more
#                                     that month count as absent
#
# Vacation days are deducted like absence because leave salary is paid
# for them separately, as an addition, when he goes. The accountant can
# still mark any single entry paid or unpaid, and that decision stands.

LEAVE_KINDS = {"absent": "Absent", "sick": "Sick", "vacation": "Annual vacation",
               "unpaid": "Unpaid leave", "holiday": "Company holiday / day off",
               "paid_leave": "Paid leave (other)"}
_UNPAID_KINDS = {"absent", "vacation", "unpaid"}
_PAID_KINDS = {"holiday", "paid_leave"}
SICK_DAYS_PAID_A_MONTH = 1.0


def _leave_kind(l):
    if l.kind:
        return l.kind
    r = (l.reason or "").lower()
    return "sick" if "sick" in r else ("absent" if not l.paid else "paid_leave")


def _judge_days(rows):
    """Each day of one person's calendar month, and how much of it is paid.

    Returns (row, paid portion, unpaid portion, why) in date order. The
    sick allowance is used up in date order, so it is the first sick day
    of the month that is paid and the later ones that are not.
    """
    allowance = SICK_DAYS_PAID_A_MONTH
    out = []
    for l in sorted(rows, key=lambda x: (x.on_date, x.id or 0)):
        kind = _leave_kind(l)
        portion = l.portion or 1.0
        rule = l.pay_rule or "auto"
        if rule == "paid":
            paid, why = portion, "marked paid"
        elif rule == "unpaid":
            paid, why = 0.0, "marked unpaid"
        elif kind == "sick":
            paid = min(portion, max(allowance, 0.0))
            why = ("the month's paid sick day" if paid >= portion else
                   "beyond the one paid sick day" if paid == 0 else "part of the paid sick day")
        elif kind in _PAID_KINDS:
            paid, why = portion, "paid"
        else:
            paid, why = 0.0, "deducted"
        if kind == "sick" and paid:
            allowance -= paid
        out.append((l, round(paid, 2), round(portion - paid, 2), why))
    return out


STAFF_LEAVE_RUNS_ON_FROM = date(2026, 11, 1)       # office staff: the November 2026 month on (23/11/2026)


def _month_rows(db, employee_id, a, b):
    rows = (db.query(models.StaffLeave)
              .filter(models.StaffLeave.employee_id == employee_id,
                      models.StaffLeave.on_date >= a - timedelta(days=14), models.StaffLeave.on_date <= b)
              .all())
    rows = _leave_runs_on_staff(rows)
    return [l for l in rows if a <= l.on_date <= b]


def _leave_runs_on_staff(rows):
    """Leave runs on to the next working day (23/11/2026, Praveen): a vacation or unpaid leave whose last day is a
    Saturday (or the day before his company holiday) also takes the Sunday / holiday after it - he is back on the
    next working day, and his salary starts from there. Nothing is written: the day is added here, where the salary
    and the absence register read the month, with the same kind and pay rule as the leave before it. A Sunday he
    has an entry of his own for (absent, sick) keeps that entry; a company-holiday entry on it gives way."""
    from types import SimpleNamespace
    by_day = {}
    for l in rows:
        by_day.setdefault(l.on_date, []).append(l)
    out = list(rows)
    for d in sorted(by_day):
        for l in by_day[d]:
            kind = _leave_kind(l)
            if kind not in ("vacation", "unpaid") or (l.portion or 1.0) < 1:
                continue
            n = d + timedelta(days=1)
            while n >= STAFF_LEAVE_RUNS_ON_FROM:
                there = by_day.get(n, [])
                hol = [x for x in there if _leave_kind(x) == "holiday"]
                if n.weekday() != 6 and not hol:
                    break                                        # a working day: he is back
                if [x for x in there if x not in hol]:
                    break                                        # its own entry stands (or the leave goes on anyway)
                v = SimpleNamespace(id=None, employee_id=l.employee_id, on_date=n, portion=1.0, kind=kind, paid=l.paid,
                                    pay_rule=l.pay_rule, reason="Leave runs on to the next working day", certificate=False,
                                    notes="", batch=l.batch, run_on=True, run_of=(l.batch or f"L{l.id}"),
                                    replaces=[x.id for x in hol], created_by=None, created_at=None)
                for x in hol:
                    out.remove(x)
                out.append(v)
                by_day[n] = [v]
                n += timedelta(days=1)
            break
    return sorted(out, key=lambda x: (x.on_date, x.id or 0))


def _day_rate(gross):
    # Gross over thirty, dropped to whole dirhams - the rule the August
    # statements were written to (Arathi's half day 133.00, not 133.34).
    return float(int((gross or 0) / 30.0))


def _span_text(days):
    """24/08/2026, 10/09/2026 - 19/09/2026, 03/09/2026 (half) - consecutive days run together."""
    days = sorted(days, key=lambda d: d[0])
    out, i = [], 0
    while i < len(days):
        j = i
        while (j + 1 < len(days) and days[j + 1][1] >= 1 and days[j][1] >= 1
               and (days[j + 1][0] - days[j][0]).days == 1):
            j += 1
        a, b = days[i][0], days[j][0]
        if i == j:
            out.append(a.strftime("%d/%m/%Y") + (" (half)" if days[i][1] < 1 else ""))
        else:
            out.append(f"{a:%d/%m/%Y} - {b:%d/%m/%Y}")
        i = j + 1
    return ", ".join(out)


def _absence_deduction(db, e, month_year, gross=None):
    """What the unpaid days that month cost him, and which days they were.

    A day is gross over thirty dropped to whole dirhams; a half day half
    of that. Never more than the month's salary: a man away the whole of
    a 31-day month loses his salary, not a day more.
    """
    a, b = _staff_month_bounds(month_year)
    judged = _judge_days(_month_rows(db, e.id, a, b))
    unpaid = [(l.on_date, u, _leave_kind(l)) for l, _, u, _ in judged if u > 0]
    total = sum(u for _, u, _ in unpaid)
    if not total:
        return 0.0, ""
    g = _gross(e) if gross is None else gross
    if _om.exact_month(month_year):
        # From November 2026: gross / 30 x the days, exact, then up to the fils (office_money).
        amount = _om.take_up(_om.days_cost(g, total))
    else:
        amount = _day_rate(g) * total
    if total >= (b - a).days + 1:
        amount = g
    # "Sick 10/09/2026; Absent 15/09/2026 (half); Vacation 20/09/2026 - 24/09/2026" - each kind
    # named, so the remark on the statement says why, not just when.
    short = {"absent": "Absent", "sick": "Sick", "vacation": "Vacation",
             "unpaid": "Unpaid leave", "holiday": "Holiday", "paid_leave": "Leave"}
    order = []
    for _, _, k in unpaid:
        if k not in order:
            order.append(k)
    note = "; ".join(f"{short.get(k, k.title())} "
                     + _span_text([(d, u) for d, u, kk in unpaid if kk == k]) for k in order)
    return round(min(amount, g), 2), note


def _approved_months(db, e):
    """The months already approved for this person's statement, which
    nothing entered afterwards may change."""
    return {r.month_year for r in db.query(models.PayrollRun).filter(
        models.PayrollRun.company_id == e.company_id,
        models.PayrollRun.group == (e.pay_group or "staff"),
        models.PayrollRun.status == "approved").all()}


def _month_name(d):
    return d.strftime("%B %Y")


def _guard_months(db, e, days):
    locked = sorted({_month_name(d) for d in days} & _approved_months(db, e),
                    key=lambda m: datetime.strptime(m, "%B %Y"))
    if locked:
        raise HTTPException(status_code=400,
            detail=f"{', '.join(locked)} is already approved for {e.company or 'this company'}. "
                   "Reopen that salary cycle first, then change the entry.")


def _staff_by_code(db, emp_no):
    e = db.query(models.Employee).filter(
        models.Employee.emp_no == str(emp_no or "").strip()).first()
    if not e:
        raise HTTPException(status_code=404, detail=f"No staff member with code {emp_no}.")
    return e


def _entry_dict(db, rows, e, judged_by_id, month_bounds=None, run_on=(), replaced=()):
    rows = sorted(rows, key=lambda l: l.on_date)
    first = rows[0]
    kind = _leave_kind(first)
    batch = first.batch or f"L{first.id}"
    in_month = rows if not month_bounds else [
        l for l in rows if month_bounds[0] <= l.on_date <= month_bounds[1]]
    gone = [l for l in in_month if l.id in replaced]          # a holiday entry taken into the leave before it
    in_month = [l for l in in_month if l.id not in replaced]
    paid = sum(judged_by_id.get(l.id, (0, 0))[0] for l in in_month) + sum(p for _, p, _ in run_on)
    unpaid = sum(judged_by_id.get(l.id, (0, 0))[1] for l in in_month) + sum(u for _, _, u in run_on)
    days = sum(l.portion or 1.0 for l in in_month) + sum(l.portion or 1.0 for l, _, _ in run_on)
    whys = {judged_by_id.get(l.id, (0, 0, ""))[2] for l in in_month} - {""}
    if run_on:
        whys.add("with " + ", ".join(f"{l.on_date:%d/%m/%Y}" for l, _, _ in run_on) + " - leave runs on to the next working day")
    if gone and not in_month:
        pay = "Counted in the leave before it"
    elif unpaid and paid:
        pay = f"{paid:g} paid, {unpaid:g} deducted"
    elif unpaid:
        pay = "Deducted"
    else:
        pay = "Paid"
    items = db.query(models.PayItem).filter(models.PayItem.source == f"leave:{batch}").all()
    ls = next((i for i in items if i.category == "leave_salary"), None)
    at = next((i for i in items if i.category == "air_ticket"), None)
    gross = 0.0
    if month_bounds:
        b_, a_ = _salary_as_of(db, e, month_bounds[1])
        gross = b_ + a_
    return {
        "batch": batch, "emp_no": e.emp_no, "name": e.name, "employee_id": e.id,
        "kind": kind, "kind_label": LEAVE_KINDS.get(kind, kind.title()),
        "from": rows[0].on_date.isoformat(), "to": max([rows[-1].on_date] + [l.on_date for l, _, _ in run_on]).isoformat(),
        "half": len(rows) == 1 and (first.portion or 1.0) < 1,
        "days_total": round(sum(l.portion or 1.0 for l in rows), 2),
        "days": round(days, 2), "paid_days": round(paid, 2), "unpaid_days": round(unpaid, 2),
        "pay": pay, "why": "; ".join(sorted(whys)),
        "pay_rule": first.pay_rule or "auto",
        "cost": (_om.take_up(_om.days_cost(gross, unpaid)) if month_bounds and month_bounds[0] >= _om.EXACT_FROM
                 else round(_day_rate(gross) * unpaid, 2)) if month_bounds else 0.0,
        "certificate": bool(first.certificate), "notes": first.notes or "",
        "leave_salary": round(ls.amount, 2) if ls else 0.0,
        "air_ticket": round(at.amount, 2) if at else 0.0,
        "pay_month": (ls or at).month_year if (ls or at) else "",
    }


@app.get("/employees/leave")
def list_leave(month_year: str = "", emp_no: str = "", db: Session = Depends(get_db),
                user: models.User = HR):
    """The month's absences, one line an entry - a week's vacation is
    one line, not seven - with what each costs that month."""
    emps = {e.id: e for e in db.query(models.Employee).all()}
    q = db.query(models.StaffLeave)
    bounds = None
    if month_year.strip():
        bounds = _staff_month_bounds(month_year)
        q = q.filter(models.StaffLeave.on_date >= bounds[0],
                     models.StaffLeave.on_date <= bounds[1])
    if emp_no.strip():
        e = db.query(models.Employee).filter(models.Employee.emp_no == emp_no.strip()).first()
        q = q.filter(models.StaffLeave.employee_id == (e.id if e else -1))
    hits = q.all()
    # Judge each person's whole month, so the sick allowance is counted
    # the same way the salary cycle counts it.
    judged, extras, replaced = {}, {}, set()
    def take(month_rows):
        for l, p, u, why in _judge_days(month_rows):
            if getattr(l, "run_on", False):          # a Sunday / holiday the leave runs on to (23/11/2026)
                extras.setdefault(l.run_of, []).append((l, p, u))
                replaced.update(l.replaces)
            else:
                judged[l.id] = (p, u, why)
    for eid in {l.employee_id for l in hits}:
        if bounds:
            take(_month_rows(db, eid, *bounds))
        else:
            by_month = {}
            for l in hits:
                if l.employee_id == eid:
                    by_month.setdefault((l.on_date.year, l.on_date.month), None)
            for (y, m) in by_month:
                a = date(y, m, 1)
                b = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
                take(_month_rows(db, eid, a, b))
    if bounds:                                       # a leave ending the month before, running on into this one
        for eid in {l.employee_id for l in db.query(models.StaffLeave).filter(
                models.StaffLeave.on_date >= bounds[0] - timedelta(days=14), models.StaffLeave.on_date < bounds[0],
                models.StaffLeave.kind.in_(("vacation", "unpaid"))).all()} - {l.employee_id for l in hits}:
            if not emp_no.strip() or (emps.get(eid) and emps[eid].emp_no == emp_no.strip()):
                take(_month_rows(db, eid, *bounds))
    batches = {}
    for l in hits:
        batches.setdefault(l.batch or f"L{l.id}", []).append(l)
    for key, ex in extras.items():
        if key not in batches:
            src = (db.query(models.StaffLeave).filter(models.StaffLeave.batch == key).all() if not key.startswith("L")
                   else db.query(models.StaffLeave).filter(models.StaffLeave.id == int(key[1:])).all() if key[1:].isdigit() else [])
            if src:
                batches[key] = src
    # A range reaching outside the month still shows whole, so its dates
    # read right; only the days inside the month are counted.
    rows = []
    for batch, ls in batches.items():
        e = emps.get(ls[0].employee_id)
        if not e:
            continue
        whole = (db.query(models.StaffLeave).filter(models.StaffLeave.batch == batch).all()
                 if ls[0].batch else ls)
        rows.append(_entry_dict(db, whole, e, judged, bounds, extras.get(batch, []), replaced))
    rows.sort(key=lambda r: (r["from"], r["emp_no"]))
    return {"rows": rows, "kinds": LEAVE_KINDS,
            "days": round(sum(r["days"] for r in rows), 2),
            "unpaid_days": round(sum(r["unpaid_days"] for r in rows), 2),
            "cost": round(sum(r["cost"] for r in rows), 2)}


def _leave_from_payload(payload):
    kind = (payload.get("kind") or "").strip().lower()
    reason = (payload.get("reason") or "").strip()
    if not kind:
        # The older form: a reason and a paid box.
        kind = "sick" if "sick" in reason.lower() else (
            "absent" if payload.get("paid") is False else "paid_leave")
    if kind not in LEAVE_KINDS:
        raise HTTPException(status_code=400,
            detail=f"What kind of absence? One of: {', '.join(LEAVE_KINDS.values())}.")
    rule = (payload.get("pay_rule") or "").strip().lower()
    if not rule:
        rule = ("auto" if "paid" not in payload else ("paid" if payload.get("paid") else "unpaid"))
    if rule not in ("auto", "paid", "unpaid"):
        rule = "auto"
    start = _as_date(payload.get("from") or payload.get("on_date"))
    if not start:
        raise HTTPException(status_code=400, detail="Which day, or from which day?")
    end = _as_date(payload.get("to")) or start
    if end < start:
        raise HTTPException(status_code=400, detail="The last day is before the first.")
    if (end - start).days > 366:
        raise HTTPException(status_code=400, detail="That range is longer than a year - check the dates.")
    half = bool(payload.get("half")) or float(payload.get("portion") or 1) < 1
    if half and end != start:
        raise HTTPException(status_code=400, detail="A half day is one day - give a single date.")
    return kind, rule, start, end, (0.5 if half else 1.0), reason


# ---- The absence register and the leave register are one record --------
# A spell of leave on Staff > Leave (approved or returned) puts its days on
# the absence register, which is what the salary cycle reads; a vacation,
# sick or unpaid run entered on the absence register shows on the leave
# register as its spell. The days of a spell carry the batch "lr<id>", so
# each side always finds the other and nothing is typed twice.
LEAVE_TYPE_KIND = {"annual": "vacation", "sick": "sick", "emergency": "unpaid",
                   "unpaid": "unpaid", "other": "unpaid"}
MIRRORED_KINDS = {"vacation", "sick", "unpaid"}


def _lr_batch(rec_id):
    return f"lr{rec_id}"


def _lr_id(batch):
    b = batch or ""
    return int(b[2:]) if b.startswith("lr") and b[2:].isdigit() else None


def _spell_days(r):
    """The days a spell of leave keeps him away: the date of leave to the
    day before the date of return, or for the days approved. None while
    there is no end to it yet, or while it is not approved."""
    if r.status not in ("approved", "returned") or not r.leave_on:
        return None
    if r.return_on:
        last = r.return_on - timedelta(days=1)
    elif r.approved_days:
        last = r.leave_on + timedelta(days=int(r.approved_days) - 1)
    else:
        return None
    if last < r.leave_on:
        return []
    return [r.leave_on + timedelta(days=i) for i in range((last - r.leave_on).days + 1)]


def sync_spell_days(db, r, user):
    """Bring the absence register into line with one spell of leave.
    Only the days that change are touched."""
    e = db.query(models.Employee).filter(models.Employee.id == r.employee_id).first()
    batch = _lr_batch(r.id)
    have = {l.on_date: l for l in db.query(models.StaffLeave).filter(models.StaffLeave.batch == batch).all()}
    days = _spell_days(r) if (e and e.staff) else []
    if days is None:                       # no end yet: leave what is there alone
        days = sorted(have) if r.status in ("approved", "returned") else []
    kind = LEAVE_TYPE_KIND.get(r.leave_type or "annual", "unpaid")
    why = None
    if kind == "vacation" and e and r.leave_on and annual_leave_from(e) and r.leave_on < annual_leave_from(e) \
            and r.status in ("approved", "returned") and days \
            and not any("before one year of service" in (l.reason or "") for l in have.values()):   # old spells still save
        raise HTTPException(status_code=400, detail=no_annual_leave_msg(e))
    if kind == "vacation" and e and _first_year_unpaid(e, r.leave_on):
        kind, why = "unpaid", "Unpaid leave - vacation before one year of service"
    elif kind == "unpaid" and e and (r.leave_type or "") == "unpaid" and _first_year_unpaid(e, r.leave_on) and \
            any("before one year of service" in (l.reason or "") for l in have.values()):
        why = "Unpaid leave - vacation before one year of service"   # a first-year vacation's spell made longer
    want = {d: kind for d in days}
    drop = [l for d, l in have.items() if d not in want or _leave_kind(l) != kind or l.employee_id != r.employee_id]
    add = [d for d in want if d not in have or have[d] in drop]
    # A month whose salary is already approved is history - it was paid
    # as it stood, so its days are left exactly as they are. A day that is
    # already on the register under another entry is the same leave typed
    # before; it is not entered a second time.
    locked = {}
    def is_locked(emp_id, d):
        if emp_id not in locked:
            emp = db.query(models.Employee).get(emp_id)
            locked[emp_id] = _approved_months(db, emp) if emp else set()
        return _month_name(d) in locked[emp_id]
    drop = [l for l in drop if not is_locked(l.employee_id, l.on_date)]
    add = [d for d in add if not is_locked(r.employee_id, d)]
    if add:
        taken = {l.on_date for l in db.query(models.StaffLeave).filter(
            models.StaffLeave.employee_id == r.employee_id,
            models.StaffLeave.on_date >= min(add), models.StaffLeave.on_date <= max(add)).all()
            if l.batch != batch}
        add = [d for d in add if d not in taken]
    if not drop and not add:
        return 0
    for l in drop:
        db.delete(l)
    db.flush()
    for d in add:
        db.add(models.StaffLeave(
            employee_id=r.employee_id, on_date=d, portion=1.0, kind=kind, pay_rule="auto",
            batch=batch, reason=why or LEAVE_KINDS[kind], paid=kind in _PAID_KINDS,
            notes="From the leave register", created_by=user.id if user else None))
    if kind != "vacation" or not want:
        for it in db.query(models.PayItem).filter(models.PayItem.source == f"leave:{batch}").all():
            if it.month_year not in locked.get(r.employee_id, set()):
                db.delete(it)
    return len(add) + len(drop)


def remove_spell_days(db, r):
    """A spell deleted: its days come off the absence register."""
    rows = db.query(models.StaffLeave).filter(models.StaffLeave.batch == _lr_batch(r.id)).all()
    e = db.query(models.Employee).filter(models.Employee.id == r.employee_id).first()
    done = _approved_months(db, e) if e else set()       # paid months stay as they were paid
    for l in rows:
        if _month_name(l.on_date) not in done:
            db.delete(l)
    for it in db.query(models.PayItem).filter(models.PayItem.source == f"leave:{_lr_batch(r.id)}").all():
        if it.month_year not in done:
            db.delete(it)


def _mirror_spell(db, e, rec_id, kind, start, end, user):
    """The leave register's line for a run of days entered on the absence
    register. Returns the spell's id."""
    r = db.query(models.LeaveRecord).filter(models.LeaveRecord.id == rec_id).first() if rec_id else None
    if not r:
        r = models.LeaveRecord(employee_id=e.id, created_by=user.id, approved_by=user.full_name or user.username,
                               remark="Entered on the absence register")
        db.add(r)
    r.employee_id = e.id
    if kind == "vacation":
        r.leave_type = "annual"
    elif kind == "sick":
        r.leave_type = "sick"
    elif r.leave_type not in ("unpaid", "emergency", "other"):
        r.leave_type = "unpaid"
    r.leave_on, r.return_on = start, end + timedelta(days=1)
    r.approved_days = (end - start).days + 1
    r.status = "returned" if end < _dubai_today() else "approved"
    db.flush()
    return r.id


def _first_year_unpaid(e, start):
    """House rule: a vacation taken before the first full year of service is
    unpaid leave - the days are deducted, no leave salary, and they do not
    come off the annual leave balance. From one year on it is annual
    vacation with a full month's leave salary."""
    j = getattr(e, "joined_on", None)
    if not (e.staff and j and start):
        return False
    try:
        anniversary = j.replace(year=j.year + 1)
    except ValueError:                       # 29 February
        anniversary = j.replace(year=j.year + 1, day=28)
    return start < anniversary


STAFF_FIRST_YEAR_OUT = True     # read-only comparison scripts switch it off to show the old figures


def annual_leave_from(e):
    """Owner, 31/12/2026: no annual leave for office and local staff until 365 days after joining. The first day
    annual leave can be taken, or None when the rule does not apply (labour, no joining date)."""
    j = getattr(e, "joined_on", None)
    if not (getattr(e, "staff", False) and j):
        return None
    try:                                     # the same day as the first-year rule everywhere else
        return j.replace(year=j.year + 1)
    except ValueError:                       # 29 February
        return j.replace(year=j.year + 1, day=28)


def no_annual_leave_msg(e):
    return (f"No annual leave before one year of service - {e.name} can take annual leave from "
            f"{annual_leave_from(e).strftime('%d/%m/%Y')}. Leave before then is unpaid leave: enter it as Unpaid leave.")


def _write_entry(db, e, payload, user, batch=None, replacing=()):
    kind, rule, start, end, portion, reason = _leave_from_payload(payload)
    if e.staff:
        payload = {**payload, "air_ticket": 0}   # air ticket allowance is for labour only
    if kind == "vacation" and annual_leave_from(e) and start < annual_leave_from(e):
        raise HTTPException(status_code=400, detail=no_annual_leave_msg(e))
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    _guard_months(db, e, days + [r.on_date for r in replacing])
    taken = {l.on_date for l in db.query(models.StaffLeave).filter(
        models.StaffLeave.employee_id == e.id,
        models.StaffLeave.on_date >= start, models.StaffLeave.on_date <= end).all()
        if l not in replacing}
    clash = sorted(d for d in days if d in taken)
    if clash:
        raise HTTPException(status_code=400,
            detail=f"{e.name} already has {_span_text([(d, 1) for d in clash])} recorded. "
                   "Change that entry instead.")
    for r in replacing:
        db.delete(r)
    # Vacation, sick and unpaid runs are spells of leave: keep the leave
    # register's line for them, under the same batch.
    old_batch, link = batch, _lr_id(batch)
    if e.staff and kind in MIRRORED_KINDS and portion == 1.0:
        batch = _lr_batch(_mirror_spell(db, e, link, kind, start, end, user))
    elif link:
        gone = db.query(models.LeaveRecord).filter(models.LeaveRecord.id == link).first()
        if gone:
            db.delete(gone)
        batch = None
    batch = batch or uuid.uuid4().hex[:12]
    if old_batch and old_batch != batch:
        db.query(models.PayItem).filter(models.PayItem.source == f"leave:{old_batch}").delete()
    for d in days:
        db.add(models.StaffLeave(
            employee_id=e.id, on_date=d, portion=portion, kind=kind, pay_rule=rule,
            batch=batch, reason=reason or LEAVE_KINDS[kind],
            paid=(rule == "paid" or (rule == "auto" and kind in _PAID_KINDS)),
            certificate=bool(payload.get("certificate")),
            notes=(payload.get("notes") or "").strip(), created_by=user.id))
    # Leave salary and the ticket travel with the vacation they are for.
    db.query(models.PayItem).filter(models.PayItem.source == f"leave:{batch}").delete()
    if kind == "vacation":
        pay_month = (payload.get("pay_month") or "").strip() or _month_name(start)
        for cat, key in (("leave_salary", "leave_salary"), ("air_ticket", "air_ticket")):
            amt = float(payload.get(key) or 0)
            if amt > 0:
                _guard_months(db, e, [datetime.strptime(f"1 {pay_month}", "%d %B %Y").date()])
                if cat == "air_ticket":
                    # His file's "last ticket" is this one.
                    prof = db.query(models.PeopleProfile).filter(models.PeopleProfile.employee_id == e.id).first()
                    if prof and (not prof.last_ticket_on or prof.last_ticket_on < start):
                        prof.last_ticket_on = start
                db.add(models.PayItem(
                    employee_id=e.id, month_year=pay_month, direction="add", category=cat,
                    amount=amt, on_date=start, source=f"leave:{batch}",
                    notes=f"Vacation {_span_text([(start, 1)])}"
                          + (f" - {_span_text([(end, 1)])}" if end != start else ""),
                    created_by=user.id))
    db.commit()
    return batch, len(days)


@app.post("/employees/leave")
def add_leave(payload: dict = Body(...), db: Session = Depends(get_db),
               user: models.User = HR):
    """An absence: one day, a half day, or a run of days entered once."""
    e = _staff_by_code(db, payload.get("emp_no"))
    batch, n = _write_entry(db, e, payload, user)
    log_action(db, user.id, "leave_added", f"{e.emp_no} {payload.get('kind') or ''} "
               f"{payload.get('from') or payload.get('on_date')} ({n} day(s))")
    return {"ok": True, "batch": batch, "days": n}


@app.put("/employees/leave/entry/{batch}")
def edit_leave(batch: str, payload: dict = Body(...), db: Session = Depends(get_db),
                user: models.User = HR):
    old = db.query(models.StaffLeave).filter(models.StaffLeave.batch == batch).all()
    if not old:
        raise HTTPException(status_code=404, detail="That entry is not on file.")
    e = db.query(models.Employee).filter(models.Employee.id == old[0].employee_id).first()
    if payload.get("emp_no") and str(payload["emp_no"]).strip() != e.emp_no:
        _guard_months(db, e, [r.on_date for r in old])
        e = _staff_by_code(db, payload["emp_no"])
        for r in old:
            db.delete(r)
        db.query(models.PayItem).filter(models.PayItem.source == f"leave:{batch}").delete()
        db.flush()
        old = []
    batch, n = _write_entry(db, e, payload, user, batch=batch, replacing=old)
    log_action(db, user.id, "leave_changed", f"{e.emp_no} entry {batch} ({n} day(s))")
    return {"ok": True, "batch": batch, "days": n}


@app.delete("/employees/leave/entry/{batch}")
def delete_leave_entry(batch: str, db: Session = Depends(get_db), user: models.User = HR):
    rows = db.query(models.StaffLeave).filter(models.StaffLeave.batch == batch).all()
    if not rows:
        raise HTTPException(status_code=404, detail="That entry is not on file.")
    e = db.query(models.Employee).filter(models.Employee.id == rows[0].employee_id).first()
    _guard_months(db, e, [r.on_date for r in rows])
    for r in rows:
        db.delete(r)
    db.query(models.PayItem).filter(models.PayItem.source == f"leave:{batch}").delete()
    if _lr_id(batch):
        db.query(models.LeaveRecord).filter(models.LeaveRecord.id == _lr_id(batch)).delete()
    db.commit()
    log_action(db, user.id, "leave_removed", f"{e.emp_no} entry {batch}")
    return {"ok": True}


@app.delete("/employees/leave/{leave_id}")
def delete_leave(leave_id: int, db: Session = Depends(get_db), user: models.User = HR):
    l = db.query(models.StaffLeave).filter(models.StaffLeave.id == leave_id).first()
    if not l:
        raise HTTPException(status_code=404, detail="That leave entry is not on file.")
    e = db.query(models.Employee).filter(models.Employee.id == l.employee_id).first()
    _guard_months(db, e, [l.on_date])
    batch = l.batch
    db.delete(l); db.flush()
    if _lr_id(batch):
        r = db.query(models.LeaveRecord).filter(models.LeaveRecord.id == _lr_id(batch)).first()
        left = sorted(x.on_date for x in db.query(models.StaffLeave).filter(models.StaffLeave.batch == batch).all())
        if r and left:
            r.leave_on, r.return_on, r.approved_days = left[0], left[-1] + timedelta(days=1), len(left)
        elif r:
            db.delete(r)
    db.commit()
    return {"ok": True}


# ---- Additions and deductions ------------------------------------------

PAY_CATEGORIES = {
    "add": {"taxi": "Taxi bills", "bills": "Other bills / reimbursement",
            "fees": "SOE / fees paid", "overtime": "Overtime", "bonus": "Bonus / incentive",
            "leave_salary": "Leave salary", "air_ticket": "Air ticket",
            "other_add": "Other addition"},
    "deduct": {"iloe": "ILOE", "fine": "Traffic fine", "advance": "Salary advance",
               "damage": "Damage / loss", "other_ded": "Other deduction"},
}


def _item_dict(i, e):
    return {"id": i.id, "emp_no": e.emp_no if e else "", "name": e.name if e else "",
            "employee_id": i.employee_id, "month_year": i.month_year,
            "direction": i.direction, "category": i.category,
            "category_label": PAY_CATEGORIES.get(i.direction, {}).get(i.category, i.category),
            "amount": round(i.amount or 0, 2),
            "on_date": i.on_date.isoformat() if i.on_date else "",
            "notes": dmy_text(i.notes or "", i.on_date or i.month_year), "source": i.source or "",
            "leave_days": round(i.leave_days or 0, 1),
            "from_vacation": (i.source or "").startswith("leave:")}


@app.get("/employees/pay-items")
def list_pay_items(month_year: str = "", emp_no: str = "", db: Session = Depends(get_db),
                    user: models.User = HR):
    emps = {e.id: e for e in db.query(models.Employee).all()}
    q = db.query(models.PayItem)
    if month_year.strip():
        q = q.filter(models.PayItem.month_year == month_year.strip())
    if emp_no.strip():
        e = db.query(models.Employee).filter(models.Employee.emp_no == emp_no.strip()).first()
        q = q.filter(models.PayItem.employee_id == (e.id if e else -1))
    rows = [_item_dict(i, emps.get(i.employee_id)) for i in q.all()]
    rows.sort(key=lambda r: (r["month_year"], r["emp_no"], r["direction"], r["id"]))
    return {"rows": rows, "categories": PAY_CATEGORIES,
            "additions": round(sum(r["amount"] for r in rows if r["direction"] == "add"), 2),
            "deductions": round(sum(r["amount"] for r in rows if r["direction"] == "deduct"), 2)}


def _item_from_payload(db, payload):
    e = _staff_by_code(db, payload.get("emp_no"))
    month = (payload.get("month_year") or "").strip()
    try:
        first = datetime.strptime(f"1 {month}", "%d %B %Y").date()
    except ValueError:
        raise HTTPException(status_code=400,
            detail='Which month\'s salary? Give it as a month and year, like "September 2026".')
    direction = (payload.get("direction") or "").strip().lower()
    if direction not in PAY_CATEGORIES:
        raise HTTPException(status_code=400, detail="Is it an addition or a deduction?")
    cat = (payload.get("category") or "").strip().lower()
    if cat not in PAY_CATEGORIES[direction]:
        raise HTTPException(status_code=400,
            detail=f"Which kind? One of: {', '.join(PAY_CATEGORIES[direction].values())}.")
    if cat == "air_ticket" and e.staff:
        raise HTTPException(status_code=400, detail="Air ticket allowance is for labour only, not office staff.")
    try:
        amount = round(float(str(payload.get("amount") or 0).replace(",", "")), 2)
    except ValueError:
        amount = 0
    if amount <= 0:
        raise HTTPException(status_code=400, detail="How much?")
    return e, month, first, direction, cat, amount


def _leave_days_of(payload, cat, old_without_days=False):
    """Leave salary: how many leave days it pays for (10/12/2026) - required when paid instead of leave, they come off
    the leave balance. For a vacation already recorded (Staff > Leave / Absence) the days are taken already: 0.
    An older entry with no days can still be corrected without them."""
    if cat != "leave_salary":
        return 0.0
    if (payload.get("leave_for") or "") == "vacation":
        return 0.0
    if old_without_days and payload.get("leave_days") in (None, "", 0, "0"):
        return 0.0
    try:
        d = float(str(payload.get("leave_days") or 0).replace(",", ""))
    except ValueError:
        d = 0
    if d <= 0 or d > 120:
        raise HTTPException(status_code=400, detail="How many leave days does this leave salary pay for? (e.g. 30) - "
                                                    "they come off the leave balance, so the final settlement does not pay them again. "
                                                    "If it is for a vacation already recorded, choose 'For a vacation already recorded'.")
    return round(d, 1)


@app.post("/employees/pay-items")
def add_pay_item(payload: dict = Body(...), db: Session = Depends(get_db),
                  user: models.User = HR):
    e, month, first, direction, cat, amount = _item_from_payload(db, payload)
    days = _leave_days_of(payload, cat)
    _guard_months(db, e, [first])
    i = models.PayItem(employee_id=e.id, month_year=month, direction=direction, category=cat,
                       amount=amount, on_date=_as_date(payload.get("on_date")), leave_days=days,
                       notes=(payload.get("notes") or "").strip(), created_by=user.id)
    db.add(i); db.commit(); db.refresh(i)
    log_action(db, user.id, "pay_item_added",
               f"{e.emp_no} {month} {direction} {cat} {amount:,.2f}" + (f" ({days:g} leave days)" if days else ""))
    return _item_dict(i, e)


@app.put("/employees/pay-items/{item_id}")
def edit_pay_item(item_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                   user: models.User = HR):
    i = db.query(models.PayItem).filter(models.PayItem.id == item_id).first()
    if not i:
        raise HTTPException(status_code=404, detail="That entry is not on file.")
    old_e = db.query(models.Employee).filter(models.Employee.id == i.employee_id).first()
    _guard_months(db, old_e, [datetime.strptime(f"1 {i.month_year}", "%d %B %Y").date()])
    e, month, first, direction, cat, amount = _item_from_payload(db, payload)
    days = 0.0 if (i.source or "").startswith("leave:") else \
        _leave_days_of(payload, cat, old_without_days=(i.category == "leave_salary" and not i.leave_days))   # a vacation's: its days are taken
    _guard_months(db, e, [first])
    i.employee_id, i.month_year, i.direction, i.category, i.amount = e.id, month, direction, cat, amount
    i.leave_days = days
    i.on_date = _as_date(payload.get("on_date"))
    i.notes = (payload.get("notes") or "").strip()
    db.commit()
    log_action(db, user.id, "pay_item_changed", f"{e.emp_no} {month} {cat} {amount:,.2f}")
    return _item_dict(i, e)


@app.delete("/employees/pay-items/{item_id}")
def delete_pay_item(item_id: int, db: Session = Depends(get_db), user: models.User = HR):
    i = db.query(models.PayItem).filter(models.PayItem.id == item_id).first()
    if not i:
        raise HTTPException(status_code=404, detail="That entry is not on file.")
    e = db.query(models.Employee).filter(models.Employee.id == i.employee_id).first()
    _guard_months(db, e, [datetime.strptime(f"1 {i.month_year}", "%d %B %Y").date()])
    db.delete(i); db.commit()
    log_action(db, user.id, "pay_item_removed", f"{e.emp_no if e else ''} {i.month_year} {i.category}")
    return {"ok": True}


def _items_for(db, e, month_year):
    return db.query(models.PayItem).filter(models.PayItem.employee_id == e.id,
                                           models.PayItem.month_year == month_year).all()


def _auto_remark(items, absent_note, loan, balance=None):
    parts = []
    for i in sorted(items, key=lambda i: (i.direction != "add", i.id)):
        label = PAY_CATEGORIES.get(i.direction, {}).get(i.category, i.category)
        text = i.notes if (i.notes and not (i.source or "").startswith("leave:")) else label
        if i.category in ("leave_salary", "air_ticket"):
            text = label + (f" - {i.leave_days:g} days" if i.category == "leave_salary" and i.leave_days else "")
        # The screen shows additions and deductions as one figure, so the
        # remark says what made it up - "Leave salary 7,000.00".
        amt = f"{i.amount:,.2f}"
        text = text if amt in text else f"{text} {'-' if i.direction == 'deduct' else ''}{amt}"
        parts.append(text)
    if loan:
        # What matters to the reader is what is still owed once this
        # instalment comes off, so the remark carries the balance.
        if balance is not None:
            parts.append(f"Loan {loan:,.2f}, balance {balance:,.2f}")
        else:
            parts.append(f"Loan {loan:,.2f}")
    if absent_note:
        parts.append(absent_note)
    return "; ".join(parts)


def _fill_line(db, l, e, month_year, a, b):
    """Every figure on a draft line, from the registers."""
    basic, allow = _salary_as_of(db, e, b)
    gross = round(basic + allow, 2)
    ded, note = _absence_deduction(db, e, month_year, gross)
    part, pnote = _part_month(e, a, b, gross)
    items = _items_for(db, e, month_year)
    add = lambda cats=None, excl=(): round(sum(i.amount for i in items if i.direction == "add"
                                               and (cats is None or i.category in cats)
                                               and i.category not in excl), 2)
    l.basic, l.allowance, l.fixed_salary = basic, allow, gross
    l.deduction = round(min(ded + part, gross), 2)
    l.deduction_note = "; ".join(x for x in (pnote, note) if x)
    l.other_allowance = add(excl=("leave_salary", "air_ticket"))
    l.leave_salary = add(("leave_salary",))
    l.air_ticket = add(("air_ticket",))
    l.statutory = round(sum(i.amount for i in items if i.direction == "deduct"), 2)
    l.pension = e.pension or 0
    if not l.loan_edited:
        l.loan_deduction = _loan_due(db, e.id, b)
    if not l.remark_edited:
        owed = _loan_outstanding(db, e.id)
        l.remarks = _auto_remark(items, l.deduction_note, l.loan_deduction,
                                 round(max(owed - (l.loan_deduction or 0), 0), 2)
                                 if l.loan_deduction else None)
    l.net_pay = _line_net(l, month_year)


def _refresh_run(db, r):
    """Bring a draft cycle up to date with the registers.

    Opening a cycle early and then recording a taxi bill, an absence or
    a new joiner is the normal order of things, so a draft is never a
    snapshot: each time it is looked at, it is filled again from what is
    on file. Only what the accountant typed on the sheet itself - an
    instalment skipped, a remark - is kept. An approved cycle is never
    touched.
    """
    if r.status == "approved":
        return
    a, b = _staff_month_bounds(r.month_year)
    # A row paid in full keeps the figures it was paid on (it is locked); a change to the month afterwards is
    # carried to next month's additions & deductions (paystatus).
    try:
        import paystatus as _ps
        paid = _ps.paid_line_ids(db, r)
    except Exception as ex:
        print("paid rows:", ex); paid, _ps = set(), None
    # Someone moved to the other statement leaves this draft.
    for l in list(r.lines):
        e = db.get(models.Employee, l.employee_id)
        if e and (e.pay_group or "staff") != r.group and l.id not in paid:
            db.delete(l)
    db.flush(); db.refresh(r)
    have = {l.employee_id for l in r.lines}
    for e in (db.query(models.Employee).filter(models.Employee.staff == True,  # noqa: E712
                                                models.Employee.company_id == r.company_id)
                .order_by(models.Employee.emp_no).all()):
        if e.id in have:
            continue
        if (e.pay_group or "staff") == r.group and _employed_in(e, a, b) and \
           (e.active or (e.terminated_on and e.terminated_on >= a)):
            db.add(models.PayrollLine(run_id=r.id, employee_id=e.id))
    db.flush(); db.refresh(r)
    emps = {e.id: e for e in db.query(models.Employee).filter(
        models.Employee.id.in_([l.employee_id for l in r.lines])).all()}
    for l in r.lines:
        if l.id in paid:
            try:
                _ps.office_carry(db, r, l, emps[l.employee_id], a, b)
            except Exception as ex:
                print("carry:", ex)
            continue
        _fill_line(db, l, emps[l.employee_id], r.month_year, a, b)
    db.commit(); db.refresh(r)


def _migrate_hr(db):
    """Bring what was entered before the registers existed into them.

    Leave rows get the decision they were actually paid on, so a signed
    month still adds up the same; and the bills, fees, leave salary and
    tickets typed straight onto the August sheets become entries in the
    additions register, so re-opening August does not lose them.
    Runs once: after that there is nothing left to bring across.
    """
    changed = False
    # Duplicate drafts of one month, from before opening was guarded.
    seen = {}
    for r in db.query(models.PayrollRun).order_by(models.PayrollRun.id).all():
        key = (r.company_id, r.month_year, r.group)
        if key in seen and r.status != "approved":
            db.delete(r); changed = True
        else:
            seen.setdefault(key, r.id)
    for l in db.query(models.StaffLeave).filter(models.StaffLeave.batch.is_(None)).all():
        l.batch = f"L{l.id}"
        l.kind = l.kind or _leave_kind(l)
        if not l.pay_rule:
            l.pay_rule = "paid" if l.paid else "unpaid"
        changed = True
    if get_setting(db, "hr_household_on_office") != "1":
        # Household staff are paid with the office; only the nationals on
        # GPSSA stay on the early local statement.
        for e in db.query(models.Employee).filter(models.Employee.staff == True,  # noqa: E712
                                                  models.Employee.pay_group == "local").all():
            if (e.scheme or "gratuity") != "pension":
                e.pay_group = "staff"
        # The two housemaids: 1,500 a month, no salary was on file for them.
        for e in db.query(models.Employee).filter(models.Employee.emp_no.in_(["IC008", "IC028"])).all():
            if not (e.basic_salary or 0) and not (e.allowance or 0):
                e.basic_salary, e.allowance, e.total_salary = 600.0, 900.0, 1500.0
                if not db.query(models.SalaryChange).filter(models.SalaryChange.employee_id == e.id).first() and e.joined_on:
                    db.add(models.SalaryChange(employee_id=e.id, effective_on=e.joined_on, kind="joining",
                                               basic=600.0, allowance=900.0, amount=0, reason="On joining"))
        put_setting(db, "hr_household_on_office", "1")
        changed = True
    if get_setting(db, "hr_household_on_office_2") != "1":
        # Again, after the household tab went: the housemaids had come
        # back onto the local statement. Only GPSSA nationals stay there.
        for e in db.query(models.Employee).filter(models.Employee.staff == True,  # noqa: E712
                                                  models.Employee.pay_group == "local").all():
            if (e.scheme or "gratuity") != "pension":
                e.pay_group = "staff"
        put_setting(db, "hr_household_on_office_2", "1")
        changed = True
    if get_setting(db, "hr_cash_no_gratuity") != "1":
        for e in db.query(models.Employee).filter(models.Employee.staff == True,  # noqa: E712
                                                  models.Employee.pay_route == "cash").all():
            if (e.scheme or "gratuity") == "gratuity":
                e.scheme = "none"
        put_setting(db, "hr_cash_no_gratuity", "1")
        changed = True
    if get_setting(db, "hr_items_migrated") != "1":
        for r in db.query(models.PayrollRun).all():
            for ln in r.lines:
                if db.query(models.PayItem).filter(
                        models.PayItem.employee_id == ln.employee_id,
                        models.PayItem.month_year == r.month_year).first():
                    continue
                rem = (ln.remarks or "").lower()
                todo = []
                if ln.other_allowance:
                    cat = "taxi" if "taxi" in rem else ("fees" if ("soe" in rem or "fee" in rem) else "bills")
                    todo.append(("add", cat, ln.other_allowance))
                if ln.leave_salary:
                    todo.append(("add", "leave_salary", ln.leave_salary))
                if ln.air_ticket:
                    todo.append(("add", "air_ticket", ln.air_ticket))
                if ln.statutory:
                    todo.append(("deduct", "iloe" if "iloe" in rem else "other_ded", ln.statutory))
                for d, cat, amt in todo:
                    db.add(models.PayItem(employee_id=ln.employee_id, month_year=r.month_year,
                                          direction=d, category=cat, amount=amt,
                                          notes=ln.remarks or "", source="migrated"))
                ln.remark_edited = bool(ln.remarks)
                ln.loan_edited = True
        put_setting(db, "hr_items_migrated", "1")
        changed = True
    if changed:
        db.commit()


# ---- The monthly run --------------------------------------------------
# Office staff run on the calendar month, not the 26th-to-25th cycle the
# labour cards use: the August leave sheet carries the 26th, 27th and
# 29th of August, which would fall in the next labour cycle. Two
# different rhythms for two different ways of being paid.

def _staff_month_bounds(month_year: str):
    d = datetime.strptime(f"1 {month_year}", "%d %B %Y").date()
    nxt = date(d.year + (d.month == 12), (d.month % 12) + 1, 1)
    return d, nxt - timedelta(days=1)


def _salary_as_of(db, e, day):
    """Basic and allowance as they stood on a given day.

    A cycle is paid at the salary in force that month, not at whatever
    the record says today. Opening August after September's rise has
    gone in must still give August's figure - otherwise re-running a
    signed month quietly pays the rise a month early.
    """
    ch = (db.query(models.SalaryChange)
            .filter(models.SalaryChange.employee_id == e.id,
                     models.SalaryChange.effective_on <= day)
            .order_by(models.SalaryChange.effective_on.desc(),
                       models.SalaryChange.id.desc()).first())
    if ch:
        return round(ch.basic or 0, 2), round(ch.allowance or 0, 2)
    return round(e.basic_salary or 0, 2), round(e.allowance or 0, 2)


def _employed_in(e, a, b):
    """On the books for at least one day of the month a..b."""
    if e.joined_on and e.joined_on > b:
        return False
    if e.terminated_on and e.terminated_on < a:
        return False
    return True


def _part_month(e, a, b, gross):
    """The days of the month before he joined or after he left.

    Charged the same way an unpaid day is - gross over thirty, dropped
    to whole dirhams - so a man who starts on the 10th is proposed nine
    days off his first salary, with the reason on the row. It is a
    proposal like every other deduction: the accountant can change it.
    """
    out, notes = 0, []
    if e.joined_on and a < e.joined_on <= b:
        out += (e.joined_on - a).days
        notes.append(f"joined {e.joined_on.strftime('%d/%m/%Y')}")
    if e.terminated_on and a <= e.terminated_on < b:
        out += (b - e.terminated_on).days
        notes.append(f"left {e.terminated_on.strftime('%d/%m/%Y')}")
    if not out:
        return 0.0, ""
    if a >= _om.EXACT_FROM:
        amount = min(_om.take_up(_om.days_cost(gross, out)), gross)     # exact, up to the fils (office_money)
    else:
        amount = min(float(int(gross / 30.0)) * out, gross)
    return round(amount, 2), f"{' / '.join(notes).capitalize()} - {out} day(s) not employed"


def _line_sum(l):
    """The office line's figures added up, to the fils (before the net is brought to a whole dirham)."""
    # Pension is not in here. The one local-staff statement on file pays
    # Khadija 6,000 net with her 700 pension in a column of its own, so
    # it is carried on the line and printed, but never added to the pay.
    return round((l.fixed_salary or 0) - (l.deduction or 0) - (l.statutory or 0)
                 - (l.loan_deduction or 0) + (l.other_allowance or 0)
                 + (l.leave_salary or 0) + (l.air_ticket or 0), 2)


def _line_net(l, month_year=None):
    """Net pay. November 2026 on: to the nearest whole dirham (payroll_cycle.dirham, owner 28/11/2026); the line's
    figures keep their fils and the difference is the line's round off (_line_round_off)."""
    total = _line_sum(l)
    if _om.exact_month(month_year or _line_month(l)):
        return pcyc.dirham(total)
    return total


def _line_round_off(l, month_year=None):
    """Net pay less the line's figures added up: up to 50 fils either way (0.0 before November 2026)."""
    d = round((l.net_pay or 0) - _line_sum(l), 2)
    return d if _om.exact_month(month_year or _line_month(l)) and abs(d) >= 0.005 else 0.0


def _line_month(l):
    """The month a payroll line is for - the year for a stored note's '9 Sep'."""
    run = getattr(l, "run", None)
    return getattr(run, "month_year", None) if run is not None else None


def _line_dict(l, e):
    return {"id": l.id, "employee_id": l.employee_id,
            "emp_no": e.emp_no if e else "", "name": e.name if e else "",
            "designation": (e.designation or e.trade or "") if e else "",
            "joined_on": e.joined_on.isoformat() if e and e.joined_on else "",
            "pay_route": (e.pay_route or "wps") if e else "wps",
            "scheme": (e.scheme or "gratuity") if e else "gratuity",
            "basic": round(l.basic or 0, 2), "allowance": round(l.allowance or 0, 2),
            "fixed_salary": round(l.fixed_salary or 0, 2),
            "deduction": round(l.deduction or 0, 2),
            "deduction_note": dmy_text(l.deduction_note or "", _line_month(l)),
            "statutory": round(l.statutory or 0, 2),
            "other_allowance": round(l.other_allowance or 0, 2),
            "loan_deduction": round(l.loan_deduction or 0, 2),
            "leave_salary": round(l.leave_salary or 0, 2),
            "air_ticket": round(l.air_ticket or 0, 2),
            "pension": round(l.pension or 0, 2),
            "payable": round((l.fixed_salary or 0) + (l.other_allowance or 0)
                             - (l.deduction or 0) - (l.statutory or 0), 2),
            "net_pay": round(l.net_pay or 0, 2), "round_off": _line_round_off(l), "remarks": dmy_text(l.remarks or "", _line_month(l)),
            "loan_edited": bool(l.loan_edited), "remark_edited": bool(l.remark_edited),
            "held": bool(l.held)}


def _full_month_key(month_year, group):
    return f"hr_full_month:{month_year}:{group}"


def _full_month_info(db, month_year, group):
    """(on, employee ids or None). None = the whole statement is on the full month; a set = only those people
    (the ones ticked when Pay full month now was pressed). Stored as "date" or "date|id,id,..."."""
    v = get_setting(db, _full_month_key(month_year, group)) or ""
    if not v:
        return False, None
    if "|" in v:
        ids = {int(x) for x in v.split("|", 1)[1].split(",") if x.strip().isdigit()}
        return True, ids
    return True, None


def _line_full_month(db, r, employee_id):
    """Is this person on the whole month's salary (approved, or Pay full month now covers him)?"""
    if r.status == "approved":
        return True
    on, ids = _full_month_info(db, r.month_year, r.group or "staff")
    return on and (ids is None or employee_id in ids)


@app.post("/employees/payroll/full-month")
def set_full_month(payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = HR):
    """Pay the whole month before it ends - every company's sheet of that
    statement (office or local) for the month shows and prints the full
    salary instead of the salary to date. Undo puts it back."""
    month_year = (payload.get("month_year") or "").strip()
    group = payload.get("group") if payload.get("group") in ("staff", "local") else "staff"
    _staff_month_bounds(month_year)
    on = bool(payload.get("on", True))
    # Only the people ticked on the sheet go on the full month; the rest stay on the salary to date.
    ids = [int(x) for x in (payload.get("employee_ids") or []) if str(x).isdigit()]
    if on and "employee_ids" in payload and not ids:
        raise HTTPException(status_code=400, detail="Tick the staff to pay the full month first.")
    val = (_dubai_today().isoformat() + ("|" + ",".join(str(i) for i in sorted(set(ids))) if ids else "")) if on else ""
    put_setting(db, _full_month_key(month_year, group), val)
    log_action(db, user.id, "payroll_full_month",
               f"{month_year} {'office' if group == 'staff' else 'local'} staff: {'full month' if on else 'salary to date'}"
               + (f" ({len(set(ids))} ticked)" if on and ids else ""))
    db.commit()
    return {"ok": True, "month_year": month_year, "group": group, "on": on, "count": len(set(ids)) if ids else None}


def _run_dict(r, db):
    emps = {e.id: e for e in db.query(models.Employee).all()}
    lines = [_line_dict(l, emps.get(l.employee_id))
             for l in sorted(r.lines, key=lambda l: (emps.get(l.employee_id).emp_no
                                                      if emps.get(l.employee_id) else ""))]
    by_route = {}
    paid = [l for l in lines if not l["held"]]
    for l in paid:
        by_route[l["pay_route"]] = round(by_route.get(l["pay_route"], 0) + l["net_pay"], 2)
    # How far into the month we are, and what each person has earned so
    # far - the office's version of the labour live card. Salary accrues
    # evenly across the calendar month; absences, additions and
    # deductions count as recorded. The loan instalment comes off at the
    # month end, so it is left out of the running figure.
    for l in lines:
        left = 0.0
        for ln in (db.query(models.StaffLoan).options(joinedload(models.StaffLoan.repayments))
                     .filter(models.StaffLoan.employee_id == l["employee_id"]).all()):
            left += (ln.amount or 0) - sum(x.amount or 0 for x in ln.repayments)
        l["loan_balance"] = round(max(left, 0), 2)
        l["adjust"] = round(l["other_allowance"] + l["leave_salary"] + l["air_ticket"]
                            - l["statutory"], 2)
    a, b = _staff_month_bounds(r.month_year)
    today = _dubai_today()
    days = (b - a).days + 1
    done = 0 if today < a else days if today > b else (today - a).days + 1
    exact = _om.exact_month(r.month_year)
    for l in lines:
        # From November 2026 the salary earned so far is exact, down to the fils (office_money).
        earned = (_om.pay_down(_om.D(l["fixed_salary"]) * done / days) if exact
                  else round(l["fixed_salary"] * done / days, 2))
        l["earned_to_date"] = earned
        l["to_date"] = round(earned - l["deduction"] - l["statutory"] + l["other_allowance"]
                             + l["leave_salary"] + l["air_ticket"], 2)
        if exact:                                   # paid like the net: a whole dirham (28/11/2026)
            l["to_date"] = pcyc.dirham(l["to_date"])
    # Paid early (the 1st is a holiday, or local staff before month end):
    # once "Pay full month" is pressed, or the sheet is approved, every
    # figure is the whole month's, never the salary to date.
    try:
        import paystatus as _ps
        pay = _ps.office_rows(db, r)
    except Exception as ex:
        print("pay status:", ex); pay = {}
    for l in lines:
        l["pay"] = pay.get(l["id"]) or {"state": "none", "paid": 0, "balance": l["net_pay"], "payments": [], "slips": {}, "locked": False}
    # Pay full month now may cover only the people ticked: theirs is the whole month, the rest the salary to date.
    fm_on, fm_ids = _full_month_info(db, r.month_year, r.group or "staff")
    for l in lines:
        l["full_month"] = r.status == "approved" or (fm_on and (fm_ids is None or l["employee_id"] in fm_ids))
        # The month over, or the row already paid in full (paid early: the whole month, or a leaver): what he
        # has to date is the month's net pay - the same as paystatus.office_to_date - not the salary earned
        # so far without the loan instalment.
        if l["full_month"] or done >= days or (l["pay"] or {}).get("locked"):
            l["to_date"] = l["net_pay"]
    full = r.status == "approved" or (fm_on and fm_ids is None) or bool(lines and all(l["full_month"] for l in lines))
    progress = {"day": done, "days": days, "pct": round(done * 100 / days),
                "running": 0 < done < days and not full, "full_month": full,
                "full_month_on": get_setting(db, _full_month_key(r.month_year, r.group or "staff")),
                "early": 0 < done < days, "as_of": min(max(today, a), b).isoformat(),
                "to_date": round(sum(l["to_date"] for l in paid), 2)}
    return {
        "id": r.id, "month_year": r.month_year, "group": r.group,
        "company_id": r.company_id,
        "company": r.company.name if r.company else "",
        "company_short": (r.company.short_name or r.company.name) if r.company else "",
        "status": r.status,
        "approved_on": r.approved_on.isoformat() if r.approved_on else "",
        "notes": dmy_text(r.notes or "", r.month_year), "lines": lines, "progress": progress,
        "totals": {
            "held": len([l for l in lines if l["held"]]),
            "fixed_salary": round(sum(l["fixed_salary"] for l in paid), 2),
            "deduction": round(sum(l["deduction"] + l["statutory"] for l in paid), 2),
            "other_allowance": round(sum(l["other_allowance"] for l in paid), 2),
            "loan_deduction": round(sum(l["loan_deduction"] for l in paid), 2),
            "leave_salary": round(sum(l["leave_salary"] + l["air_ticket"] for l in paid), 2),
            "pension": round(sum(l["pension"] for l in paid), 2),
            "payable": round(sum(l["payable"] for l in paid), 2),
            "basic": round(sum(l["basic"] for l in paid), 2),
            "allowance": round(sum(l["allowance"] for l in paid), 2),
            "net_pay": round(sum(l["net_pay"] for l in paid), 2),
        },
        "by_route": by_route,
    }


@app.get("/employees/payroll/runs")
def list_payroll_runs(db: Session = Depends(get_db), user: models.User = HR):
    rows = (db.query(models.PayrollRun).options(joinedload(models.PayrollRun.lines))
              .order_by(models.PayrollRun.id.desc()).limit(200).all())
    return {"rows": [{"id": r.id, "month_year": r.month_year, "group": r.group,
                       "company": r.company.short_name or r.company.name if r.company else "",
                       "status": r.status, "lines": len(r.lines),
                       "net_pay": round(sum(l.net_pay or 0 for l in r.lines if not l.held), 2),
                       "approved_on": r.approved_on.isoformat() if r.approved_on else ""}
                      for r in rows]}


@app.post("/employees/payroll/runs")
def open_payroll_run(payload: dict = Body(...), db: Session = Depends(get_db),
                      user: models.User = HR):
    """Open a cycle for one company, filled in as far as it can be.

    Every figure the system already knows arrives on the row: the fixed
    salary from the staff record, the absence deduction proposed from
    the leave register, the loan instalment due, the pension for a
    national. What is left to enter is what actually happened that
    month - a taxi bill, leave salary, a ticket.
    """
    month_year = (payload.get("month_year") or "").strip()
    try:
        _staff_month_bounds(month_year)
    except Exception:
        raise HTTPException(status_code=400,
            detail='Which cycle? Give it as a month and year, like "August 2026".')
    c = _hr_company(db, company_id=payload.get("company_id"))
    if not c:
        raise HTTPException(status_code=400, detail="Which company is this run for?")
    group = (payload.get("group") or "staff").strip().lower()
    existing = db.query(models.PayrollRun).filter(
        models.PayrollRun.month_year == month_year,
        models.PayrollRun.company_id == c.id,
        models.PayrollRun.group == group).first()
    if existing:
        _refresh_run(db, existing)
        return _run_dict(existing, db)

    brought = apply_due_increments(db)
    a, b = _staff_month_bounds(month_year)
    q = db.query(models.Employee).filter(
        models.Employee.staff == True,  # noqa: E712
        models.Employee.company_id == c.id)
    # Everyone on the books for any part of the month, on this statement.
    # A man who left in the month is still paid for it, so "active" is
    # not the test; the dates are.
    people = [e for e in q.order_by(models.Employee.emp_no).all()
              if (e.pay_group or "staff") == group and _employed_in(e, a, b)
              and (e.active or (e.terminated_on and e.terminated_on >= a))]
    if not people:
        raise HTTPException(status_code=400,
            detail=f"No {group} staff on file for {c.short_name or c.name}.")
    r = models.PayrollRun(company_id=c.id, month_year=month_year, group=group,
                           status="draft", created_by=user.id)
    db.add(r); db.flush()
    for e in people:
        db.add(models.PayrollLine(run_id=r.id, employee_id=e.id))
    db.commit(); db.refresh(r)
    # Two requests to open the same month at the same moment - a month
    # picked twice quickly - must not leave two drafts of it. The first
    # one on file wins and any other is removed.
    twins = (db.query(models.PayrollRun).filter(
        models.PayrollRun.month_year == month_year, models.PayrollRun.company_id == c.id,
        models.PayrollRun.group == group).order_by(models.PayrollRun.id).all())
    if len(twins) > 1:
        keep = twins[0]
        for t in twins[1:]:
            if t.status != "approved":
                db.delete(t)
        db.commit()
        r = db.query(models.PayrollRun).filter(models.PayrollRun.id == keep.id).first()
    _refresh_run(db, r)
    log_action(db, user.id, "payroll_opened",
               f"{c.short_name or c.name} {month_year} ({len(people)} staff)")
    out = _run_dict(r, db)
    if brought:
        out["notice"] = "Increments now due were applied: " + ", ".join(brought)
    return out


@app.get("/employees/payroll/runs/{run_id}")
def get_payroll_run(run_id: int, db: Session = Depends(get_db), user: models.User = HR):
    r = db.query(models.PayrollRun).options(
        joinedload(models.PayrollRun.lines)).filter(models.PayrollRun.id == run_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="That payroll run is not on file.")
    _refresh_run(db, r)
    return _run_dict(r, db)


@app.put("/employees/payroll/runs/{run_id}")
def save_payroll_run(run_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                      user: models.User = HR):
    """The month's exceptions, as entered."""
    r = db.query(models.PayrollRun).options(
        joinedload(models.PayrollRun.lines)).filter(models.PayrollRun.id == run_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="That payroll run is not on file.")
    if r.status == "approved":
        raise HTTPException(status_code=400,
            detail=f"{r.month_year} is approved and locked. Reopen it to change a figure.")
    # Only the two things decided on the sheet itself: an instalment taken
    # differently this month, and the remark. Every other figure comes
    # from the registers - absence, additions, deductions - and changing
    # it means changing the entry there, so the record and the pay agree.
    by_id = {l.id: l for l in r.lines}
    for row in payload.get("lines") or []:
        l = by_id.get(row.get("id"))
        if not l:
            continue
        if "loan_deduction" in row:
            v = round(float(str(row.get("loan_deduction") or 0).replace(",", "")), 2)
            if abs(v - (l.loan_deduction or 0)) > 0.005:
                l.loan_deduction, l.loan_edited = v, True
        if row.get("loan_reset"):
            l.loan_edited = False
        if "held" in row:
            l.held = bool(row.get("held"))
        if "remarks" in row:
            text = (row.get("remarks") or "").strip()
            if text not in ((l.remarks or ""), dmy_text(l.remarks or "", _line_month(l))):   # as shown is not a change
                l.remarks, l.remark_edited = text, bool(text)
        l.net_pay = _line_net(l)
    if "notes" in payload:
        if (payload.get("notes") or "").strip() != dmy_text(r.notes or "", r.month_year):   # as shown is not a change
            r.notes = (payload.get("notes") or "").strip()
    db.commit(); db.refresh(r)
    _refresh_run(db, r)
    return _run_dict(r, db)


@app.delete("/employees/payroll/runs/{run_id}")
def delete_payroll_run(run_id: int, db: Session = Depends(get_db), user: models.User = HR):
    """Throw away a draft - nothing in it is lost, since every figure
    comes from the registers and a fresh one fills itself again."""
    r = db.query(models.PayrollRun).filter(models.PayrollRun.id == run_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="That payroll run is not on file.")
    if r.status == "approved":
        raise HTTPException(status_code=400,
            detail=f"{r.month_year} is approved. Reopen it before it can be removed.")
    for l in list(r.lines):
        db.delete(l)
    db.delete(r); db.commit()
    log_action(db, user.id, "payroll_draft_removed", r.month_year)
    return {"ok": True}


@app.post("/employees/payroll/runs/{run_id}/approve")
def approve_payroll_run(run_id: int, db: Session = Depends(get_db), user: models.User = HR):
    """Lock the cycle and take the loan instalments off the balances.

    Until this moment nothing has moved: the deductions sat on the run
    as intentions. Approving is what turns them into recoveries against
    the loans, so a run opened and abandoned never touches a balance.
    """
    r = db.query(models.PayrollRun).options(
        joinedload(models.PayrollRun.lines)).filter(models.PayrollRun.id == run_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="That payroll run is not on file.")
    if r.status == "approved":
        raise HTTPException(status_code=400, detail=f"{r.month_year} is already approved.")
    _refresh_run(db, r)
    _, month_end = _staff_month_bounds(r.month_year)
    import paystatus as _ps
    already = _ps.paid_line_ids(db, r) | {p.source_id for p in db.query(models.PayPayment).filter(
        models.PayPayment.run_id == r.id, models.PayPayment.void == False, models.PayPayment.loan_repaid > 0).all()}  # noqa: E712
    for l in r.lines:
        if l.held or l.id in already:      # paid already: its instalment went with the payment
            continue
        left = round(l.loan_deduction or 0, 2)
        if left <= 0.005:
            continue
        for loan in (db.query(models.StaffLoan)
                       .options(joinedload(models.StaffLoan.repayments))
                       .filter(models.StaffLoan.employee_id == l.employee_id,
                                models.StaffLoan.closed == False,  # noqa: E712
                                models.StaffLoan.taken_on <= month_end)
                       .order_by(models.StaffLoan.taken_on).all()):
            if left <= 0.005:
                break
            owed = (loan.amount or 0) - sum(x.amount or 0 for x in loan.repayments)
            if owed <= 0.005:
                continue
            take = min(left, owed)
            db.add(models.LoanRepayment(loan_id=loan.id, amount=take, paid_on=month_end,
                                         month_year=r.month_year, source="payroll"))
            if take >= owed - 0.005:
                loan.closed = True
            left = round(left - take, 2)
    r.status = "approved"
    r.approved_by = user.id
    r.approved_on = _dubai_today()
    db.commit(); db.refresh(r)
    log_action(db, user.id, "payroll_approved",
               f"{r.company.short_name if r.company else ''} {r.month_year}: "
               f"{sum(l.net_pay or 0 for l in r.lines if not l.held):,.2f}")
    return _run_dict(r, db)


@app.post("/employees/payroll/runs/{run_id}/reopen")
def reopen_payroll_run(run_id: int, db: Session = Depends(get_db), user: models.User = HR):
    """Unlock a cycle, putting back the loan recoveries it made.

    Not a silent edit: the reopening is logged, and the balances return
    to where they stood so approving again cannot recover the same
    instalment twice.
    """
    r = db.query(models.PayrollRun).options(
        joinedload(models.PayrollRun.lines)).filter(models.PayrollRun.id == run_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="That payroll run is not on file.")
    if r.status != "approved":
        raise HTTPException(status_code=400, detail=f"{r.month_year} is not approved.")
    back = (db.query(models.LoanRepayment)
              .filter(models.LoanRepayment.month_year == r.month_year,
                       models.LoanRepayment.source == "payroll").all())
    emp_ids = {l.employee_id for l in r.lines}
    for rep in back:
        loan = db.query(models.StaffLoan).filter(
            models.StaffLoan.id == rep.loan_id).first()
        if loan and loan.employee_id in emp_ids:
            loan.closed = False
            db.delete(rep)
    r.status = "draft"
    r.approved_by = None
    r.approved_on = None
    db.commit(); db.refresh(r)
    log_action(db, user.id, "payroll_reopened", f"{r.month_year}")
    return _run_dict(r, db)


@app.get("/employees/payroll/consolidated")
def consolidated_statement(month_year: str = "", group: str = "", db: Session = Depends(get_db),
                            user: models.User = HR):
    """Every company's cycle for one month, on one sheet.

    This is the document that went wrong in August. It was built by
    hand from the two signed statements and lost three deductions, two
    leave salaries and a loan instalment on the way across, so it came
    out at 93,187.00 against a true 103,988.00 - short by 10,801 with
    nothing on the page to show it.

    It cannot happen here, because nothing is carried across. The rows
    below are the same payroll lines the company statements print, read
    a second time. If a figure changes on a run it changes here in the
    same breath, and if the two ever disagreed it would mean the sum of
    the parts had stopped equalling the whole.
    """
    month_year = (month_year or "").strip()
    if not month_year:
        raise HTTPException(status_code=400,
            detail='Which month? Give it as a month and year, like "August 2026".')
    runs = (db.query(models.PayrollRun).options(joinedload(models.PayrollRun.lines))
              .filter(models.PayrollRun.month_year == month_year)
              .order_by(models.PayrollRun.company_id, models.PayrollRun.id).all())
    if group in ("staff", "local"):
        # One statement across the companies: office staff or local staff.
        runs = [r for r in runs if (r.group or "staff") == group]
    # A draft is filled again from the registers each time it is looked at (_refresh_run) - so the statement
    # shows what the run shows, never what it showed when somebody last opened it.
    if any(r.status != "approved" for r in runs):
        for r in runs:
            _refresh_run(db, r)
        db.commit()
        for r in runs:
            db.refresh(r)
    emps = {e.id: e for e in db.query(models.Employee).all()}
    rows, drafts = [], []
    try:
        import paystatus as _ps
    except Exception:
        _ps = None
    for r in runs:
        paid_ids = _ps.paid_line_ids(db, r) if _ps else set()
        if r.status != "approved":
            drafts.append(r.company.short_name or r.company.name if r.company else "?")
        for l in sorted(r.lines, key=lambda l: (emps.get(l.employee_id).emp_no
                                                 if emps.get(l.employee_id) else "")):
            e = emps.get(l.employee_id)
            if l.held:
                continue
            d = _line_dict(l, e)
            d["company"] = (r.company.short_name or r.company.name) if r.company else ""
            d["status"] = r.status
            d["run_id"] = r.id
            d["paid_full"] = l.id in paid_ids
            rows.append(d)

    def tot(*fields):
        return round(sum(sum(r[f] for f in fields) for r in rows), 2)

    by_route, by_company = {}, {}
    for d in rows:
        by_route[d["pay_route"]] = round(by_route.get(d["pay_route"], 0) + d["net_pay"], 2)
        by_company[d["company"]] = round(by_company.get(d["company"], 0) + d["net_pay"], 2)
    return {
        "month_year": month_year, "rows": rows,
        "companies": [{"name": k, "net_pay": v} for k, v in by_company.items()],
        "by_route": by_route,
        "draft_companies": drafts,
        "totals": {
            "fixed_salary": tot("fixed_salary"),
            "deduction": tot("deduction", "statutory"),
            "other_allowance": tot("other_allowance"),
            "loan_deduction": tot("loan_deduction"),
            "leave_salary": tot("leave_salary", "air_ticket"),
            "pension": tot("pension"),
            "payable": tot("payable"),
            "net_pay": tot("net_pay"),
        },
    }


# ---- The HR papers -----------------------------------------------------
#
# Six sheets, all of them built the same way the rest of the app builds a
# report: one set of rows, read once, printed three ways. The salary
# statement is the one that matters - it is the document that goes to the
# bank and the one the accountant signs - so its columns are the columns
# of the sheet he has been typing by hand, in the same order, under the
# same headings.

DOC_STANDING = {"expired": "Expired", "urgent": "Due within 30 days",
                "soon": "Due within 90 days", "valid": "Valid"}


def _require_hr_reader(user):
    if "hrpayroll" not in effective_permissions(user):
        raise HTTPException(status_code=403,
            detail="Only the accounts and admin accounts can see office pay.")


def _dmy(d):
    """A date as every person-facing output shows it: dd/mm/yyyy."""
    return d.strftime("%d/%m/%Y") if d else "-"


def _parse_ids(text):
    """'12,15,18' -> {12, 15, 18}; '' -> None (no selection sent: everyone, as before)."""
    if text is None or str(text).strip() == "":
        return None
    return {int(x) for x in str(text).split(",") if x.strip().isdigit()}


def _statement_rows(lines, consolidated=False, progress=None, pick=None):
    """The salary statement, the same columns as the salary sheet on screen.

    One salary figure, one column for everything in Additions & Deductions
    (leave salary and tickets included - the remark names each one), the
    absence deduction, the loan, and net pay. Salary + Add / Ded - Absent
    = Salary Payable; Salary Payable - Loan = Net Pay, on every row.
    """
    out = []
    # The pension column appears only on a statement that has any - the
    # local staff one - and sits after net pay, because it is not in it.
    pensions = any(l.get("pension") for l in lines)
    # While the month is still running the sheet also carries what has
    # been earned so far, the way the screen does.
    running = bool(progress and progress.get("running"))
    for l in lines:
        if l.get("held"):
            continue
        # Only the people ticked under PAY on the sheet (pick = their employee ids); someone already paid
        # who was ticked again is marked so on the statement.
        if pick is not None and l.get("employee_id") not in pick:
            continue
        name = l["name"] + ("  (Already paid)" if pick is not None and l.get("paid_full") else "")
        adj = round(l["other_allowance"] + l["leave_salary"] + l["air_ticket"] - l["statutory"], 2)
        r = {"Emp. Code": l["emp_no"], "Employee Name": name,
             "Joining Date": _dmy(_as_date(l["joined_on"])) if l["joined_on"] else "-"}
        if consolidated:
            r["Company"] = l.get("company", "")
        r.update({
            "Gross Salary": l["fixed_salary"],
            "Add / Ded.": adj,
            "Absent Ded.": l["deduction"],
            "Loan": l["loan_deduction"],
        })
        if any(x.get("round_off") for x in lines) and not running:
            r["Round Off"] = l.get("round_off") or 0           # November 2026 on: net to the nearest dirham
        r.update({
            # While the month runs the sheet shows what has been earned so
            # far in place of the month's net pay.
            "Salary To Date" if running else "Net Pay": l.get("to_date", 0) if running else l["net_pay"],
        })
        if pensions:
            r["Pension"] = l.get("pension") or 0
        r["Remark"] = l["remarks"] or l["deduction_note"] or ""
        out.append(r)
    return out


STATEMENT_MONEY = ["Gross Salary", "Add / Ded.", "Absent Ded.", "Loan", "Round Off", "Net Pay", "Salary To Date", "Pension"]


def _route_line(by_route):
    """The three figures the accountant writes at the foot of the sheet."""
    names = [("wps", "WPS TOTAL"), ("bank", "BANK TRANSFER"), ("cash", "CASH SALARY TOTAL")]
    order = {k: i for i, (k, _) in enumerate(names)}
    label = dict(names)
    parts = [f"{label.get(k, k.upper())}: {by_route[k]:,.2f}"
             for k in sorted(by_route, key=lambda k: (order.get(k, 9), k))]
    return "   |   ".join(parts)


def _run_or_404(db, run_id):
    r = db.query(models.PayrollRun).options(
        joinedload(models.PayrollRun.lines)).filter(models.PayrollRun.id == run_id).first()
    if not r:
        raise HTTPException(status_code=404, detail="That payroll run is not on file.")
    return r


def _picked_routes(lines, pick, running):
    out = {}
    for l in lines:
        if l.get("held") or (pick is not None and l.get("employee_id") not in pick):
            continue
        out[l["pay_route"]] = round(out.get(l["pay_route"], 0) + (l.get("to_date", 0) if running else l["net_pay"]), 2)
    return out


def _statement_parts(db, run_id, pick=None):
    r = _run_or_404(db, run_id)
    d = _run_dict(r, db)
    for l in d["lines"]:
        l["paid_full"] = bool((l.get("pay") or {}).get("locked"))
    rows = _statement_rows(d["lines"], progress=d.get("progress"), pick=pick)
    if pick is not None:
        d["by_route"] = _picked_routes(d["lines"], pick, bool((d.get("progress") or {}).get("running")))
    title = f"Salary Statement for {d['month_year']}"
    p = d.get("progress") or {}
    if p.get("running"):
        title += f" (to {_dmy(_as_date(p['as_of']))})"
    sub = (f"{d['company']}   |   {len(rows)} staff"
           + (f" ({d['totals']['held']} held over)" if d['totals'].get('held') else "") + "   |   "
           f"{_route_line(d['by_route'])}"
           + ("" if d["status"] == "approved" else "   |   DRAFT"))
    return rows, title, sub


@app.get("/export/payroll/statement")
def export_payroll_statement(run_id: int, token: str, format: str = "pdf", emps: str = "",
                              db: Session = Depends(get_db)):
    _require_hr_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _statement_parts(db, run_id, _parse_ids(emps))
    return _hr_file(title, rows, sub, format, STATEMENT_MONEY, "Salary_Statement")


@app.get("/export/payroll/statement/view")
def view_payroll_statement(run_id: int, token: str, emps: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_hr_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _statement_parts(db, run_id, _parse_ids(emps))
    url = f"/export/payroll/statement?run_id={run_id}&token={t}" + (f"&emps={quote(emps)}" if emps.strip() else "")
    return _preview_page(title, sub, rows, url, url,
                         money_cols=STATEMENT_MONEY, total_cols=STATEMENT_MONEY)


def _consolidated_parts(db, month_year, group="", pick=None):
    d = consolidated_statement(month_year=month_year, group=group, db=db, user=None)
    rows = _statement_rows(d["rows"], consolidated=True, pick=pick)
    if pick is not None:
        d["by_route"] = _picked_routes(d["rows"], pick, False)
        d["companies"] = list({x["company"] for x in d["rows"] if x.get("employee_id") in pick})
    title = {"staff": "Office Staff Salary Statement - All Companies",
             "local": "Local Staff Salary Statement - All Companies"}.get(group, "Consolidated Employee Salary Statement")
    sub = (f"{month_year}   |   {len(rows)} staff across "
           f"{len(d['companies'])} companies   |   {_route_line(d['by_route'])}"
           + (f"   |   DRAFT: {', '.join(d['draft_companies'])}"
              if d["draft_companies"] else ""))
    return rows, title, sub


@app.get("/export/payroll/consolidated")
def export_consolidated(month_year: str, token: str, format: str = "pdf", group: str = "", emps: str = "",
                         db: Session = Depends(get_db)):
    _require_hr_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _consolidated_parts(db, month_year, group, _parse_ids(emps))
    stem = {"staff": "Office_Staff_Statement", "local": "Local_Staff_Statement"}.get(group, "Consolidated_Statement")
    return _hr_file(title, rows, sub, format, STATEMENT_MONEY, stem)


@app.get("/export/payroll/consolidated/view")
def view_consolidated(month_year: str, token: str, group: str = "", emps: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_hr_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _consolidated_parts(db, month_year, group, _parse_ids(emps))
    url = (f"/export/payroll/consolidated?month_year={quote(month_year)}&group={quote(group)}&token={t}"
           + (f"&emps={quote(emps)}" if emps.strip() else ""))
    return _preview_page(title, sub, rows, url, url,
                         money_cols=STATEMENT_MONEY, total_cols=STATEMENT_MONEY)


# ---- Loans -------------------------------------------------------------

LOAN_MONEY = ["Total Loan Taken", "Repaid", "Balance", "Monthly"]


def _loan_parts(db):
    d = list_loans(db=db, user=None)
    rows = [{"Sr.": i, "Emp. Code": l["emp_no"], "Employee Name": l["name"],
             "Taken On": _dmy(_as_date(l["taken_on"])) if l["taken_on"] else "-",
             "Total Loan Taken": l["amount"], "Repaid": l["repaid"],
             "Balance": l["balance"], "Monthly": l["instalment"],
             "Agreed Reimbursement Terms": l["terms"] or "-",
             "Status": "Closed" if l["closed"] else "Running"}
            for i, l in enumerate(d["rows"], 1)]
    sub = (f"{len(rows)} loan(s)   |   Outstanding "
           f"{sum(r['Balance'] for r in rows):,.2f}   |   "
           f"As at {_dubai_today():%d/%m/%Y}")
    return rows, "Staff Loan Statement", sub


@app.get("/export/payroll/loans")
def export_loans(token: str, format: str = "pdf", db: Session = Depends(get_db)):
    _require_hr_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _loan_parts(db)
    return _hr_file(title, rows, sub, format, LOAN_MONEY, "Loan_Statement")


@app.get("/export/payroll/loans/view")
def view_loans(token: str, db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_hr_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _loan_parts(db)
    url = f"/export/payroll/loans?token={t}"
    return _preview_page(title, sub, rows, url, url,
                         money_cols=LOAN_MONEY,
                         total_cols=["Total Loan Taken", "Repaid", "Balance"])


# ---- Leave -------------------------------------------------------------

def _leave_parts(db, month_year, emp_no=""):
    d = list_leave(month_year=month_year, emp_no=emp_no, db=db, user=None)

    def when(r):
        a_, b_ = _as_date(r["from"]), _as_date(r["to"])
        return _dmy(a_) if a_ == b_ else f"{_dmy(a_)} to {_dmy(b_)}"
    rows = [{"Sr.": i, "Emp. Code": r["emp_no"], "Staff": r["name"],
             "Type": r["kind_label"], "Date(s)": when(r),
             "Days": ("Half" if r["half"] else f"{r['days']:g}"),
             "Pay": r["pay"], "Deduction": r["cost"],
             "Certificate": "Yes" if r["certificate"] else "-",
             "Remark": r["notes"] or "-"}
            for i, r in enumerate(d["rows"], 1)]
    who = (f"   |   {d['rows'][0]['emp_no']} {d['rows'][0]['name']}" if d["rows"] else f"   |   {emp_no.strip()}") \
        if emp_no.strip() else ""
    sub = (f"{month_year or 'All'}{who}   |   {len(rows)} entr{'y' if len(rows) == 1 else 'ies'}, "
           f"{d['days']:g} day(s), {d['unpaid_days']:g} deducted   |   "
           f"Deductions {d['cost']:,.2f}")
    return rows, "Staff Absence & Leave", sub


# ---- Additions and deductions ------------------------------------------

ITEM_MONEY = ["Addition", "Deduction"]


def _items_parts(db, month_year, emp_no=""):
    d = list_pay_items(month_year=month_year, emp_no=emp_no, db=db, user=None)
    rows = [{"Sr.": i, "Emp. Code": r["emp_no"], "Staff": r["name"],
             "Month": r["month_year"], "Item": r["category_label"],
             "Addition": r["amount"] if r["direction"] == "add" else 0.0,
             "Deduction": r["amount"] if r["direction"] == "deduct" else 0.0,
             "Remark": r["notes"] or "-"}
            for i, r in enumerate(d["rows"], 1)]
    who = (f"   |   {d['rows'][0]['emp_no']} {d['rows'][0]['name']}" if d["rows"] else f"   |   {emp_no.strip()}") \
        if emp_no.strip() else ""
    sub = (f"{month_year or 'All months'}{who}   |   {len(rows)} entr{'y' if len(rows) == 1 else 'ies'}   |   "
           f"Additions {d['additions']:,.2f}   |   Deductions {d['deductions']:,.2f}")
    return rows, "Salary Additions & Deductions", sub


@app.get("/export/payroll/items")
def export_items(token: str, month_year: str = "", format: str = "pdf", emp_no: str = "",
                  db: Session = Depends(get_db)):
    _require_hr_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _items_parts(db, month_year, emp_no)
    return _hr_file(title, rows, sub, format, ITEM_MONEY, "Additions_Deductions")


@app.get("/export/payroll/items/view")
def view_items(token: str, month_year: str = "", emp_no: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_hr_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _items_parts(db, month_year, emp_no)
    url = f"/export/payroll/items?month_year={quote(month_year)}&emp_no={quote(emp_no)}&token={t}"
    return _preview_page(title, sub, rows, url, url, money_cols=ITEM_MONEY, total_cols=ITEM_MONEY)


# ---- Salary history ----------------------------------------------------

HISTORY_MONEY = ["Increase", "Basic", "Allowance", "Salary"]


def _history_parts(db, emp_no=""):
    d = list_increments(emp_no=emp_no, db=db, user=None)
    out, people = _history_rows(d["rows"], False)
    sub = f"{people} staff   |   {len(out)} entries   |   As at {_dubai_today():%d/%m/%Y}"
    return out, "Salary History", sub


# Labour rate changes - Labour payroll > Increments. A labourer's rate is
# changed on Labour master data; this is the record of every change.
LABOUR_INC_MONEY = ["Increase", "Basic", "Allowance", "Salary"]


def _require_labour_pay(user):
    if "combine" not in effective_permissions(user):
        raise HTTPException(status_code=403, detail="Not available to this login: Labour payroll.")


@app.get("/employees/labour-increments")
def list_labour_increments(emp_no: str = "", db: Session = Depends(get_db),
                           user: models.User = Depends(require_screen("combine"))):
    return {"rows": _labour_rate_rows(db, emp_no)}


def _labour_rate_rows(db, emp_no=""):
    """Every current labourer's rate history, each starting at his joining
    date. A rate on file from before any change was recorded (stored
    dated 1 Jan 2000) is shown from his joining date; a labourer with no
    change on file yet gets one line - joined, at his rate on file - so
    nobody is missing from the list. Display only: what is stored, and
    what is paid, is untouched."""
    rows = _tidy_rate_history(list_increments(emp_no=emp_no, db=db, user=None, labour=True)["rows"])
    q = db.query(models.Employee).filter(models.Employee.staff != True)  # noqa: E712
    if emp_no.strip():
        q = q.filter(models.Employee.emp_no == emp_no.strip())
    emps = {e.emp_no: e for e in q.all()}
    for r in rows:
        e = emps.get(r["emp_no"])
        r["joined_on"] = e.joined_on.isoformat() if e and e.joined_on else ""
        if r["effective_on"] == "2000-01-01" and r["joined_on"]:
            r["effective_on"] = r["joined_on"]
            r["date_fixed"] = True          # the stored date is not his to edit
    have = {r["emp_no"] for r in rows}
    for e in emps.values():
        if e.emp_no in have or e.active is False or e.terminated_on:
            continue
        b, t = round(e.basic_salary or 0, 2), round(e.total_salary or 0, 2)
        rows.append({"id": None, "emp_no": e.emp_no, "name": e.name, "trade": e.trade or e.designation or "",
                     "effective_on": e.joined_on.isoformat() if e.joined_on else "2000-01-01",
                     "joined_on": e.joined_on.isoformat() if e.joined_on else "",
                     "kind": "joining", "amount": 0, "basic": b, "allowance": round(t - b, 2), "gross": t,
                     "reason": "No change recorded since joining", "future": False})
    return rows


@app.post("/employees/labour-increments")
def add_labour_increment(payload: dict = Body(...), db: Session = Depends(get_db),
                         user: models.User = Depends(require_screen("masterdata"))):
    """A labourer's rise, recorded the way Master Data records a new rate:
    from this cycle, or from the last one for a rise agreed late. Cycles
    before it keep the rate they were paid at. By the same house rule as
    the office, a rise goes onto the allowance and the basic stays."""
    emp_no = str(payload.get("emp_no") or "").strip()
    e = find_by_code(db, emp_no)
    if not e or e.staff:
        raise HTTPException(status_code=404, detail=f"No labourer with number {emp_no}.")
    try:
        amount = round(float(payload.get("amount") or 0), 2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="The increase must be a number.")
    if not amount:
        raise HTTPException(status_code=400, detail="How much is the increment?")
    onto = (payload.get("onto") or "allowance").strip().lower()
    old_basic, old_total = float(e.basic_salary or 0), float(e.total_salary or 0)
    new_basic = round(old_basic + (amount if onto == "basic" else 0), 2)
    new_total = round(old_total + amount, 2)
    if new_total <= 0 or new_basic < 0 or new_basic > new_total + 0.005:
        raise HTTPException(status_code=400, detail="That would leave his salary below zero or below the basic.")
    cs, _, _ = pcyc.cycle_bounds_for(_dubai_today())
    late = (payload.get("from") or "this") == "previous"
    start = pcyc.cycle_bounds_for(cs - timedelta(days=1))[0] if late else cs
    reason = (payload.get("reason") or "").strip() or "Increment"
    _record_labour_rate(db, e, new_basic, new_total, start, reason, user.id)
    e.basic_salary, e.total_salary = new_basic, new_total
    db.commit()
    for (cycle,) in db.query(models.EmployeeSummary.month_year).filter(
            models.EmployeeSummary.emp_no == e.emp_no).distinct().all():
        services.recalculate_summary(db, e, cycle)
    log_action(db, user.id, "labour_increment",
               f"{e.emp_no} {amount:+,.2f} from {start.isoformat()} ({'basic' if onto == 'basic' else 'allowance'})")
    return {"ok": True, "detail": f"{e.name}: {amount:+,.2f} from {start.strftime('%d/%m/%Y')} - salary now {new_total:,.2f}."}


@app.put("/employees/labour-increments/{change_id}")
def edit_labour_increment(change_id: int, payload: dict = Body(...), db: Session = Depends(get_db),
                          user: models.User = Depends(require_screen("masterdata"))):
    """Correct a step in a labourer's rate history - a rate typed wrong.
    The figures are given as they should read. His current rate follows
    the latest step, and his cycles are worked out again from the
    corrected history."""
    c = db.query(models.SalaryChange).filter(models.SalaryChange.id == change_id).first()
    e = db.query(models.Employee).filter(models.Employee.id == c.employee_id).first() if c else None
    if not c or not e or e.staff:
        raise HTTPException(status_code=404, detail="That entry is not on file.")
    if payload.get("effective_on") and c.kind != "opening":
        c.effective_on = _as_date(payload["effective_on"]) or c.effective_on
    if "basic" in payload:
        c.basic = _num(payload["basic"])
    if "allowance" in payload:
        c.allowance = _num(payload["allowance"])
    if (c.basic or 0) < 0 or (c.allowance or 0) < 0:
        raise HTTPException(status_code=400, detail="Basic and allowance cannot be below zero.")
    if "reason" in payload:
        c.reason = (payload.get("reason") or "").strip()
    db.flush()
    latest = (db.query(models.SalaryChange).filter(models.SalaryChange.employee_id == e.id)
                .order_by(models.SalaryChange.effective_on.desc(), models.SalaryChange.id.desc()).first())
    e.basic_salary = round(latest.basic or 0, 2)
    e.total_salary = round((latest.basic or 0) + (latest.allowance or 0), 2)
    db.commit()
    for (cycle,) in db.query(models.EmployeeSummary.month_year).filter(
            models.EmployeeSummary.emp_no == e.emp_no).distinct().all():
        services.recalculate_summary(db, e, cycle)
    log_action(db, user.id, "labour_rate_corrected", f"{e.emp_no} {c.effective_on}")
    return {"ok": True, "detail": f"{e.name}: corrected - salary now {e.total_salary:,.2f}."}


def _tidy_rate_history(rows):
    """A labourer's rate as it actually stood, date by date.

    A rate typed wrong on Master Data and put right a minute later is
    stored as two or three changes on the same day; shown as they are,
    the history read 1,100 > 300 > 1,300. Here each date keeps only the
    rate it was finally left at (the last entry made - the one payroll
    uses), the increase is worked out from the rate before it, and a
    "change" that changed nothing is dropped. What is stored, and what
    is paid, is untouched."""
    out = []
    by_emp = {}
    for r in rows:
        by_emp.setdefault(r["emp_no"], []).append(r)
    for emp, rs in by_emp.items():
        rs.sort(key=lambda r: (r["effective_on"], r["id"]))
        last_of_day = {}
        for r in rs:
            last_of_day[r["effective_on"]] = r          # later id wins
        prev = None
        for day in sorted(last_of_day):
            r = dict(last_of_day[day])
            if prev is not None and abs(r["gross"] - prev["gross"]) < 0.005 and abs(r["basic"] - prev["basic"]) < 0.005:
                continue
            r["amount"] = round(r["gross"] - prev["gross"], 2) if prev is not None else 0
            # the same words the office history uses
            r["kind"] = "joining" if prev is None else ("increment" if r["amount"] >= 0 else "correction")
            out.append(r)
            prev = r
    return out


def _history_rows(rows, labour):
    """One block per person: code and name on his first line only, as on
    the screen - not repeated down every line of his history."""
    rows = sorted(rows, key=lambda r: (r["emp_no"], r["effective_on"], r.get("id") or 0))
    kind = {"joining": "Joined", "increment": "Increment", "correction": "Correction",
            "opening": "Starting rate", "rate": "Rate change"}
    out, last, n = [], None, 0
    for r in rows:
        first = r["emp_no"] != last
        last = r["emp_no"]
        if first:
            n += 1
        # " " not "": an empty cell prints as "-", and these are meant blank.
        line = {"Sr.": n if first else " ", "Emp. Code": r["emp_no"] if first else " ",
                "Employee Name": r["name"] if first else " "}
        if labour:
            line["Trade"] = (r.get("trade") or "-") if first else " "
        # A rate on file before any change was recorded, with no joining
        # date to hang it on, is dated 1 Jan 2000 - shown as no date.
        line.update({"From": "-" if r["effective_on"] == "2000-01-01" else _dmy(_as_date(r["effective_on"])),
                     "Change": kind.get(r["kind"], r["kind"].title()) + (" (due)" if r["future"] else ""),
                     "Increase": r["amount"], "Basic": r["basic"]})
        if not labour:
            line["Allowance"] = r["allowance"]
        line.update({"Salary": r["gross"], "Reason": r["reason"] or "-"})
        out.append(line)
    return out, n


def _labour_history_parts(db, emp_no=""):
    rows = _labour_rate_rows(db, emp_no)
    out, people = _history_rows(rows, False)
    who = (f"{rows[0]['emp_no']} {rows[0]['name']}" if emp_no.strip() and rows
           else f"{people} workers")
    sub = f"{who}   |   {len(out)} entries   |   As at {_dubai_today():%d/%m/%Y}"
    return out, "Labour Salary History", sub


LAB_GRAT_MONEY = ["Basic", "Day's basic", "Gratuity to date"]


def _labour_gratuity_one(db, emp_no):
    e = _labour_by_code(db, emp_no)
    g = gratuity_detail(e, db)
    basis = ("No joining date" if not e.joined_on else "Accruing" if g["amount"] else "Under 1 year")
    rows = [{"Item": "Labourer", "Detail": f"{e.emp_no} {e.name} - {e.trade or ''}".rstrip(" -")},
            {"Item": "Joining date", "Detail": _dmy(e.joined_on) if e.joined_on else "-"},
            {"Item": "Service days", "Detail": f"{g['service_days']}"},
            {"Item": "Absent / leave days", "Detail": f"{g.get('unpaid_days', 0):g}"},
            {"Item": "Service counted", "Detail": f"{g['years']:.2f} years"},
            {"Item": "Basic wage", "Detail": f"{(e.basic_salary or 0):,.2f}"},
            {"Item": f"A day's basic ({g.get('daily_how') or 'basic / 30'})", "Detail": f"{g['daily']:,.2f}"},
            {"Item": "Days accrued (21 a year first 5 years, 30 after)", "Detail": f"{g['days']:.1f}"},
            {"Item": "Basis", "Detail": basis + (" (capped at two years' basic)" if g["capped"] else "")},
            {"Item": "Gratuity to date", "Detail": f"{g['amount']:,.2f}"},
            {"Item": "Working", "Detail": g.get("why") or "-"}]
    return rows, f"End of Service Gratuity - {e.name}", f"As at {_dubai_today():%d/%m/%Y}   |   UAE labour law, article 51"


def _labour_gratuity_parts(db, include_left=False):
    q = db.query(models.Employee).filter(models.Employee.staff != True)  # noqa: E712
    if not include_left:
        # Current workers only: a leaver stays "active" until his last
        # cycle is paid, but he has a leaving date and is not listed.
        q = q.filter(models.Employee.active == True, models.Employee.terminated_on.is_(None))  # noqa: E712
    rows, total = [], 0.0
    for e in sorted(q.all(), key=lambda x: (str(x.emp_no or "")).zfill(12)):
        g = gratuity_detail(e, db)
        total += g["amount"]
        rows.append({"Code": e.emp_no, "Name": e.name, "Trade": e.trade or "",
                     "Joined": _dmy(e.joined_on) if e.joined_on else "-",
                     "Service days": g["service_days"], "Absent / leave days": g.get("unpaid_days", 0),
                     "Years counted": round(g["years"], 2),
                     "Basic": round(e.basic_salary or 0, 2), "Day's basic": g["daily"],
                     "Gratuity to date": g["amount"], "Note": g["why"] if not g["amount"] else ("capped" if g["capped"] else "")})
    sub = (f"{len(rows)} labourers   |   as at {_dmy(_dubai_today())}   |   21 days' basic a year for the first 5 years, 30 after; "
           f"from one year's service; absent / leave days taken off the service; capped at 24 months' basic   |   total {total:,.2f}")
    return rows, "Labour Gratuity", sub


def _labour_by_code(db, emp_no):
    e = db.query(models.Employee).filter(models.Employee.emp_no == (emp_no or "").strip(),
                                         models.Employee.staff != True).first()  # noqa: E712
    if not e:
        raise HTTPException(status_code=404, detail=f"No labourer with number {emp_no}.")
    return e


def _labour_absence(db, e, upto):
    """His Absent and Leave halves on the attendance, cycle by cycle."""
    by = {}
    if not e.joined_on:
        return []
    for my, d, am, pm in (db.query(models.DailyRow.month_year, models.DailyRow.full_date, models.DailyRow.am, models.DailyRow.pm)
                            .filter(models.DailyRow.emp_no == e.emp_no, models.DailyRow.full_date >= e.joined_on,
                                    models.DailyRow.full_date <= upto,
                                    or_(func.lower(models.DailyRow.am).in_(("absent", "leave")),
                                        func.lower(models.DailyRow.pm).in_(("absent", "leave")))).all()):
        r = by.setdefault(my, {"month_year": my, "first": d, "last": d, "absent": 0.0, "leave": 0.0})
        r["first"], r["last"] = min(r["first"], d), max(r["last"], d)
        for h in (am, pm):
            h = (h or "").strip().lower()
            if h == "absent":
                r["absent"] += 0.5
            elif h == "leave":
                r["leave"] += 0.5
    out = sorted(by.values(), key=lambda r: r["first"])
    for r in out:
        r["first"], r["last"] = r["first"].isoformat(), r["last"].isoformat()
    return out


def _labour_file(db, e, user=None):
    end = _dubai_today()
    if e.terminated_on and e.terminated_on < end:
        end = e.terminated_on
    g = gratuity_detail(e, db)
    gross = round(e.total_salary or ((e.basic_salary or 0) + (e.allowance or 0)), 2)
    absence = _labour_absence(db, e, end)
    hist = sorted(_tidy_rate_history(list_increments(emp_no=e.emp_no, db=db, user=user, labour=True)["rows"]),
                  key=lambda r: r["effective_on"])
    return {"worker": {"emp_no": e.emp_no, "name": e.name, "trade": e.trade or "", "site": getattr(e, "site", "") or "",
                       "joined_on": e.joined_on.isoformat() if e.joined_on else "",
                       "terminated_on": e.terminated_on.isoformat() if e.terminated_on else "",
                       "active": bool(e.active), "years": _service_years(e) if e.joined_on else 0,
                       "basic": round(e.basic_salary or 0, 2), "allowance": round(gross - (e.basic_salary or 0), 2),
                       "gross": gross},
            "gratuity": g, "absence": absence,
            "absent_days": round(sum(r["absent"] for r in absence), 2),
            "leave_days": round(sum(r["leave"] for r in absence), 2),
            "history": hist}


@app.get("/employees/labour-gratuity/{emp_no}")
def labour_gratuity_file(emp_no: str, db: Session = Depends(get_db),
                         user: models.User = Depends(require_screen("combine"))):
    """One labourer's gratuity page: salary, the working, his absence and
    leave, and his rate history - laid out like the office one."""
    return _labour_file(db, _labour_by_code(db, emp_no), user)


@app.get("/employees/labour-gratuity")
def list_labour_gratuity(include_left: bool = False, db: Session = Depends(get_db),
                         user: models.User = Depends(require_screen("combine"))):
    rows, title, sub = _labour_gratuity_parts(db, include_left)
    return {"rows": rows, "total": round(sum(r["Gratuity to date"] for r in rows), 2)}


@app.get("/export/labour-gratuity")
def export_labour_gratuity(token: str, format: str = "pdf", include_left: bool = False, emp_no: str = "",
                          db: Session = Depends(get_db)):
    _require_labour_pay(auth.get_download_user_from_token(token, db))
    if emp_no.strip():
        rows, title, sub = _labour_gratuity_one(db, emp_no)
        return _hr_file(title, rows, sub, format, [], "Gratuity", totals=[])
    rows, title, sub = _labour_gratuity_parts(db, include_left)
    return _hr_file(title, rows, sub, format, LAB_GRAT_MONEY, "Labour_Gratuity", totals=["Gratuity to date"])


@app.get("/export/labour-gratuity/view")
def view_labour_gratuity(token: str, include_left: bool = False, emp_no: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_labour_pay(user)
    t = quote(auth.create_view_token(user.username), safe="")
    if emp_no.strip():
        rows, title, sub = _labour_gratuity_one(db, emp_no)
        url = f"/export/labour-gratuity?emp_no={quote(emp_no.strip())}&token={t}"
        return _preview_page(title, sub, rows, url, url, money_cols=[], total_cols=[], orientation="portrait")
    rows, title, sub = _labour_gratuity_parts(db, include_left)
    url = f"/export/labour-gratuity?include_left={'true' if include_left else 'false'}&token={t}"
    return _preview_page(title, sub, rows, url, url, money_cols=LAB_GRAT_MONEY, total_cols=["Gratuity to date"])


@app.get("/export/labour-increments")
def export_labour_history(token: str, emp_no: str = "", format: str = "pdf",
                          db: Session = Depends(get_db)):
    _require_labour_pay(auth.get_download_user_from_token(token, db))
    rows, title, sub = _labour_history_parts(db, emp_no)
    return _hr_file(title, rows, sub, format, LABOUR_INC_MONEY, "Labour_Salary_History", totals=[])


@app.get("/export/labour-increments/view")
def view_labour_history(token: str, emp_no: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_labour_pay(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _labour_history_parts(db, emp_no)
    url = f"/export/labour-increments?emp_no={quote(emp_no)}&token={t}"
    return _preview_page(title, sub, rows, url, url, money_cols=LABOUR_INC_MONEY, total_cols=[])


@app.get("/export/payroll/increments")
def export_history(token: str, emp_no: str = "", format: str = "pdf",
                    db: Session = Depends(get_db)):
    _require_hr_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _history_parts(db, emp_no)
    return _hr_file(title, rows, sub, format, HISTORY_MONEY, "Salary_History", totals=[])


@app.get("/export/payroll/increments/view")
def view_history(token: str, emp_no: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_hr_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _history_parts(db, emp_no)
    url = f"/export/payroll/increments?emp_no={quote(emp_no)}&token={t}"
    return _preview_page(title, sub, rows, url, url, money_cols=HISTORY_MONEY, total_cols=[])


@app.get("/export/payroll/leave")
def export_leave(token: str, month_year: str = "", format: str = "pdf", emp_no: str = "",
                  db: Session = Depends(get_db)):
    _require_hr_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _leave_parts(db, month_year, emp_no)
    return _hr_file(title, rows, sub, format, ["Deduction"], "Absence_Leave")


@app.get("/export/payroll/leave/view")
def view_leave(token: str, month_year: str = "", emp_no: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_hr_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _leave_parts(db, month_year, emp_no)
    url = f"/export/payroll/leave?month_year={quote(month_year)}&emp_no={quote(emp_no)}&token={t}"
    return _preview_page(title, sub, rows, url, url, money_cols=["Deduction"],
                         total_cols=["Deduction"])


# ---- Documents ---------------------------------------------------------

WITHIN_WORD = {"30": "Expired or due in 30 days", "7": "Expired or due in 7 days", "0": "Expired only",
               "w": "Due in 7 days", "m": "Due in 8 to 30 days", "90": "Expired or due in 90 days"}


def _within_ok(wv, soonest, expired):
    """The expiry screens' "Show" bands, the same rule as on screen."""
    if wv == "w":
        return soonest is not None and 0 <= soonest <= 7
    if wv == "m":
        return soonest is not None and 8 <= soonest <= 30
    days = int(wv) if wv.lstrip("-").isdigit() else -1
    if days < 0:
        return True
    return expired if days == 0 else (soonest if soonest is not None else 10**6) <= days


def _narrowed(*bits):
    t = "   |   ".join(b for b in bits if b)
    return (t + "   |   ") if t else ""


def _missing_doc_parts(db, who="all", q=""):
    q = (q or "").strip().lower()
    ps = [p for p in expiry.missing_people(db) if (who in ("", "all") or (who == "staff") == bool(p["staff"]))
          and (not q or q in f"{p['emp_no']} {p['name']}".lower())]
    out = [{"Sr.": i, "Emp. Code": p["emp_no"], "Employee Name": p["name"], "Staff": "Office" if p["staff"] else "Labour",
            "Company": p["company"] or "-", "Missing": ", ".join(p["missing"])} for i, p in enumerate(ps, 1)]
    sub = _narrowed({"staff": "Office staff", "labour": "Labour"}.get(who, ""), f'matching "{q}"' if q else "") + \
        f"{len(out)} people with a document missing   |   As at {_dubai_today():%d/%m/%Y}"
    return out, "Missing Documents", sub


def _document_parts(db, within="-1", who="all", q=""):
    """One line a person, one column a document - the tracker's layout,
    narrowed the way the screen is: the Show band, office / labour, and
    the search box ("missing" is its own list of who lacks what)."""
    wv = str(within if within is not None else "-1").strip()
    if wv == "missing":
        return _missing_doc_parts(db, who, q)
    q = (q or "").strip().lower()
    d = list_documents(db=db, user=None)
    people = {}
    for x in d["rows"]:
        p = people.setdefault(x["employee_id"], {"x": x, "cols": {}, "other": []})
        col = "visa" if x["kind"] == "eid" else x["kind"]            # Visa / EID one column, the labour card its own
        if col in ("visa", "labour_card", "passport"):
            have = p["cols"].get(col)
            if not have or (x["days_left"] if x["days_left"] is not None else 10**6) < \
                           (have["days_left"] if have["days_left"] is not None else 10**6):
                p["cols"][col] = x
        else:
            p["other"].append(x)
    rank = {"expired": 0, "urgent": 1, "soon": 2, "valid": 3}

    def cell(x):
        if not x:
            return "-"
        n = x["days_left"]
        tail = ("" if n is None or n > 90 else
                f" (expired {-n}d)" if n < 0 else f" ({n}d)")
        return _dmy(_as_date(x["expires_on"])) + tail

    rows = []
    for p in people.values():
        docs = list(p["cols"].values()) + p["other"]
        soonest = min((x["days_left"] for x in docs if x["days_left"] is not None),
                      default=10**6)
        worst = min((x["status"] for x in docs), key=lambda k: rank[k], default="valid")
        x = p["x"]
        if not _within_ok(wv, None if soonest == 10**6 else soonest, worst == "expired"):
            continue
        if who in ("staff", "labour") and (who == "staff") != bool(x["staff"]):
            continue
        if q and q not in f"{x['emp_no']} {x['name']}".lower():
            continue
        rows.append((soonest, x["emp_no"], {
            "Emp. Code": x["emp_no"], "Employee Name": x["name"],
            "Staff": "Office" if x["staff"] else "Labour",
            "Visa / EID": cell(p["cols"].get("visa")),
            "Labour Card": cell(p["cols"].get("labour_card")),
            "Passport": cell(p["cols"].get("passport")),
            "Other": ", ".join(f"{o['kind_label']} {cell(o)}" for o in p["other"]) or "-",
            "Standing": DOC_STANDING[worst]}))
    rows.sort(key=lambda r: (r[0], r[1]))
    out = []
    for i, (_, _, r) in enumerate(rows, 1):
        out.append({"Sr.": i, **r})
    counts = {k: sum(1 for r in out if r["Standing"] == DOC_STANDING[k]) for k in rank}
    sub = _narrowed(WITHIN_WORD.get(wv, ""), {"staff": "Office staff", "labour": "Labour"}.get(who, ""),
                    f'matching "{q}"' if q else "") + \
        (f"{len(out)} people   |   {counts['expired']} with something expired, "
           f"{counts['urgent']} due within 30 days, {counts['soon']} within 90   |   "
           f"As at {_dubai_today():%d/%m/%Y}")
    return out, "Document Expiry Tracker", sub


def _expiry_parts(db, within="-1", cat="", q=""):
    wv = str(within if within is not None else "-1").strip()
    q = (q or "").strip().lower()
    rows = [r for r in list_expiries(db=db, user=None)["rows"]
            if (not cat or r["category"] == cat)
            and (not q or q in f"{r['item']} {r['number']} {r['kind']} {r['category']}".lower())
            and _within_ok(wv, r["days_left"], r["status"] == "expired")]
    out = []
    for i, r in enumerate(rows, 1):
        n = r["days_left"]
        out.append({"Sr.": i, "Category": r["category"], "Item": r["item"], "Document": r["kind"],
                    "Number": r["number"] or "-", "Expires": _dmy(_as_date(r["expires_on"])),
                    "Days Left": ("expired %dd" % -n) if n is not None and n < 0 else (n if n is not None else "-"),
                    "Standing": "Expires today" if n == 0 else DOC_STANDING[r["status"]], "Notes": r["notes"] or "-"})
    c = lambda k: sum(1 for r in rows if r["status"] == k)
    sub = _narrowed(WITHIN_WORD.get(wv, ""), cat, f'matching "{q}"' if q else "") + \
        (f"{len(out)} items   |   {c('expired')} expired, {c('urgent')} due within 30 days, {c('soon')} within 90"
           f"   |   As at {_dubai_today():%d/%m/%Y}")
    return out, "Company & Vehicle Expiry Tracker", sub


@app.get("/export/payroll/expiries")
def export_expiries(token: str, within: str = "-1", format: str = "pdf", cat: str = "", q: str = "",
                    db: Session = Depends(get_db)):
    _require_docs_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _expiry_parts(db, within, cat, q)
    return _hr_file(title, rows, sub, format, [], "Expiry_Tracker")


@app.get("/export/payroll/expiries/view")
def view_expiries(token: str, within: str = "-1", cat: str = "", q: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_docs_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _expiry_parts(db, within, cat, q)
    url = f"/export/payroll/expiries?within={quote(within)}&cat={quote(cat)}&q={quote(q)}&token={t}"
    return _preview_page(title, sub, rows, url, url, money_cols=[], total_cols=[])


@app.get("/export/payroll/documents")
def export_documents(token: str, within: str = "-1", format: str = "pdf", who: str = "all", q: str = "",
                      db: Session = Depends(get_db)):
    _require_docs_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _document_parts(db, within, who, q)
    return _hr_file(title, rows, sub, format, [], "Document_Tracker")


@app.get("/export/payroll/documents/view")
def view_documents(token: str, within: str = "-1", who: str = "all", q: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_docs_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _document_parts(db, within, who, q)
    url = f"/export/payroll/documents?within={quote(within)}&who={quote(who)}&q={quote(q)}&token={t}"
    return _preview_page(title, sub, rows, url, url, money_cols=[], total_cols=[])


# ---- The staff register, with what each man has earned in gratuity -----

STAFF_MONEY = ["Basic", "Fix Allown.", "Gross"]


def _staff_parts(db, company_id="", q=""):
    """The register as the screen shows it: one company and / or a
    search narrow the paper the same way."""
    cid = int(company_id) if str(company_id or "").strip().isdigit() else None
    d = list_staff(company_id=cid, db=db, user=None)
    q = (q or "").strip()
    if q:
        d["rows"] = [s for s in d["rows"] if q.lower() in f"{s['emp_no']} {s['name']}".lower()]
    rows = [{"Sr.": i, "Emp. Code": s["emp_no"], "Employee Name": s["name"],
             "Company": s["company"], "Designation": s["designation"] or "-",
             "Joining Date": _dmy(_as_date(s["joined_on"])) if s["joined_on"] else "-",
             "Years": s["years"], "Basic": s["basic"], "Fix Allown.": s["allowance"],
             "Gross": s["gross"], "Paid By": (s["pay_route"] or "wps").upper()}
            for i, s in enumerate(d["rows"], 1)]
    narrowed = "   |   ".join(x for x in ((d["rows"][0]["company"] if cid and d["rows"] else ""),
                                          (f'matching "{q}"' if q else "")) if x)
    sub = ((narrowed + "   |   ") if narrowed else "") + (f"{len(rows)} staff   |   Monthly payroll "
           f"{sum(r['Gross'] for r in rows):,.2f}   |   As at {_dubai_today():%d/%m/%Y}")
    return rows, "Office Staff Register", sub


GRATUITY_MONEY = ["Basic", "Per Day", "Gratuity To Date"]


def _gratuity_parts(db, emp_no=""):
    d = list_staff(db=db, user=None)
    if emp_no.strip():
        d["rows"] = [s for s in d["rows"] if s["emp_no"] == emp_no.strip()]
    basis = lambda s: ("GPSSA pension" if s["scheme"] == "pension" else "Not entitled" if s["scheme"] == "none"
                       else "No joining date" if not s["joined_on"] else "Accruing" if s["gratuity"] else "Under 1 year")
    rows = [{"Sr.": i, "Emp. Code": s["emp_no"], "Employee Name": s["name"], "Company": s["company"],
             "Joining Date": _dmy(_as_date(s["joined_on"])) if s["joined_on"] else "-",
             "Years": s["years"], "Basic": s["basic"], "Per Day": s["gratuity_daily"],
             "Days": s["gratuity_days"], "Gratuity To Date": s["gratuity"], "Basis": basis(s)}
            for i, s in enumerate(d["rows"], 1)]
    if emp_no.strip() and rows:
        r = rows[0]
        s = d["rows"][0]
        # One person: the working, line by line, rather than a register.
        e1 = db.query(models.Employee).filter(models.Employee.emp_no == s["emp_no"]).first()
        g1 = gratuity_detail(e1, db) if e1 else {}
        rows = [{"Item": "Employee", "Detail": f"{r['Emp. Code']} {r['Employee Name']} - {r['Company']}"},
                {"Item": "Joining date", "Detail": r["Joining Date"]},
                {"Item": "Service", "Detail": f"{s['years']:.2f} years"},
                {"Item": "Absent / leave days", "Detail": f"{g1.get('unpaid_days', 0) or 0:g}"},
                {"Item": "Service counted", "Detail": f"{g1['years']:.2f} years" if g1.get("years") is not None else "-"},
                {"Item": "Basic wage", "Detail": f"{s['basic']:,.2f}"},
                {"Item": f"A day's basic ({g1.get('daily_how') or 'basic / 30'})", "Detail": f"{s['gratuity_daily']:,.2f}"},
                {"Item": "Days accrued (21 a year first 5 years, 30 after)", "Detail": f"{s['gratuity_days']:.1f}"},
                {"Item": "Basis", "Detail": r["Basis"]},
                {"Item": "Gratuity to date", "Detail": f"{s['gratuity']:,.2f}"},
                {"Item": "Working", "Detail": s.get("gratuity_why") or "-"}]
        return rows, f"End of Service Gratuity - {s['name']}", f"As at {_dubai_today():%d/%m/%Y}   |   UAE labour law, article 51"
    sub = (f"{len(rows)} staff   |   Liability {sum(r['Gratuity To Date'] for r in rows):,.2f}"
           f"   |   21 / 30 days' basic a year, basic / 30 a day"
           + (" (x 12 / 365 for those who left before 08/12/2026)" if any((s.get("gratuity_daily_how") or "basic / 30") != "basic / 30" for s in d["rows"]) else "")
           + f"   |   As at {_dubai_today():%d/%m/%Y}")
    return rows, "End of Service Gratuity", sub


@app.get("/export/payroll/gratuity")
def export_gratuity(token: str, emp_no: str = "", format: str = "pdf", db: Session = Depends(get_db)):
    _require_hr_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _gratuity_parts(db, emp_no)
    return _hr_file(title, rows, sub, format, [] if emp_no else GRATUITY_MONEY, "Gratuity")


@app.get("/export/payroll/gratuity/view")
def view_gratuity(token: str, emp_no: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_hr_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _gratuity_parts(db, emp_no)
    url = f"/export/payroll/gratuity?emp_no={quote(emp_no)}&token={t}"
    if emp_no:
        return _preview_page(title, sub, rows, url, url, money_cols=[], total_cols=[], orientation="portrait")
    return _preview_page(title, sub, rows, url, url, money_cols=GRATUITY_MONEY, total_cols=["Gratuity To Date"])


@app.get("/export/payroll/staff")
def export_staff_register(token: str, format: str = "pdf", company_id: str = "", q: str = "",
                          db: Session = Depends(get_db)):
    _require_hr_reader(auth.get_download_user_from_token(token, db))
    rows, title, sub = _staff_parts(db, company_id, q)
    return _hr_file(title, rows, sub, format, STAFF_MONEY, "Staff_Register")


@app.get("/export/payroll/staff/view")
def view_staff_register(token: str, company_id: str = "", q: str = "", db: Session = Depends(get_db)):
    user = auth.get_download_user_from_token(token, db)
    _require_hr_reader(user)
    t = quote(auth.create_view_token(user.username), safe="")
    rows, title, sub = _staff_parts(db, company_id, q)
    url = f"/export/payroll/staff?company_id={quote(company_id)}&q={quote(q)}&token={t}"
    return _preview_page(title, sub, rows, url, url, money_cols=STAFF_MONEY,
                         total_cols=["Gross"])


def _hr_file(title, rows, sub, format, money, stem, totals=None):
    """One sheet, as paper or as a spreadsheet. Which way up the page
    goes is left to the data, the same as every other report here.
    totals: the columns that add up (default: the money ones); a salary
    history adds up nothing - salaries over the years are not a sum."""
    totals = money if totals is None else totals
    if format == "excel":
        buf = export_web.build_store_report_excel(title, rows, sub, money_cols=money,
                                                   total_cols=totals)
        return StreamingResponse(
            buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=Infinia_{stem}.xlsx"})
    buf = export_web.build_store_report_pdf(title, rows, sub, money_cols=money,
                                             total_cols=totals)
    return StreamingResponse(buf, media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=Infinia_{stem}.pdf"})


# ---------------------------------------------------------------------
# DAILY REPORT - Attendance > Daily attendance > Daily report
# ---------------------------------------------------------------------
# One day's attendance read back any way it is wanted: numbers per site,
# or the names of who was present, absent, sick, on leave, on half day,
# on overtime, or not marked yet - for one site or trade or all. The
# screen, the PDF, the Excel and the WhatsApp text all come from here.
DAILY_REPORTS = {
    "summary": "Site-wise numbers", "present": "Present", "absent": "Absentees", "sick": "Sick / medical",
    "leave": "On leave", "halfday": "Half day", "ot": "Overtime", "everyone": "Site-wise labour list",
    "unmarked": "Not marked yet",
}
DAILY_COLS = ["Present", "Absent", "Sick", "Medical", "Half day", "Leave", "Off"]


def _day_status(r):
    am, pm = (r.am or "").strip(), (r.pm or "").strip()
    if not am and not pm:
        return ""
    if am == pm or not pm or not am:
        s = am or pm
    elif "Present" in (am, pm):
        s = "Half day"
    else:
        s = am
    if s in ("Half", "Half Day"):
        s = "Half day"
    if s in ("Present", "Absent", "Sick", "Medical", "Leave", "Half day", "Terminated"):
        return s
    return "Off"          # Sunday, holiday, rest day


def daily_report_parts(db, day, report="summary", site="", trade=""):
    if report not in DAILY_REPORTS:
        raise HTTPException(status_code=400, detail="No such daily report.")
    site, trade = (site or "").strip(), (trade or "").strip().upper()
    # a man on leave or sick is counted under his site too (the nearest site he was marked at)
    rows = _with_day_sites(db, db.query(models.DailyRow).filter(models.DailyRow.full_date == day).all())
    marked = [r for r in rows if _day_status(r) and _day_status(r) != "Terminated"]
    staff = {e.emp_no: e for e in _labour(db.query(models.Employee)).all()}
    trade_of = lambda r: ((staff.get(r.emp_no).trade if staff.get(r.emp_no) else "") or r.trade or "").strip().upper()
    sites = sorted({r.site for r in marked if r.site}, key=lambda x: (len(x), x))
    trades = sorted({trade_of(r) for r in marked if trade_of(r)})
    pick = [r for r in marked if (not site or (r.site or "") == site) and (not trade or trade_of(r) == trade)]
    counts = {c: sum(1 for r in pick if _day_status(r) == c) for c in DAILY_COLS}
    # Workers on the books that day with nothing marked.
    done = {r.emp_no for r in rows if _day_status(r)}
    expected = [e for e in staff.values() if e.active and on_books_on(e, day) and e.emp_no not in done
                and (not trade or (e.trade or "").strip().upper() == trade)]
    counts["Not marked"] = 0 if site else len(expected)
    when = f"{day:%A %d/%m/%Y}"
    scope = " - ".join(x for x in [f"Site {site}" if site else "", trade.title() if trade else ""] if x)
    title = f"Daily Report - {DAILY_REPORTS[report]}"
    sub = when + (f"   |   {scope}" if scope else "")
    out = []
    if report == "summary":
        groups = {}
        for r in pick:
            groups.setdefault(r.site or "", []).append(r)
        keys = sorted(groups, key=lambda x: (x == "", len(x), x))
        for k in keys:
            g = groups[k]
            line = {"Site": k or "No site (leave / office)"}
            for c in DAILY_COLS:
                line[c] = sum(1 for r in g if _day_status(r) == c)
            line["OT hrs"] = round(sum((r.ot or 0) for r in g if _day_status(r) in ("Present", "Half day")), 2)
            line["Total"] = len(g)
            out.append(line)
        if out:
            tot = {"Site": "Total"}
            for c in DAILY_COLS + ["OT hrs", "Total"]:
                tot[c] = round(sum(x[c] for x in out), 2)
            out.append(tot)
        # A column nobody is in is left off.
        if out:
            keep = [k for k in out[0] if k in ("Site", "Total") or any(x[k] for x in out[:-1])]
            out = [{k: x[k] for k in keep} for x in out]
    elif report == "unmarked":
        last = {}
        for emp_no, s in (db.query(models.DailyRow.emp_no, models.DailyRow.site)
                          .filter(models.DailyRow.full_date < day, models.DailyRow.site != "")
                          .order_by(models.DailyRow.full_date).all()):
            last[emp_no] = s
        for e in sorted(expected, key=lambda e: (last.get(e.emp_no, "~"), e.emp_no)):
            out.append({"Code": e.emp_no, "Name": e.name, "Trade": (e.trade or "").title(), "Last site": last.get(e.emp_no, "")})
    else:
        want = {"present": {"Present", "Half day"}, "absent": {"Absent", "Half day"}, "sick": {"Sick", "Medical"},
                "leave": {"Leave"}, "halfday": {"Half day"}, "everyone": set(DAILY_COLS)}.get(report)
        lst = [r for r in pick if (want is None and (r.ot or 0) > 0 and _day_status(r) in ("Present", "Half day"))
               or (want is not None and _day_status(r) in want)]
        lst.sort(key=lambda r: (r.site == "", len(r.site or ""), r.site or "", r.emp_no))
        for r in lst:
            worked = _day_status(r) in ("Present", "Half day")
            out.append({"Site": r.site or "-", "Code": r.emp_no, "Name": r.emp_name or (staff[r.emp_no].name if r.emp_no in staff else ""),
                        "Trade": trade_of(r).title(), "Morning": r.am or "-", "Afternoon": r.pm or "-",
                        "OT": (r.ot or 0) if worked and (r.ot or 0) else "", "Engineer": r.engineer or "", "Comments": r.comments or ""})
        if out:
            keep = [k for k in out[0] if k in ("Site", "Code", "Name") or any(str(x[k]).strip() for x in out)]
            out = [{k: x[k] for k in keep} for x in out]
    return {"title": title, "sub": sub, "report": report, "label": DAILY_REPORTS[report], "date": day.isoformat(),
            "counts": counts, "sites": sites, "trades": trades, "rows": out}


@app.get("/attendance/report/daily")
def daily_report(day: date, report: str = "summary", site: str = "", trade: str = "",
                 db: Session = Depends(get_db), user: models.User = Depends(require_screen("attendance"))):
    return daily_report_parts(db, day, report, site, trade)


def _daily_reader(token, db):
    user = auth.get_download_user_from_token(token, db)
    if "attendance" not in effective_permissions(user):
        raise HTTPException(status_code=403, detail="Not available to this login.")
    return user


@app.get("/export/attendance/daily")
def export_daily_report(token: str, day: date, report: str = "summary", site: str = "", trade: str = "",
                        format: str = "pdf", db: Session = Depends(get_db)):
    _daily_reader(token, db)
    d = daily_report_parts(db, day, report, site, trade)
    rows = d["rows"] or [{"Note": "Nothing to show for this day."}]
    return _hr_file(d["title"], rows, d["sub"], format, [], f"Daily_Report_{day:%Y_%m_%d}")


@app.get("/export/attendance/daily/view")
def view_daily_report(token: str, day: date, report: str = "summary", site: str = "", trade: str = "",
                      db: Session = Depends(get_db)):
    user = _daily_reader(token, db)
    d = daily_report_parts(db, day, report, site, trade)
    t = quote(auth.create_view_token(user.username), safe="")
    url = f"/export/attendance/daily?token={t}&day={day.isoformat()}&report={quote(report)}&site={quote(site)}&trade={quote(trade)}"
    rows = d["rows"] or [{"Note": "Nothing to show for this day."}]
    return _preview_page(d["title"], d["sub"], rows, url, url)


@app.get("/permissions/screens")
def list_screens(user: models.User = Depends(auth.get_current_user)):
    return {"screens": ALL_SCREENS, "role_defaults": ROLE_DEFAULTS}


@app.get("/permissions/glance")
def dashboard_glance(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """The dashboard greeting's figures, each only for a login that may see
    it: workers at work today and on how many sites (attendance), and
    deliveries on the way (requests)."""
    perms = effective_permissions(user)
    out = {"name": ((user.full_name or user.username or "").strip().split() or [""])[0].title()}
    today = _dubai_today()
    if "attendance" in perms:
        rows = db.query(models.DailyRow.am, models.DailyRow.pm, models.DailyRow.site).filter(models.DailyRow.full_date == today).all()
        at_work = [r for r in rows if "present" in ((r.am or "") + (r.pm or "")).lower()]
        out["workers"] = len(at_work)
        out["sites"] = len({(r.site or "").strip() for r in at_work if (r.site or "").strip()})
        out["day_off"] = bool(rows) and not at_work
    if "requests" in perms or "approvals" in perms:
        out["deliveries"] = db.query(models.MaterialRequest).filter(
            models.MaterialRequest.status.in_(("ordered", "arranging", "lpo_sent", "partial"))).count()
    return out


@app.get("/permissions/me")
def my_permissions(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    # job = the Access role the login was given (Store Keeper, PRO...):
    # the dashboard puts that job's own buttons first.
    job = ""
    if user.role == "admin":
        job = "admin"
    elif getattr(user, "access_role_id", None):
        r = db.query(models.AccessRole).filter(models.AccessRole.id == user.access_role_id).first()
        job = r.name if r else ""
    return {"role": user.role, "job": job, "screens": effective_permissions(user), "tabs": effective_tabs(user)}


# ---------------------------------------------------------------------
# PHONE NOTIFICATIONS - see push.py
# ---------------------------------------------------------------------
def _push_ready():
    if not push.available():
        raise HTTPException(status_code=503, detail="Phone notifications are not set up on this server yet (the cryptography library is missing).")


@app.get("/notifications/push/key")
def push_key(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    _push_ready()
    _, pub = push.vapid_keys(db, models)
    return {"key": pub}


@app.post("/notifications/push/subscribe")
def push_subscribe(payload: dict = Body(...), db: Session = Depends(get_db),
                   user: models.User = Depends(auth.get_current_user)):
    ep = str(payload.get("endpoint") or "").strip()
    keys = payload.get("keys") or {}
    if not ep.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise HTTPException(status_code=400, detail="That is not a push address this phone can use.")
    s = db.query(push.PushSubscription).filter(push.PushSubscription.endpoint == ep).first()
    if not s:
        s = push.PushSubscription(endpoint=ep)
        db.add(s)
    s.user_id = user.id
    s.p256dh, s.auth = keys["p256dh"], keys["auth"]
    s.device = str(payload.get("device") or "")[:120]
    db.commit()
    # What is already waiting is not pushed all at once to a phone that
    # has just signed up - only what comes after.
    push.push_new(SessionLocal, models, _notes_for, seed=True, only_user=user.id)
    log_action(db, user.id, "push_on", s.device or "a device")
    return {"ok": True, "devices": db.query(push.PushSubscription).filter(push.PushSubscription.user_id == user.id).count()}


@app.post("/notifications/push/unsubscribe")
def push_unsubscribe(payload: dict = Body(...), db: Session = Depends(get_db),
                     user: models.User = Depends(auth.get_current_user)):
    ep = str(payload.get("endpoint") or "").strip()
    db.query(push.PushSubscription).filter(push.PushSubscription.endpoint == ep,
                                           push.PushSubscription.user_id == user.id).delete()
    db.commit()
    return {"ok": True}


@app.get("/notifications/push/status")
def push_status(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    subs = db.query(push.PushSubscription).filter(push.PushSubscription.user_id == user.id).all()
    return {"devices": [{"device": s.device or "Phone", "since": s.created_at.isoformat() if s.created_at else "",
                         "last_ok": s.last_ok.isoformat() if s.last_ok else ""} for s in subs]}


def _push_test_message(db, user):
    """The test looks like the real thing: a certificate waiting for this login (tapping opens its approval
    page), or else the newest item in the bell - and only a plain line when the bell is empty."""
    try:
        items = [n for n in _work_out_notifications(db, user).get("notifications", [])]
        pick = next((n for n in items if n.get("kind") == "subpc" and n.get("url")), None) \
            or next((n for n in items if n.get("kind") == "subpc"), None) or (items[0] if items else None)
        if pick:
            m = push.message_for(pick)
            m["title"] = "Test - " + (m.get("title") or "Infinia")
            m["tag"] = "test"
            return m
    except Exception as e:
        print("push test message:", e)
    return {"title": "Infinia", "body": "Test notification - phone notifications are working.", "tag": "test", "url": "/"}


@app.post("/notifications/push/test")
def push_test(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    _push_ready()
    key, pub = push.vapid_keys(db, models)
    subs = db.query(push.PushSubscription).filter(push.PushSubscription.user_id == user.id).all()
    if not subs:
        raise HTTPException(status_code=400, detail="No device is signed up for notifications on this login yet.")
    msg = _push_test_message(db, user)
    res = []
    for s in subs:
        st = push.send(key, pub, s, msg)
        if st in (404, 410):
            db.delete(s)
        elif st in (200, 201, 202):
            s.last_ok = datetime.utcnow()
        res.append(st)
    db.commit()
    ok = sum(1 for x in res if x in (200, 201, 202))
    return {"sent": ok, "devices": len(subs), "statuses": res}


def _notes_for(db, user):
    """The bell's list for one login - what its phone is told about."""
    return _with_chat(db, user, _work_out_notifications(db, user)).get("notifications", [])


@app.on_event("startup")
def _start_push_loop():
    if os.environ.get("INFINIA_NO_PUSH") != "1" and push.available():
        push.start_loop(SessionLocal, models, _notes_for)


@app.post("/users/{user_id}/permissions")
def set_permissions(user_id: int, payload: schemas.PermissionsIn,
                     db: Session = Depends(get_db),
                     user: models.User = Depends(require_screen("settings_logins"))):
    target = db.query(models.User).filter(models.User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target.role == "admin":
        raise HTTPException(status_code=400,
            detail="An admin always has access to everything - nothing to set.")
    wanted = [s.strip() for s in (payload.permissions or "").split(",") if s.strip()]
    bad = [s for s in wanted if s not in ALL_SCREENS]
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown screen(s): {', '.join(bad)}")
    guard_target(user, target, "change")
    guard_rights(user, set(wanted) ^ set(effective_permissions(target)), "give or take away")
    target.permissions = ",".join(wanted)
    db.commit()
    log_action(db, user.id, "set_permissions", f"{target.username}: {target.permissions or '(role default)'}")
    return {"ok": True, "permissions": effective_permissions(target)}


# ---------------------------------------------------------------------
# NOTIFICATIONS
# ---------------------------------------------------------------------
# Plain words for a status, used when telling someone a request is late.
MR_STATUS_WORDS = {
    "pending": "waiting on the office",
    "approved": "approved, not yet ordered",
    "ordered": "on order",
    "arranging": "on order",
    "lpo_sent": "on order",
    "partial": "partly delivered",
}


# ---- Which notifications: the role's allow-list, then the person's own choice ----
# Each bell / phone item has a kind; these are the groups a role is
# ticked for on Settings > Access and a person can switch off for
# themselves on Settings > General.
NOTIF_GROUPS = [
    ("requests", "Material requests - new, late, status changes", ("request", "late", "status"), ("approvals", "requests")),
    ("purchase", "Purchasing - orders to raise, deliveries due", ("purchase",), ("approvals",)),
    ("store", "Store - low stock, rentals due back", ("low", "rental"), ("store",)),
    ("attendance", "Attendance - missing or incomplete days", ("attendance",), ("attendance",)),
    ("expiry", "Expiry reminder - documents, licences, NOCs", ("expiry",), ("expiry",)),
    ("pdc", "PDC cheques due", ("pdc",), ("pdc",)),
    ("seccheque", "Security cheques to collect back", ("seccheque",), ("security_cheques",)),
    ("zoho", "Zoho - lines not in Zoho after 3 days", ("zoho",), ("accounts_zoho",)),
    ("trello", "Trello - cards you are on, @mentions", ("board",), ("estimation_boards",)),
    ("subpc", "Subcontractor PCs waiting for you", ("subpc",), ("estimation_projects", "accounts_bank")),
    ("bills", "Client bills (IPA) waiting for you to sign", ("bill",), ("estimation_projects", "accounts_bank")),
    ("watch", "Activity monitor - risky changes by staff", ("watch",), ("__admin__",)),
    ("chat", "Chat - private messages and @mentions", ("chat",), ("__any__",)),
]
# A notification type added to the app without a group here is never hidden: it is always shown,
# rather than being switched off by some other group's tick.
NOTIF_KIND_GROUP = {k: g for g, _, kinds, _ in NOTIF_GROUPS for k in kinds}


def notif_groups_for(db, user):
    """(allowed by the role, switched off by the person). Admin: all allowed."""
    allowed = {g for g, *_ in NOTIF_GROUPS}
    if user.role != "admin" and user.access_role_id:
        r = db.query(models.AccessRole).filter(models.AccessRole.id == user.access_role_id).first()
        if r is not None and r.notif is not None:
            allowed = {x for x in (r.notif or "").split(",") if x}
    off = {x for x in (user.notif_off or "").split(",") if x}
    return allowed, off


def notif_filter(db, user, items):
    allowed, off = notif_groups_for(db, user)
    keep = allowed - off
    return [n for n in items if NOTIF_KIND_GROUP.get(n.get("kind")) is None or NOTIF_KIND_GROUP[n.get("kind")] in keep]


@app.get("/notifications/settings")
def notif_settings(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    allowed, off = notif_groups_for(db, user)
    rights = set(effective_permissions(user)) if user.role != "admin" else set(ALL_SCREENS) | {"__admin__"}
    # only what this login can have: its access gives it the feature and its role lets it be told
    import watch as _watch
    # the activity monitor is offered only while it is switched on (watch.ENABLED) - no switch for a feature that is off
    return {"groups": [{"id": g, "label": l, "allowed": True, "on": g not in off}
                       for g, l, _, needs in NOTIF_GROUPS if g in allowed and ("__any__" in needs or any(r in rights for r in needs))
                       and (g != "watch" or _watch.ENABLED)]}


@app.post("/notifications/settings")
def save_notif_settings(payload: dict = Body(...), db: Session = Depends(get_db),
                        user: models.User = Depends(auth.get_current_user)):
    """The person's own switches: which of the allowed groups stay on."""
    on = {str(x) for x in (payload.get("on") or [])}
    shown = {g["id"] for g in notif_settings(db=db, user=user)["groups"]}
    was_off = {x for x in (user.notif_off or "").split(",") if x}
    user.notif_off = ",".join(sorted((was_off - shown) | {g for g in shown if g not in on}))
    db.commit()
    return notif_settings(db=db, user=user)


_BELL_CACHE = {}
BELL_KEEP = 30          # seconds a person's bell is kept when nothing has been saved anywhere


@app.get("/notifications")
def get_notifications(db: Session = Depends(get_db),
                       user: models.User = Depends(auth.get_current_user)):
    """The bell. Every open tab asks every 20 seconds, and working it out reads the requests, the stock ledger,
    attendance, expiries, Zoho, Trello, the bills and the certificates - so a person's bell is kept for up to
    BELL_KEEP seconds, and thrown away the moment anything is saved (by anyone)."""
    import time as _t
    key = (user.id, user.role, getattr(user, "permissions", None))
    hit = _BELL_CACHE.get(key)
    now = _t.monotonic()
    if hit and hit[0] == _WRITE_GEN[0] and now - hit[1] < BELL_KEEP:
        return _with_chat(db, user, hit[2])
    gen = _WRITE_GEN[0]
    out = _work_out_notifications(db, user)
    if gen == _WRITE_GEN[0]:
        if len(_BELL_CACHE) > 300:
            _BELL_CACHE.clear()
        _BELL_CACHE[key] = (gen, now, out)
    return _with_chat(db, user, out)


def _with_chat(db, user, out):
    """Unread private messages and mentions, always fresh, on top of the bell."""
    try:
        import chat as _chat
        items = notif_filter(db, user, _chat.bell_items(db, user))
    except Exception as e:
        print("chat bell:", e)
        items = []
    if not items:
        return out
    if isinstance(out, dict):
        out = dict(out); out["notifications"] = items + list(out.get("notifications") or [])
        if "count" in out:
            out["count"] = len(out["notifications"])
        return out
    return items + list(out)


def _work_out_notifications(db, user):
    """
    Notifications the way people expect them: each event goes to the
    role that has to act on it, and clicking one lands on the exact
    item. Derived from live data, so nothing can go stale.

      office (approvals)  <- a new request arrives; a request is late
      site (requests)     <- their request was approved, ordered,
                             delivered or rejected
      keeper (store)      <- stock is low; a rental is overdue back
      attendance          <- yesterday's sheet is missing or incomplete
    """
    today = _dubai_today()
    allowed = effective_permissions(user)
    out = []
    recent_cutoff = today - timedelta(days=7)

    def _mr_lines(m):
        n = len(m.lines)
        return f"{n} material{'s' if n != 1 else ''}"

    reqs = db.query(models.MaterialRequest).all() if ("approvals" in allowed or "requests" in allowed) else []

    # ---- Office: things to act on -----------------------------------
    if "approvals" in allowed:
        for m in reqs:
            if m.status == "pending":
                out.append({"id": f"new-req-{m.id}", "kind": "request", "request_id": m.id,
                             "title": f"New material request {m.ref}",
                             "detail": f"{_person_name(m.requested_by) or 'Someone'} asked for {_mr_lines(m)}"
                                       + (f" for site {m.site}" if m.site else " for the central store")
                                       + (f", needed by {m.needed_by:%d/%m/%Y}" if m.needed_by else ""),
                             "screen": "approvals", "target": m.ref,
                             "when": m.requested_on.isoformat(), "level": "info"})
            if (m.needed_by and m.needed_by < today
                    and m.status not in ("delivered", "received", "closed", "rejected")):
                out.append({"id": f"late-{m.id}-{m.needed_by}", "kind": "late", "request_id": m.id,
                             "title": f"{m.ref} is late",
                             "detail": f"Needed by {m.needed_by:%d/%m/%Y}, still "
                                       f"{MR_STATUS_WORDS.get(m.status, m.status)}",
                             "screen": "approvals", "target": m.ref,
                             "when": m.needed_by.isoformat(), "level": "warn"})

    # ---- Site staff: what happened to their requests -----------------
    # ---- Purchasing: approved and waiting for an LPO -------------------
    if "approvals" in allowed:
        for m in reqs:
            if m.status == "approved":
                out.append({"id": f"lpo-{m.id}", "kind": "purchase", "request_id": m.id,
                             "title": f"{m.ref} approved - raise the LPO",
                             "detail": f"{_mr_lines(m)}" + (f" for site {m.site}" if m.site else "")
                                       + (f", needed by {m.needed_by:%d/%m/%Y}" if m.needed_by else ""),
                             "screen": "approvals", "target": m.ref,
                             "when": (m.updated_at or m.requested_on).isoformat()[:10], "level": "info"})

    if "requests" in allowed:
        try:
            import purchasing as _pur
            review_ids = _pur.review_lines(db)
        except Exception as _e:
            print("review lines:", _e); review_ids = {}
        for m in reqs:
            upd = m.updated_at.date() if m.updated_at else None
            if not upd or upd < recent_cutoff:
                continue
            if m.status == "approved":
                title, detail, lvl = f"{m.ref} approved", "The office has approved it and will order", "ok"
            elif m.status in ("ordered", "arranging", "lpo_sent") and _mr_in_review(m, review_ids):
                # the LPO is raised but not approved yet (27/11/2026): no supplier named, nobody rings him yet
                title, detail, lvl = f"{m.ref}: LPO under review", "Not approved yet - wait before calling the supplier", "info"
                out.append({"id": f"status-{m.id}-review-{upd}", "kind": "status", "request_id": m.id, "status": m.status,
                             "title": title, "detail": detail, "screen": "followup", "target": m.ref,
                             "when": upd.isoformat(), "level": lvl})
                continue
            elif m.status in ("ordered", "arranging", "lpo_sent"):
                sups = sorted({l.supplier.name for l in m.lines if l.supplier and l.id not in review_ids})   # never the supplier of an LPO still under review
                title = f"{m.ref} ordered"
                detail = ("From " + ", ".join(sups) if sups else "Ordered by the office") \
                         + (f", expected {m.expected_on:%d/%m/%Y}" if m.expected_on else "")
                lvl = "ok"
            elif m.status == "partial":
                got = sum(l.qty_received or 0 for l in m.lines)
                asked = sum(l.qty_requested or 0 for l in m.lines)
                title, detail, lvl = f"{m.ref} partly delivered", f"{got:g} of {asked:g} arrived so far", "info"
            elif m.status in ("delivered", "received"):
                title, detail, lvl = f"{m.ref} delivered", "Everything has arrived at the store", "ok"
            elif m.status == "rejected":
                title, detail, lvl = f"{m.ref} rejected", (m.office_remark or "The office turned it down"), "warn"
            else:
                continue
            out.append({"id": f"status-{m.id}-{m.status}-{upd}", "kind": "status", "request_id": m.id, "status": m.status,
                         "title": title, "detail": detail,
                         "screen": "followup" if m.status not in ("delivered", "received", "rejected") else "requests",
                         "target": m.ref, "when": upd.isoformat(), "level": lvl})

    # ---- Keeper: the store itself ------------------------------------
    if "store" in allowed:
        items = {i.id: i for i in db.query(models.StoreItem).filter(models.StoreItem.active == True).all()}  # noqa: E712
        stock = _stock_map(db)
        stocked = _ever_stocked(db)
        low = [(i, stock.get((i.id, CENTRAL), 0)) for i in items.values()
               if i.reorder_level and i.id in stocked and stock.get((i.id, CENTRAL), 0) <= i.reorder_level]
        for i, have in low[:20]:
            out.append({"id": f"low-{i.id}-{have}", "kind": "low",
                         "title": f"{i.name} is running low",
                         "detail": f"{have:g} {i.unit} left, warn level is {i.reorder_level:g}",
                         "screen": "store", "target": i.code, "when": today.isoformat(), "level": "warn"})
        for i in items.values():
            if i.item_type == "rental" and i.rental_due and i.rental_due < today:
                out.append({"id": f"rent-{i.id}-{i.rental_due}", "kind": "rental",
                             "title": f"{i.name} is overdue back to {i.rental_supplier or 'the supplier'}",
                             "detail": f"Was due {i.rental_due:%d/%m/%Y}",
                             "screen": "store", "target": i.code, "when": i.rental_due.isoformat(), "level": "warn"})

    # ---- Attendance -------------------------------------------------
    if "attendance" in allowed:
        y = today - timedelta(days=1)
        # The same workers as yesterday's grid: active and on the books in
        # that cycle. Counting every active worker kept this warning up
        # every day once a leaver dropped off the grid.
        expected = {e.emp_no for e in _labour(db.query(models.Employee)).filter(models.Employee.active == True).all()  # noqa: E712
                    if on_books_on(e, y)}
        marked = len({r.emp_no for r in db.query(models.DailyRow.emp_no)
                      .filter(models.DailyRow.full_date == y,
                              or_(models.DailyRow.am != "", models.DailyRow.pm != "")).all()} & expected)
        active = len(expected)
        if active and marked == 0:
            out.append({"id": f"att-none-{y}", "kind": "attendance",
                         "title": "No attendance saved for yesterday",
                         "detail": y.strftime("%A, %d/%m/%Y"),
                         "screen": "attendance", "when": y.isoformat(), "level": "warn"})
        elif active and marked < active:
            out.append({"id": f"att-part-{y}", "kind": "attendance",
                         "title": "Yesterday's attendance is incomplete",
                         "detail": f"{marked} of {active} workers marked",
                         "screen": "attendance", "when": y.isoformat(), "level": "info"})

    # ---- Expiry Reminder: one line a day, never one per document -------
    if "expiry" in allowed:
        try:
            import expiry as _ex
            # Documents marked "renewal started" are left out: the page
            # still shows them, the reminders stop.
            its = _ex.notice_items(db)
            exp_n = sum(1 for i in its if i["days_left"] < 0)
            week_n = sum(1 for i in its if 0 <= i["days_left"] <= 7)
            month_n = sum(1 for i in its if 8 <= i["days_left"] <= 30)
            attention = sorted((i for i in its if i["days_left"] <= 7), key=lambda i: i["days_left"])
            if exp_n or week_n:
                bits = [f"{exp_n} expired" if exp_n else "",
                        f"{week_n} due within 7 days" if week_n else "",
                        f"{month_n} within 30" if month_n else ""]
                first = ", ".join(f"{i['who']} ({i['what']})" for i in attention[:3])
                out.append({"id": f"expiry-{today}", "kind": "expiry",
                            "title": "Expiries: " + ", ".join(b for b in bits if b),
                            "detail": first + (f" and {len(attention) - 3} more" if len(attention) > 3 else ""),
                            "lines": [f"{_ex._when(i['days_left'])[0].upper() + _ex._when(i['days_left'])[1:]}  ·  {i['who']}  ·  {i['what']}" for i in attention],
                            "screen": "expiry", "when": today.isoformat(), "count": exp_n + week_n,
                            # Split for the tabs inside Expiry Reminder.
                            "people": sum(1 for i in its if i["days_left"] <= 7 and i["type"] == "person"),
                            "company": sum(1 for i in its if i["days_left"] <= 7 and i["type"] == "company"),
                            "level": "warn" if exp_n else "info"})
        except Exception:
            pass

    # ---- PDCs: admin and the pdc right only - nobody else sees a word -----
    if "security_cheques" in allowed:
        try:
            import seccheque as _sc
            n = _sc.notification(db, today)
            if n:
                out.append(n)
        except Exception:
            pass

    # ---- Zoho: anything not in Zoho 3 days after its date --------------------
    if "accounts_zoho" in allowed:
        try:
            import zohosync as _zs
            n = _zs.overdue_notice(db, today)
            if n:
                out.append(n)
        except Exception:
            pass
        try:                         # LPOs edited or cancelled by purchasing - what changed, for accounts
            import pozoho as _pz
            out.extend(_pz.bell(db))
        except Exception as e:
            print("lpo change notices:", e)

    if "pdc" in allowed:
        try:
            import pdc as _pdc
            n = _pdc.notification(db, today)
            if n:
                out.append(n)
        except Exception:
            pass

    # ---- Watch: risky changes by staff - the admin only ------------------
    if user.role == "admin":
        try:
            out.extend(watch.notifications(db, models))
        except Exception:
            pass

    # Newest first within each urgency band
    order = {"warn": 0, "info": 1, "ok": 2}
    out.sort(key=lambda n: (order.get(n["level"], 3), n["when"]), reverse=False)
    out.sort(key=lambda n: n["when"], reverse=True)
    out.sort(key=lambda n: order.get(n["level"], 3))
    if "estimation_boards" in allowed:
        try:
            import boards as _kb
            out = _kb.bell_items(db, user) + out
        except Exception as _e:
            print("boards bell:", _e)
    if True:                                # a bill reaches whoever is named next in its chain - Estimation access or not
        try:
            import est_bills as _eb
            out = _eb.bell_items(db, user) + out
        except Exception as _e:
            print("bills bell:", _e)
    if "estimation_projects" in allowed or "accounts_bank" in allowed or user.role == "admin":
        try:
            out = estimation.bell_items(db, user) + out
        except Exception as _e:
            print("certificates bell:", _e)
    out = notif_filter(db, user, out)          # every kind, Trello and Estimation included, follows the ticks
    return {"notifications": out[:60], "count": len(out)}


@app.post("/store/requests/{req_id}/receive-bulk")
def receive_request_bulk(req_id: int, payload: schemas.ReceiveRequestIn,
                          db: Session = Depends(get_db),
                          user: models.User = Depends(require_any_screen("store", "approvals"))):
    """
    Record a whole delivery against a request in one go.

    The store keeper opens the request, adjusts the quantities that
    actually turned up (a supplier often sends less than was ordered) and
    saves. Each line files its own 'in' stock movement, so the ledger
    stays the single source of truth, and the request advances to
    'partial' or 'delivered' by itself based on what is still owed.
    """
    mr = db.query(models.MaterialRequest).filter(models.MaterialRequest.id == req_id).first()
    if not mr:
        raise HTTPException(status_code=404, detail="Request not found")
    if (mr.status or "pending") in ("pending", "rejected", "cancelled"):
        raise HTTPException(status_code=400,
            detail=f"{mr.ref} is {'still waiting for the office' if (mr.status or 'pending') == 'pending' else 'rejected'} - "
                   "a delivery can only be booked against an approved request.")

    # Where the load went. Every delivery used to be booked into the
    # central store, so material dropped straight at a site showed as
    # sitting in a store it never reached, and had to be issued out
    # again to correct it. The request's own site is the default now,
    # and the keeper can say otherwise.
    where = payload.deliver_to if payload.deliver_to is not None else (mr.site or "")
    where = (where or "").strip()
    # A stock top-up for the central store is raised against "STORE" - it
    # goes into the central store, not to a site of that name.
    if where.upper() in ("STORE", "CENTRAL STORE", CENTRAL_LABEL.upper()):
        where = CENTRAL
    if where and where != CENTRAL:
        # Spelled as the site list spells it, so 904 and 904 are one
        # place rather than two columns in the stock report. A site not
        # on the list is still accepted as typed: requests are raised
        # for sites before anyone gets round to adding them, and
        # refusing the delivery would leave real material unrecorded.
        known = db.query(models.Site).filter(func.lower(models.Site.code) == where.lower()).first()
        if known:
            where = known.code

    when = payload.received_on or _dubai_today()
    # Deliveries are often written up a few days late, and sometimes
    # booked a day or two ahead for a load already on its way. Both are
    # real, so only a date far in the future is refused - that is a
    # typed year or month slip, not a delivery.
    if when > _dubai_today() + timedelta(days=30):
        raise HTTPException(status_code=400,
            detail="Delivery date is more than a month ahead - check the date.")

    wanted = [l for l in payload.lines if l.qty and l.qty > 0]
    if not wanted:
        raise HTTPException(status_code=400, detail="Enter how much arrived for at least one material.")

    # Learn the supplier as the delivery is recorded: the name is tidied
    # to one spelling, and the request keeps a link to it so the keeper
    # can chase the next order without asking who sold it to us.
    sup = _find_or_create_supplier(db, payload.supplier) if (payload.supplier or "").strip() else None
    sup_name = sup.name if sup else ""

    errors, done = [], 0
    for w in wanted:
        line = db.query(models.MaterialRequestLine).filter(
            models.MaterialRequestLine.id == w.line_id,
            models.MaterialRequestLine.request_id == req_id).first()
        if not line:
            errors.append(f"Line {w.line_id} is not on this request."); continue
        if not line.item_id:
            errors.append(f"'{line.description}' isn't a store item yet, so it can't be received into stock.")
            continue
        if (line.status or "pending") == "rejected":
            name = line.item.name if line.item else line.description
            errors.append(f"{name}: the office rejected this material.")
            continue
        outstanding = (line.qty_requested or 0) - (line.qty_received or 0)
        if w.qty > outstanding + 1e-9:
            name = line.item.name if line.item else line.description
            errors.append(f"{name}: only {round(outstanding, 2)} {line.unit} still due.")
            continue
        # Supplier, in order of authority: what was typed against this
        # material, then the trader it was ordered from, then whoever
        # the delivery header names.
        own = (getattr(w, "supplier", "") or "").strip()
        if own:
            own_sup = _find_or_create_supplier(db, own)
            if own_sup and not line.supplier_id:
                line.supplier_id = own_sup.id
            line_sup = own_sup.name if own_sup else own
        else:
            line_sup = (line.supplier.name if line.supplier else "") or sup_name
        db.add(models.StoreMovement(
            item_id=line.item_id, kind="in", qty=w.qty, location=where,
            supplier=line_sup, reference=payload.reference or mr.ref,
            notes=(payload.notes or f"Against {mr.ref}"), moved_on=when, created_by=user.id, request_id=mr.id))
        line.qty_received = (line.qty_received or 0) + w.qty
        # The trader on the delivery note is who this line was bought
        # from - learn it on lines that never got a supplier at ordering.
        if sup and not line.supplier_id:
            line.supplier_id = sup.id
        done += 1

    # The request-level supplier is a shortcut kept only while every
    # line agrees; recompute rather than overwrite.
    sup_ids = {l.supplier_id for l in mr.lines}
    mr.supplier_id = list(sup_ids)[0] if len(sup_ids) == 1 and None not in sup_ids else None

    if errors and not done:
        raise HTTPException(status_code=400, detail={"errors": errors})

    # A rejected line is never coming, so it must not hold the request
    # open. Judged on the lines that were actually wanted; otherwise a
    # request with one line turned down sits on the chase list forever
    # with nothing left to chase.
    wanted = [l for l in mr.lines if (l.status or "pending") != "rejected"]
    all_done = bool(wanted) and all((l.qty_received or 0) >= (l.qty_requested or 0) - 1e-9 for l in wanted)
    any_done = any((l.qty_received or 0) > 0 for l in wanted)
    mr.status = "delivered" if all_done else ("partial" if any_done else mr.status)
    if all_done:
        mr.closed_on = when
    db.commit()
    log_action(db, user.id, "material_request_receive",
               f"{mr.ref}: {done} line(s) received on {when}")
    return {"ok": True, "received_lines": done, "status": mr.status, "warnings": errors}


# ---------------------------------------------------------------------
# PEOPLE and ACCESS - built beside the app; see people.py
# ---------------------------------------------------------------------
import people  # noqa: E402
app.include_router(people.router)
people.seed_leave_records(SessionLocal)
people.link_existing_leave(SessionLocal)
people.seed_birthdays(SessionLocal)
import settlement  # noqa: E402
app.include_router(settlement.router)
import pettycash  # noqa: E402
app.include_router(pettycash.router)
import zohosync  # noqa: E402
app.include_router(zohosync.router)
import zohoapi  # noqa: E402
app.include_router(zohoapi.router)
import bank  # noqa: E402
app.include_router(bank.router)
import invzoho  # noqa: E402
app.include_router(invzoho.router)
import supzoho  # noqa: E402
app.include_router(supzoho.router)
import zoholog  # noqa: E402
app.include_router(zoholog.router)
import docsoffice  # noqa: E402
app.include_router(docsoffice.router)
import cashflow  # noqa: E402  - Accounts > Cash forecast
app.include_router(cashflow.router)
import diesel  # noqa: E402  - Store > Diesel: in and used, site by site
app.include_router(diesel.router)
import owner  # noqa: E402  - the owner's dashboard (admin)
app.include_router(owner.router)
import visa  # noqa: E402
app.include_router(visa.router)
import camp  # noqa: E402
app.include_router(camp.router)
import pozoho  # noqa: E402
app.include_router(pozoho.router)
import purchasing  # noqa: E402  - deliveries against LPOs, Rentals links, bill check (31 Oct 2026)
app.include_router(purchasing.router)
import purchtrack  # noqa: E402  - the order tracker: one line per request / LPO, its step and who is next (2 Nov 2026)
app.include_router(purchtrack.router)
import ppe  # noqa: E402
app.include_router(ppe.router)
import forms  # noqa: E402  - Admin > Forms
app.include_router(forms.router)
import bankstmt  # noqa: E402  - Accounts > Bank: the ADCB statement check
app.include_router(bankstmt.router)
import pdc  # noqa: E402
app.include_router(pdc.router)
import seccheque  # noqa: E402  - Expiry Reminder > Security cheques
app.include_router(seccheque.router)
seccheque.SecurityCheque.__table__.create(bind=engine, checkfirst=True)
try:   # the deposit / cheque column, added after the table was first made
    from sqlalchemy import inspect as _insp2, text as _text2
    if "kind" not in {c["name"] for c in _insp2(engine).get_columns("security_cheques")}:
        with engine.begin() as _cx:
            _cx.execute(_text2("ALTER TABLE security_cheques ADD COLUMN kind VARCHAR DEFAULT 'cheque'"))
except Exception as _e:
    print("security cheques column:", _e)
import expiry  # noqa: E402
app.include_router(expiry.router)
import accounts  # noqa: E402
accounts.create_tables(engine)
app.include_router(accounts.router)
import projectpay  # noqa: E402
projectpay.create_tables(engine)
app.include_router(projectpay.router)
projectpay.seed_once(SessionLocal)


def _receipts_from_bank():
    """Once: every client's payment already on Accounts > Bank gets its receipt (made automatically from now on)."""
    db = SessionLocal()
    try:
        if db.query(models.Setting).filter(models.Setting.key == "receipts_from_bank").first():
            return
        import receipts as _rc
        _rc.backfill(db)
        db.add(models.Setting(key="receipts_from_bank", value="1"))
        db.commit()
    except Exception as e:  # never keep the app from starting over this
        db.rollback(); print("receipts from bank:", e)
    finally:
        db.close()


_receipts_from_bank()
import agent  # noqa: E402  - Claude connector: ask the app anything, read-only
app.include_router(agent.router)
import projexpense  # noqa: E402  - Accounts > Project expense: cost per project
app.include_router(projexpense.router)
import credentials  # noqa: E402  - Accounts > Credentials: the company's logins
app.include_router(credentials.router)
credentials.Credential.__table__.create(bind=engine, checkfirst=True)
import personal  # noqa: E402  (24/11/2026: an admin's own never-forget list, at their own address)
app.include_router(personal.router)
try:   # kept answers older than 7 days go, and the download keys that should never have been kept (27/11/2026:
    offline_once.create_tables(engine)   # this was never called - the table only ever grew, to 251,656 rows / 166 MB)
except Exception as _e:
    print("offline_requests tidy:", _e)
try:                                                     # never let the personal space stop the app starting
    personal.create_tables(engine)
except Exception as _e:
    print("personal tables:", _e)
try:   # a column added after the table was first made
    from sqlalchemy import inspect as _insp, text as _text
    if "admin_only" not in {c["name"] for c in _insp(engine).get_columns("credentials")}:
        with engine.begin() as _cx:
            _cx.execute(_text("ALTER TABLE credentials ADD COLUMN admin_only BOOLEAN DEFAULT FALSE"))
except Exception as _e:
    print("credentials column:", _e)


import paystatus  # noqa: E402  - paid status and payslips, office and labour payroll
app.include_router(paystatus.router)

import chat  # noqa: E402  - in-app chat: who is online, Everyone, private chats
app.include_router(chat.router)
try:
    chat.create_tables(engine)
    chat.backfill_audit(SessionLocal)    # chat messages sent before the Activity Monitor logged them
    _d = SessionLocal()
    try:
        chat.purge_old(_d)               # a day only - older chat is deleted at once, not 30 seconds later
    finally:
        _d.close()
    # No longer run at start (14/11/2026): even one backup at a time, a single snapshot opened in full grew the app
    # past its memory cap and it was killed again on every start. New backups leave the chat out already.
    chat.start_cleaner(SessionLocal)      # files and voice messages are removed after chat.KEEP_DAYS days
except Exception as _e:
    print("chat tables:", _e)


import boards  # noqa: E402  - Estimation > Trello: boards, lists and cards
app.include_router(boards.router)
try:
    boards.create_tables(engine)
    boards.setup_live_sync(SessionLocal)
except Exception as _e:
    print("boards tables:", _e)


import estimation  # noqa: E402  - Estimation > Dashboard / Projects / Tenders
app.include_router(estimation.router)
try:
    estimation.create_tables(engine)
    estimation.seed_projects(SessionLocal)
    estimation.seed_variations(SessionLocal)
    import est_dummy
    est_dummy.run(SessionLocal)      # ESTIMATION DUMMY DATA - on / off in est_dummy.MODE
    estimation.renumber_variations(SessionLocal)     # every variation V01, V02 ... (once)
    estimation.fill_plots(SessionLocal)              # each project's plot no. from its site (once)
    estimation.migrate_pc_flow(SessionLocal)         # certificates on the old steps moved onto the new approval way (once)
    estimation.fill_authority(SessionLocal)          # authority fees out of the remarks of bills brought in (once)
    estimation.submittal_codes(SessionLocal)         # submittals onto the consultant's codes NS / UR / A / AAN / R&R / R (once)
    estimation.drop_qs_log_refs(SessionLocal)        # "QS log ref. ..." taken off variation remarks (once)
    import est_bills
    est_bills.create_tables(engine)                  # Bills: formats and monthly bills
    import est_golive
    est_golive.run(SessionLocal)                     # go-live 26 Oct 2026: Estimation starts clean (once; backup kept)
    import est_onetime
    est_onetime.run(SessionLocal)                    # one-time data fixes with the normal deploy (each once, only if its checks pass)
except Exception as _e:
    print("estimation tables:", _e)


@app.on_event("startup")
def _boards_rules_start():
    if not os.environ.get("INFINIA_NO_SCHED"):      # tests switch it off
        boards.start_scheduler()


@app.on_event("startup")
def _personal_reminders_start():
    if os.environ.get("INFINIA_NO_PUSH") != "1" and not os.environ.get("INFINIA_NO_SCHED"):
        personal.start(SessionLocal)


@app.on_event("startup")
def _expiry_mail_start():
    expiry.start()
