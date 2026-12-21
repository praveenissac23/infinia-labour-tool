"""Estimation > Bills: the monthly bill (interim payment application) to the client / consultant, in their own format.

A project's format is uploaded once - the last bill as the consultant wants it, as an Excel workbook. Each month
"New bill" starts from the last one: Previous % takes last month's Total %, the bill no. moves on, the issue date
is today, last bill goes onto the previous payments to be completed when the money comes in. Staff type the
month's Total % on each line (and anything else typed on the sheets - payments, authority fees); every formula is
worked out as Excel does. The bill goes out as the same workbook (Excel), or printed / PDF.
"""
import base64
import io
import json
import os
import tempfile
import re
from datetime import date, datetime

from fastapi import Body, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
from sqlalchemy import Column, Date, DateTime, Float, Integer, LargeBinary, String, Text, func
from sqlalchemy.orm import Session, deferred

import auth
import models
from database import Base, get_db
import estimation as E
import est_bills_engine as BE
import est_bills_render as BR

router = E.router
STATUSES = ["Draft", "Returned to Prepared by", "Awaiting approval", "Approved", "Submitted", "Certified", "Paid"]


class EstBillFormat(Base):
    __tablename__ = "est_bill_formats"
    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, nullable=False, index=True)
    contract_id = Column(Integer, nullable=True, index=True)   # which of the project's contracts (only when it has several)
    name = Column(String, default="")              # "IPA - Emkaan format"
    filename = Column(String, default="")
    # both big (megabytes): loaded only when used - not on every list or bill request
    data = deferred(Column(LargeBinary))           # the workbook as uploaded (the bill comes out as this file)
    model = deferred(Column(Text, default=""))     # read once: cells, formulas, look, where the month's figures go
    checked = Column(Text, default="")             # how many formulas give Excel's own figures
    # what the upload is (01/12/2026): "template" (Upload bill format - layout and formulas only, never a bill),
    # "template_ipa1" (a template whose figures are IPA 1's own), "template_old" (replaced; bills issued on it keep
    # it), "previous" or "" (a bill from before the app, uploaded as such - the next bill carries on from it)
    role = Column(String, default="")
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class EstBill(Base):
    __tablename__ = "est_bills"
    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, nullable=False, index=True)
    format_id = Column(Integer, nullable=False, index=True)
    contract_id = Column(Integer, nullable=True, index=True)   # the format's contract
    seq = Column(Integer, default=1)
    label = Column(String, default="")             # the bill no. as on the bill (9, 7-R2 ...)
    issue_date = Column(Date, nullable=True)
    status = Column(String, default="Draft")
    inputs = Column(Text, default="{}")            # {sheet: {"r,c": value}} - what was typed this month
    total_due = Column(Float, default=0.0)
    work_done = Column(Float, default=0.0)
    notes = Column(Text, default="")
    signs = Column(Text, default="")               # who signs: {group: {"name", "title"}} (the person's signature from est_signatures)
    returns = Column(Text, default="")             # rejections by the final approver, each round kept: [{at, by, reason, areas, ...}]
    created_by = Column(Integer, nullable=True)
    updated_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class EstBillFile(Base):
    """A file put with a bill's rejection (the approver's marked-up PDF, a photo, an Excel)."""
    __tablename__ = "est_bill_files"
    id = Column(Integer, primary_key=True)
    bill_id = Column(Integer, index=True)
    name = Column(String, default="")
    mime = Column(String, default="")
    data = Column(LargeBinary)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class EstSignature(Base):
    """A person's signature for the bills (uploaded once, used on every bill they prepare / check)."""
    __tablename__ = "est_signatures"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False, index=True)
    title = Column(String, default="")
    png = deferred(Column(LargeBinary))            # cleaned: white made see-through, cropped
    updated_by = Column(Integer, nullable=True)
    user_id = Column(Integer, nullable=True, index=True)   # the login it belongs to: only that login changes it (Settings)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class EstBillHist(Base):
    """Undo / redo: one row per change of a bill's typed cells and look (inputs), with what it was and became.
    Signatures are kept apart (est_bills.signs) and are never part of it."""
    __tablename__ = "est_bill_hist"
    id = Column(Integer, primary_key=True)
    bill_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, nullable=True)
    label = Column(String, default="")
    page = Column(String, default="")              # the bill's step: cover / work / pay / fees / sheets / review
    sheet = Column(String, default="")
    cell = Column(String, default="")
    before = Column(Text, default="{}")
    after = Column(Text, default="{}")
    state = Column(String, default="done")         # done | undone | dead (a redo no longer possible)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    moved_at = Column(DateTime(timezone=True), nullable=True)


def create_tables(engine):
    from sqlalchemy import inspect, text
    for t in (EstBillFormat, EstBill, EstSignature, EstBillHist, EstBillFile):
        t.__table__.create(bind=engine, checkfirst=True)
    for tb, col, typ in (("est_bills", "signs", "TEXT"), ("est_bills", "contract_id", "INTEGER"), ("est_bill_formats", "contract_id", "INTEGER"), ("est_signatures", "user_id", "INTEGER"), ("est_bills", "returns", "TEXT"),
                         ("est_bill_formats", "role", "VARCHAR")):
        try:                                       # columns added after the tables were made
            have = {c["name"] for c in inspect(engine).get_columns(tb)}
            if col not in have:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {tb} ADD COLUMN {col} {typ}"))
        except Exception as e:
            print(f"{tb}.{col}:", e)


_MODEL_CACHE = {}
_LIST_CACHE = {}
_RECHECK = {}          # format id -> the formula check again, once the format is worked out as Excel does


def _check_short(fmt):
    """Whether the check kept at upload found formulas that did not give Excel's figure."""
    try:
        chk = json.loads(fmt.checked or "{}")
    except ValueError:
        return False
    return bool(chk.get("mismatch")) or (chk.get("formulas", 0) or 0) > (chk.get("same", 0) or 0)


def _model(fmt):
    hit = _MODEL_CACHE.get(fmt.id)
    if hit is None:
        hit = json.loads(fmt.model or "{}")
        if hit.get("sheets") and hit.get("mv") != BE.MODEL_VERSION and fmt.data:
            try:                                          # read before the latest reading rules: read the kept workbook again,
                was = hit
                hit = BE.read_format(fmt.data, fmt.filename or "")
                if is_template(fmt) and "moved_fees" in was:   # a template holds no authority payments, read again or not
                    BE.fees_out(hit)
                    for k_ in ("moved_fees", "moved_fees_add", "file_total"):
                        if k_ in was:
                            hit[k_] = was[k_]
                from sqlalchemy.orm import object_session   # and keep it, so this happens once - not on every visit
                ses = object_session(fmt)
                if ses is not None:
                    fmt.model = json.dumps(hit)
                    ses.commit()
            except Exception:
                pass
        if hit.get("sheets") and (hit.get("map") or {}).get("v") != BE.MAP_VERSION:
            hit["map"] = BE.find_inputs(hit)             # a format read before the latest reading rules
        if hit.get("sheets") and not hit.get("precision_shown") and _check_short(fmt):
            chk = BE.recover_precision_shown(hit)        # kept without Excel's "precision as displayed": worked out as Excel does
            if chk:
                _RECHECK[fmt.id] = chk
        _MODEL_CACHE[fmt.id] = hit
        if len(_MODEL_CACHE) > 12:
            _MODEL_CACHE.pop(next(iter(_MODEL_CACHE)))
    return hit


_EXP_CACHE = {}


def _forget_owed(fid):
    """The dashboards' Submitted this month / Outstanding read this format's bills afresh (est_owed)."""
    try:
        import est_owed
        est_owed.forget_format(fid)
    except Exception:
        pass


def _bill_model(fmt, b_or_inputs):
    """The format with this bill's inserted rows applied (lines the office added to a table)."""
    inputs = b_or_inputs if isinstance(b_or_inputs, dict) else _inputs(b_or_inputs)
    model = _model(fmt)
    rows = tuple((sh, json.dumps(inp.get("_rows"))) for sh, inp in sorted(inputs.items()) if isinstance(inp, dict) and inp.get("_rows"))
    pages = json.dumps(BE.pages_of(inputs))
    if not rows and pages == "[]":
        return _looks(BE.restyle_pay_rows(model, inputs), inputs)   # payment lines like the first; DD/MM/YYYY; office formatting
    key = (fmt.id, rows, pages)
    hit = _EXP_CACHE.get(key)
    if hit is None:
        hit = BE.expand(BE.add_pages(model, inputs), inputs)
        _EXP_CACHE[key] = hit
        if len(_EXP_CACHE) > 24:
            _EXP_CACHE.pop(next(iter(_EXP_CACHE)))
    return _looks(BE.restyle_pay_rows(hit, inputs), inputs)


def _looks(model, inputs):
    """The bill as it is drawn: dates DD/MM/YYYY, Description / Remarks wrapping, then the office's own formatting."""
    m = BE.dates_dmy(BE.pending_totals(model, inputs))   # a payment still Pending: left out of the previous-payments total
    w = BE.with_defaults(m, inputs)
    out = dict(BE.a4_pages(BE.apply_fmt(m, w), inputs))   # every sheet on A4 (Page setup on the bill on top)
    out["_with"] = w                                     # the same formatting for the Excel file
    return out


import contextvars
_WHY = contextvars.ContextVar("est_bill_why", default=None)


def _why(label, page="", sheet="", cell=""):
    """What the change about to be saved is called in the undo history ("Bold on 3 cells - V03")."""
    _WHY.set({"label": str(label)[:120], "page": page, "sheet": str(sheet)[:80], "cell": str(cell)[:20]})


def _undo_skip():
    _WHY.set({"skip": True})


from sqlalchemy import event as _sa_event, inspect as _sa_inspect


@_sa_event.listens_for(Session, "before_flush")
def _record_bill_change(session, ctx, instances):
    for obj in list(session.dirty):
        if not isinstance(obj, EstBill):
            continue
        h = _sa_inspect(obj).attrs.inputs.history
        if not h.has_changes() or not h.deleted:
            continue
        old, new = h.deleted[0] or "{}", obj.inputs or "{}"
        if old == new:
            continue
        w = _WHY.get() or {}
        if w.get("skip"):
            continue
        uid = obj.updated_by
        # a new change: the steps this person undid can no longer be redone
        session.query(EstBillHist).filter(EstBillHist.bill_id == obj.id, EstBillHist.user_id == uid, EstBillHist.state == "undone").update({"state": "dead"}, synchronize_session=False)
        session.add(EstBillHist(bill_id=obj.id, user_id=uid, label=w.get("label") or "Change", page=w.get("page") or "", sheet=w.get("sheet") or "",
                                cell=w.get("cell") or "", before=old, after=new, state="done"))


def _diff(before, after):
    """What one change did: {(sheet or None, key): (was, became)} - a sheet's typed cell / look, or a bill-wide entry."""
    out = {}
    for k in set(before) | set(after):
        a, b = before.get(k), after.get(k)
        if isinstance(a, dict) or isinstance(b, dict):
            a, b = a or {}, b or {}
            if not (isinstance(a, dict) and isinstance(b, dict)):
                out[(None, k)] = (before.get(k), after.get(k)); continue
            for kk in set(a) | set(b):
                if a.get(kk, "__none__") != b.get(kk, "__none__"):
                    out[(k, kk)] = (a.get(kk, "__none__"), b.get(kk, "__none__"))
        elif a != b:
            out[(None, k)] = (before.get(k, "__none__"), after.get(k, "__none__"))
    return out


def _apply(inputs, d, side):
    """inputs with a change taken back (side 0) or put in again (side 1) - only the cells that change touched."""
    out = json.loads(json.dumps(inputs))
    for (sh, k), pair in d.items():
        v = pair[side]
        if sh is None:
            if v == "__none__":
                out.pop(k, None)
            else:
                out[k] = v
        else:
            box = out.setdefault(sh, {})
            if v == "__none__":
                box.pop(k, None)
            else:
                box[k] = v
            if not box:
                out.pop(sh, None)
    return out


def _signed_at(b):
    """The last signing on the bill: (when, who) - undo never goes back past it."""
    last = None
    for x in (_signs(b) or {}).values():
        if isinstance(x, dict) and x.get("signed_at"):
            # the exact time when kept; a signing from before that: the end of its day (nothing that day undone)
            t = x.get("signed_ts") or (str(x["signed_at"]) + ("T23:59:59" if len(str(x["signed_at"])) == 10 else ""))
            if not last or _as_utc(t) > _as_utc(last[0]):
                last = (t, x.get("signed_by_name") or x.get("name") or "")
    for rd in _rounds(b):                                 # a rejection is a boundary too: undo never goes back past it
        t = rd.get("at")
        if t and (not last or _as_utc(t) > _as_utc(last[0])):
            last = (t, f"{rd.get('by')} (rejected)")
    return last


def _as_utc(t):
    """A time from the database or a signing (naive = UTC) as an aware UTC time, to compare."""
    from datetime import timezone as _tz
    try:
        d = t if isinstance(t, datetime) else datetime.fromisoformat(str(t).replace("Z", "+00:00").replace(" ", "T", 1))
    except Exception:
        return datetime.min.replace(tzinfo=_tz.utc)
    return d.replace(tzinfo=_tz.utc) if d.tzinfo is None else d.astimezone(_tz.utc)


def _dmy_hm(t):
    try:
        d = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
        try:
            from zoneinfo import ZoneInfo
            d = d.astimezone(ZoneInfo("Asia/Dubai")) if d.tzinfo else d
        except Exception:
            pass
        return d.strftime("%d/%m/%Y %H:%M")
    except Exception:
        return str(t)[:16]


def _hist_state(db, b, user):
    """The Undo / Redo buttons: what each would do now, or why it cannot."""
    q = db.query(EstBillHist).filter(EstBillHist.bill_id == b.id, EstBillHist.user_id == user.id)
    u = q.filter(EstBillHist.state == "done").order_by(EstBillHist.id.desc()).first()
    r = q.filter(EstBillHist.state == "undone").order_by(EstBillHist.moved_at.desc(), EstBillHist.id.desc()).first()
    pg = {"cover": "Cover & details", "work": "Work done", "pay": "Payments received", "fees": "Authority fees", "sheets": "Sheets", "review": "Approve & send"}
    where = lambda h: (h.sheet if h.sheet else pg.get(h.page, ""))
    out = {"undo": None, "redo": None, "blocked": "", "takeback": None}
    if b.status == "Awaiting approval":
        # submitted, but nobody after the QS has signed yet: the QS (or an admin) takes it back to change or undo
        sg_ = {k: v for k, v in _signs(b).items() if isinstance(v, dict) and v.get("name")}
        prep = next(((k, v) for k, v in sg_.items() if v.get("step") == 0 and v.get("signed_at")), None)
        later = [v for v in sg_.values() if v.get("step", 0) > 0 and v.get("signed_at")]
        if later:
            v = max(later, key=lambda v: v.get("signed_ts") or v.get("signed_at") or "")
            out["blocked"] = f"{v.get('name')} has signed it - to change it, {v.get('name')} sends it back (Send back on the approval page)."
            return out
        if prep and (user.role == "admin" or same_person(user.full_name or "", prep[1].get("signed_by_name") or prep[1]["name"])
                     or same_person(user.full_name or "", prep[1]["name"])):
            out["takeback"] = {"key": prep[0], "name": prep[1]["name"]}
            out["blocked"] = "Submitted for approval - take it back to undo (nobody has checked it yet)."
            if u:
                out["undo"] = {"id": u.id, "label": u.label, "where": where(u), "takeback": True}
            return out
    if b.status not in ("Draft", RETURNED):
        out["blocked"] = f"This bill is {b.status} - nothing can be undone."
        return out
    if not _may_edit(b, user):
        out["blocked"] = "Returned to the person who prepared it - only they can change it."
        return out
    sg = _signed_at(b)
    if u:
        if sg and _as_utc(u.created_at) < _as_utc(sg[0]):
            out["blocked"] = f"Can't undo - bill was signed by {sg[1]} on {_dmy_hm(sg[0])}."
        else:
            out["undo"] = {"id": u.id, "label": u.label, "where": where(u)}
    if r:
        out["redo"] = {"id": r.id, "label": r.label, "where": where(r)}
    return out


@router.get("/store/est/ipa/bill/{bid}/history")
def bill_history(bid: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    return _hist_state(db, _get(db, EstBill, bid), user)


@router.post("/store/est/ipa/bill/{bid}/undo")
def bill_undo(bid: int, payload: dict = Body(default={}), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Undo ({"redo": true} = redo) this person's last change on this bill - only the cells it changed; the bill's
    totals worked out again. Signatures are never touched; never past a signing; Draft bills only."""
    b = _get(db, EstBill, bid)
    _guard(b, user)
    redo = bool(payload.get("redo"))
    st = _hist_state(db, b, user)
    if st.get("takeback") and not redo:
        if not st.get("undo"):
            raise HTTPException(400, "Nothing to undo.")
        if not payload.get("takeback"):
            raise HTTPException(409, f"This bill is waiting for approval. Take it back to undo? Your signature comes off - sign again when it is right.")
        _sign(bid, {"key": st["takeback"]["key"], "undo": True}, db, user)   # back to Draft; the checker is no longer told
        db.refresh(b)
        st = _hist_state(db, b, user)
    if st["blocked"] and not redo:
        raise HTTPException(400, st["blocked"])
    if b.status not in ("Draft", RETURNED):
        raise HTTPException(400, f"This bill is {b.status} - nothing can be undone.")
    pick = st["redo"] if redo else st["undo"]
    if not pick:
        raise HTTPException(400, "Nothing to redo." if redo else "Nothing to undo.")
    h = db.get(EstBillHist, pick["id"])
    d = _diff(json.loads(h.before or "{}"), json.loads(h.after or "{}"))
    # someone else changed the same cells since: ask first
    later = db.query(EstBillHist).filter(EstBillHist.bill_id == b.id, EstBillHist.id > h.id, EstBillHist.user_id != user.id, EstBillHist.state == "done").all()
    clash = [x for x in later if set(_diff(json.loads(x.before or "{}"), json.loads(x.after or "{}"))) & set(d)]
    if clash and not payload.get("force"):
        who = db.get(models.User, clash[-1].user_id)
        raise HTTPException(409, f"{(who.full_name or who.username) if who else 'Someone'} changed this after you. {'Redo' if redo else 'Undo'} anyway?")
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _apply(_inputs(b), d, 1 if redo else 0)
    if fees_held(_inputs(b)) != fees_held(inputs) and _later_bill(db, b):
        raise HTTPException(400, HELD_LATER_MSG)
    model = _bill_model(fmt, inputs)
    inputs, values = _calc(model, inputs)
    _undo_skip()
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    h.state = "done" if redo else "undone"
    from datetime import timezone as _tz
    h.moved_at = datetime.now(_tz.utc)                 # to the microsecond: redo takes the last one undone
    db.commit()
    p = db.get(E.EstProject, b.project_id)
    E.M.log_action(db, user.id, "est_bill_redo" if redo else "est_bill_undo",
                   f"{p.code if p else ''} bill {b.label or b.seq}: {'redone' if redo else 'undone'} - {h.label}{(' (' + (h.sheet or h.page) + ')') if (h.sheet or h.page) else ''}")
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    out = _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))
    out["undone"] = {"label": h.label, "page": h.page, "sheet": h.sheet, "cell": h.cell, "redo": redo}
    out["hist"] = _hist_state(db, b, user)
    return out


def _inputs(b):
    try:
        return json.loads(b.inputs or "{}")
    except ValueError:
        return {}


def _get(db, model, i):
    x = db.query(model).get(i)
    if not x:
        raise HTTPException(404, "That bill is not there any more." if model is EstBill else "That format is not there any more.")
    return x


def _date_of(v):
    if isinstance(v, (int, float)) and 20000 < v < 80000:
        return (BE.EPOCH.date() + __import__("datetime").timedelta(days=int(v)))
    if isinstance(v, str):
        m = re.match(r"^\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\s*$", v)
        if m:
            d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                return date(y + 2000 if y < 100 else y, mo, d)
            except ValueError:
                return None
    return None


def _facts(model, values):
    """Bill no., issue date, total due and work done to date, read from the worked-out sheets."""
    mp = model.get("map", {})
    g = lambda ref: values.get(ref["sheet"], {}).get(f"{ref['r']},{ref['c']}") if ref else None
    bno = g(mp.get("bill_no"))
    label = BE.general(bno) if bno is not None else ""
    total = g(mp.get("total_due"))
    work = 0.0
    for t in mp.get("progress", []):
        pass
    return {"label": label, "issue_date": _date_of(g(mp.get("issue_date"))), "total_due": float(total) if isinstance(total, (int, float)) else 0.0}


def _progress(model, values, inputs):
    """The lines staff update each month, sheet by sheet: description, amount, Previous %, Total %, this month."""
    out = []
    for t in model.get("map", {}).get("progress", []):
        sh = t["sheet"]
        vals = values.get(sh, {})
        lines = []
        for ln in t["lines"]:
            r = ln["r"]
            amt = vals.get(f"{r},{t['amount_c']}") if t.get("amount_c") else None
            prev = vals.get(f"{r},{t['prev_c']}")
            tot = vals.get(f"{r},{t['tot_c']}")
            how = ln.get("how", "tot" if ln["typed_total"] else None)
            cur = vals.get(f"{r},{t['cur_c']}") if t.get("cur_c") else None
            tx = lambda c, dflt: (BE.general(vals.get(f"{r},{c}")).strip() if vals.get(f"{r},{c}") not in (None, "") else "") if c else dflt
            lines.append({"r": r, "item": tx(t.get("item_c"), ln["item"]), "desc": tx(t.get("desc_c"), ln["desc"])[:300] or ln["desc"] if t.get("desc_c") else ln["desc"],
                          "unit": tx(t.get("unit_c"), ln.get("unit", "")),
                          "amount": amt if isinstance(amt, (int, float)) else None, "amount_text": amt if isinstance(amt, str) else "",
                          "prev": prev if isinstance(prev, (int, float)) else None, "total": tot if isinstance(tot, (int, float)) else None,
                          "cur": cur if isinstance(cur, (int, float)) else None,
                          "tot_key": f"{r},{t['tot_c']}", "prev_key": f"{r},{t['prev_c']}", "cur_key": f"{r},{t['cur_c']}" if t.get("cur_c") else None,
                          "how": how, "follows": ln.get("follows", ""),
                          "tot_typed": how == "tot", "prev_typed": ln["typed_prev"],
                          "changed": isinstance(tot, (int, float)) and isinstance(prev, (int, float)) and abs(tot - prev) > 1e-9})
        sd = next((x for x in model["sheets"] if x["name"] == sh), None)
        vis = sd["visible"] if sd else True
        # a line of the file emptied and hidden on the bill (a page copied from V03 for V05: V03's own lines, 19/12/2026)
        # is no line any more - not listed, not counted
        _hid = set(int(x) for x in (inputs.get(sh) or {}).get("_hide") or []) | set((sd or {}).get("hidden_rows") or [])
        _blank = lambda r, c: not c or vals.get(f"{r},{c}") in (None, "")
        lines = [ln for ln in lines if not (ln["r"] in _hid and ln["amount"] in (None, 0) and _blank(ln["r"], t.get("desc_c"))
                                            and _blank(ln["r"], t.get("item_c")) and not ln["prev"] and not ln["total"])]
        added = BE.added_rows(inputs, sh)
        inp = inputs.get(sh) or {}
        if sd:
            for ln in lines:
                ln["fields"] = _line_fields(model, sd, t, ln["r"], vals, inputs)
                a = added.get(ln["r"])
                ln["added"] = bool(a)
                ln["can_remove"] = bool(a) and not (ln["prev"] or 0)        # never billed: may be taken out again
        hds = _heads(model, sd, t, vals, inputs, added) if sd else []
        import est_vobill as _VI
        _VI.flags(inputs, sh, lines, t)                  # a VO's lines: Awaiting approval / Absorbed / Omitted (04/12/2026)
        if sd:
            _parts(sd, t, lines, hds, vals)
        out.append({"sheet": sh, "lines": lines, "hidden": not vis, "heads": hds, "totals": _sub_totals(sd, t, lines, hds, vals, inputs.get(sh) or {}) if sd else [],
                    "editable": bool(sd) and bool(t.get("item_c") or t.get("desc_c")), "final": _final_row(sd, t, lines, vals) if sd else None})
    out.sort(key=lambda t: t["hidden"])                  # sheets the consultant hid (not printed) go last
    return out


_SUBTOT = re.compile(r"^\s*(sub\s*-?\s*)?total\b", re.I)


def _sub_totals(s, t, lines, heads, vals, inp=None):
    """A total row among the lines (TOTAL - VARIATION ORDER - 05 under its items, 19/12/2026): shown on Work done in
    its place, read only - [{"r", "label", "amount", "prev", "now", "todate"}]. Never a line: it has no %, and the
    section is counted from the lines, so it is never counted twice."""
    if not lines:
        return []
    taken = {ln["r"] for ln in lines} | {h["r"] for h in heads}
    lo, hi = min(ln["r"] for ln in lines), max(ln["r"] for ln in lines) + 1
    dc, ac, tc = t.get("desc_c"), t.get("amount_c"), t["tot_c"]
    if not (dc and ac):
        return []
    num = lambda r, c: (lambda x: float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None)(vals.get(f"{r},{c}"))
    out = []
    for r in range(lo, hi + 1):
        if r in taken or f"{r},{dc}" not in (inp or {}):
            continue                                      # only a total put in on the bill - never the file's own
                                                          # "TOTAL FOR SITE WORKS" under each item (913, 19/12/2026)
        d = vals.get(f"{r},{dc}")
        if not (isinstance(d, str) and _SUBTOT.match(d)) or _FINAL.search(d) or num(r, ac) is None:
            continue
        if re.search(r"carried|collection|brought", d, re.I):
            continue                                      # a page's "TOTAL CARRIED TO COLLECTION": not a section's total
        # only a total of the lines above it (since the last heading / total): never a total of something else
        # (from any heading above - VO-05's total takes in the lines under its sub-headings too)
        floor = max([x["r"] for x in out] + [lo - 1])
        starts = sorted({h["r"] for h in heads if floor <= h["r"] < r} | {floor}, reverse=True)
        if not any([ln for ln in lines if st < ln["r"] < r] and abs(sum(num(ln["r"], ac) or 0.0 for ln in lines if st < ln["r"] < r) - num(r, ac)) <= 0.01
                   for st in starts):
            continue
        out.append({"r": r, "label": d.strip()[:120], "amount": num(r, ac), "prev": num(r, tc + 1), "now": num(r, tc + 2), "todate": num(r, tc + 3)})
    return out


_FINAL = re.compile(r"grand\s*total|net\s*total|total\s+(after|less)\s+discount|net\s+(amount|value)|total\s+net", re.I)


def _final_row(s, t, lines, vals):
    """The sheet's own last total after a discount (V03: Total 652,950.77, Discount (27,950.77), GRAND TOTAL 625,000.00):
    {"r", "label", "value", "prev", "now", "todate"} - the section is counted at that figure, not the lines added up
    (7 Nov 2026). None when the sheet has no such row."""
    if not lines:
        return None
    last = max(ln["r"] for ln in lines)
    ac = t.get("amount_c")
    if not ac:
        return None
    hit = None
    for r in range(last + 1, min(last + 15, s.get("maxr", last) + 1)):
        words = " ".join(str(vals.get(f"{r},{c}", (s["cells"].get(f"{r},{c}") or {}).get("v")) or "") for c in range(1, ac))
        if _FINAL.search(words):
            v = vals.get(f"{r},{ac}")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                hit = (r, words.strip())
    if not hit:
        return None
    r, label = hit
    num = lambda c: (lambda x: float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None)(vals.get(f"{r},{c}"))
    tc = t["tot_c"]
    # the amounts done: the three columns after Total % (Previous / Current / Total work done), as the sheet has them
    prev, now, todate = num(tc + 1), num(tc + 2), num(tc + 3)
    return {"r": r, "label": label[:40], "value": num(ac), "prev": prev, "now": now, "todate": todate}


def _parts(s, t, lines, heads, vals):
    """The break-up the consultant lists under a lump-sum line without pricing it (SITE WORKS 287,497 = 1 Clearance
    of site, 2 Density test, ... 9 Filling): the unpriced rows after the line, up to the next line, heading or the
    section's TOTAL. Shown only, never billed: ln["parts"] = [{"item", "desc", "sub"}]."""
    ic, dc = t.get("item_c"), t.get("desc_c")
    if not dc:
        return
    taken = {ln["r"] for ln in lines} | {h["r"] for h in heads}
    ends = sorted(taken)
    for ln in lines:
        nxt = next((r for r in ends if r > ln["r"]), (t.get("last_r") or s.get("maxr") or ln["r"]) + 1)
        parts = []
        for r in range(ln["r"] + 1, min(nxt, ln["r"] + 80)):
            it = vals.get(f"{r},{ic}") if ic and ic != dc else None
            it = BE.general(it).strip() if it not in (None, "") else ""
            ds = vals.get(f"{r},{dc}")
            ds = BE.general(ds).strip() if ds not in (None, "") else ""
            if not (it or ds):
                continue
            both = f"{it} {ds}"
            if re.search(r"\b(total|carried|brought\s+forward|collection|sub\s*-?\s*total)\b", both, re.I):
                break                                     # the section's total: the break-up ends there
            if re.search(r"cont'?d|\(cont|continued", both, re.I):
                continue                                  # a page's repeated title
            if not ds:
                ds, it = it, ""
            parts.append({"item": it, "desc": ds[:400], "sub": not it and ds.upper() == ds and len(ds) <= 80})
        ln["parts"] = parts


def _head_text(s, t, c):
    return " ".join(filter(None, [BE._text(s, t["head_row"], c), BE._text(s, t["head_row"] + 1, c)])).replace("\n", " ").strip()


def _nice_head(h):
    """RATE (AED) -> Rate (AED), QTY stays QTY: a column heading as a form label."""
    return " ".join(w if (w.startswith("(") or (len(w) <= 3 and w.isupper())) else w.capitalize() for w in (h or "").split())


def _line_fields(model, s, t, r, vals, inputs):
    """What can be typed about a line itself: item, description, unit and its amount - or, where the amount is
    worked out (QTY x RATE), the figures it is worked out from. [{"f", "k", "label", "value", "num", "edit"}]."""
    out = []
    def add(f, c, label, num):
        if not c:
            return
        k = f"{r},{c}"
        v = vals.get(k)
        out.append({"f": f, "k": k, "label": label, "value": v if v is not None else "", "num": num,
                    "edit": BR.editable(model, s, k, inputs)})
    add("item", t.get("item_c"), "Item / ref.", False)
    if t.get("desc_c") and t.get("desc_c") != t.get("item_c"):
        add("desc", t["desc_c"], "Description", False)
    add("unit", t.get("unit_c"), "Unit", False)
    ac = t.get("amount_c")
    if ac:
        k = f"{r},{ac}"
        if BR.editable(model, s, k, inputs):
            add("amount", ac, "Amount", True)
        else:                                           # worked out: the figures on the same line it comes from
            cell = s["cells"].get(k) or {}
            f = (inputs.get(s["name"]) or {}).get(k)
            f = f[1:] if isinstance(f, str) and f.startswith("=") else cell.get("f", "")
            cols = []
            for m in BE.REF_RE.finditer(f or ""):
                if not m.group(1) and int(m.group(5)) == r:
                    c = BE.column_index_from_string(m.group(3))
                    if c not in cols and c != ac:
                        cols.append(c)
            for c in sorted(cols):
                add(f"c{c}", c, _nice_head(_head_text(s, t, c)) or BE.get_column_letter(c), True)
            add("amount", ac, "Amount", True)
    return out


def _heads(model, s, t, vals, inputs, added):
    """The heading over each run of lines (3.1.1 Concrete (PCC/Blinding C20), Back Fill (with excavated soil)) and
    the sections put in on the bill. Only the nearest real heading above a run of lines: never the column headings
    and title the sheet repeats on every printed page, an item priced as "Included", or a specification paragraph."""
    if not t["lines"]:
        return []
    line_rows = sorted(ln["r"] for ln in t["lines"])
    mine = set(int(x) for x in ((inputs.get(s["name"]) or {}).get("_heads") or []))
    ic, dc, ac, uc = t.get("item_c"), t.get("desc_c"), t.get("amount_c"), t.get("unit_c")
    styles = model.get("styles") or []
    norm = lambda x: re.sub(r"[^a-z0-9]+", "", str(x or "").lower())
    # what the sheet prints at the top of each page: its title rows and column headings
    top = set()
    for r in range(1, t["head_row"] + 3):
        for c in range(1, (t.get("last_c") or s["maxc"]) + 1):
            v = (s["cells"].get(f"{r},{c}") or {}).get("v")
            if isinstance(v, str) and v.strip():
                top.add(norm(v))
    top.discard("")

    def head(r):
        if r in mine:
            return True
        cell = lambda c: (s["cells"].get(f"{r},{c}") or {}) if c else {}
        g = lambda c: vals.get(f"{r},{c}") if c else None
        item, desc = g(ic), g(dc)
        item = BE.general(item).strip() if item not in (None, "") else ""
        desc = desc.strip() if isinstance(desc, str) else ""
        if not (item or desc) or len(desc) > 120:
            return False
        if g(ac) not in (None, "") or (uc and g(uc) not in (None, "")):
            return False                                  # an item with a quantity or "Included": not a heading
        if "f" in cell(dc) or "f" in cell(ic) or re.search(r"cont'?d|continued", desc, re.I):
            return False                                  # the page title repeated: =$C$6&" (CONT'D)"
        if norm(desc) in top or norm(item) in top:
            return False                                  # the column headings repeated on the page
        if re.search(r"\b(total|carried|brought\s+forward|collection|sub\s*-?\s*total)\b", desc, re.I):
            return False
        st = cell(dc).get("s")
        bold = isinstance(st, int) and st < len(styles) and (styles[st] or {}).get("b")
        return bool(item) or bool(bold) or len(desc) <= 60
    out, prev = [], (t.get("start") or t["head_row"] + 1) - 1
    for lr in line_rows + [max(line_rows + list(mine)) + 1]:
        gap = [r for r in range(prev + 1, lr) if r not in line_rows]
        mine_here = [r for r in gap if r in mine]
        near = next((r for r in reversed(gap) if r not in mine and head(r)), None) if lr <= line_rows[-1] else None
        for r in sorted(set(mine_here + ([near] if near else []))):
            g = lambda c: vals.get(f"{r},{c}") if c else None
            it = g(ic); it = BE.general(it).strip() if it not in (None, "") else ""
            ds = g(dc); ds = ds.strip() if isinstance(ds, str) else ""
            out.append({"r": r, "item": it, "desc": ds, "added": r in mine, "can_remove": bool(added.get(r)),
                        "fields": [x for x in _line_fields(model, s, t, r, vals, inputs) if x["f"] in ("item", "desc")]})
        prev = lr
    return out


def _payments(model, values, inputs):
    mp = model.get("map", {})
    out = []
    for p in mp.get("payments", []):
        sh, cols = p["sheet"], p["cols"]
        vals = values.get(sh, {})
        s = next(x for x in model["sheets"] if x["name"] == sh)
        rows = []
        pend = set(BE.pending_rows(model, inputs).get(sh, []))
        for r in range(p["head_row"] + 1, p["total_row"]):
            row = {"r": r, "pending": r in pend}
            for k, c in cols.items():
                key = f"{r},{c}"
                raw = inputs.get(sh, {}).get(key)
                cell = s["cells"].get(key) or {}
                if raw is None:
                    raw = cell.get("v") if "v" in cell else (("=" + cell["f"]) if "f" in cell else None)
                row[k] = {"key": key, "value": vals.get(key), "raw": raw, "nf": model["styles"][cell.get("s", 0)].get("nf", "General")}
            rows.append(row)
        total = vals.get(f"{p['total_row']},{cols['amount']}")
        out.append({"sheet": sh, "cols": list(cols.keys()), "rows": rows, "total": total if isinstance(total, (int, float)) else None})
    return out


# ---- authority fees of a bill still Pending, carried onto this bill (10 Nov 2026) ----------------------------------
# A row of the previous payments marked Pending: that earlier bill's "Payment paid to Authorities" (its Appendix B
# total) is claimed again on this bill, as its own read-only line "Carried from Payment Application No 8 (Pending)".
# Only the fees - nothing else of that bill. Marked Received: the line comes off. A fee carried on a bill already
# submitted is never carried again. Each bill keeps what it carried in its inputs (fees sheet, "_carry").
CARRY_RE = re.compile(r"^\s*Carried from\s+(.+?)\s*\(Pending\)", re.I)
OPEN_STATUS = ("Draft", "Returned to Prepared by")
_FEES_CACHE = {}


def _fees_total_of(db, bill):
    """An earlier bill's Appendix B total (paid to authorities in that bill)."""
    key = (bill.id, str(bill.updated_at), bill.inputs and len(bill.inputs))
    if key in _FEES_CACHE:
        return _FEES_CACHE[key]
    tot = 0.0
    try:
        fmt = db.get(EstBillFormat, bill.format_id)
        inp = _inputs(bill)
        model = _bill_model(fmt, inp)
        if (bill.status or "Draft") in OPEN_STATUS:
            inp, values = _calc(model, inp)
        else:
            values = BE.calculate(model, inp)             # a bill sent: its figures as it went out
        for t in model.get("map", {}).get("fees", []):
            v = values.get(t["sheet"], {}).get(f"{t['total_row']},{t['cols']['amount']}")
            tot += v if isinstance(v, (int, float)) else 0
    except Exception:
        tot = 0.0
    _FEES_CACHE[key] = round(tot, 2)
    if len(_FEES_CACHE) > 200:
        _FEES_CACHE.pop(next(iter(_FEES_CACHE)))
    return _FEES_CACHE[key]


def _carry_of(bill):
    out = []
    for sh, inp in _inputs(bill).items():
        if isinstance(inp, dict):
            out += [x for x in (inp.get("_carry") or []) if isinstance(x, dict)]
    return out


def _own_fee_lines(db, bill):
    """The authority fees ENTERED in a bill - its own lines under its heading, never lines it carried itself
    (21/12/2026, 912: a fee carried from IPA 08 was carried again by IPA 9, 10 and 11). [{"desc", "ref", "amount"}]"""
    key = ("own", bill.id, str(bill.updated_at), bill.inputs and len(bill.inputs))
    if key in _FEES_CACHE:
        return _FEES_CACHE[key]
    out = []
    try:
        fmt = db.get(EstBillFormat, bill.format_id)
        inp = _inputs(bill)
        model = _bill_model(fmt, inp)
        if (bill.status or "Draft") in OPEN_STATUS:
            inp, values = _calc(model, inp)
        else:
            values = BE.calculate(model, inp)             # a bill sent: its figures as it went out
        for t in model.get("map", {}).get("fees", []):
            sh, cols = t["sheet"], t["cols"]
            v = values.get(sh, {})
            for r, k in BE.fee_bill_rows(model, inp, t):
                if k != "line":
                    continue
                d = " ".join(str(v.get(f"{r},{cols['desc']}") or "").split())
                a = v.get(f"{r},{cols['amount']}")
                if CARRY_RE.match(d) or not isinstance(a, (int, float)) or not a:
                    continue
                ref = " ".join(str(v.get(f"{r},{cols['ref']}") or "").split()) if cols.get("ref") else ""
                out.append({"desc": d, "ref": ref, "amount": round(float(a), 2)})
    except Exception:
        out = []
    _FEES_CACHE[key] = out
    if len(_FEES_CACHE) > 200:
        _FEES_CACHE.pop(next(iter(_FEES_CACHE)))
    return out


def _bill_tag(n):
    return f"IPA {int(n):02d}"


def _carry_key(c):
    return (str(c.get("from")), (c.get("ref") or c.get("desc") or "").strip().upper())


def _carry_wanted(db, b, model, inputs, values):
    """The fees to carry onto this bill: for every earlier bill still Pending on its payments list, the fees ENTERED
    in that bill (never ones it carried itself), one line each, named after that bill - each claimed once: not when a
    bill already sent carried it, nor when another bill being made carries it now (21/12/2026)."""
    pend = BE.pending_rows(model, inputs)
    if not pend:
        return []
    q = db.query(EstBill).filter(EstBill.project_id == b.project_id, EstBill.id != (b.id or 0))
    if b.contract_id:
        q = q.filter(EstBill.contract_id == b.contract_id)
    others = q.all()
    carries = [(o, _carry_of(o)) for o in others]         # read once
    sent = {_carry_key(c) for o, cs in carries if (o.status or "Draft") not in OPEN_STATUS for c in cs}
    sent_src = {str(c.get("from")) for o, cs in carries if (o.status or "Draft") not in OPEN_STATUS for c in cs if not (c.get("ref") or c.get("desc"))}
    open_now = {_carry_key(c) for o, cs in carries if (o.status or "Draft") in OPEN_STATUS for c in cs if (c.get("ref") or c.get("desc"))}
    # an invoice already claimed anywhere else - carried on another bill, or typed on this one - is never carried again
    refs_taken = {str(c.get("ref") or "").strip().upper() for o, cs in carries for c in cs if (c.get("ref") or "").strip()}
    for t in model.get("map", {}).get("fees", []):
        cols = t["cols"]
        if not cols.get("ref"):
            continue
        for r, k in BE.fee_bill_rows(model, inputs, t):
            d = str(values.get(t["sheet"], {}).get(f"{r},{cols['desc']}") or "")
            ref = " ".join(str(values.get(t["sheet"], {}).get(f"{r},{cols['ref']}") or "").split()).upper()
            if k == "line" and ref and not CARRY_RE.match(d):
                refs_taken.add(ref)
    want = []
    for p in model.get("map", {}).get("payments", []):
        dc = p["cols"].get("desc")
        for r in pend.get(p["sheet"], []):
            label = values.get(p["sheet"], {}).get(f"{r},{dc}") if dc else None
            label = " ".join(str(label or "").split())
            nums = re.findall(r"\d+", label)
            if not nums:
                continue
            n = int(nums[-1])
            cand = [o for o in others if (str(o.label or "").strip() == str(n) or o.seq == n) and (not b.seq or (o.seq or 0) < b.seq)]
            x = next((o for o in cand if str(o.label or "").strip() == str(n)), cand[0] if cand else None)
            if x:
                src, lines = x.id, _own_fee_lines(db, x)
            else:                                       # a bill from before the app: its lines under "IPA 08" on this Appendix B
                src, lines = f"sheet:{n}", _fees_lines_in_sheet(model, values, inputs, n)
            if str(src) in sent_src:
                continue                                # carried as one sum on a bill already sent (before 21/12/2026)
            for ln in lines:
                c = {"from": src, "label": _bill_tag(n), "desc": ln["desc"], "ref": ln["ref"], "amount": ln["amount"]}
                if _carry_key(c) in sent or _carry_key(c) in open_now or (c["ref"] and c["ref"].strip().upper() in refs_taken):
                    continue                            # claimed already - never twice
                want.append(c)
    return want


def _fees_lines_in_sheet(model, values, inputs, n):
    """An earlier bill's authority fees as its lines stand on this bill's Appendix B: the lines under its heading
    ("IPA 08", "IPA 8", "Bill 8") down to the next heading - carried lines left out. [{"desc", "ref", "amount"}]"""
    out = []
    for t in model.get("map", {}).get("fees", []):
        sh, cols = t["sheet"], t["cols"]
        vals = values.get(sh, {})
        inside = False
        for r in range(t["head_row"] + 1, t["total_row"]):
            d = vals.get(f"{r},{cols['desc']}")
            a = vals.get(f"{r},{cols['amount']}")
            if isinstance(d, str) and re.match(r"^\s*(ipa|bill|interim|payment (application|certificate))\b", d, re.I) and a in (None, "", 0):
                m = re.search(r"(\d+)\s*$", d.strip())
                inside = bool(m and int(m.group(1)) == n)
                continue
            if inside and isinstance(a, (int, float)) and a and not (isinstance(d, str) and CARRY_RE.match(d)):
                ref = " ".join(str(vals.get(f"{r},{cols['ref']}") or "").split()) if cols.get("ref") else ""
                out.append({"desc": " ".join(str(d or "").split()), "ref": ref, "amount": round(float(a), 2)})
    return out


def _fees_in_sheet(model, values, inputs, n):
    return round(sum(x["amount"] for x in _fees_lines_in_sheet(model, values, inputs, n)), 2)


def _bill_by_no(bills, n):
    """The bill numbered n, whatever its label says ("8", "08", "IPA 08") - else the n-th bill."""
    num = lambda o: (lambda f: int(f[-1]) if f else None)(re.findall(r"\d+", str(o.label or "")))
    return next((o for o in bills if num(o) == n), None) or next((o for o in bills if o.seq == n), None)


def _project_bills(db, b):
    q = db.query(EstBill).filter(EstBill.project_id == b.project_id)
    if b.contract_id:
        q = q.filter(EstBill.contract_id == b.contract_id)
    return q.all()


def _carry_origin(db, b, n, bills=None):
    """Where a carried fee really came from: bill n, or - when bill n entered no fee itself and only carried one -
    the bill it carried from, and so on back (912: IPA 11 <- 10 <- 09 <- 08). Returns the bill's label or None."""
    bills = bills if bills is not None else _project_bills(db, b)
    by_id = {x.id: x for x in bills}
    x, seen = _bill_by_no(bills, n), set()
    while x is not None and x.id not in seen:
        seen.add(x.id)
        if _own_fee_lines(db, x):
            return str(x.label or "").strip()
        src = next((c.get("from") for c in _carry_of(x) if isinstance(c.get("from"), int)), None)
        if src is None:
            return str(x.label or "").strip()
        x = by_id.get(src)
    return None


def _mark_carried_copies(db, b, out):
    """In "Claimed in earlier bills": a carried line is a copy of another bill's fee, not a fee of its own - said so,
    with the bill it really came from (21/12/2026)."""
    bills = None
    for t in out.get("fees") or []:
        for e in t.get("earlier") or []:
            d = str(e.get("desc") or "")
            m = CARRY_RE.match(d)
            if not m:
                continue
            nums = re.findall(r"\d+", m.group(1))
            bills = bills if bills is not None else _project_bills(db, b)      # loaded once
            org = _carry_origin(db, b, int(nums[-1]), bills) if nums else None
            org = re.findall(r"\d+", org)[-1] if org and re.findall(r"\d+", org) else org
            e["note"] = f"carried copy of {_bill_tag(org) if org and org.isdigit() else (org or 'an earlier')} fee - not a new fee"
    return out


def _carry_text(w):
    return f"Carried from {w['label']} (Pending)" + (f" - {w['desc']}" if w.get("desc") else "")


def mark_unpaid_pending(model, inputs):
    """On a new bill: every earlier bill on the previous-payments list that names a bill no. but has no money and no
    Received date yet is marked Pending - it is left out of what was paid (so it is billed again in full, with its
    VAT) and its authority fees are carried. Lines with an amount or a date are left as they are."""
    values = BE.calculate(model, inputs)
    bn = model.get("map", {}).get("bill_no")
    cur = BE.strip_rev(BE.general(values.get(bn["sheet"], {}).get(f"{bn['r']},{bn['c']}"))) if bn else ""
    cur = int(cur) if re.fullmatch(r"\d+", cur or "") else None
    if cur is None:
        return inputs                                     # without this bill's no. the earlier bills cannot be told apart
    for p in model.get("map", {}).get("payments", []):
        sh, cols = p["sheet"], p["cols"]
        if not (cols.get("received") and cols.get("desc")):
            continue
        s = next((x for x in model["sheets"] if x["name"] == sh), None)
        if not s:
            continue
        inp = inputs.setdefault(sh, {})
        for r in range(p["head_row"] + 1, p["total_row"]):
            d = values.get(sh, {}).get(f"{r},{cols['desc']}")
            if not (isinstance(d, str) and re.search(r"(payment|ipa|ipc|bill|certificate|application)", d, re.I) and BE.bill_num_match(BE.strip_rev(d))):
                continue
            if re.search(r"advance", d, re.I) or int(BE.bill_num_match(BE.strip_rev(d)).group(0)) >= cur:
                continue                                  # only bills before this one (not the spare lines for later ones)
            a = values.get(sh, {}).get(f"{r},{cols['amount']}")
            rk = f"{r},{cols['received']}"
            rv = inp[rk] if rk in inp else (s["cells"].get(rk) or {}).get("v")
            if a in (None, "", 0) and rv in (None, ""):
                inp[rk] = "Pending"
    return inputs


def _refresh_carry(db, b, fmt, inputs):
    """A bill still being made (Draft / returned) is opened: the authority fees of the bills still Pending are
    brought up to date at once - not only at the next change typed (10 Nov 2026). Not an undo step."""
    if (b.status or "Draft") not in OPEN_STATUS:
        return inputs
    try:
        before = json.dumps(inputs, sort_keys=True)
        new = _sync_carry(db, b, fmt, json.loads(before))
        new = BE.with_pay_numbers(_bill_model(fmt, new), new)   # a line without its Sl No is numbered on opening too
        carried = json.dumps(new, sort_keys=True) != before
        new = BE.with_fee_numbers(_bill_model(fmt, new), new)   # numbered first, then the empty fee lines off (28/11/2026)
        new = _drop_blank_fees(_bill_model(fmt, new), new)
        new = _print_ready(_bill_model(fmt, new), new)
        new = BE.without_contract_value(_bill_model(fmt, new), new)   # page 1 without "Revised Contract Value" (30/11/2026)
        import est_vobill as _VI
        new, vo_notes = _VI.approve_refresh(db, b, fmt, new)          # a VO approved since it went in: its amounts count
        if json.dumps(new, sort_keys=True) == before:
            return inputs
        model = _bill_model(fmt, new)
        new, values = _calc(model, new)
        _undo_skip()
        b.inputs = json.dumps(new)
        _save_totals(b, model, values)
        db.commit()
        for n_ in vo_notes:
            E.M.log_action(db, None, "est_bill_vo", f"bill #{b.id} {b.label}: {n_}")
        if carried:
            E.M.log_action(db, None, "est_bill_carry", f"bill #{b.id} {b.label}: authority fees of the Pending bills brought onto Appendix B - total due {b.total_due:,.2f}")
        return new
    except Exception:
        import logging
        logging.getLogger("est_bills").exception("bill %s: carried fees on opening", b.id)
        db.rollback()
        return inputs


def _sync_carry(db, b, fmt, inputs):
    """This bill's carried lines on Appendix B made to match the Pending rows: lines put in above the total, or taken
    out again. Returns the inputs (changed or not)."""
    model = _bill_model(fmt, inputs)
    fees = model.get("map", {}).get("fees") or []
    if not fees:
        return inputs
    t = fees[0]; sh = t["sheet"]; cols = t["cols"]
    if not BE.pending_rows(model, inputs) and not ((inputs.get(sh) or {}).get("_carry")):
        return inputs
    values = BE.calculate(model, inputs)
    want = _carry_wanted(db, b, model, inputs, values)
    tab = next((x for x in _fees(model, values, inputs) if x["sheet"] == sh), None)
    cur = [x["r"] for x in (tab["rows"] if tab else []) if x.get("carry")]
    if [(w["amount"], w.get("ref"), w.get("desc")) for w in want] == [(w.get("amount"), w.get("ref"), w.get("desc")) for w in ((inputs.get(sh) or {}).get("_carry") or [])] and len(cur) == len(want):
        ok = all(" ".join(str((inputs.get(sh) or {}).get(f"{r},{cols['desc']}") or "").split()) == " ".join(_carry_text(w).split()) for r, w in zip(cur, want))
        if ok:
            return inputs
    # fewer wanted: the extra lines come out (bottom first)
    for r in sorted(cur[len(want):], reverse=True):
        nx = BE.drop_added(inputs, sh, r)
        if nx is None:                                  # not a row put in by the app: just emptied
            for c in cols.values():
                (inputs.get(sh) or {}).pop(f"{r},{c}", None)
        else:
            inputs = nx
    cur = cur[:len(want)]
    # more wanted: a line put in just above the total, like the line above it
    while len(cur) < len(want):
        model = _bill_model(fmt, inputs)
        t = next(x for x in model["map"]["fees"] if x["sheet"] == sh)
        at = t["total_row"]
        moved = BE.shift_inputs(inputs.get(sh) or {}, sh, at, 1)
        moved.setdefault("_rows", []).append([at, 1, [at - 1], {"kind": "line", "carry": True}])
        tr, ac = at + 1, t["cols"]["amount"]
        k = f"{tr},{ac}"
        if isinstance(moved.get(k), str) and moved[k].upper().startswith("=SUM("):
            m_ = re.match(r"=SUM\(([A-Z]+)(\d+):([A-Z]+)(\d+)\)$", moved[k], re.I)
            if m_ and int(m_.group(4)) == at - 1:
                moved[k] = f"=SUM({m_.group(1)}{m_.group(2)}:{m_.group(3)}{at})"
        inputs[sh] = moved
        cur.append(at)
    inp = inputs.setdefault(sh, {})
    for r, w in zip(cur, want):
        inp[f"{r},{cols['desc']}"] = _carry_text(w)
        if cols.get("ref"):
            inp[f"{r},{cols['ref']}"] = w.get("ref") or ""
        inp[f"{r},{cols['amount']}"] = w["amount"]
    if want:
        inp["_carry"] = want
    else:
        inp.pop("_carry", None)
    return inputs


def _cover(model, values):
    """The payment summary on the cover, as the consultant set it out: each line's words and amount, the total due
    and the amount in words - shown on the bill's first step."""
    mp = model.get("map", {})
    td = mp.get("total_due")
    if not td:
        return None
    s = next((x for x in model["sheets"] if x["name"] == td["sheet"]), None)
    if not s:
        return None
    vals = values.get(s["name"], {})
    g = lambda r, c: vals.get(f"{r},{c}") if f"{r},{c}" in vals else (s["cells"].get(f"{r},{c}") or {}).get("v")
    top = td["r"]
    for r in range(td["r"] - 1, max(1, td["r"] - 30), -1):
        if any(isinstance(g(r, c), str) and re.fullmatch(r"\s*description\s*", g(r, c), re.I) for c in range(1, td["c"])):
            top = r
            break
    rows = []
    for r in range(top + 1, td["r"] + 1):
        if r in set(s.get("hidden_rows") or []):
            continue
        texts = [g(r, c) for c in range(1, td["c"]) if isinstance(g(r, c), str) and g(r, c).strip()]
        amt = g(r, td["c"])
        if not texts and not isinstance(amt, (int, float)):
            continue
        rows.append({"label": texts[0].strip() if texts else "", "detail": BR.tidy_text(" ".join(t.strip() for t in texts[1:])) if len(texts) > 1 else "",
                     "amount": amt if isinstance(amt, (int, float)) else None, "total": r == td["r"]})
    words = ""
    for w in mp.get("words", []):
        x = values.get(w["sheet"], {}).get(f"{w['r']},{w['c']}")
        if isinstance(x, str):
            words = x.strip()
    # the cover's own facts: "Project", "Location", "Client" ... with the value beside or under the label
    facts = {}
    want = {"project": r"project(\s+name)?", "location": r"location|site", "client": r"client|employer", "consultant": r"consultant|engineer"}
    for r in range(1, top):
        for c in range(1, s["maxc"] + 1):
            x = g(r, c)
            if not isinstance(x, str):
                continue
            t = x.strip().rstrip(":").strip()
            for k, pat in want.items():
                if k in facts:
                    continue
                m = re.match(rf"^({pat})\s*:\s*(.+)$", t, re.I | re.S)
                if m:                                          # "PROJECT NAME: PROPOSED ..." in one cell
                    facts[k] = m.group(m.lastindex).strip(); continue
                if re.fullmatch(pat, t, re.I):
                    right = next((g(r, cc) for cc in range(c + 1, min(c + 6, s["maxc"] + 1)) if isinstance(g(r, cc), str) and g(r, cc).strip()), None)
                    below = next((g(rr, c) for rr in range(r + 1, min(r + 4, top)) if isinstance(g(rr, c), str) and g(rr, c).strip()), None)
                    # Client / Consultant are usually headings with the name under them; Project / Location have it beside
                    v = (below or right) if k in ("client", "consultant") else (right or below)
                    if v and not re.fullmatch(r"(client|consultant|contractor|project|location)\s*:?", v.strip(), re.I):
                        facts[k] = v.strip()
    if "project" not in facts:                          # a title line across the top with no label
        for r in range(1, min(top, 4)):
            for c in range(1, s["maxc"] + 1):
                x = g(r, c)
                if isinstance(x, str) and len(x.strip()) > 25 and not re.search(r"payment application|interim", x, re.I):
                    facts["project"] = x.strip(); break
            if "project" in facts:
                break
    return {"rows": rows, "words": words, "facts": facts}


def _key(name):
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _signs(b):
    try:
        return json.loads(b.signs or "{}") or {}
    except ValueError:
        return {}


def _sig_store(db):
    return {_key(x.name): x for x in db.query(EstSignature).all()}


def _groups(model):
    """Signing places grouped by the person the format names (the same person signs the cover and an appendix)."""
    out = {}
    for i, g in enumerate(model.get("map", {}).get("signs", [])):
        k = _key(g["name"]["orig"])
        x = out.setdefault(k, {"key": k, "orig": g["name"]["orig"], "orig_title": (g["title"] or {}).get("orig", ""), "places": [], "labels": []})
        x["places"].append(i)
        lab = g["label"] if g["label"].lower() != "signature" else "Signature"
        if lab not in x["labels"]:
            x["labels"].append(lab)
        x.setdefault("sheets", [])
        if g["sheet"] not in x["sheets"]:
            x["sheets"].append(g["sheet"])
    return list(out.values())


def _png_url(data):
    import base64 as _b
    return "data:image/png;base64," + _b.b64encode(data).decode() if data else ""


def signed_model(model, signs, store):
    """The format with this bill's signatures in place: a person's own signature where the format has one (or
    beside the name where it has none); a picture of someone no longer signing is taken off."""
    import copy, base64 as _b
    plan = sign_images(model, signs, store)
    if not plan:
        return model
    m = dict(model); m["sheets"] = list(model["sheets"])
    for si, sh in enumerate(m["sheets"]):
        mine = [p for p in plan if p["sheet"] == sh["name"]]
        if not mine:
            continue
        sh = dict(sh); ims = [dict(x) for x in sh.get("images", [])]
        drop = set()
        for p in mine:
            if p["img"] is not None:
                if p["png"] is None:
                    drop.add(p["img"])
                else:
                    base = {k: v for k, v in ims[p["img"]].items() if not (p.get("box") and k in ("c2", "r2", "dx2", "dy2"))}
                    box = {k: v for k, v in (p.get("box") or {}).items() if k in ("cx", "cy")}
                    base.pop("_stamp", None)
                    ims[p["img"]] = dict(base, data=_b.b64encode(p["png"]).decode(), ext="png", sig=True, **box)
            elif p["png"] is not None:
                ims.append(dict(p["place"], data=_b.b64encode(p["png"]).decode(), ext="png", sig=True))
        sh["images"] = [x for i, x in enumerate(ims) if i not in drop]
        m["sheets"][si] = sh
    return m


def sign_images(model, signs, store):
    """What changes on the pictures: [{sheet, img (index or None), png (bytes or None = take off), place}]."""
    out = []
    places = model.get("map", {}).get("signs", [])
    for g in _groups(model):
        want = (signs or {}).get(g["key"]) or {}
        if want.get("removed"):
            for pi in g["places"]:
                p = places[pi]
                if p["img"] is not None:
                    out.append({"sheet": p["sheet"], "img": p["img"], "png": None, "box": {}})
            continue
        name = (want.get("name") or "").strip() or g["orig"]
        signed = bool(want.get("signed_at"))
        sig = _sig_for(store, name)
        same = same_person(name, g["orig"])
        if not signed:
            png = None                                  # not signed yet: no signature on the bill, not even the format's
        elif same and not sig:
            continue                                    # signed, no signature uploaded: the format's own picture stays
        else:
            png = sig.png if sig else None
        for pi in g["places"]:
            p = places[pi]
            sh = next(x for x in model["sheets"] if x["name"] == p["sheet"])
            if p["img"] is not None:
                box = {}
                if png:                                 # keep the new signature's own shape inside the old picture's place
                    box = _fit_box(sh, sh["images"][p["img"]], png)
                out.append({"sheet": p["sheet"], "img": p["img"], "png": png, "box": box})
            elif png:
                out.append({"sheet": p["sheet"], "img": None, "png": png, "place": _new_place(sh, p, png)})
    return out


def _fit_box(sh, im, png):
    """A one-cell anchor at the old picture's top-left, sized to the old picture's height, the new one's shape."""
    try:
        from PIL import Image
        w, h = Image.open(io.BytesIO(png)).size
    except Exception:
        return {}
    if "cx" in im:
        hh = im.get("cy", 0) or 381000
    else:
        rows = range(im["r"] + 1, im.get("r2", im["r"]) + 1)
        hh = sum(int((sh["rowh"].get(str(r), sh["rowh"].get(r)) or sh.get("drh", 15)) * 12700) for r in rows) - im.get("dy", 0) + im.get("dy2", 0)
        hh = max(hh, 254000)
    hh = min(hh, 571500)                                # at most ~45 pt tall
    cx = int(hh * w / max(1, h))
    if cx > 1714500:                                    # and at most ~135 pt wide: a long scrawl is made smaller, not wider
        hh, cx = int(hh * 1714500 / cx), 1714500
    return {"cx": cx, "cy": int(hh)}


def _new_place(sh, p, png):
    """Where a signature goes on a format that had none: above the name, right of the label."""
    try:
        from PIL import Image
        w, h = Image.open(io.BytesIO(png)).size
    except Exception:
        w, h = 3, 1
    hh = 381000                                         # 30 pt tall
    col = p["c"]                                        # 1-based label column
    cw = (sh["colw"].get(str(col), sh["colw"].get(col)) or sh.get("dcw", 8.43)) * 7 + 5
    cx = int(hh * w / max(1, h))
    if cx > 1714500:
        hh, cx = int(hh * 1714500 / cx), 1714500
    return {"r": max(0, p["name"]["r"] - 3), "c": col - 1, "dx": int(cw * 9525 * 0.45), "dy": 0, "cx": cx, "cy": hh}


def _fee_cover(model, values, t):
    """The cover line that reads the fees' sub-total ("Add: Payment paid to Authorities in Current Bill"):
    {"sheet", "r", "c", "label", "value"} - or None when no formula on another sheet reads it."""
    sh, ac = t["sheet"], t["cols"]["amount"]
    want = (sh.strip().lower(), t["total_row"], ac)
    for s in model["sheets"]:
        if s["name"] == sh:
            continue
        for k, cell in s["cells"].items():
            f = cell.get("f")
            if not f or "!" not in f:
                continue
            for m in BE.REF_RE.finditer(f):
                if m.group(1) and (m.group(1).strip("'").replace("''", "'").strip().lower(), int(m.group(5)), BE.column_index_from_string(m.group(3))) == want:
                    r, c = (int(x) for x in k.split(","))
                    label = next((str((s["cells"].get(f"{r},{cc}") or {}).get("v")).strip() for cc in range(1, c)
                                  if isinstance((s["cells"].get(f"{r},{cc}") or {}).get("v"), str) and str((s["cells"].get(f"{r},{cc}") or {}).get("v")).strip()), "")
                    v = values.get(s["name"], {}).get(k)
                    return {"sheet": s["name"], "r": r, "c": c, "label": label[:80], "value": v if isinstance(v, (int, float)) else None}
    return None


def _fees(model, values, inputs):
    """Payments to authorities this bill: the lines above the total (history rows hidden), each typed."""
    out = []
    for t in model.get("map", {}).get("fees", []):
        sh, cols = t["sheet"], t["cols"]
        s = next(x for x in model["sheets"] if x["name"] == sh)
        vals = values.get(sh, {})
        inp = inputs.get(sh, {})
        hid = set(s.get("hidden_rows") or []) | set(int(x) for x in inp.get("_hide") or [])   # not the empty lines: typed into here
        rows, earlier = [], []
        for r in range(t["head_row"] + 1, t["total_row"]):
            if r in hid:
                # an earlier bill's line: the consultant's sheet keeps it hidden (not printed again) - shown on screen, read only
                ev = {k: vals.get(f"{r},{c}") for k, c in cols.items()}
                d = ev.get("desc")
                araw = inp.get(f"{r},{cols['amount']}", (s["cells"].get(f"{r},{cols['amount']}") or {}).get("f"))
                if BE.fee_total_label(d) and (araw in (None, "") or "f" in (s["cells"].get(f"{r},{cols['amount']}") or {}) or str(araw).startswith("=")):
                    continue                     # "Sub-Total claimed in Previous Bills": a total, not a line
                if any(v not in (None, "") for k, v in ev.items() if k != "sn"):
                    # a heading: "IPA 08", "From Current Bill (IPA No 01)", "From Previous Bill" - words only, no amount
                    ev["head"] = (bool(isinstance(d, str) and BE.FEE_HEAD_RE.match(d)) or (isinstance(d, str) and ev.get("ref") in (None, ""))) \
                        and ev.get("amount") in (None, "", 0)
                    ev["amount"] = ev["amount"] if isinstance(ev.get("amount"), (int, float)) else None
                    ev["_r"] = r
                    earlier.append(ev)
                continue
            if BE.fee_total_label(vals.get(f"{r},{cols['desc']}")):
                continue                         # a total of its own in the table (shown on the sheet, not a line)
            row = {"r": r}
            for k, c in cols.items():
                key = f"{r},{c}"
                cell = s["cells"].get(key) or {}
                raw = inp.get(key)
                if raw is None:
                    raw = cell.get("v") if "v" in cell else (("=" + cell["f"]) if "f" in cell else None)
                row[k] = {"key": key, "value": vals.get(key), "raw": raw}
            d = row["desc"]["value"]
            row["carry"] = bool(isinstance(row["desc"]["raw"], str) and CARRY_RE.match(row["desc"]["raw"]))
            row["head"] = bool(isinstance(d, str) and BE.FEE_HEAD_RE.match(d)) and row["amount"]["value"] in (None, "", 0)
            rows.append(row)
        # the lines of this bill: from its heading ("IPA 10") on; the spacer rows above are left alone
        last_head = max((i for i, x in enumerate(rows) if x["head"]), default=None)
        if last_head is not None:
            for x in rows[:last_head]:          # lines of earlier bills above this bill's heading: also shown, read only
                ev = {k: x[k]["value"] for k in cols}
                if any(v not in (None, "") for v in ev.values()):
                    ev["head"] = x["head"]
                    ev["amount"] = ev["amount"] if isinstance(ev.get("amount"), (int, float)) else None
                    earlier.append(ev)
            rows = rows[last_head:]
        # a heading of an earlier bill with no line under it ("IPA 10" when nothing was paid that month): not shown
        earlier = [e for i, e in enumerate(earlier) if not e["head"] or next((not x["head"] for x in earlier[i + 1:]), False)]
        total = vals.get(f"{t['total_row']},{cols['amount']}")
        # the same figure in the three places (04/12/2026): step 4's lines, the sheet's sub-total, the cover's line
        num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
        lines_sum = round(sum(num(x["amount"]["value"]) for x in rows if not x["head"]), 2)
        cover = _fee_cover(model, values, t)
        diffs = []
        if isinstance(total, (int, float)) and abs(lines_sum - total) > 0.005:
            diffs.append(f"the lines here come to {lines_sum:,.2f}, the {sh.strip()} sheet's sub-total is {total:,.2f}")
        if cover and isinstance(total, (int, float)) and abs((cover["value"] or 0) - total) > 0.005:
            diffs.append(f"the cover's \"{cover['label']}\" is {(cover['value'] or 0):,.2f}, the {sh.strip()} sheet's sub-total {total:,.2f}")
        held_rows = {int(h["r"]) for h in (inp.get("_held") or [])}
        if inp.get("_held") is not None:
            rows = [x for x in rows if x["r"] not in held_rows]
            earlier = [e for e in earlier if e.get("_r") not in held_rows]
        out.append({"sheet": sh, "cols": list(cols.keys()), "rows": rows, "total": total if isinstance(total, (int, float)) else None,
                    "hold": inp.get("_held") is not None,
                    "held": [{k: v for k, v in x.items() if k not in ("sheet",)} for x in _held_lines(model, {sh: inp})],
                    "cover": cover, "differs": diffs,
                    "total_row": t["total_row"], "hidden": len([r for r in range(t["head_row"] + 1, t["total_row"]) if r in hid]),
                    "earlier": earlier, "earlier_total": round(sum(x["amount"] or 0 for x in earlier if not x["head"]), 2)})
    return out


def _bill_out(b, fmt, model, values, inputs, users=None, store=None):
    f = _facts(model, values)
    return {"id": b.id, "project_id": b.project_id, "format_id": b.format_id, "format": fmt.name or fmt.filename, "seq": b.seq,
            "label": f["label"] or b.label, "issue_date": (f["issue_date"] or b.issue_date).isoformat() if (f["issue_date"] or b.issue_date) else "",
            "status": b.status, "total_due": f["total_due"], "notes": b.notes or "",
            "by": (users or {}).get(b.updated_by or b.created_by, ""),
            "sheets": [{"i": i, "name": s["name"], "added": bool(s.get("page_of")), "of": s.get("page_of") or "",
                        "hidden": len((inputs.get(s["name"]) or {}).get("_hide") or [])} for i, s in enumerate(model["sheets"]) if s["visible"]],
            "progress": _progress(model, values, inputs), "payments": _payments(model, values, inputs), "fees": _fees(model, values, inputs), "cover": _cover(model, values),
            "bill_no_raw": BE.general(values.get(model["map"]["bill_no"]["sheet"], {}).get(f"{model['map']['bill_no']['r']},{model['map']['bill_no']['c']}")) if model.get("map", {}).get("bill_no") else "",
            "has_date": bool(model.get("map", {}).get("issue_date")), "has_no": bool(model.get("map", {}).get("bill_no")),
            "changed": sum(len(v) for v in inputs.values()),
            "signers": _signers_out(b, model, store or {}, ((_cover(model, values) or {}).get("facts") or {}).get("consultant") or ""),
            "signers_off": [{"key": g["key"], "labels": g["labels"], "was": (_signs(b).get(g["key"]) or {}).get("was") or g["orig"]}
                            for g in _groups(model) if (_signs(b).get(g["key"]) or {}).get("removed")] if not _roles_on(b) else [],
            # rejections by the final approver: every round, and what changed since the last one
            "rounds": [{k: v for k, v in rd.items() if k not in ("snapshot",)} for rd in _rounds(b)],
            "since_reject": _since_reject(b, model, values, inputs) if b.returns else None,
            "returned": b.status == RETURNED}


# ---- who signs a bill: the same four lines on the Cover & details page of every bill --------------------------
# Kept in the settings (est_bill_signers) so the office can change the people later; these are the defaults.
SIGN_ROLES_DEFAULT = [
    {"role": "prep", "label": "Signature / Prepared by", "sheets": "IPA, APP A-Payment summary", "title": "Quantity Surveyor",
     "people": ["Neethu Treesa Jose", "Preenu Annie Daniel", "Arathi S", "Sreelekshmi MS"]},
    {"role": "check", "label": "Signature / Checked by", "sheets": "IPA, APP A-Payment summary", "title": "Chief Accountant", "people": ["Shafeeq"]},
    {"role": "appr", "label": "Approved by", "sheets": "IPA", "title": "Senior Contracts Manager", "people": ["Anoop Subramanian"]},
    {"role": "cons", "label": "Approved by", "sheets": "IPA", "title": "", "people": [], "external": True},
]
_ROLES_CACHE = {"t": 0, "v": None}


def sign_roles():
    import time
    if _ROLES_CACHE["v"] is not None and time.time() - _ROLES_CACHE["t"] < 60:
        return _ROLES_CACHE["v"]
    v = SIGN_ROLES_DEFAULT
    try:
        from database import SessionLocal
        db = SessionLocal()
        try:
            row = db.query(models.Setting).filter(models.Setting.key == "est_bill_signers").first()
            if row and row.value:
                got = json.loads(row.value)
                if isinstance(got, list) and got:
                    v = got
        finally:
            db.close()
    except Exception:
        pass
    _ROLES_CACHE.update(t=time.time(), v=v)
    return v


_COMPANY = re.compile(r"(\bm\s*/\s*s\b|\bllc\b|l\.l\.c|consult|engineer|architect|design|\bco\.?\b|limited|\bltd\b)", re.I)


def _role_map(model, sg):
    """The format's signing places matched to the four lines: {role: group}; the rest are extra (not signed, taken
    off the printed bill)."""
    groups = sorted(_groups(model), key=lambda g: _step_of(g["labels"]))
    roles = {r["role"]: r for r in sign_roles()}
    name = lambda g: ((sg.get(g["key"]) or {}).get("was") or (sg.get(g["key"]) or {}).get("name") or g["orig"])
    has = lambda g, rx: any(re.search(rx, l, re.I) for l in g["labels"])
    used, out = set(), {}

    def pick(pred):
        for g in groups:
            if g["key"] not in used and pred(g):
                used.add(g["key"])
                return g
        return None
    listed = lambda g, r: any(same_person(name(g), p) for p in (roles.get(r) or {}).get("people", []))
    out["prep"] = pick(lambda g: has(g, "prepar|submit"))
    out["check"] = pick(lambda g: has(g, "check|review|verif") and listed(g, "check")) or pick(lambda g: has(g, "check|review|verif") and has(g, "signature")) \
        or pick(lambda g: has(g, "check|review|verif"))
    out["cons"] = pick(lambda g: has(g, "approv|certif") and _COMPANY.search(name(g) or ""))
    out["appr"] = pick(lambda g: has(g, "approv|certif") and listed(g, "appr")) or pick(lambda g: has(g, "approv|certif") and not _COMPANY.search(name(g) or ""))
    extra = [g for g in groups if g["key"] not in used]
    return {k: v for k, v in out.items() if v}, extra


def _role_name(r, raw):
    """A name for lines 1-3: the full name from the line's list (Anoop S -> Anoop Subramanian), or "" if not on it."""
    for p in r.get("people", []):
        if raw and same_person(raw, p):
            return p
    return ""


def _role_rows(b, model, store, consultant=""):
    """The four lines of the Cover & details page, in order: prepared, checked, approved, the consultant."""
    sg = _signs(b)
    gm, extra = _role_map(model, sg)
    places = model.get("map", {}).get("signs", [])
    out = []
    for i, r in enumerate(sign_roles()):
        g = gm.get(r["role"])
        key = g["key"] if g else "role:" + r["role"]
        want = sg.get(key) or {}
        raw = want.get("name") if "name" in want else (g["orig"] if g else "")
        if r.get("external"):
            name = (raw or "").strip() or consultant
            title = want.get("title") if want.get("title") is not None else (g["orig_title"] if g else "")
        else:
            name = _role_name(r, raw) or ("" if (raw or g or len(r.get("people", [])) != 1) else r["people"][0])
            if not raw and not g and len(r.get("people", [])) == 1:
                name = r["people"][0]
            title = r.get("title", "")
        sig = _sig_for(store, name) if name else None
        fimg = None
        if g:
            for pi in g["places"]:
                p = places[pi]
                if p["img"] is not None:
                    sh = next(x for x in model["sheets"] if x["name"] == p["sheet"])
                    im = sh["images"][p["img"]]
                    fimg = f"data:image/{'jpeg' if im['ext'] in ('jpg', 'jpeg') else im['ext']};base64,{im['data']}"
                    break
        shown = _png_url(sig.png) if sig else (fimg if g and same_person(name, g["orig"]) else "")
        out.append({"key": key, "role": r["role"], "labels": [x.strip() for x in r["label"].split("/")], "label": r["label"],
                    "sheets": g["sheets"] if g else [x.strip() for x in r.get("sheets", "").split(",") if x.strip()],
                    "orig": g["orig"] if g else "", "orig_title": g["orig_title"] if g else "", "name": name, "title": title or "",
                    "options": r.get("people", []), "fixed_title": not r.get("external"), "ext": bool(r.get("external")),
                    "sig": shown, "own": bool(sig), "format_has": bool(fimg), "step": i,
                    "signed_at": want.get("signed_at") or "", "signed_by": want.get("signed_by") or ""})
    nxt = next((x for x in out if not x["ext"] and not x["signed_at"]), None)
    for x in out:
        x["turn"] = x is nxt
    return out, extra


def apply_roles(b, model, inputs, consultant=""):
    """Puts a bill on the four lines: names written in full from each line's list (Anoop S -> Anoop Subramanian),
    a name not on the list left for the office to pick, the fixed designations, the consultant on the last line,
    and any other signing place of the format (913: Checked by Remya Uchambally) taken off the printed bill.
    Returns what changed (for the log); the caller saves b.signs and inputs."""
    sg = _signs(b)
    rows, extra = _role_rows(b, model, {}, consultant)
    places = model.get("map", {}).get("signs", [])
    groups = {g["key"]: g for g in _groups(model)}
    log = []
    for x in rows:
        cur = dict(sg.get(x["key"]) or {})
        if cur.get("signed_at"):
            continue
        old_n = cur.get("name") if "name" in cur else (x["orig"] or "")
        if old_n != x["name"] or cur.get("title", x["orig_title"]) != x["title"] or x["key"] not in sg:
            log.append(f"{x['label']}: {old_n or '-'} -> {x['name'] or '(to pick)'}")
        cur.update(name=x["name"], title=x["title"], step=x["step"])
        cur.pop("removed", None); cur.pop("was", None)
        sg[x["key"]] = cur
        g = groups.get(x["key"])
        for pi in (g["places"] if g else []):
            p = places[pi]
            inputs.setdefault(p["sheet"], {})[f"{p['name']['r']},{p['name']['c']}"] = ((p["name"]["prefix"] or "") + x["name"]) if x["name"] else (p["name"]["prefix"] or "").rstrip()
            if p.get("title"):
                inputs[p["sheet"]][f"{p['title']['r']},{p['title']['c']}"] = x["title"] or ""
    for g in extra:
        if (sg.get(g["key"]) or {}).get("removed"):
            continue
        log.append(f"{' / '.join(g['labels'])}: {(sg.get(g['key']) or {}).get('name') or g['orig']} removed")
        sg[g["key"]] = {"removed": True, "step": _step_of(g["labels"]), "was": (sg.get(g["key"]) or {}).get("name") or g["orig"]}
        for pi in g["places"]:
            p = places[pi]
            inputs.setdefault(p["sheet"], {})[f"{p['name']['r']},{p['name']['c']}"] = (p["name"]["prefix"] or "").rstrip()
            if p.get("title"):
                inputs[p["sheet"]][f"{p['title']['r']},{p['title']['c']}"] = ""
    b.signs = json.dumps(sg)
    return log


def _roles_on(b):
    return (b.status or "Draft") in ("Draft", "Awaiting approval", RETURNED)


def _signers_out(b, model, store, consultant=""):
    if _roles_on(b):
        return _role_rows(b, model, store, consultant)[0]
    sg = _signs(b)
    out = []
    import base64 as _b
    places = model.get("map", {}).get("signs", [])
    for g in _groups(model):
        want = sg.get(g["key"]) or {}
        if want.get("removed"):
            continue
        name = want.get("name") or g["orig"]
        title = want.get("title") if want.get("title") is not None else g["orig_title"]
        sig = _sig_for(store, name)
        fimg = None
        for pi in g["places"]:
            p = places[pi]
            if p["img"] is not None:
                sh = next(x for x in model["sheets"] if x["name"] == p["sheet"])
                im = sh["images"][p["img"]]
                fimg = f"data:image/{'jpeg' if im['ext'] in ('jpg', 'jpeg') else im['ext']};base64,{im['data']}"
                break
        shown = _png_url(sig.png) if sig else (fimg if same_person(name, g["orig"]) else "")
        out.append({"key": g["key"], "labels": g["labels"], "sheets": g["sheets"], "orig": g["orig"], "orig_title": g["orig_title"],
                    "name": name, "title": title, "sig": shown, "own": bool(sig), "format_has": bool(fimg),
                    "step": _step_of(g["labels"]), "signed_at": want.get("signed_at") or "", "signed_by": want.get("signed_by") or ""})
    out.sort(key=lambda x: x["step"])
    # who signs next: the first unsigned in order (prepared -> checked -> approved); the rest wait
    nxt = next((x for x in out if not x["signed_at"]), None)
    for x in out:
        x["turn"] = x is nxt
    return out


STEP_ORDER = (("prepar", 0), ("submit", 0), ("review", 1), ("check", 1), ("verif", 1), ("certif", 2), ("approv", 3))


def _step_of(labels):
    """Where a signer stands in the chain: Prepared by 0, Checked / Reviewed by 1, Approved by 3; a bare 'Signature'
    is placed by where it sits on the sheet (left first), as 9 + nothing - the sort below keeps their sheet order."""
    best = None
    for lab in labels:
        l = lab.lower()
        for word, n in STEP_ORDER:
            if word in l:
                best = n if best is None else min(best, n)
    return best if best is not None else 1


_TITLES = {"mr", "mrs", "ms", "miss", "dr", "eng", "engr", "m/s"}


def _toks(name):
    return [t for t in re.split(r"[^a-z]+", (name or "").lower()) if t and t not in _TITLES]


def _skel(t):
    """A word with its vowels and doubled letters taken out: Shafiq / Shafeeq / Shafik -> shfq."""
    t = t.replace("k", "q").replace("ph", "f")
    out = t[0] + "".join(ch for ch in t[1:] if ch not in "aeiouy")
    return re.sub(r"(.)\1+", r"\1", out)


def same_person(a, b):
    """The same person written two ways: "Anoop S" / "ANOOP SUBRAMANIAN" / login "anoop"; "Shafeeq" / "MOHAMED
    SHAFEEQ" / login "Shafiq". Every word of the shorter name must be in the longer one - whole, as its initial,
    or spelt a little differently - and at least one word must be whole (not just initials)."""
    ta, tb = _toks(a), _toks(b)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    whole = False
    pool = list(long_)
    for t in short:
        hit = None
        for i, u in enumerate(pool):
            if t == u or (len(t) > 2 and len(u) > 2 and _skel(t) == _skel(u)):
                hit = i; whole = True; break
            if (len(t) == 1 and u.startswith(t)) or (len(u) == 1 and t.startswith(u)):
                hit = i; break
        if hit is None:
            return False
        pool.pop(hit)
    return whole


def can_sign(user, signer):
    """The person named signs (their login: full name or username, as the staff register has them), or an admin
    on their behalf."""
    if user.role == "admin":
        return True
    return same_person(user.full_name or "", signer["name"]) or same_person(user.username or "", signer["name"])


def _user_for(db, name):
    for u in db.query(models.User).filter(models.User.active == True).all():  # noqa: E712
        if same_person(u.full_name or "", name) or same_person(u.username or "", name):
            return u
    return None


def _sig_for(store, name):
    """The saved signature of this person, whichever way the name is written."""
    hit = store.get(_key(name))
    if hit:
        return hit
    for k, v in store.items():
        if same_person(v.name, name):
            return v
    return None


def staff_people(db):
    """Office staff from the staff register (QS, contracts manager, accounts ...) for picking who signs a bill."""
    out = []
    try:
        rows = db.query(models.Employee).filter(models.Employee.staff == True, models.Employee.active == True).all()  # noqa: E712
    except Exception:
        return out
    for e in rows:
        if getattr(e, "terminated_on", None):
            continue
        nm = " ".join(w.capitalize() if not re.match(r"^[A-Z]\.?$", w) else w for w in (e.name or "").split())
        out.append({"name": nm, "designation": _full_title(e.designation or ""), "short": e.designation or ""})
    out.sort(key=lambda x: x["name"])
    return out


def _full_title(d):
    t = (d or "").strip()
    m = {"qs": "Quantity Surveyor", "senior qs": "Senior Quantity Surveyor", "sr qs": "Senior Quantity Surveyor", "sr. qs": "Senior Quantity Surveyor",
         "accounts": "Accountant", "pm": "Project Manager", "pe": "Project Engineer"}
    return m.get(t.lower(), t)


def bell_items(db, user):
    """For the app's bell (asked every few seconds by every login): bills waiting for this person to check or
    approve. Read from what each bill has saved about its chain - no workbook is opened here."""
    out = []
    try:
        bills = db.query(EstBill.id, EstBill.project_id, EstBill.label, EstBill.seq, EstBill.total_due, EstBill.signs,
                         EstBill.updated_at, EstBill.created_at, EstBill.status, EstBill.returns).filter((EstBill.status == "Awaiting approval") |
                         (EstBill.status == RETURNED) |
                         ((EstBill.status == "Draft") & EstBill.signs.like('%"back_note"%'))).order_by(EstBill.id.desc()).limit(40).all()
        if not bills:
            return out
        projects = {p.id: p for p in db.query(E.EstProject).filter(E.EstProject.id.in_({x.project_id for x in bills})).all()}
        for b in bills:
            try:
                sg = json.loads(b.signs or "{}") or {}
            except ValueError:
                continue
            chain = sorted(((v.get("step", 1), k, v) for k, v in sg.items() if isinstance(v, dict) and v.get("name")), key=lambda x: (x[2].get("ord", 99), x[0]))
            if b.status == RETURNED:                      # rejected: only the person who prepared it is told
                try:
                    rd = (json.loads(b.returns or "[]") or [{}])[-1]
                except ValueError:
                    rd = {}
                to = rd.get("to") or ""
                if to and (same_person(user.full_name or "", to) or same_person(user.username or "", to)):
                    p = projects.get(b.project_id)
                    out.append({"id": f"ipa-{b.id}-ret-{rd.get('n', 1)}", "kind": "bill",
                                "title": f"Bill returned to you: Interim Bill {b.label or b.seq} of {p.code if p else ''} - rejected by {rd.get('by', '')}",
                                "detail": f"{rd.get('at_dmy', '')} - {rd.get('reason', '')}" + (f" ({', '.join(rd.get('areas') or [])})" if rd.get("areas") else ""),
                                "screen": "pgestproj", "target": f"ipa{b.id}", "pid": b.project_id, "bill": b.id,
                                "when": (rd.get("at") or "")[:10], "level": "warn", "returned": True})
                continue
            if b.status == "Draft":                       # sent back: the QS who prepared it is told, with the note
                prep = next((x for x in chain if x[0] == 0 and x[2].get("back_note")), None)
                if prep and (same_person(user.full_name or "", prep[2]["name"]) or same_person(user.username or "", prep[2]["name"])):
                    p = projects.get(b.project_id)
                    out.append({"id": f"ipa-{b.id}-back-{prep[2].get('back_at', '')}", "kind": "bill",
                                "title": f"Bill {b.label or b.seq} of {p.code if p else ''} sent back by {prep[2].get('back_by', '')}",
                                "detail": prep[2].get("back_note", ""), "screen": "pgestproj", "target": f"ipa{b.id}",
                                "pid": b.project_id, "bill": b.id, "when": (prep[2].get("back_at") or "")[:10], "level": "warn"})
                continue
            nxt = next((x for x in chain if not x[2].get("signed_at")), None)
            if not nxt or nxt[0] == 0:
                continue
            name = nxt[2]["name"]
            if not (same_person(user.full_name or "", name) or same_person(user.username or "", name)):
                continue
            p = projects.get(b.project_id)
            word = {1: "check", 2: "certify", 3: "approve"}.get(nxt[0], "sign")
            when = b.updated_at or b.created_at
            out.append({"id": f"ipa-{b.id}-{nxt[1]}", "kind": "bill", "title": f"Bill {b.label or b.seq} of {p.code if p else ''} waits for you to {word} and sign",
                        "detail": f"{p.name if p else ''} - AED {b.total_due or 0:,.2f}", "screen": "pcapprove", "url": f"/portal/approve.html?bill={b.id}",
                        "pid": b.project_id, "bill": b.id, "when": when.date().isoformat() if when else "", "level": "info"})
    except Exception as e:
        print("bills bell:", e)
    return out


def _waits(b):
    """Who the bill waits for, from what is saved (no workbook read): the first unsigned in the chain."""
    sg = _signs(b)
    if not sg:
        return ""
    rows = sorted(sg.values(), key=lambda v: v.get("step", 1))
    nxt = next((v for v in rows if not v.get("signed_at")), None)
    return (nxt.get("name") or "") if nxt else ""


def _save_totals(b, model, values):
    f = _facts(model, values)
    b.total_due = f["total_due"]
    try:                                           # work done to date: every % line's amount x its Total % (as the Work done step adds it up)
        each = lambda v: v
        if model.get("precision_shown"):          # Excel's "precision as displayed": each line's value is kept to the cent the
            each = lambda v: BE._round(v, 2, BE.ROUND_HALF_UP)   # sheet shows, so the total is the sheet's (35,471.07 not .06)
        def k_(t):                                 # a section counted at its GRAND TOTAL after a discount
            v = sum(l["amount"] or 0 for l in t["lines"])
            return (t["final"]["value"] / v) if t.get("final") and isinstance(t["final"].get("value"), (int, float)) and v else 1.0
        b.work_done = round(sum(k_(t) * sum(each((l["amount"] or 0) * (l["total"] or 0)) for l in t["lines"]) for t in _progress(model, values, {})), 2)
    except Exception:
        pass
    b.label = f["label"] or b.label
    b.issue_date = f["issue_date"] or b.issue_date


def _calc(model, inputs):
    inputs = BE.with_pay_numbers(model, inputs)          # Sl No of the previous payments: always the app's (28/11/2026)
    inputs = BE.with_fee_numbers(model, inputs)          # SN of the authority fees: 1, 2, 3 under each heading (28/11/2026)
    inputs = BE.with_fee_totals(model, inputs)           # "Sub-Total from Current Bill" = this bill's lines only (19/12/2026)
    inputs = BE.with_words(model, inputs)
    inputs = BE.with_blanks(model, inputs)               # empty lines left out of every sheet, PDF and Excel
    return inputs, BE.calculate(model, inputs)


def _print_ready(model, inputs, status="Draft"):
    """A bill as it prints, also one saved before 28/11/2026: empty lines left out; the fee SN worked out only on
    a bill still being made (a bill already sent prints the numbers it went out with)."""
    if (status or "Draft") in OPEN_STATUS:
        inputs = BE.with_fee_numbers(model, inputs)
        inputs = BE.without_contract_value(model, inputs)   # also before the bill is next opened (30/11/2026)
    return BE.with_blanks(model, inputs)


def _this_bill_head(model, inputs, t):
    """The row this bill's fee lines start under: its heading (the last one shown), or the table's own head row
    when the bill has no heading (the first bill made from a format with an empty APP B)."""
    return max((r for r, k in BE.fee_rows(model, inputs, t) if k == "head"), default=t["head_row"])


def _unhide_typed_fees(model, inputs, cells_by_sheet):
    """Something typed into a fee line of this bill that was taken off (an empty line taken off while another tab
    still showed it): the line is shown again - never a line counted in the sub-total but not printed."""
    for t in model.get("map", {}).get("fees", []):
        inp = inputs.get(t["sheet"])
        typed = cells_by_sheet.get(t["sheet"]) or {}
        if not inp or not inp.get("_hide") or not typed:
            continue
        head = _this_bill_head(model, inputs, t)
        hid = set(int(x) for x in inp["_hide"])
        back = {int(k.split(",")[0]) for k, v in typed.items() if re.match(r"^\d+,\d+$", k) and v not in (None, "")}
        back = {r for r in back if r in hid and head < r < t["total_row"]}
        if back:
            inp["_hide"] = sorted(hid - back)


def _drop_blank_fees(model, inputs):
    """A bill still being made is opened: the empty lines of this bill's authority fees are taken off (kept in the
    file, not shown) - one is kept to type in when the bill has no fee yet. Returns the inputs (changed or not)."""
    out = inputs
    for t in model.get("map", {}).get("fees", []):
        rows = BE.fee_rows(model, out, t)
        heads = [i for i, (_, k) in enumerate(rows) if k == "head"]
        mine = rows[heads[-1] + 1:] if heads else rows
        blanks = [r for r, k in mine if k == "blank"]
        if not any(k == "line" for _, k in mine):
            blanks = blanks[1:]                          # nothing typed yet: one empty line stays, ready to type
        if blanks:
            if out is inputs:
                out = json.loads(json.dumps(inputs))
            inp = out.setdefault(t["sheet"], {})
            inp["_hide"] = sorted(set(int(x) for x in inp.get("_hide") or []) | set(blanks))
    return out


# ---------------------------------------------------------------------------------------------------- reading

@router.get("/store/est/ipa/list")
def list_bills(project_id: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    fmts = db.query(EstBillFormat).filter(EstBillFormat.project_id == project_id).order_by(EstBillFormat.id).all()
    bills = db.query(EstBill).filter(EstBill.project_id == project_id).order_by(EstBill.seq.desc(), EstBill.id.desc()).all()
    out_f = []
    for f in fmts:
        try:
            chk = json.loads(f.checked or "{}")
        except ValueError:
            chk = {}
        m = _MODEL_CACHE.get(f.id) or _LIST_CACHE.get(f.id)   # the list only needs names and counts: never re-reads a workbook
        if m is None:
            try:
                full = json.loads(f.model or "{}")
            except ValueError:
                full = {}
            m = {"sheets": [{"name": x["name"], "visible": x["visible"]} for x in full.get("sheets", [])],
                 "map": {k: full.get("map", {}).get(k) for k in ("progress", "bill_no", "issue_date", "total_due")},
                 "no": _fmt_no(full, f.filename),
                 "held": full.get("moved_fees") if full.get("moved_fees_add") is None else []}
            if f.id not in _RECHECK and full.get("sheets") and not full.get("precision_shown") and _check_short(f):
                again = BE.recover_precision_shown(full)    # the count as the bills from it are now worked out
                if again:
                    _RECHECK[f.id] = again
            _LIST_CACHE[f.id] = m
        chk = _RECHECK.get(f.id) or chk
        mp = m.get("map", {})
        no = m["no"] if "no" in m else _fmt_no(m, f.filename)      # m is the full workbook when it was in use already
        out_f.append({"id": f.id, "no": no or [0, ""], "contract_id": f.contract_id, "name": f.name or f.filename, "filename": f.filename, "on": f.created_at.date().isoformat() if f.created_at else "",
                      "by": users.get(f.created_by, ""), "formulas": chk.get("formulas", 0), "same": chk.get("same", 0),
                      "sheets": [s["name"] for s in m.get("sheets", []) if s["visible"]],
                      "lines": sum(len(t["lines"]) for t in mp.get("progress", [])), "bill_no": bool(mp.get("bill_no")),
                      "issue_date": bool(mp.get("issue_date")), "total_due": bool(mp.get("total_due")),
                      "bills": sum(1 for b in bills if b.format_id == f.id), "role": f.role or "previous",
                      "template": is_template(f),
                      "held_fees": ([] if any(b.format_id == f.id for b in bills) else
                                    (m.get("held") if "held" in m else (m.get("moved_fees") if m.get("moved_fees_add") is None else [])) or []),
                      "issued": sum(1 for b in bills if b.format_id == f.id and b.status not in OPEN_STATUS)})
    # The latest bill from before the app = the uploaded bill with the highest bill no.; templates are never bills
    cur = {}
    for x in out_f:
        if x["template"]:
            continue
        k = x["contract_id"] or 0
        if k not in cur or (x["no"][0], x["id"]) > (cur[k]["no"][0], cur[k]["id"]):
            cur[k] = x
    for x in out_f:
        x["current"] = cur.get(x["contract_id"] or 0) is x
    nxt = {}
    for k in set(cur) | {x["contract_id"] or 0 for x in out_f if x["template"]}:
        f_, last = next_source(db, project_id, k or None)
        nxt[str(k)] = ({"kind": "bill", "id": last.id, "label": last.label or str(last.seq), "status": last.status} if last else
                       {"kind": "template", "id": f_.id, "label": "1", "figures": f_.role == "template_ipa1"} if is_template(f_) else
                       {"kind": "format", "id": f_.id if f_ else None, "label": (cur[k]["no"][1] or str(cur[k]["no"][0])) if f_ and k in cur else ""})
    return {"formats": out_f, "statuses": STATUSES, "next_from": nxt,
            "bills": [{"id": b.id, "seq": b.seq, "label": b.label, "issue_date": b.issue_date.isoformat() if b.issue_date else "",
                       "status": b.status, "total_due": round(b.total_due or 0, 2), "work_done": round(b.work_done or 0, 2), "format_id": b.format_id,
                       "contract_id": b.contract_id, "waits": _waits(b),
                       "by": users.get(b.updated_by or b.created_by, ""), "updated": (b.updated_at or b.created_at).isoformat() if (b.updated_at or b.created_at) else ""}
                      for b in bills]}


def _fmt_no(full, filename=""):
    """The bill no. of an uploaded workbook - from its bill no. cell ('7-R2' -> 7), else the file name
    ('914 - IPA - 07 - R2.xlsx' -> 7): [number, as written]."""
    raw = ""
    try:
        b = (full or {}).get("map", {}).get("bill_no")
        if b:
            sh = next((x for x in full["sheets"] if x["name"] == b["sheet"]), None)
            cell = (sh or {}).get("cells", {}).get(f"{b['r']},{b['c']}") or {}
            raw = cell.get("v")
    except Exception:
        raw = ""
    def num(t):
        m_ = BE.bill_num_match(BE.strip_rev(t))
        return int(m_.group(0)) if m_ else 0
    if isinstance(raw, (int, float)) and raw:
        return [int(raw), str(int(raw))]
    n = num(raw)
    if not n:
        stem = re.sub(r"\.xls[xm]?$", "", filename or "", flags=re.I)
        stem = re.sub(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", " ", stem)      # a date in the file name is not the bill no.
        m_ = re.search(r"IPA\D*(\d+)", stem, re.I)
        n = int(m_.group(1)) if m_ else num(stem)
        raw = raw or (str(n) if n else "")
    return [n, str(raw or "")]


def _bill_num(label):
    m_ = BE.bill_num_match(BE.strip_rev(label))
    return int(m_.group(0)) if m_ else 0


TEMPLATE_ROLES = ("template", "template_ipa1")


def is_template(f):
    """An upload made with "Upload bill format": a template, never a bill (01/12/2026)."""
    return bool(f) and (f.role or "").startswith("template")


def _current_template(db, pid, cid=None):
    """The bill format (template) in use for a project / contract: the newest one."""
    q = db.query(EstBillFormat).filter(EstBillFormat.project_id == pid, EstBillFormat.role.in_(TEMPLATE_ROLES))
    if cid:
        q = q.filter(EstBillFormat.contract_id == int(cid))
    return q.order_by(EstBillFormat.id.desc()).first()


def same_layout(a, b):
    """Two workbooks a bill's typed cells fit both of: the same sheets, and the month's figures, bill no., date,
    previous payments and fees in the same cells. Only then can a bill move to the other (a replaced template)."""
    try:
        ma, mb = a["map"], b["map"]
        if [x["name"] for x in a["sheets"]] != [x["name"] for x in b["sheets"]]:
            return False
        prog = lambda m: [(t["sheet"], t["prev_c"], t.get("cur_c"), t["tot_c"], [l["r"] for l in t["lines"]]) for t in m.get("progress", [])]
        tab = lambda m, k: [(t["sheet"], t["head_row"], t["total_row"], sorted((t.get("cols") or {}).items())) for t in m.get(k, [])]
        one = lambda m, k: (m.get(k) or {}) and (m[k]["sheet"], m[k]["r"], m[k]["c"])
        return (prog(ma) == prog(mb) and tab(ma, "payments") == tab(mb, "payments") and tab(ma, "fees") == tab(mb, "fees")
                and one(ma, "bill_no") == one(mb, "bill_no") and one(ma, "issue_date") == one(mb, "issue_date"))
    except (KeyError, TypeError):
        return False


# ---- the INFINIA company stamp on every page of every bill (01/12/2026) --------------------------------------------
# One stamp for the whole company, uploaded in Settings > Company stamp (an admin can replace it, and set its size and
# place once for every bill). Added on top of each printed page - Preview, "the bill as it will print", PDF, Excel,
# Print, Share - never in the bill's figures or its Undo.
STAMP_KEY, STAMP_POS_KEY = "est_company_stamp", "est_company_stamp_pos"
STAMP_DEFAULT = {"size_mm": 38.0, "right_mm": 0.0, "bottom_mm": 0.0}
_STAMP_CACHE = {}


def company_stamp(db):
    """The stamp as the bill pages draw it: {"data": base64 PNG, "ext", "w", "h" (pixels), "size_mm", "right_mm",
    "bottom_mm"}; None when none is uploaded."""
    row = db.query(models.Setting).filter(models.Setting.key == STAMP_KEY).first()
    if row is None and not _STAMP_CACHE.get("looked"):
        row = _stamp_from_workbooks(db)                  # none uploaded yet: the one in the bills already uploaded
    if not row or not row.value:
        return None
    pos = db.query(models.Setting).filter(models.Setting.key == STAMP_POS_KEY).first()
    tag = (len(row.value), row.value[-40:], pos.value if pos else "")
    hit = _STAMP_CACHE.get("v")
    if hit and hit[0] == tag:
        return hit[1]
    try:
        meta = json.loads(row.value)
        place = dict(STAMP_DEFAULT)
        if pos and pos.value:
            place.update({k: float(v) for k, v in json.loads(pos.value).items() if k in STAMP_DEFAULT})
        st = {"data": meta["png"], "ext": "png", "w": meta["w"], "h": meta["h"], "by": meta.get("by", ""), "on": meta.get("on", ""), **place}
    except (ValueError, KeyError, TypeError):
        return None
    _STAMP_CACHE["v"] = (tag, st)
    return st


def _squareish(im):
    """A picture about as tall as it is wide (a round stamp), from its PNG / JPEG header - no decoding."""
    try:
        raw = base64.b64decode(im.get("data", "")[:400] + "=" * (-len(im.get("data", "")[:400]) % 4))
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
        else:
            from PIL import Image
            w, h = Image.open(io.BytesIO(base64.b64decode(im["data"]))).size
        return w >= 100 and 0.85 <= w / max(1, h) <= 1.15
    except Exception:
        return False


def _stamp_from_workbooks(db):
    """No stamp uploaded in Settings yet: the INFINIA stamp found in the bill workbooks already uploaded is kept as the
    company stamp - the round stamp in coloured ink the bills have carried, the one on the most sheets (912 / 913 /
    914 / 915 / 919 carry the same one on nearly every sheet) - so it is on every bill at once, and Settings shows it
    ("taken from ..."), to be replaced if it is not the right one. Looked for once; one workbook read at a time."""
    import hashlib
    _STAMP_CACHE["looked"] = True
    try:
        seen = {}                                        # picture -> [sheets carrying it, its data, a file it is in]
        ids = [i for (i,) in db.query(EstBillFormat.id).order_by(EstBillFormat.id.desc()).all()]
        for fid in ids:
            f = db.get(EstBillFormat, fid)
            try:
                m = json.loads(f.model or "{}")
            except ValueError:
                continue
            for sh in m.get("sheets", []):
                for im in sh.get("images", []):
                    h = hashlib.sha1(im.get("data", "").encode()).hexdigest()
                    if h in seen:
                        seen[h][0] += 1
                        seen[h][3].add(f.project_id)
                    elif _squareish(im):
                        seen[h] = [1, im["data"], f.filename, {f.project_id}, BE.is_stamp(dict(im))]
            del m
            db.expire(f)
        # the stamp: a square picture in coloured ink, or the square picture carried by the bills of more than one
        # project (a consultant's stamp is on his own projects only; the INFINIA one is on all of them)
        cands = [v for v in seen.values() if v[4] or len(v[3]) >= 2]
        if not cands:
            return None
        n, data, fname = max(cands, key=lambda x: (len(x[3]), x[4], x[0]))[:3]
        from PIL import Image
        I = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGBA")
        buf = io.BytesIO(); I.save(buf, "PNG")
        meta = {"png": base64.b64encode(buf.getvalue()).decode(), "w": I.size[0], "h": I.size[1],
                "by": f"taken from the uploaded bills ({fname})", "on": E.today().isoformat()}
        row = models.Setting(key=STAMP_KEY, value=json.dumps(meta))
        db.add(row)
        db.commit()
        E.M.log_action(db, None, "est_company_stamp", f"company stamp taken from the uploaded bills ({fname}, on {n} sheets; {I.size[0]} x {I.size[1]} px) - "
                       "on every page of every bill; replace it in Settings > Company stamp if it is not the right one")
        return row
    except Exception as e:
        db.rollback()
        print("company stamp not found in the workbooks:", repr(e))
    return None


def stamped(db, model):
    """The bill's model with the company stamp on every printed page (a copy - the kept model is not changed). The
    consultant's own stamp in the template stays where he put it."""
    st = company_stamp(db)
    if not st:
        return model
    m = dict(model)
    m["_company_stamp"] = st
    sheets = []
    for sh in model["sheets"]:
        if sh.get("images"):
            sh = dict(sh)
            sh["images"] = [dict(im, _stamp=False) for im in sh["images"]]   # drawn where they are
        sheets.append(sh)
    m["sheets"] = sheets
    return m


@router.get("/store/est/ipa/stamp/company")
def get_company_stamp(db: Session = Depends(get_db), user: models.User = E.VIEW):
    st = company_stamp(db)
    if not st:
        return {"present": False, **STAMP_DEFAULT}
    return {"present": True, "png": st["data"], "w": st["w"], "h": st["h"], "by": st["by"], "on": st["on"],
            **{k: st[k] for k in STAMP_DEFAULT}}


@router.post("/store/est/ipa/stamp/company")
async def upload_company_stamp(file: UploadFile = File(...), db: Session = Depends(get_db),
                               user: models.User = Depends(E.M.require_screen("settings_company"))):
    """Settings > Company stamp: the INFINIA stamp (PNG with a transparent background, high resolution)."""
    raw = await file.read()
    if len(raw) > 8 * 1024 * 1024:
        raise HTTPException(400, "The stamp image is too big (8 MB at most).")
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        im.load()
        im = im.convert("RGBA")
    except Exception:
        raise HTTPException(400, "That is not an image - upload the stamp as a PNG (transparent background) or JPG.")
    if max(im.size) < 200:
        raise HTTPException(400, f"The stamp is only {im.size[0]} x {im.size[1]} pixels - it would print blurred. Upload a larger one (600 pixels or more).")
    bbox = im.getchannel("A").getbbox()                     # the empty border round it taken off
    if bbox:
        im = im.crop(bbox)
    if max(im.size) > 1200:
        k = 1200 / max(im.size)
        im = im.resize((max(1, round(im.size[0] * k)), max(1, round(im.size[1] * k))), Image.LANCZOS)
    buf = io.BytesIO(); im.save(buf, "PNG", optimize=True)
    meta = {"png": base64.b64encode(buf.getvalue()).decode(), "w": im.size[0], "h": im.size[1],
            "by": user.full_name or user.username, "on": E.today().isoformat()}
    row = db.query(models.Setting).filter(models.Setting.key == STAMP_KEY).first()
    if row:
        row.value = json.dumps(meta)
    else:
        db.add(models.Setting(key=STAMP_KEY, value=json.dumps(meta)))
    db.commit()
    _STAMP_CACHE.clear(); _EXP_CACHE.clear()
    E.M.log_action(db, user.id, "est_company_stamp", f"company stamp {'replaced' if row else 'uploaded'} ({im.size[0]} x {im.size[1]} px) - on every page of every bill")
    return get_company_stamp(db, user)


@router.patch("/store/est/ipa/stamp/company")
def place_company_stamp(payload: dict = Body(...), db: Session = Depends(get_db),
                        user: models.User = Depends(E.M.require_screen("settings_company"))):
    """Its size (mm across) and place (mm in from the bottom-right), once for every bill."""
    place = dict(STAMP_DEFAULT)
    row = db.query(models.Setting).filter(models.Setting.key == STAMP_POS_KEY).first()
    if row and row.value:
        place.update(json.loads(row.value))
    try:
        if "size_mm" in payload:
            place["size_mm"] = min(60.0, max(20.0, float(payload["size_mm"])))
        for k in ("right_mm", "bottom_mm"):
            if k in payload:
                place[k] = min(80.0, max(-10.0, float(payload[k])))
    except (TypeError, ValueError):
        raise HTTPException(400, "Size and place are in millimetres.")
    if row:
        row.value = json.dumps(place)
    else:
        db.add(models.Setting(key=STAMP_POS_KEY, value=json.dumps(place)))
    db.commit()
    _STAMP_CACHE.clear(); _EXP_CACHE.clear()
    E.M.log_action(db, user.id, "est_company_stamp", f"company stamp: {place['size_mm']:.0f} mm across, {place['right_mm']:.0f} mm in from the right, "
                   f"{place['bottom_mm']:.0f} mm up from the bottom")
    return get_company_stamp(db, user)


@router.delete("/store/est/ipa/stamp/company")
def delete_company_stamp(db: Session = Depends(get_db), user: models.User = Depends(E.M.require_screen("settings_company"))):
    row = db.query(models.Setting).filter(models.Setting.key == STAMP_KEY).first()
    if row:
        row.value = ""                                   # kept empty: removed on purpose, not looked for again
    else:
        db.add(models.Setting(key=STAMP_KEY, value=""))
    db.commit()
    _STAMP_CACHE.clear(); _EXP_CACHE.clear()
    E.M.log_action(db, user.id, "est_company_stamp", "company stamp taken off - bills print without it")
    return {"present": False, **STAMP_DEFAULT}


def mapped_cells(model):
    """{sheet: set of (r, c)} - the cells a bill fills from its month's figures (work done, the bill no. and date,
    previous payments, authority fees). What is typed elsewhere (the people who sign, notes) is the office's own."""
    out = {}
    mp = model["map"]
    for t in mp.get("progress", []):
        for ln in t["lines"]:
            for c in (t["prev_c"], t.get("cur_c"), t["tot_c"]):
                if c:
                    out.setdefault(t["sheet"], set()).add((ln["r"], c))
    for k in ("bill_no", "issue_date"):
        if mp.get(k):
            out.setdefault(mp[k]["sheet"], set()).add((mp[k]["r"], mp[k]["c"]))
    for k in ("payments", "fees"):
        for t in mp.get(k, []):
            s = next((x for x in model["sheets"] if x["name"] == t["sheet"]), None)
            for r in range(t["head_row"], t["total_row"] + 1):
                for c in range(1, int((s or {}).get("maxc") or 12) + 1):
                    out.setdefault(t["sheet"], set()).add((r, c))
    return out


def template_fees_out(db, fmt):
    """A template uploaded before its authority payments were taken out (01/12/2026): the APP B lines go out of the
    template. Each bill made on it gets those cells as its own first, so what it shows and prints stays exactly as it
    is (925: IPA 1 keeps its Change Contractor Fee 520.00). Not done - and said why - when a bill has rows put in on
    APP B (its cells are not where the template's are) or a total would move. -> list of (bill, total) kept."""
    m = json.loads(json.dumps(_model(fmt)))
    if "moved_fees" in m:
        return []
    tables = (m.get("map") or {}).get("fees", [])
    sheets = {x["name"]: x for x in m["sheets"]}
    cells = {}
    for t in tables:
        s_ = sheets.get(t["sheet"])
        for r in range(t["head_row"] + 1, t["total_row"]):
            for c in t["cols"].values():
                x = (s_["cells"].get(f"{r},{c}") or {}) if c else {}
                v = x.get("v") if "v" in x else (("=" + x["f"]) if x.get("f") else None)
                if v not in (None, ""):
                    cells.setdefault(t["sheet"], {})[f"{r},{c}"] = v
    bills = db.query(EstBill).filter(EstBill.format_id == fmt.id).all()
    for b in bills:
        if any((_inputs(b).get(sh) or {}).get("_rows") for sh in cells):
            raise ValueError(f"bill {b.label or b.seq} has rows put in on {', '.join(cells)} - for a person to look at")
    t_ = m["map"].get("total_due") or {}
    if t_ and "file_total" not in m:
        m["file_total"] = BE.calculate(m, {}).get(t_["sheet"], {}).get(f"{t_['r']},{t_['c']}")
    before = {b.id: (b.total_due, _inputs(b)) for b in bills}
    found = BE.fees_out(m)
    m["moved_fees"], m["moved_fees_add"] = [], False          # already on the bills they belong to - never added again
    kept = []
    for b in bills:
        was_t = b.updated_at                                  # nothing on the bill changed: its date stays
        inp = before[b.id][1]
        for sh, cs in cells.items():
            for k, v in cs.items():
                inp.setdefault(sh, {}).setdefault(k, v)       # the bill's own cell, as it showed it
        b.inputs = json.dumps(inp)
        b.updated_at = was_t
    fmt.model = json.dumps(m)
    for c_ in (_MODEL_CACHE, _LIST_CACHE):
        c_.pop(fmt.id, None)
    _forget_owed(fmt.id)
    for k_ in [k_ for k_ in _EXP_CACHE if k_[0] == fmt.id]:
        _EXP_CACHE.pop(k_, None)
    for b in bills:
        inp = _inputs(b)
        model = _bill_model(fmt, inp)
        due = BE.calculate(model, inp)
        td = model["map"].get("total_due") or {}
        now = due.get(td.get("sheet"), {}).get(f"{td.get('r')},{td.get('c')}") if td else b.total_due
        if isinstance(b.total_due, (int, float)) and not isinstance(now, (int, float)):
            raise ValueError(f"bill {b.label or b.seq}: its total could not be worked out again")
        if isinstance(now, (int, float)) and isinstance(b.total_due, (int, float)) and abs(now - b.total_due) > 0.005:
            raise ValueError(f"bill {b.label or b.seq} would move from {b.total_due:,.2f} to {now:,.2f}")
        kept.append((b.label or str(b.seq), b.total_due))
    return found, kept


def redo_first_bill(db, fmt, b, user_id=None):
    """A bill format (template) that was taken for "Previous bills - Bill 1": made a template (its figures as IPA 1)
    and its first bill, still a Draft, made again as IPA 1 (01/12/2026). The people who sign and anything else typed
    outside the month's figures are kept. IPA 1's total must come out as the workbook's own total due, or nothing
    changes. -> (old total, new total)."""
    if b.status not in OPEN_STATUS:
        raise ValueError(f"bill {b.label} is {b.status} - not changed")
    old = _inputs(b)
    # the template holds no authority payments: its APP B lines taken out and put on IPA 1 as this bill's
    total_file = None
    m0 = json.loads(json.dumps(_model(fmt)))
    t_ = m0["map"].get("total_due") or {}
    if t_:
        total_file = BE.calculate(m0, {}).get(t_["sheet"], {}).get(f"{t_['r']},{t_['c']}")
    if "moved_fees" not in m0:
        m0["file_total"] = total_file
        m0["moved_fees"] = BE.fees_out(m0)
        m0["moved_fees_add"] = True
    fmt.role = "template_ipa1"
    fmt.model = json.dumps(m0)
    for c_ in (_MODEL_CACHE, _LIST_CACHE):
        c_.pop(fmt.id, None)
    _forget_owed(fmt.id)
    for k_ in [k_ for k_ in _EXP_CACHE if k_[0] == fmt.id]:
        _EXP_CACHE.pop(k_, None)
    model = _model(fmt)
    keep = mapped_cells(model)
    issue = b.issue_date or E.today()
    new = BE.first_bill(model, True, issue)
    names = {x["name"] for x in model["sheets"]}
    for sh, cells in old.items():
        if sh not in names or not isinstance(cells, dict) or cells.get("_rows"):
            continue                                  # bill options, pages; rows put in on the old bill (its cells are not where the template's are)
        for k in ("_fmt", "_rowh"):                   # the office's own formatting
            if cells.get(k) and k not in new.get(sh, {}):
                new.setdefault(sh, {})[k] = cells[k]
        for k, v in cells.items():
            if not re.match(r"^\d+,\d+$", k):
                continue
            r, c = (int(x) for x in k.split(","))
            if (r, c) not in keep.get(sh, set()) and k not in new.get(sh, {}):
                new.setdefault(sh, {})[k] = v
    model = _bill_model(fmt, new)
    new = BE.without_contract_value(model, new)
    new, values = _calc(model, new)
    own = total_file                                  # the file's own total, as uploaded (its fees in it)
    b_due0 = b.total_due
    b.inputs = json.dumps(new)
    if user_id:
        b.updated_by = user_id
    _save_totals(b, model, values)
    if isinstance(own, (int, float)) and abs((b.total_due or 0) - own) > 0.005:
        raise ValueError(f"IPA 1 would total {b.total_due:,.2f}, the workbook {own:,.2f}")
    return b_due0, b.total_due, old


def next_source(db, pid, cid=None):
    """What the next bill is made from -> (format, last bill or None). The last bill made in the app (with every
    line, section and page added on it) - or a bill from before the app uploaded with a higher bill no. With no
    bill at all: the latest bill from before the app, else the bill format (template) - then the new bill is IPA 1.
    The template is never a previous bill (01/12/2026)."""
    fmt = _current_format(db, pid, cid)
    q = db.query(EstBill).filter(EstBill.project_id == pid)
    if cid:
        q = q.filter(EstBill.contract_id == int(cid))
    last = q.order_by(EstBill.seq.desc(), EstBill.id.desc()).first()
    if last is not None:
        fno = None
        if fmt is not None:
            fno = _format_no(fmt)          # the same reading as the current format's - not just its file name
        if fmt is None or _bill_num(last.label or last.seq) >= (fno or [0])[0] or fmt.id == last.format_id:
            return db.get(EstBillFormat, last.format_id), last
    return (fmt or _current_template(db, pid, cid)), None


def _format_no(f):
    """An uploaded workbook's bill no. [number, as written] - its bill no. cell, else its file name."""
    n = (_LIST_CACHE.get(f.id) or {}).get("no")
    if n is None:
        try:
            n = _fmt_no(json.loads(f.model or "{}"), f.filename)
        except ValueError:
            n = _fmt_no(None, f.filename)
    return n


def _current_format(db, pid, cid=None):
    """The latest bill from before the app: the uploaded bill with the highest bill no. (not the one uploaded last).
    A bill format (template) is never one."""
    q = db.query(EstBillFormat).filter(EstBillFormat.project_id == pid, ~EstBillFormat.role.like("template%") | EstBillFormat.role.is_(None))
    if cid:
        q = q.filter(EstBillFormat.contract_id == int(cid))
    best = None
    for f in q.all():
        n = _format_no(f)
        if best is None or (n[0], f.id) > best[0]:
            best = ((n[0], f.id), f)
    return best[1] if best else None


@router.get("/store/est/ipa/format/{fid}/sheet/{i}")
def format_sheet(fid: int, i: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    """A previous bill as uploaded, one sheet at a time, to read - nothing typed in."""
    fmt = _get(db, EstBillFormat, fid)
    model = _model(fmt)
    shown = [k for k, x in enumerate(model["sheets"]) if x.get("visible", True)]
    if not shown:
        raise HTTPException(404, "This workbook has no sheets to show.")
    i = i if i in shown else shown[0]
    values = BE.calculate(model, {})
    wm = BR.autowrap(model, values)                      # long table text wraps in its cell, the row grows to show it
    html, w, h = BR.sheet_html(wm, wm["sheets"][i], values, {}, edit=False, grow=BR.row_fit(wm, wm["sheets"][i], values))
    return {"html": html, "width": w, "height": h, "name": model["sheets"][i]["name"], "i": i, "css": BR.SHEET_CSS,
            "sheets": [{"i": k, "name": model["sheets"][k]["name"]} for k in shown], "file": fmt.filename, "no": _fmt_no(model, fmt.filename)}


@router.get("/store/est/ipa/bill/{bid}")
def get_bill(bid: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    b = _get(db, EstBill, bid)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    inputs = _refresh_carry(db, b, fmt, inputs)
    model = _bill_model(fmt, inputs)
    if (b.status or "Draft") in OPEN_STATUS:
        fixed = BE.with_fee_totals(model, inputs)        # a "Current Bill" sub-total taking in earlier bills' fees (19/12/2026)
        if fixed is not inputs:
            new_in, new_v = _calc(model, fixed)
            old_v = BE.calculate(model, inputs)
            fee_of = lambda vv: [round(float(vv.get(t["sheet"], {}).get(f"{t['total_row']},{t['cols']['amount']}") or 0), 2)
                                 for t in model.get("map", {}).get("fees", [])]
            if fee_of(new_v) != fee_of(old_v) or abs((_facts(model, new_v).get("total_due") or 0) - (b.total_due or 0)) >= 0.005:
                _undo_skip()                             # saved only when it changes what the bill claims
                inputs = new_in
                b.inputs = json.dumps(inputs)
                _save_totals(b, model, new_v)
                db.commit()
    values = BE.calculate(model, inputs)
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    out = _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))
    try:
        return _mark_carried_copies(db, b, out)
    except Exception:                                     # a note only - never in the way of opening the bill
        import logging
        logging.getLogger("est_bills").exception("bill %s: carried copies note", b.id)
        return out


@router.get("/store/est/ipa/bill/{bid}/sheet/{i}")
def bill_sheet(bid: int, i: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    """One sheet of the bill as laid out by the consultant, the cells staff may type in marked."""
    b = _get(db, EstBill, bid)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    if not (0 <= i < len(model["sheets"])):
        raise HTTPException(404, "No such sheet.")
    inputs = _print_ready(model, inputs, b.status)
    book = BE.Book(model, inputs)
    values = book.all_values()
    s = model["sheets"][i]
    typed = inputs.get(s["name"]) or {}               # only a formula typed on the bill is flagged (the consultant's own
    circ = {f"{r},{c}" for (shn, r, c) in getattr(book, "circ", set()) if shn == s["name"] and f"{r},{c}" in typed}   # loops keep Excel's figures)
    mark = {}
    for t in model.get("map", {}).get("progress", []):
        if t["sheet"] == s["name"]:
            for ln in t["lines"]:
                mark[f"{ln['r']},{t['tot_c']}"] = "tot"
    sm = stamped(db, signed_model(model, _signs(b), _sig_store(db)))    # the INFINIA stamp under the sheet too
    html, w, h = BR.sheet_html(sm, sm["sheets"][i], values, inputs, edit=b.status in ("Draft", RETURNED), mark=mark, circ=circ)
    return {"html": html, "width": w, "height": h, "name": s["name"], "css": BR.SHEET_CSS,
            "remarks": bool(BE.remarks_cols(s, model["styles"])), "clear_remarks": bool((inputs.get("_opts") or {}).get("clear_remarks")),
            "pages": _page_starts(model, s, inputs, values), "manual": sorted(int(x) + 1 for x in (s.get("print") or {}).get("breaks") or [])}


def _page_starts(model, s, inputs, values):
    """The first row of every printed page after the first (for the A4 lines on the screen)."""
    try:
        pl = BR.page_plan(model, s, inputs, values)
        return [own[0] for _, own in pl["pages"][1:] if own]
    except Exception:
        return []


@router.post("/store/est/ipa/bill/{bid}/opts")
def bill_opts(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Choices for the next bill: {"clear_remarks": true} = the next bill starts with the Remarks empty (kept by default)."""
    b = _get(db, EstBill, bid)
    _why("Clear remarks for next bill", "sheets")
    if b.status == "Paid" and user.role != "admin":
        raise HTTPException(400, "A paid bill cannot be changed.")
    _guard(b, user)
    inputs = _inputs(b)
    o = dict(inputs.get("_opts") or {})
    if "clear_remarks" in payload:
        if payload.get("clear_remarks"):
            o["clear_remarks"] = True
        else:
            o.pop("clear_remarks", None)
    if o:
        inputs["_opts"] = o
    else:
        inputs.pop("_opts", None)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    db.commit()
    return {"clear_remarks": bool(o.get("clear_remarks"))}


# ---------------------------------------------------------------------------------------------------- the format

_PARTS = os.path.join(tempfile.gettempdir(), "infinia_ipa_parts")


@router.post("/store/est/ipa/format/part")
async def upload_part(upload_id: str = Form(...), index: int = Form(...), file: UploadFile = File(...), user: models.User = E.VIEW):
    """A big workbook comes in pieces (the web server takes about 1 MB per request); put together by upload_format."""
    if not re.fullmatch(r"[a-f0-9]{16,40}", upload_id) or not (0 <= index < 60):
        raise HTTPException(400, "Bad upload.")
    os.makedirs(_PARTS, exist_ok=True)
    data = await file.read()
    with open(os.path.join(_PARTS, f"{user.id}_{upload_id}_{index:02d}"), "wb") as f:
        f.write(data)
    return {"ok": True, "bytes": len(data)}


def _joined(user_id, upload_id, parts):
    if not re.fullmatch(r"[a-f0-9]{16,40}", upload_id) or not (1 <= parts <= 60):
        raise HTTPException(400, "Bad upload.")
    out = b""
    for i in range(parts):
        fp = os.path.join(_PARTS, f"{user_id}_{upload_id}_{i:02d}")
        if not os.path.exists(fp):
            raise HTTPException(400, "Part of the file did not arrive - please upload it again.")
        with open(fp, "rb") as f:
            out += f.read()
        os.remove(fp)
    return out


@router.get("/store/est/ipa/xls-check")
def xls_check(user: models.User = E.VIEW):
    """Read-only: can this server turn an old .xls bill into .xlsx? Runs LibreOffice on a two-cell sheet made
    on the spot (nothing saved) and says what happened - which program, how long, and any error it printed."""
    import getpass, shutil, subprocess, time
    exe = shutil.which("soffice") or shutil.which("libreoffice")
    out = {"soffice": exe or "", "user": getpass.getuser(), "path": os.environ.get("PATH", "")}
    if not exe:
        out["ok"] = False; out["why"] = "LibreOffice is not installed on the server"
        return out
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "t.csv")
        with open(src, "w") as f:
            f.write("a,b\n1,2\n")
        t = time.time()
        try:
            r = subprocess.run([exe, "--headless", "--norestore", f"-env:UserInstallation=file://{d}/lo", "--convert-to", "xlsx",
                                "--outdir", d, src], capture_output=True, timeout=150, env={**os.environ, "HOME": d})
            out.update({"rc": r.returncode, "stdout": r.stdout.decode(errors="ignore")[-400:], "stderr": r.stderr.decode(errors="ignore")[-600:]})
        except Exception as ex:
            out["error"] = f"{type(ex).__name__}: {ex}"
        out["seconds"] = round(time.time() - t, 1)
        out["ok"] = os.path.exists(os.path.join(d, "t.xlsx"))
    return out


@router.post("/store/est/ipa/format")
async def upload_format(project_id: int = Form(...), name: str = Form(""), file: UploadFile = File(None), contract_id: str = Form(""),
                        upload_id: str = Form(""), parts: int = Form(0), filename: str = Form(""), force: str = Form(""),
                        role: str = Form(""), replaces: str = Form(""),
                        db: Session = Depends(get_db), user: models.User = E.VIEW):
    """A workbook uploaded. role (01/12/2026): "template" / "template_ipa1" = Upload bill format - a template, never a
    bill ("template_ipa1": its figures are IPA 1's); "previous" (or none) = a bill from before the app. replaces = the
    template it takes the place of."""
    E._project(db, project_id)
    role = role if role in ("template", "template_ipa1", "previous") else ""
    old_t = None
    if str(replaces).strip().isdigit():
        old_t = _get(db, EstBillFormat, int(replaces))
        if old_t.project_id != project_id or not is_template(old_t):
            raise HTTPException(400, "That is not this project's bill format.")
        role = role if role.startswith("template") else old_t.role
    cid = E._contract_ok(db, project_id, int(contract_id) if str(contract_id).strip().isdigit() else None)
    if file is None:
        if not upload_id:
            raise HTTPException(400, "Pick the Excel bill.")
        data = _joined(user.id, upload_id, parts)

        class _F:                                         # the pieces put back together, named as picked
            pass
        file = _F(); file.filename = filename or "bill.xlsx"
    else:
        data = await file.read()
    if not data:
        raise HTTPException(400, "That file is empty.")
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(400, "That workbook is over 25 MB - remove pictures it does not need and upload it again.")
    try:
        if (file.filename or "").lower().endswith(".xls") or data[:4] == b"\xd0\xcf\x11\xe0":   # old Excel: converted here, kept as .xlsx
            data = BE.xls_to_xlsx(data)
            file.filename = re.sub(r"\.xls$", "", file.filename or "bill", flags=re.I) + ".xlsx"
        model = BE.read_format(data, file.filename or "")
    except BE.BillError as e:
        raise HTTPException(400, str(e))
    chk = BE.check_against_excel(model)
    mp = model["map"]
    if not mp.get("progress"):
        raise HTTPException(400, "No lines with Previous % / Total % were found in this workbook. Upload the bill as sent to the consultant "
                                 "(the sheets with the % of work done).")
    # A formula that does not give Excel's own figure here would make every bill from this format wrong: the upload
    # stops and says which, and goes ahead only when the person chooses to (force=1) after checking.
    if chk.get("mismatch") and str(force) != "1":
        from fastapi.responses import JSONResponse
        n = chk["mismatch"]
        return JSONResponse(status_code=409, content={
            "detail": f"{n} of {chk['formulas']} formulas in this workbook {'does' if n == 1 else 'do'} not give Excel's own figure here - bills made from it could be wrong.",
            "different": chk["different"][:10], "formulas": chk["formulas"], "same": chk["same"], "mismatch": chk["mismatch"]})
    fees_found = []
    carry_fees = None
    if old_t is not None and not db.query(EstBill).filter(EstBill.format_id == old_t.id).count():
        om_ = _model(old_t)                          # no bill yet: what was held out of it is still to go on IPA 1
        carry_fees = (om_.get("moved_fees") or [], om_.get("moved_fees_add"))
    if role.startswith("template"):
        # 01/12/2026: the template holds no authority payments - APP B's lines taken out (its layout, formulas and
        # total row stay). The lines found go on IPA 1 only when the person says so; never again on a Replace.
        t0 = model["map"].get("total_due") or {}
        if t0:                                       # the file's own total, as uploaded (its fees in it)
            model["file_total"] = BE.calculate(model, {}).get(t0["sheet"], {}).get(f"{t0['r']},{t0['c']}")
        fees_found = BE.fees_out(model)
        model["moved_fees"] = [] if old_t is not None else fees_found
        model["moved_fees_add"] = None if fees_found and old_t is None else False     # None: not answered yet
        if carry_fees and carry_fees[0]:
            model["moved_fees"], model["moved_fees_add"] = carry_fees
    f = EstBillFormat(project_id=project_id, contract_id=cid, name=(name or "").strip()[:120] or re.sub(r"\.xlsx?$", "", file.filename or "Bill format", flags=re.I)[:120],
                      filename=(file.filename or "")[:200], data=data, model=json.dumps(model), checked=json.dumps(chk), created_by=user.id,
                      role=role)
    if old_t is not None and f.contract_id != old_t.contract_id:
        f.contract_id = old_t.contract_id
    db.add(f)
    db.flush()
    kept, fits = [], True
    if old_t is not None:
        # replaced: bills still being made move to the new layout and formulas when their typed cells fit it;
        # bills sent, approved or paid keep the format they were issued with
        fits = same_layout(_model(old_t), model)
        for b in db.query(EstBill).filter(EstBill.format_id == old_t.id).all():
            if b.status in OPEN_STATUS:
                if fits:
                    b.format_id = f.id
                    inp_ = _inputs(b)
                    m_ = _bill_model(f, inp_)
                    inp_, v_ = _calc(m_, inp_)
                    b.inputs = json.dumps(inp_)
                    _save_totals(b, m_, v_)          # its totals as the new file works them out
                else:
                    kept.append(b.label or str(b.seq))
        old_t.role = "template_old"
    db.commit()
    if old_t is not None and db.query(EstBill).filter(EstBill.format_id == old_t.id).count() == 0:
        db.delete(old_t)                                 # nothing issued on it: the old template goes
        db.commit()
        for c_ in (_MODEL_CACHE, _LIST_CACHE, _RECHECK):
            c_.pop(old_t.id, None)
        _forget_owed(old_t.id)
    what = {"template": "bill format (template)", "template_ipa1": "bill format (template, its figures as IPA 1)",
            "previous": "previous bill", "": "bill workbook"}[role]
    E.M.log_action(db, user.id, "est_bill_format", f"project #{project_id}: {what} {f.filename} ({chk['same']}/{chk['formulas']} formulas as Excel)"
                   + (f" - replaces {old_t.filename}" if old_t is not None else ""))
    return {"id": f.id, "role": role, "kept_old_layout": kept, "fees_found": [] if old_t is not None else fees_found, "layout_changed": old_t is not None and not fits, "formulas": chk["formulas"], "same": chk["same"], "different": chk["different"][:10],
            "lines": sum(len(t["lines"]) for t in mp["progress"]), "sheets": [t["sheet"] for t in mp["progress"]],
            "bill_no": bool(mp.get("bill_no")), "issue_date": bool(mp.get("issue_date")), "total_due": bool(mp.get("total_due")),
            "payments": bool(mp.get("payments"))}


@router.post("/store/est/ipa/format/{fid}/fees")
def template_fees(fid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """The answer to "1 authority payment found (520.00). Add it to IPA 1?" (01/12/2026): {"add": true|false}. The
    lines were taken out of the template on uploading; they go on IPA 1 as this bill's when the answer is yes."""
    f = _get(db, EstBillFormat, fid)
    if not is_template(f):
        raise HTTPException(400, "That is not a bill format (template).")
    m = json.loads(f.model or "{}")
    if db.query(EstBill).filter(EstBill.format_id == fid).count():
        raise HTTPException(400, "IPA 1 is made already - type the authority payment on its Authority fees step.")
    m["moved_fees_add"] = bool(payload.get("add"))
    f.model = json.dumps(m)
    db.commit()
    _MODEL_CACHE.pop(fid, None); _LIST_CACHE.pop(fid, None); _forget_owed(fid)
    for k in [k for k in _EXP_CACHE if k[0] == fid]:
        _EXP_CACHE.pop(k, None)
    lines = m.get("moved_fees") or []
    E.M.log_action(db, user.id, "est_bill_format", f"bill format #{fid} {f.filename}: {len(lines)} authority payment(s) "
                   f"({sum(float(x.get('amount') or 0) for x in lines if isinstance(x.get('amount'), (int, float))):,.2f}) "
                   + ("to go on IPA 1" if m["moved_fees_add"] else "not put on any bill"))
    return {"ok": True, "add": m["moved_fees_add"]}


@router.patch("/store/est/ipa/format/{fid}")
def move_format(fid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Which contract a bill format (and the bills made on it) belongs to."""
    f = _get(db, EstBillFormat, fid)
    cid = E._contract_ok(db, f.project_id, payload.get("contract_id"))
    f.contract_id = cid
    db.query(EstBill).filter(EstBill.format_id == fid).update({"contract_id": cid}, synchronize_session=False)
    db.commit()
    E.M.log_action(db, user.id, "est_bill_format_moved", f"bill format #{fid} {f.filename} -> contract #{cid}")
    return {"ok": True}


@router.delete("/store/est/ipa/format/{fid}")
def delete_format(fid: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    f = _get(db, EstBillFormat, fid)
    n = db.query(EstBill).filter(EstBill.format_id == fid).count()
    issued = db.query(EstBill).filter(EstBill.format_id == fid, ~EstBill.status.in_(OPEN_STATUS)).count()
    if is_template(f) and issued:
        raise HTTPException(400, f"{issued} bill(s) sent or approved on this bill format keep it - use Replace to change the layout for new bills.")
    if n and user.role != "admin":
        raise HTTPException(400, f"{n} bill(s) are made on this format - only an admin can remove it (and they go with it).")
    db.query(EstBill).filter(EstBill.format_id == fid).delete(synchronize_session=False)
    db.delete(f)
    db.commit()
    _MODEL_CACHE.pop(fid, None); _LIST_CACHE.pop(fid, None); _forget_owed(fid); _RECHECK.pop(fid, None)
    for k in [k for k in _EXP_CACHE if k[0] == fid]:
        _EXP_CACHE.pop(k, None)
    E.M.log_action(db, user.id, "est_bill_format_removed", f"bill format #{fid} {f.filename}")
    return {"ok": True}


# ---------------------------------------------------------------------------------------------------- the bills

@router.post("/store/est/ipa/new")
def new_bill(payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Next month's bill: from the last bill on this format (or the format itself for the first one)."""
    pid = int(payload.get("project_id") or 0)
    E._project(db, pid)
    fid = int(payload.get("format_id") or 0)
    cid = payload.get("contract_id")
    q = db.query(EstBillFormat).filter(EstBillFormat.project_id == pid)
    if cid:
        q = q.filter(EstBillFormat.contract_id == int(cid))
    if fid:
        fmt = _get(db, EstBillFormat, fid)
        last = (db.query(EstBill).filter(EstBill.format_id == fmt.id).order_by(EstBill.seq.desc(), EstBill.id.desc()).first())
    else:
        fmt, last = next_source(db, pid, cid)      # the latest bill - with whatever was added on it
    if not fmt or fmt.project_id != pid:
        raise HTTPException(400, "Upload the bill format for this " + ("contract" if cid else "project") + " first.")
    if last is not None and is_template(db.get(EstBillFormat, last.format_id)):
        # the template was replaced since the last bill: the new one is used when the bill's cells fit it
        cur_t = _current_template(db, pid, fmt.contract_id)
        if cur_t and cur_t.id != fmt.id and same_layout(_model(fmt), _model(cur_t)):
            fmt = cur_t
    first_from = None
    prev_inputs = _inputs(last) if last else {}
    model = _bill_model(fmt, prev_inputs)
    if last is None and is_template(fmt):
        fm0 = _model(fmt)
        if fm0.get("moved_fees") and fm0.get("moved_fees_add") is None:
            n_ = len(fm0["moved_fees"])
            raise HTTPException(400, f"First answer on the Primary template: {n_} authority payment{'s' if n_ > 1 else ''} found "
                                     f"({sum(x['amount'] for x in fm0['moved_fees'] if isinstance(x.get('amount'), (int, float))):,.2f}) - add to IPA 1?")
        # IPA 1 from the bill format (template): every Previous is 0; the template's figures are this bill's only
        # when the person said so on uploading
        inputs = BE.first_bill(model, fmt.role == "template_ipa1", E.today())
        first_from = fmt
    else:
        prev_values = BE.calculate(model, prev_inputs)
        inputs = BE.roll_over(model, prev_inputs, prev_values, E.today())
    model = _bill_model(fmt, inputs)                       # rows the roll-over put in (a heading for this bill's fees)
    for sh_, inp_ in inputs.items():                       # last bill's carried lines are history now; this bill carries afresh
        if isinstance(inp_, dict):
            inp_.pop("_carry", None)
    inputs = mark_unpaid_pending(model, inputs)            # an earlier bill with no money in yet: Pending, carried in full
    inputs = BE.without_contract_value(model, inputs)      # no "Revised Contract Value" row on page 1 (30/11/2026)
    for sh_, inp_ in inputs.items():                       # a held fee is never history: it comes back below as this bill's
        if isinstance(inp_, dict):
            inp_.pop("_held", None)
    if last is not None and fees_held(prev_inputs):        # the last bill held its authority fees: claimed on this one
        inputs = bring_held(prev_inputs, fmt, model, inputs)
        model = _bill_model(fmt, inputs)
    inputs, values = _calc(model, inputs)
    seq = (db.query(func.max(EstBill.seq)).filter(EstBill.project_id == pid, *([EstBill.contract_id == fmt.contract_id] if fmt.contract_id else [])).scalar() or 0) + 1
    carried = {}
    for k, v in (_signs(last) if last else {}).items():     # the same people sign next month - each signs afresh
        carried[k] = {"name": v.get("name"), "title": v.get("title"), "step": v.get("step", 1)}
    for k, v in (_signs(last) if last else {}).items():     # a line taken off stays off
        if v.get("removed"):
            carried[k] = {"removed": True, "step": v.get("step", 1), "was": v.get("was")}
    b = EstBill(project_id=pid, format_id=fmt.id, contract_id=fmt.contract_id, seq=seq, status="Draft", inputs=json.dumps(inputs), created_by=user.id, updated_by=user.id,
                signs=json.dumps(carried) if carried else "")
    try:                                                    # a payment still Pending: its authority fees carried onto this bill
        inputs = _sync_carry(db, b, fmt, inputs)
        model = _bill_model(fmt, inputs)
        inputs, values = _calc(model, inputs)
        b.inputs = json.dumps(inputs)
    except Exception as e:
        print("carried fees not set on the new bill:", e)
    try:                                                    # the four lines of Cover & details, the same on every bill
        apply_roles(b, model, inputs, ((_cover(model, values) or {}).get("facts") or {}).get("consultant") or "")
        inputs, values = _calc(model, inputs)
        b.inputs = json.dumps(inputs)
    except Exception as e:
        print("signers not set on the new bill:", e)
    _save_totals(b, model, values)
    db.add(b)
    db.commit()
    E.M.log_action(db, user.id, "est_bill_new", f"project #{pid}: bill {b.label} started")
    warn = ""
    if first_from is not None:                    # IPA 1 checked against what the person said on uploading
        if first_from.role == "template_ipa1":
            fm_ = _model(first_from)
            t_ = fm_["map"].get("total_due") or {}
            own = fm_["file_total"] if "file_total" in fm_ else (
                BE.calculate(fm_, {}).get(t_.get("sheet"), {}).get(f"{t_.get('r')},{t_.get('c')}") if t_ else None)
            if isinstance(own, (int, float)) and not fm_.get("moved_fees_add"):     # its fees left off IPA 1 on purpose
                own -= sum(x["amount"] for x in fm_.get("moved_fees") or [] if isinstance(x.get("amount"), (int, float)))
            if isinstance(own, (int, float)) and abs((b.total_due or 0) - own) > 0.005:
                warn = (f"IPA 1 comes to AED {b.total_due or 0:,.2f}, the file says {own:,.2f}: the file shows earlier payments or "
                        "earlier figures, and IPA 1 has none. Check IPA 1 against the file before sending.")
        elif abs(b.total_due or 0) > 0.005 or abs(b.work_done or 0) > 0.005:
            warn = (f"The file is used as layout only, but IPA 1 already comes to AED {b.total_due or 0:,.2f} - figures typed in the file "
                    "outside the Previous % / Total % lines (a lump sum on the Summary, say). Clear them on IPA 1 before sending.")
    return {"id": b.id, "warn": warn}


def _parse(v):
    if v is None or isinstance(v, (int, float, bool)):
        return v
    s = str(v)
    if s.startswith("="):
        BE.parse_formula(s[1:], "x")              # refused here if it cannot be read
        return s
    return s


@router.put("/store/est/ipa/bill/{bid}")
def save_bill(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Typed cells changed: {"set": {sheet: {"r,c": value or null (back to the format's)}}, "notes": ...}."""
    b = _get(db, EstBill, bid)
    w = payload.get("why") or {}
    cells_ = [(sh_, k_) for sh_, cs in (payload.get("set") or {}).items() for k_ in (cs or {})]
    if cells_:
        sh0, k0 = cells_[0]
        try:
            r0, c0 = (int(x) for x in k0.split(","))
            a0 = BE.get_column_letter(c0) + str(r0)
        except Exception:
            a0 = k0
        _why(w.get("label") or (f"Typing in {a0}" if len(cells_) == 1 else f"{len(cells_)} cells changed"), w.get("page") or "", w.get("sheet") or sh0, k0)
    if b.status == "Paid" and user.role != "admin":
        raise HTTPException(400, "A paid bill cannot be changed.")
    _guard(b, user)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    names = {s["name"]: s for s in model["sheets"]}
    for sh, cells in (payload.get("set") or {}).items():
        s = names.get(sh)
        if not s:
            raise HTTPException(400, f"No sheet called {sh}.")
        for k, v in (cells or {}).items():
            if not re.match(r"^\d+,\d+$", k):
                raise HTTPException(400, "Bad cell.")
            if not BR.editable(model, s, k, inputs):
                raise HTTPException(400, f"{sh} {k}: that figure is worked out by the sheet - change what it comes from.")
            if _fee_held_row(model, inputs, sh, int(k.split(",")[0])):
                raise HTTPException(400, HELD_MSG)
            import est_vobill as _VI
            why_locked = _VI.locked(model, inputs, sh, k)
            if why_locked:
                raise HTTPException(400, why_locked)
            if v is None:
                inputs.get(sh, {}).pop(k, None)
                continue
            try:
                inputs.setdefault(sh, {})[k] = _parse(v)
            except BE.BillError:
                raise HTTPException(400, f"That formula cannot be read: {v}")
    _unhide_typed_fees(model, inputs, payload.get("set") or {})
    if any(sh_ in (payload.get("set") or {}) for sh_ in {t["sheet"] for t in model.get("map", {}).get("fees", [])}):
        inputs = BE.with_fee_totals(model, inputs)       # a fee typed: "Sub-Total from Current Bill" takes every line in (04/12/2026)
    mp = model.get("map", {})
    if payload.get("issue_date") and mp.get("issue_date"):
        try:
            d = date.fromisoformat(str(payload["issue_date"])[:10])
        except ValueError:
            raise HTTPException(400, "Pick the issue date.")
        x = mp["issue_date"]
        inputs.setdefault(x["sheet"], {})[f"{x['r']},{x['c']}"] = BE.date_input(model, d)
    if payload.get("bill_no") not in (None, "") and mp.get("bill_no"):
        x = mp["bill_no"]
        v = str(payload["bill_no"]).strip()[:40]
        inputs.setdefault(x["sheet"], {})[f"{x['r']},{x['c']}"] = int(v) if v.isdigit() else v
    if isinstance(payload.get("signs"), dict):
        sg = _signs(b)
        places = mp.get("signs", [])
        groups = {g["key"]: g for g in _groups(model)}
        rows_now = {x["key"]: x for x in _role_rows(b, model, {})[0]} if _roles_on(b) else {}
        for k, want in payload["signs"].items():
            g = groups.get(k)
            row = rows_now.get(k)
            if row and isinstance(want, dict) and not want.get("removed"):
                if row["ext"]:
                    want = dict(want, name=str(want.get("name") or "").strip()[:120], title=str(want.get("title") or "").strip()[:80])
                else:
                    nm = _role_name({"people": row["options"]}, str(want.get("name") or ""))
                    if want.get("name") and not nm:
                        raise HTTPException(400, f"{row['label']}: pick one of {', '.join(row['options'])}.")
                    want = dict(want, name=nm, title=row["title"])
                if not g:                                    # a line the format has no place for: kept with the bill only
                    prev = {x: v for x, v in (sg.get(k) or {}).items() if x not in ("removed", "was")}
                    if not same_person(prev.get("name") or "", want["name"]):
                        prev = {}
                    sg[k] = dict(prev, name=want["name"], title=want["title"], step=row["step"])
                    continue
            if not g or not isinstance(want, dict):
                continue
            if want.get("removed"):                      # nobody signs here on this bill: name, designation and picture off
                sg[k] = {"removed": True, "step": _step_of(g["labels"]), "was": (sg.get(k) or {}).get("name") or g["orig"]}
                for pi in g["places"]:
                    p = places[pi]
                    inputs.setdefault(p["sheet"], {})[f"{p['name']['r']},{p['name']['c']}"] = (p["name"]["prefix"] or "").rstrip()
                    if p.get("title"):
                        inputs[p["sheet"]][f"{p['title']['r']},{p['title']['c']}"] = ""
                continue
            name = str(want.get("name") or "").strip()[:80] if (row and "name" in want) else (str(want.get("name") or "").strip()[:80] or (sg.get(k) or {}).get("was") or g["orig"])
            title = str(want.get("title") if want.get("title") is not None else g["orig_title"]).strip()[:80]
            prev = {x: v for x, v in (sg.get(k) or {}).items() if x not in ("removed", "was")}
            if not same_person(prev.get("name") or g["orig"], name):
                prev = {}                                  # another person: they sign afresh
            sg[k] = dict(prev, name=name, title=title, step=_step_of(g["labels"]))
            for pi in g["places"]:                       # the name and designation printed where the format has them
                p = places[pi]
                inputs.setdefault(p["sheet"], {})[f"{p['name']['r']},{p['name']['c']}"] = (p["name"]["prefix"] or "") + name
                if p.get("title") and title:
                    inputs[p["sheet"]][f"{p['title']['r']},{p['title']['c']}"] = title
        b.signs = json.dumps(sg)
    if "notes" in payload:
        b.notes = str(payload.get("notes") or "")[:2000]
    pend_was = BE.pending_rows(model, _inputs(b))
    pend_now = BE.pending_rows(model, inputs)
    if (b.status or "Draft") in OPEN_STATUS:
        try:                                              # the fees of a bill still Pending carried onto this one
            inputs = _sync_carry(db, b, fmt, inputs)
            model = _bill_model(fmt, inputs)
        except Exception:
            import logging
            logging.getLogger("est_bills").exception("bill %s: carried fees", bid)
    try:
        inputs, values = _calc(model, inputs)
    except HTTPException:
        raise
    except Exception as e:                                  # never a bare "Something went wrong": say what, keep the bill as it was
        import logging
        logging.getLogger("est_bills").exception("bill %s: could not work out", bid)
        raise HTTPException(400, f"That change could not be worked out on the consultant's sheet ({type(e).__name__}). Nothing was saved - please tell the office.")
    b.inputs = json.dumps(inputs)
    b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    for sh_ in set(pend_was) | set(pend_now):           # Pending <-> Received, in the activity log
        for r_ in sorted(set(pend_was.get(sh_, [])) ^ set(pend_now.get(sh_, []))):
            p_ = next((x for x in model["map"].get("payments", []) if x["sheet"] == sh_), None)
            nm = values.get(sh_, {}).get(f"{r_},{p_['cols'].get('desc')}") if p_ else ""
            E.M.log_action(db, user.id, "est_bill_pending", f"bill #{bid} {b.label}: {nm or 'row ' + str(r_)} "
                           + ("Received -> Pending" if r_ in pend_now.get(sh_, []) else "Pending -> Received")
                           + f" ({datetime.now().strftime('%d/%m/%Y %H:%M')})")
    _log_fee_change(db, user, b, model, values, payload.get("set") or {})
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))


def _log_fee_change(db, user, b, model, values, changed):
    """An authority fee typed (on step 4 or on the sheet itself): one line in the activity log with the line and the
    sub-total of this bill now (04/12/2026)."""
    for t in model.get("map", {}).get("fees", []):
        rows = {int(k.split(",")[0]) for k in (changed.get(t["sheet"]) or {}) if re.match(r"^\d+,\d+$", k)}
        rows = {r for r in rows if t["head_row"] < r < t["total_row"]}
        if not rows:
            continue
        vals, c = values.get(t["sheet"], {}), t["cols"]
        what = "; ".join(" | ".join(BE.general(vals.get(f"{r},{c[k]}")).strip() for k in ("desc", "ref", "amount") if c.get(k)) for r in sorted(rows))
        tot = vals.get(f"{t['total_row']},{c['amount']}")
        E.M.log_action(db, user.id, "est_bill_fee", f"bill #{b.id} {b.label}: authority fee on {t['sheet'].strip()} - {what[:200]}; "
                       f"sub-total this bill {tot if not isinstance(tot, (int, float)) else f'{tot:,.2f}'} ({datetime.now().strftime('%d/%m/%Y %H:%M')})")


@router.post("/store/est/ipa/bill/{bid}/status")
def bill_status(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    b = _get(db, EstBill, bid)
    st = str(payload.get("status") or "")
    if st not in STATUSES:
        raise HTTPException(400, "Pick a status.")
    if st == RETURNED and b.status != RETURNED:
        raise HTTPException(400, "A bill is returned to the person who prepared it with Reject (Approve & send).")
    b.status, b.updated_by = st, user.id
    if st not in ("Draft", RETURNED):                                  # approved / submitted: read-only, its undo history goes
        db.query(EstBillHist).filter(EstBillHist.bill_id == b.id).delete(synchronize_session=False)
    db.commit()
    E.M.log_action(db, user.id, "est_bill_status", f"bill #{bid} {b.label}: {st}")
    return {"ok": True}


@router.delete("/store/est/ipa/bill/{bid}")
def delete_bill(bid: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    b = _get(db, EstBill, bid)
    if b.status != "Draft" and user.role != "admin":
        raise HTTPException(400, f"A {b.status.lower()} bill can only be removed by an admin.")
    later = db.query(EstBill).filter(EstBill.format_id == b.format_id, EstBill.seq > b.seq).count()
    if later and user.role != "admin":
        raise HTTPException(400, "A later bill was made from this one - remove the later one first.")
    db.delete(b)
    db.commit()
    E.M.log_action(db, user.id, "est_bill_removed", f"bill #{bid} {b.label}")
    return {"ok": True}


def _shift_other_sheets(inputs, sh, at, n):
    """Formulas typed on the other sheets that point at `sh` (the Summary line ='Amendment Log'!F45 a VO import put
    in) follow the rows put in on `sh`, as the format's own formulas do (04/12/2026)."""
    for osh, inp in list(inputs.items()):
        if osh == sh or osh.startswith("_") or not isinstance(inp, dict):
            continue
        for k, v in list(inp.items()):
            if not k.startswith("_") and isinstance(v, str) and v.startswith("=") and sh.lower() in v.lower():
                inp[k] = "=" + BE.shift_formula(v[1:], osh, sh, at, n)
    return inputs


@router.post("/store/est/ipa/bill/{bid}/rows")
def add_rows(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Lines put into a table of the bill, as the office would insert rows in Excel: {"sheet", "at": row, "n": 1}.
    Everything below moves down and every formula follows; the new rows have the ruled look of the row at `at`."""
    b = _get(db, EstBill, bid)
    _why(f"+ {int(payload.get('n') or 1)} row(s) at {payload.get('at')}", "sheets", str(payload.get("sheet") or ""))
    if b.status == "Paid" and user.role != "admin":
        raise HTTPException(400, "A paid bill cannot be changed.")
    _guard(b, user)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    sh = str(payload.get("sheet") or "")
    s = next((x for x in model["sheets"] if x["name"] == sh), None)
    at, n = int(payload.get("at") or 0), max(1, min(20, int(payload.get("n") or 1)))
    if not s or not (1 <= at <= s["maxr"] + 1):
        raise HTTPException(400, "Pick where the line goes.")
    if _fee_held_row(model, inputs, sh, at) or _fee_held_row(model, inputs, sh, at - 1):
        raise HTTPException(400, HELD_MSG)
    like = payload.get("like")
    like = [int(x) for x in like] if isinstance(like, list) else ([int(like)] if like else [])   # the look of each new row
    moved = BE.shift_inputs(inputs.get(sh) or {}, sh, at, n)
    moved.setdefault("_rows", []).append([at, n] + ([like] if like else []))
    inputs[sh] = moved
    inputs = _shift_other_sheets(inputs, sh, at, n)
    # a sub-total typed for this bill's lines grows to take the new rows in
    for t in model["map"].get("fees", []):
        if t["sheet"] == sh and t["head_row"] < at <= t["total_row"]:
            tr, ac = t["total_row"] + n, t["cols"]["amount"]
            k = f"{tr},{ac}"
            if isinstance(moved.get(k), str) and moved[k].upper().startswith("=SUM("):
                m_ = re.match(r"=SUM\(([A-Z]+)(\d+):([A-Z]+)(\d+)\)$", moved[k], re.I)
                if m_:
                    moved[k] = f"=SUM({m_.group(1)}{m_.group(2)}:{m_.group(3)}{tr - 1})"
    model = _bill_model(fmt, inputs)
    if any(t["sheet"] == sh for t in model.get("map", {}).get("fees", [])):
        inputs = BE.with_fee_totals(model, inputs)       # a fee line put in: the sub-total takes it in (04/12/2026)
    inputs, values = _calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))


def _table(model, sh):
    t = next((x for x in model.get("map", {}).get("progress", []) if x["sheet"] == sh), None)
    if not t:
        raise HTTPException(400, f"{sh} has no table of lines.")
    return t


def _num_in(v, label):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return v
    t = str(v).replace(",", "").strip()
    if t.startswith("="):
        try:
            BE.parse_formula(t[1:], "x")
        except BE.BillError:
            raise HTTPException(400, f"{label}: that formula cannot be read.")
        return t
    try:
        return float(t)
    except ValueError:
        raise HTTPException(400, f"{label}: type a number.")


_ROMAN = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def _roman(n):
    out = ""
    for v, t in _ROMAN:
        while n >= v:
            out += t; n -= v
    return out


def _unroman(t):
    t = str(t or "").strip().upper()
    if not t or not re.fullmatch(r"[MDCLXVI]+", t):
        return None
    vals = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    n = 0
    for i, ch in enumerate(t):
        v = vals[ch]
        n += -v if i + 1 < len(t) and vals[t[i + 1]] > v else v
    return n


def _mirrors(model, sh, inputs=None):
    """Sheets that copy `sh` line by line (the Summary: ='Cost Proposal Log'!F15 for every line): {sheet: {"rows":
    {sheet row: [its rows]}, "cols": {its column: sheet column}}}. A sheet with only a total or two is not one."""
    pat = re.compile(r"\s*(?:'%s'|%s)!\$?([A-Z]{1,3})\$?(\d+)\s*" % (re.escape(sh.replace("'", "''")), re.escape(sh) if re.fullmatch(r"\w+", sh) else "(?!x)x"))
    out = {}
    for s in model["sheets"]:
        if s["name"] == sh:
            continue
        rows, cols = {}, {}
        typed = {k: {"f": v[1:]} for k, v in ((inputs or {}).get(s["name"]) or {}).items() if not k.startswith("_") and isinstance(v, str) and v.startswith("=")}
        for k, c in list(s["cells"].items()) + list(typed.items()):
            if k in typed and typed[k] is not c:
                continue                                   # a typed formula takes the place of the format's
            f = c.get("f")
            if not f:
                continue
            m = pat.fullmatch(f)
            if not m:
                continue
            r, cc = (int(x) for x in k.split(","))
            rows.setdefault(int(m.group(2)), set()).add(r)
            cols.setdefault(cc, []).append(BE.column_index_from_string(m.group(1)))
        t_ = next((x for x in model.get("map", {}).get("progress", []) if x["sheet"] == sh), None)
        line_rows = {ln["r"] for ln in t_["lines"]} if t_ else set()
        if len([r for r in rows if r in line_rows]) >= 3:   # copies of the lines - not a line per block reading its TOTAL (908)
            out[s["name"]] = {"rows": rows, "cols": {cc: max(set(v), key=v.count) for cc, v in cols.items()}}
    return out


def _mirror_add(fmt, inputs, sh, at, kind):
    """A line / section put in to `sh` at row `at` also goes on every sheet that copies `sh` line by line (the
    Summary), right after the copy of the line above it, with the same look, its figures linked to the new row - so
    the Summary, its totals and TOTAL DUE take it in (7 Nov 2026, 913 bill 10: VO-04 on the Cost Proposal Log)."""
    model = _bill_model(fmt, inputs)
    t = _table(model, sh)
    xheads = {h for h in (inputs.get(sh) or {}).get("_heads") or []}
    done = []
    for osh, mm in _mirrors(model, sh, inputs).items():
        if at in mm["rows"]:
            continue                                   # already copied there
        before = [xr for xr in mm["rows"] if xr < at]
        if not before:
            continue
        xa = max(before)
        M = max(mm["rows"][xa])
        s = next(x for x in model["sheets"] if x["name"] == osh)
        lines = {ln["r"] for ln in t["lines"]}
        if kind == "head":
            hx = [xr for xr in mm["rows"] if xr < at and xr not in lines]
            like = max(mm["rows"][max(hx)]) if hx else M
        else:
            lx = [xr for xr in mm["rows"] if xr < at and xr in lines]
            like = max(mm["rows"][max(lx)]) if lx else M
        pos = M + 1
        inp = BE.shift_inputs(inputs.get(osh) or {}, osh, pos, 1)
        opts = {"kind": "line", "last_c": s["maxc"], "zero": [], "mirror_of": sh} if kind == "line" else {"kind": "head", "mirror_of": sh}
        inp.setdefault("_rows", []).append([pos, 1, [like], opts])
        if kind == "head":
            inp["_heads"] = sorted(set(inp.get("_heads") or []) | {pos})
        q = "'" + sh.replace("'", "''") + "'"
        cols = mm["cols"]
        if kind == "head":                              # a heading copies only what the headings copy (its name)
            hx = [xr for xr in mm["rows"] if xr < at and xr not in lines]
            own = {int(k.split(",")[1]) for k, c in s["cells"].items() if k.split(",")[0] == str(like) and "f" in c}
            cols = {oc: xc for oc, xc in cols.items() if oc in own} or {oc: xc for oc, xc in cols.items() if xc == (t.get("desc_c") or xc)}
        for oc, xc in cols.items():
            inp[f"{pos},{oc}"] = f"={q}!{BE.get_column_letter(xc)}{at}"
        # the item column of the copy: "A" for a line as the line above has it; the next number for a section
        mapped = set(mm["cols"])
        c1 = next((c for c in range(1, s["maxc"] + 1) if c not in mapped), None)
        if c1:
            lv = (s["cells"].get(f"{like},{c1}") or {}).get("v")
            if kind == "line" and lv not in (None, "") and not _unroman(lv):
                inp[f"{pos},{c1}"] = lv
            elif kind == "head":
                vals = BE.calculate(model, inputs).get(osh, {})
                prev = [(_unroman(vals.get(f"{r},{c1}", (s["cells"].get(f"{r},{c1}") or {}).get("v"))), r) for r in range(1, pos)]
                prev = [x for x in prev if x[0]]
                if prev:
                    n0 = prev[-1][0] + 1
                    inp[f"{pos},{c1}"] = _roman(n0)
                    # the sections after it move on by one (XI -> XII ...), as the office renumbers them in Excel
                    for r in range(pos + 1, s["maxr"] + 2):
                        k = f"{r},{c1}"
                        cur = inp.get(k, (s["cells"].get(f"{r - 1},{c1}") or {}).get("v"))
                        n = _unroman(cur)
                        if n and n >= n0:
                            inp[k] = _roman(n + 1)
        inputs[osh] = inp
        done.append((osh, pos))
    return inputs, done


def _mirror_repair(fmt, inputs):
    """Lines and sections added on a bill before 7 Nov 2026 that never reached the Summary: put on it now."""
    added = []
    for sh in list(inputs):
        if sh.startswith("_") or not isinstance(inputs.get(sh), dict):
            continue
        rows = BE.added_rows(inputs, sh)
        if not rows:
            continue
        all_rows = (inputs.get(sh) or {}).get("_rows") or []
        for r in sorted(rows):
            kind = rows[r][1]
            if kind not in ("line", "head"):
                continue
            if BE.row_opts(all_rows[rows[r][0]]).get("vo"):
                continue                               # a VO block: the Summary has its one line for the block's TOTAL
            model = _bill_model(fmt, inputs)
            try:
                _table(model, sh)
            except HTTPException:
                continue
            if not _mirrors(model, sh, inputs):
                continue
            inputs, done = _mirror_add(fmt, inputs, sh, r, kind)
            added += [(sh, r) + d for d in done]
    return inputs, added


@router.post("/store/est/ipa/bill/{bid}/line")
def add_line(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """A line (a new item, a variation) or a section heading put in to a sheet's table, after row `after`:
    {"sheet", "after", "kind": "line"|"head", "values": {"item", "desc", "unit", "amount", "c5": qty, ...}}.
    A new line takes the row-by-row formulas of the line it is modelled on (Amount = QTY x RATE, this month = Total -
    Previous, the amounts), starts at 0%, and the section's totals take it in. The next bill keeps it."""
    b = _get(db, EstBill, bid)
    _why(f"{'+ Section' if payload.get('kind') == 'head' else '+ Line'} '{str((payload.get('values') or {}).get('desc') or '')[:40]}'", payload.get("page") or "work", str(payload.get("sheet") or ""))
    if b.status == "Paid" and user.role != "admin":
        raise HTTPException(400, "A paid bill cannot be changed.")
    _guard(b, user)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    sh = str(payload.get("sheet") or "")
    s = next((x for x in model["sheets"] if x["name"] == sh), None)
    if not s:
        raise HTTPException(400, f"No sheet called {sh}.")
    t = _table(model, sh)
    kind = "head" if payload.get("kind") == "head" else "line"
    vals_in = payload.get("values") or {}
    desc = str(vals_in.get("desc") or "").strip()
    item = str(vals_in.get("item") or "").strip()
    if not (desc or item):
        raise HTTPException(400, "Type the description." if kind == "line" else "Type the section's name.")
    lines = [ln["r"] for ln in t["lines"]]
    after = int(payload.get("after") or (max(lines) if lines else t["head_row"] + 1))
    if not (t["head_row"] <= after <= s["maxr"]):
        raise HTTPException(400, "Pick where it goes.")
    at = after + 1
    if kind == "line":                 # modelled on the nearest line above (or below, at the top of the table)
        above = [r for r in lines if r <= after]
        like = above[-1] if above else (lines[0] if lines else None)
        if payload.get("like") is not None and int(payload["like"]) in lines:
            like = int(payload["like"])            # a line picked to model it on (its look and row formulas)
        if like is None:
            raise HTTPException(400, "This table has no line to model the new one on.")
        zero = [c for c in (t["prev_c"], t.get("cur_c"), t["tot_c"]) if c]
        opts = {"kind": "line", "last_c": t.get("last_c") or s["maxc"], "zero": zero}
    else:                              # a heading: the look of the nearest heading above, else of a line
        vals0 = BE.calculate(model, inputs).get(sh, {})
        hs = [h["r"] for h in _heads(model, s, t, vals0, inputs, {}) if h["r"] <= after]
        like = hs[-1] if hs else (max([r for r in lines if r <= after] or lines[:1] or [after]))
        if payload.get("like") is not None and int(payload["like"]) in [h["r"] for h in _heads(model, s, t, vals0, inputs, {})]:
            like = int(payload["like"])            # a heading picked to model it on
        opts = {"kind": "head"}
    moved = BE.shift_inputs(inputs.get(sh) or {}, sh, at, 1)
    moved.setdefault("_rows", []).append([at, 1, [like], opts])
    if kind == "head":
        moved["_heads"] = sorted(set(moved.get("_heads") or []) | {at})
    inputs[sh] = moved
    inputs = _shift_other_sheets(inputs, sh, at, 1)
    for osh, inp in list(inputs.items()):             # sub-totals typed for the bill take the new line in too
        if kind != "line" or osh.startswith("_") or not isinstance(inp, dict):
            continue
        for k, v in list(inp.items()):
            if isinstance(v, str) and v.startswith("=") and not k.startswith("_"):
                inp[k] = "=" + BE.grow_ranges(v[1:], osh, sh, at, 1)
    inputs, _mir = _mirror_add(fmt, inputs, sh, at, kind)    # the Summary takes the new line / section in too
    model = _bill_model(fmt, inputs)
    t = _table(model, sh)
    cell = lambda c: f"{at},{c}"
    put = inputs[sh]
    if item and t.get("item_c"):
        put[cell(t["item_c"])] = int(item) if item.isdigit() else item
    if desc and t.get("desc_c"):
        put[cell(t["desc_c"])] = desc
    elif desc and not t.get("desc_c") and t.get("item_c"):
        put[cell(t["item_c"])] = (item + " " + desc).strip()
    if kind == "line":
        unit = str(vals_in.get("unit") or "").strip()
        if unit and t.get("unit_c"):
            put[cell(t["unit_c"])] = unit
        for k, v in vals_in.items():
            m_ = re.fullmatch(r"c(\d+)", str(k))
            c = int(m_.group(1)) if m_ else (t.get("amount_c") if k == "amount" else None)
            if not c:
                continue
            n = _num_in(v, "Amount" if k == "amount" else "The figure")
            if n is None:
                continue
            if not BR.editable(model, next(x for x in model["sheets"] if x["name"] == sh), cell(c), inputs):
                continue                               # worked out by the line's own formula
            put[cell(c)] = n
    inputs, values = _calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    E.M.log_action(db, user.id, "est_bill_line", f"bill #{bid}: {'section' if kind == 'head' else 'line'} added on {sh} row {at} - {(item + ' ' + desc).strip()[:80]}")
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    out = _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))
    out["added_row"] = at
    return out


@router.post("/store/est/ipa/bill/{bid}/line/remove")
def remove_line(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """A line or heading put in on a bill taken out again: {"sheet", "r"}. Not a line billed before (Previous % > 0)."""
    b = _get(db, EstBill, bid)
    _why(f"Delete line (row {payload.get('r')})", payload.get("page") or "work", str(payload.get("sheet") or ""))
    if b.status == "Paid" and user.role != "admin":
        raise HTTPException(400, "A paid bill cannot be changed.")
    _guard(b, user)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    sh, r = str(payload.get("sheet") or ""), int(payload.get("r") or 0)
    values = BE.calculate(model, inputs)
    t = _table(model, sh)
    if any(ln["r"] == r for ln in t["lines"]):
        pv = values.get(sh, {}).get(f"{r},{t['prev_c']}")
        if isinstance(pv, (int, float)) and pv:
            raise HTTPException(400, "This line was billed on an earlier bill - it cannot be taken out. Type 0 or hide it on Sheets.")
    # its copy on the Summary goes with it
    for osh, oinp in list(inputs.items()):
        if osh == sh or osh.startswith("_") or not isinstance(oinp, dict):
            continue
        q = re.escape("'" + sh.replace("'", "''") + "'")
        for orow in sorted(BE.added_rows(inputs, osh), reverse=True):
            refs = [v for k, v in oinp.items() if not k.startswith("_") and k.split(",")[0] == str(orow) and isinstance(v, str)]
            if refs and all(re.fullmatch(r"=%s!\$?[A-Z]{1,3}\$?%d" % (q, r), v.strip()) for v in refs if v.startswith("=")) and any(v.startswith("=") for v in refs):
                nx = BE.drop_added(inputs, osh, orow)
                if nx is not None:
                    inputs = nx; oinp = inputs[osh]
    new = BE.drop_added(inputs, sh, r)
    if new is None:
        raise HTTPException(400, "Only a line or section added on the bill can be taken out - the consultant's own lines stay.")
    inputs = new
    model = _bill_model(fmt, inputs)
    inputs, values = _calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    E.M.log_action(db, user.id, "est_bill_line", f"bill #{bid}: row {r} of {sh} taken out")
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))


# ---- "Claim authority fees in this bill" (19/12/2026): OFF keeps this bill's fee lines saved but out of the bill -
# the cover's "Payment paid to Authorities" and the sheet's sub-total are 0.00, nothing is "claimed in earlier bills",
# and the next bill brings the lines in as its own. Kept in the fee sheet's inputs: "_held" = [{"r", "cells"}].
HELD_MSG = "Authority fees are not claimed in this bill - switch \"Claim authority fees in this bill\" on (step 4) to change them."


def _fee_held_row(model, inputs, sh, r):
    """A row of this bill's authority fees while they are held (switch off): not to be typed into."""
    if not ((inputs.get(sh) or {}).get("_held") is not None):
        return False
    t = next((x for x in model.get("map", {}).get("fees", []) if x["sheet"] == sh), None)
    return bool(t) and t["head_row"] < r <= t["total_row"]


HELD_LATER_MSG = ("A later bill was made from this one - whether this bill claims its authority fees is settled now "
                  "(the later bill took them in, or not). Remove the later bill first to change it here.")


def _later_bill(db, b):
    return db.query(EstBill).filter(EstBill.project_id == b.project_id, *([EstBill.contract_id == b.contract_id] if b.contract_id else []),
                                    EstBill.seq > (b.seq or 0)).count() > 0


def fees_held(inputs):
    return any(isinstance(v, dict) and v.get("_held") is not None for v in (inputs or {}).values())


def _held_lines(model, inputs):
    """The held lines, as they will come back: [{"sheet", "desc", "ref", "amount", ...}]."""
    out = []
    for t in model.get("map", {}).get("fees", []):
        for h in ((inputs.get(t["sheet"]) or {}).get("_held") or []):
            row = {"sheet": t["sheet"], "r": h["r"]}
            for k, c in t["cols"].items():
                v = (h.get("cells") or {}).get(f"{h['r']},{c}", {})
                row[k] = v.get("v") if isinstance(v, dict) else None
            out.append(row)
    return out


def hold_fees(model, inputs, values):
    """Switch OFF: this bill's own fee lines emptied (not carried ones) and kept under "_held"."""
    for t in model.get("map", {}).get("fees", []):
        sh, cols = t["sheet"], t["cols"]
        inp = inputs.setdefault(sh, {})
        if inp.get("_held") is not None:
            continue
        sx = next(x for x in model["sheets"] if x["name"] == sh)
        head = _this_bill_head(model, inputs, t)
        held = []
        for r, k in BE.fee_rows(model, inputs, t):
            if r <= head or k != "line":
                continue
            if CARRY_RE.match(str(BE._eff(sx, inp, r, cols["desc"]) or "")):
                continue                               # carried from a Pending bill: set on Payments received
            cells = {}
            for ck, c in cols.items():
                if ck == "sn":
                    continue
                key = f"{r},{c}"
                cells[key] = {"had": key in inp, "raw": inp.get(key), "v": values.get(sh, {}).get(key)}
                inp[key] = ""
            held.append({"r": r, "cells": cells})
        inp["_held"] = held
    return inputs


def unhold_fees(inputs):
    """Switch back ON: the lines exactly as they were."""
    for sh, inp in inputs.items():
        if not isinstance(inp, dict) or inp.get("_held") is None:
            continue
        rows = set()
        for h in inp.pop("_held") or []:
            rows.add(int(h["r"]))
            for key, x in (h.get("cells") or {}).items():
                if x.get("had"):
                    inp[key] = x.get("raw")
                else:
                    inp.pop(key, None)
        if inp.get("_hide"):
            inp["_hide"] = sorted(set(int(x) for x in inp["_hide"]) - rows)
    return inputs


def bring_held(prev_inputs, fmt, model, inputs):
    """A new bill after one that held its fees: the held lines are this bill's own (claimed once, now). Rows are put
    in under this bill's heading when there are not enough empty ones."""
    for t in model.get("map", {}).get("fees", []):
        sh, cols = t["sheet"], t["cols"]
        held = [h for h in ((prev_inputs.get(sh) or {}).get("_held") or []) if isinstance(h, dict)]
        if not held:
            continue
        def vals_of(h):
            return {k: ((h.get("cells") or {}).get(f"{h['r']},{c}") or {}).get("raw") for k, c in cols.items() if k != "sn"}
        held = [vals_of(h) for h in held]
        held = [h for h in held if any(v not in (None, "") for v in h.values())]
        if not held:
            continue
        inputs.get(sh, {}).pop("_held", None)
        head = _this_bill_head(model, inputs, t)
        rows = [r for r, k in BE.fee_rows(model, inputs, t) if r > head]
        blanks = [r for r, k in BE.fee_rows(model, inputs, t) if r > head and k == "blank"]
        need = len(held) - len(blanks)
        if need > 0:
            at = (max(rows) if rows else head) + 1
            like = [r for r, k in BE.fee_rows(model, inputs, t) if k in ("line", "blank")]
            moved = BE.shift_inputs(inputs.get(sh) or {}, sh, at, need)
            moved.setdefault("_rows", []).append([at, need] + ([[like[-1]]] if like else []))
            inputs[sh] = moved
            inputs = _shift_other_sheets(inputs, sh, at, need)
            model = _bill_model(fmt, inputs)
            inputs = BE.with_fee_totals(model, inputs)
            t = next(x for x in model["map"]["fees"] if x["sheet"] == sh)
            cols = t["cols"]
            head = _this_bill_head(model, inputs, t)
            blanks = [r for r, k in BE.fee_rows(model, inputs, t) if r > head and k == "blank"]
        inp = inputs.setdefault(sh, {})
        for r, h in zip(blanks, held):
            for k, v in h.items():
                if cols.get(k) and v not in (None, ""):
                    inp[f"{r},{cols[k]}"] = v
            if inp.get("_hide"):
                inp["_hide"] = sorted(set(int(x) for x in inp["_hide"]) - {r})
    return inputs


@router.post("/store/est/ipa/bill/{bid}/fees/hold")
def set_fee_hold(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """{"claim": true | false} - Claim authority fees in this bill (default on)."""
    b = _get(db, EstBill, bid)
    claim = bool(payload.get("claim"))
    _why("Authority fees " + ("claimed in this bill" if claim else "held - not claimed in this bill"), "fees", "")
    if b.status not in OPEN_STATUS and user.role != "admin":
        raise HTTPException(400, f"This bill is {b.status} - its authority fees can no longer be changed.")
    _guard(b, user)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    if not model.get("map", {}).get("fees"):
        raise HTTPException(400, "This bill has no authority fees table.")
    was = fees_held(inputs)
    if claim == (not was):
        users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
        inputs, values = _calc(model, inputs)
        return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))
    before = b.total_due or 0
    if _later_bill(db, b):
        raise HTTPException(400, HELD_LATER_MSG)
    if claim:
        inputs = unhold_fees(inputs)
    else:
        _, values0 = _calc(model, json.loads(json.dumps(inputs)))
        inputs = hold_fees(model, inputs, values0)
    model = _bill_model(fmt, inputs)
    inputs, values = _calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    held = sum(float(x.get("amount") or 0) for x in _held_lines(model, _inputs(b)) if isinstance(x.get("amount"), (int, float)))
    E.M.log_action(db, user.id, "est_bill_fee_hold",
                   f"bill #{bid} {b.label}: authority fees " + ("claimed in this bill" if claim else f"held - not claimed in this bill ({held:,.2f} kept for the next bill)")
                   + f"; total due {before:,.2f} -> {b.total_due or 0:,.2f} ({datetime.now().strftime('%d/%m/%Y %H:%M')})")
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))


@router.post("/store/est/ipa/bill/{bid}/fee/remove")
def remove_fee_line(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """The x on an Authority fees line: the line comes off the bill at once ({"sheet", "r"}). A row put in on the
    bill is taken out; a row of the format is emptied and kept in the file, not shown or printed. Undo brings it
    back (the bill's history). Before 28/11/2026 the x only emptied the cells and the row stayed on APP B."""
    b = _get(db, EstBill, bid)
    _why("Line removed", "fees", str(payload.get("sheet") or ""))
    if b.status == "Paid" and user.role != "admin":
        raise HTTPException(400, "A paid bill cannot be changed.")
    _guard(b, user)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    sh, r = str(payload.get("sheet") or ""), int(payload.get("r") or 0)
    t = next((x for x in model.get("map", {}).get("fees", []) if x["sheet"] == sh), None)
    if not t or not (t["head_row"] < r < t["total_row"]):
        raise HTTPException(400, "That line is not on the authority fees any more - refresh the page.")
    if _fee_held_row(model, inputs, sh, r):
        raise HTTPException(400, HELD_MSG)
    sx = next(x for x in model["sheets"] if x["name"] == sh)
    kind = dict(BE.fee_rows(model, inputs, t)).get(r)
    head = _this_bill_head(model, inputs, t)
    if kind is None or kind == "head" or r < head:
        raise HTTPException(400, "That line is not on this bill's authority fees any more - refresh the page.")
    if CARRY_RE.match(str(BE._eff(sx, inputs.get(sh) or {}, r, t["cols"]["desc"]) or "")):
        raise HTTPException(400, "This line is carried from a Pending bill - it goes when that bill is marked Received.")
    new = BE.drop_added(inputs, sh, r)
    if new is None:
        inp = inputs.setdefault(sh, {})
        for c in t["cols"].values():
            inp[f"{r},{c}"] = ""
        inp["_hide"] = sorted(set(int(x) for x in inp.get("_hide") or []) | {r})
    else:
        inputs = new
    model = _bill_model(fmt, inputs)
    inputs = BE.with_fee_totals(model, inputs)
    inputs, values = _calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    E.M.log_action(db, user.id, "est_bill_line", f"bill #{bid}: authority fee line (row {r} of {sh}) removed")
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))


@router.post("/store/est/ipa/bill/{bid}/pages")
def bill_pages(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """A page added to the bill - a copy of one of its sheets ({"from", "name"}) - or taken off ({"remove": name}).
    The copy is added after the last sheet; its lines and figures are typed like any sheet's; the next bill keeps it."""
    b = _get(db, EstBill, bid)
    _guard(b, user)
    _why(f"Delete page {payload.get('remove')}" if payload.get("remove") else f"+ Add page {payload.get('name') or ''}", "sheets", str(payload.get("from") or payload.get("remove") or ""))
    if b.status == "Paid" and user.role != "admin":
        raise HTTPException(400, "A paid bill cannot be changed.")
    _guard(b, user)
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    pages = BE.pages_of(inputs)
    if payload.get("remove"):
        nm = str(payload["remove"])
        if not any(x["name"] == nm for x in pages):
            raise HTTPException(400, "Only a page added on the bill can be taken off.")
        pages = [x for x in pages if x["name"] != nm]
        inputs.pop(nm, None)
        what = f"page {nm} taken off"
    else:
        model = _bill_model(fmt, inputs)
        src = str(payload.get("from") or "")
        if not any(x["name"] == src for x in model["sheets"]):
            raise HTTPException(400, "Pick the sheet to copy.")
        src = next((x.get("page_of") or x["name"]) for x in model["sheets"] if x["name"] == src)   # a copy of a copy: of the sheet itself
        nm = " ".join(str(payload.get("name") or "").split())[:31]
        if not nm:
            raise HTTPException(400, "Give the new page a name.")
        if BE.PAGE_BAD.search(nm) or nm.startswith("'") or nm.endswith("'"):
            raise HTTPException(400, "A page name cannot have [ ] : * ? / \\ in it.")
        if any(x["name"].lower() == nm.lower() for x in model["sheets"]):
            raise HTTPException(400, f"There is a page called {nm} already.")
        pages.append({"name": nm, "from": src})
        if isinstance(inputs.get(src), dict):            # the copy starts with the office's formatting of its sheet
            for kk in ("_fmt", "_rowh"):
                if inputs[src].get(kk):
                    inputs.setdefault(nm, {})[kk] = json.loads(json.dumps(inputs[src][kk]))
        what = f"page {nm} added (a copy of {src})"
    inputs["_pages"] = {"list": pages}
    if not pages:
        inputs.pop("_pages", None)
    model = _bill_model(fmt, inputs)
    inputs, values = _calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    E.M.log_action(db, user.id, "est_bill_page", f"bill #{bid}: {what}")
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))


@router.post("/store/est/ipa/bill/{bid}/hide")
def hide_rows(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Rows of a table hidden on this bill (kept in the file, not printed) or shown again: {"sheet", "rows": [..], "show": bool}."""
    b = _get(db, EstBill, bid)
    _guard(b, user)
    _why("Show hidden lines" if payload.get("show") else f"Hide line {', '.join(str(x) for x in payload.get('rows') or [])}", "sheets", str(payload.get("sheet") or ""))
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    sh = str(payload.get("sheet") or "")
    inp = inputs.setdefault(sh, {})
    cur = set(int(x) for x in inp.get("_hide") or [])
    rows = set(int(x) for x in payload.get("rows") or [])
    inp["_hide"] = [] if (payload.get("show") and payload.get("all")) else sorted((cur - rows) if payload.get("show") else (cur | rows))
    model = _bill_model(fmt, inputs)
    inputs, values = _calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))


def _fit_rows(model, s, values, inp, rows=None):
    """Each row's height for its text as Excel's AutoFit works it out (points): the tallest cell - its lines (wrapped
    to the column, or one) x its font size - never below the sheet's own row height."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    styles = model["styles"]; vals = values.get(s["name"], {})
    merged = {(m[0], m[1]): m for m in s.get("merges") or []}
    covered = {(r, c) for m in s.get("merges") or [] for r in range(m[0], m[2] + 1) for c in range(m[1], m[3] + 1) if (r, c) != (m[0], m[1])}
    dcw, drh = s.get("dcw", 8.43), s.get("drh", 15.0)
    width = lambda c: BR.colpx(float((s.get("colw") or {}).get(str(c), dcw))) * 0.75
    need = {}
    for r in (rows or range(1, s["maxr"] + 1)):
        h = 0
        for c in range(1, s["maxc"] + 1):
            if (r, c) in covered:
                continue
            k = f"{r},{c}"
            cell = s["cells"].get(k) or {}
            v = vals.get(k, inp.get(k, cell.get("v")))
            if v in (None, ""):
                continue
            st = styles[cell.get("s", 0)]
            txt = BR.fmt(v, st.get("nf", "General"))
            sz = st.get("sz") or 11
            m = merged.get((r, c))
            if m and m[0] != m[2]:
                continue                                 # a block over several rows keeps its rows
            w = sum(width(cc) for cc in range(c, (m[3] if m else c) + 1)) - 4
            fn = BR._measure_font(st)
            lines = 0
            for part in str(txt).split("\n"):
                if st.get("wrap") and w > 10:
                    words, cur = part.split(" "), ""
                    n = 1
                    for wd in words:
                        t2 = (cur + " " + wd).strip()
                        if stringWidth(t2, fn, sz) > w and cur:
                            n += 1; cur = wd
                        else:
                            cur = t2
                    lines += n
                else:
                    lines += 1
            h = max(h, lines * sz * 1.25 + 3)
        need[r] = round(max(h, drh if not h else min(drh, h)), 2) if h else drh
    return need


def _fit_cols(model, s, values, cols=None):
    """Each column's width for its widest unwrapped text (Excel characters)."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    styles = model["styles"]; vals = values.get(s["name"], {})
    inmerge = {(r, c) for m in s.get("merges") or [] for r in range(m[0], m[2] + 1) for c in range(m[1], m[3] + 1)}
    out = {}
    for c in (cols or range(1, s["maxc"] + 1)):
        wmax = 0
        for r in range(1, s["maxr"] + 1):
            if (r, c) in inmerge:
                continue
            k = f"{r},{c}"
            cell = s["cells"].get(k) or {}
            v = vals.get(k, cell.get("v"))
            if v in (None, ""):
                continue
            st = styles[cell.get("s", 0)]
            if st.get("wrap"):
                continue
            t = BR.fmt(v, st.get("nf", "General"))
            wmax = max(wmax, max(stringWidth(x, BR._measure_font(st), st.get("sz") or 11) for x in str(t).split("\n")))
        if wmax:
            out[c] = round(min(255, (wmax / 0.75 + 10 - 5) / 7), 2)
    return out


@router.post("/store/est/ipa/bill/{bid}/fmt")
def format_cells(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """The Sheets step's toolbar: the look of the picked cells changed on this bill, as in Excel.
    {"sheet", "cells": [[r, c], ...] (or "rows": [r, ...] = every column of those rows),
     "set": {"sz": 12, "b": true, "i": false, "u": false}  - or "like_above": true (font, size, bold, alignment and
     borders of the row above, and its height) - or "reset": true (back to the consultant's look)}.
    Kept on the bill (inputs[sheet]["_fmt"]); the next bill keeps it. Wording and figures are never touched."""
    b = _get(db, EstBill, bid)
    _guard(b, user)
    st_ = payload.get("set") or {}
    lab = ("Borders" if payload.get("borders") else "Merge / unmerge" if payload.get("merge") else "Row height" if "rowh" in payload else "Column width" if "colw" in payload
           else "Autofit" if payload.get("autofit") else "Page break" if payload.get("brk") else "Format painter" if payload.get("paint") else "Match row above" if payload.get("like_above") else "Reset" if payload.get("reset")
           else ", ".join({"sz": "Font size", "b": "Bold", "i": "Italic", "u": "Underline", "nf": "Number format", "ha": "Alignment", "va": "Alignment", "font": "Font",
                           "fc": "Text colour", "ind": "Indent", "wrap": "Wrap text"}.get(k, k) for k in st_) or "Format")
    n_ = len(payload.get("cells") or []) or len(payload.get("rows") or []) or len(payload.get("cols") or [])
    _why(f"{lab} on {n_} {'cell' if payload.get('cells') else 'row' if payload.get('rows') else 'column'}{'s' if n_ != 1 else ''}", "sheets", str(payload.get("sheet") or ""))
    if b.status not in ("Draft", RETURNED):
        raise HTTPException(400, f"This bill is {b.status} - the sheets can be changed while it is a Draft.")
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    sh = str(payload.get("sheet") or "")
    plain = BE.restyle_pay_rows(_bill_model(fmt, {k: ({kk: vv for kk, vv in v.items() if kk not in BE.FMT_EXTRA} if isinstance(v, dict) else v)
                                                   for k, v in inputs.items()}), inputs)
    s = next((x for x in plain["sheets"] if x["name"] == sh), None)
    if not s:
        raise HTTPException(400, "Pick a sheet.")
    cells = set()
    for x in payload.get("cells") or []:
        cells.add((int(x[0]), int(x[1])))
    for r in payload.get("rows") or []:
        cells.update((int(r), c) for c in range(1, s["maxc"] + 1))
    for c in payload.get("cols") or []:                  # a column header: the whole column
        cells.update((r, int(c)) for r in range(1, s["maxr"] + 1))
    cells = {(r, c) for r, c in cells if 1 <= r <= s["maxr"] + 5 and 1 <= c <= s["maxc"]}
    if not cells or len(cells) > 5000:
        raise HTTPException(400, "Pick the cells to format.")
    inp = inputs.setdefault(sh, {})
    f = dict(inp.get("_fmt") or {})
    rowh = dict(inp.get("_rowh") or {})
    rows_ = sorted({r for r, _ in cells}); cols_ = sorted({c for _, c in cells})
    box = [rows_[0], cols_[0], rows_[-1], cols_[-1]]
    handled = True
    if isinstance(payload.get("borders"), dict):         # {"r,c": {"l": "thin", "b": "double", "t": ""}}, "bdc": "000000"
        bdc = str(payload.get("bdc") or "").lstrip("#").upper()
        if bdc and not re.fullmatch(r"[0-9A-F]{6}", bdc):
            raise HTTPException(400, "Pick a line colour.")
        for k, sides in payload["borders"].items():
            r, c = (int(x) for x in str(k).split(","))
            if not isinstance(sides, dict):
                continue
            ok = {sd: (v if v in BE.BD_W else "") for sd, v in sides.items() if sd in ("l", "r", "t", "b")}
            cur = dict(f.get(f"{r},{c}") or {})
            cur["bd"] = dict(cur.get("bd") or {}, **ok)
            if bdc:
                cur["bdc"] = bdc
            f[f"{r},{c}"] = cur
    elif payload.get("merge"):                           # "center" | "across" | "merge" | "unmerge"
        mg = list(inp.get("_merge") or [])
        how = payload["merge"]
        if how == "unmerge":
            hit = [m for m in s.get("merges") or [] if not (m[2] < box[0] or m[0] > box[2] or m[3] < box[1] or m[1] > box[3])]
            for m in hit:
                mg.append(["del"] + list(m))
            for m in [x for x in mg if x[0] == "add"]:
                if not (m[3] < box[0] or m[1] > box[2] or m[4] < box[1] or m[2] > box[3]):
                    mg.append(["del"] + m[1:5])
        else:
            blocks = [[r, box[1], r, box[3]] for r in range(box[0], box[2] + 1)] if how == "across" else [box]
            for bx in blocks:
                if bx[0] == bx[2] and bx[1] == bx[3]:
                    continue
                mg.append(["add"] + bx)
                if how == "center":
                    k0 = f"{bx[0]},{bx[1]}"
                    f[k0] = dict(f.get(k0) or {}, ha="center")
        inp["_merge"] = mg
    elif isinstance(payload.get("rowh"), (int, float)):  # exact height (points) for every picked row
        h = float(payload["rowh"])
        if not 2 <= h <= 409:
            raise HTTPException(400, "Row height 2 to 409.")
        for r in rows_:
            rowh[str(r)] = h
    elif isinstance(payload.get("colw"), (int, float)):  # exact width (characters) for every picked column
        w = float(payload["colw"])
        if not 0.5 <= w <= 255:
            raise HTTPException(400, "Column width 0.5 to 255.")
        inp["_colw"] = dict(inp.get("_colw") or {}, **{str(c): w for c in cols_})
    elif payload.get("autofit") in ("rows", "cols"):
        targets = [sh] if not payload.get("all_sheets") else [x["name"] for x in plain["sheets"] if x.get("visible", True)]
        whole = payload.get("all_sheets") or payload.get("whole")
        full = _bill_model(fmt, inputs)
        vals = BE.calculate(full, inputs)
        for nm in targets:
            sx = next(x for x in full["sheets"] if x["name"] == nm)
            ix = inputs.setdefault(nm, {})
            if payload["autofit"] == "rows":
                want = _fit_rows(full, sx, vals, ix, None if whole else rows_)
                rh_ = dict(ix.get("_rowh") or {}); rh_.update({str(r): h for r, h in want.items()})
                if nm == sh:
                    rowh = rh_
                else:
                    ix["_rowh"] = rh_
            else:
                want = _fit_cols(full, sx, vals, None if whole else cols_)
                ix["_colw"] = dict(ix.get("_colw") or {}, **{str(c): w for c, w in want.items()})
    elif isinstance(payload.get("brk"), dict):           # {"above": row, "on": true} - a page break above that row
        r = int(payload["brk"].get("above") or 0)
        if r < 2:
            raise HTTPException(400, "Pick the row the new page starts with.")
        b_ = {k: list(v) for k, v in (inp.get("_brk") or {}).items()}
        add, dele = set(b_.get("add") or []), set(b_.get("del") or [])
        if payload["brk"].get("on"):
            add.add(r - 1); dele.discard(r - 1)
        else:
            add.discard(r - 1); dele.add(r - 1)
        inp["_brk"] = {"add": sorted(add), "del": sorted(dele)}
    else:
        handled = False
    if handled:
        pass
    elif payload.get("reset"):
        mg = [m for m in inp.get("_merge") or [] if m[3] < box[0] or m[1] > box[2] or m[4] < box[1] or m[2] > box[3]]
        if mg:
            inp["_merge"] = mg
        else:
            inp.pop("_merge", None)
        if payload.get("cols") or payload.get("whole"):
            cw_ = {k: v for k, v in (inp.get("_colw") or {}).items() if int(k) not in cols_}
            if cw_:
                inp["_colw"] = cw_
            else:
                inp.pop("_colw", None)
        for r, c in cells:
            f.pop(f"{r},{c}", None)
        for r in {r for r, _ in cells}:
            rowh.pop(str(r), None)
    elif isinstance(payload.get("paint"), dict):          # format painter: the look of the copied cell(s), from any sheet
        pt = payload["paint"]
        ssh = str(pt.get("sheet") or sh)
        src_s = next((x for x in plain["sheets"] if x["name"] == ssh), None)
        if not src_s:
            raise HTTPException(400, "The copied cells' sheet is not on this bill.")
        r1, c1 = int(pt.get("r1") or 0), int(pt.get("c1") or 0)
        r2, c2 = int(pt.get("r2") or r1), int(pt.get("c2") or c1)
        if r1 < 1 or c1 < 1:
            raise HTTPException(400, "Copy a cell's look first.")
        r1, r2, c1, c2 = min(r1, r2), max(r1, r2), min(c1, c2), max(c1, c2)
        sf = dict(f) if ssh == sh else dict(((inputs.get(ssh) or {}).get("_fmt") or {}))
        hh, ww = r2 - r1 + 1, c2 - c1 + 1
        for r, c in cells:                                # the copied block repeated over the cells picked, as in Excel
            sr, sc_ = r1 + (r - box[0]) % hh, c1 + (c - box[1]) % ww
            base = src_s["cells"].get(f"{sr},{sc_}") or {}
            own = dict(sf.get(f"{sr},{sc_}") or {})
            own["s"] = int(own.get("s", base.get("s", 0)))
            f[f"{r},{c}"] = own
    elif payload.get("like_above"):
        for r in sorted({r for r, _ in cells}):
            src = r - 1
            hid = set(s.get("hidden_rows") or []) | set(int(x) for x in inp.get("_hide") or [])
            while src > 1 and src in hid:
                src -= 1                                  # the row above as printed
            for c in sorted(c for rr, c in cells if rr == r):
                above = s["cells"].get(f"{src},{c}") or {}
                own = f.get(f"{src},{c}") or {}           # the row above as it looks on this bill, the office's changes too
                f[f"{r},{c}"] = dict({"s": int(own.get("s", above.get("s", 0)))}, **{a: own[a] for a in BE.FMT_KEYS if a in own})
            h = rowh.get(str(src)) or (s.get("rowh") or {}).get(str(src))
            if h:
                rowh[str(r)] = h
    else:
        st = payload.get("set") or {}
        new = {}
        if "sz" in st:
            sz = float(st["sz"])
            if not 6 <= sz <= 36:
                raise HTTPException(400, "Font size 6 to 36.")
            new["sz"] = sz
        if "font" in st:
            fn = re.sub(r"[^A-Za-z0-9 \-]", "", str(st["font"] or ""))[:40].strip()
            if fn:
                new["font"] = fn
        if "fc" in st:
            fc = str(st["fc"] or "").lstrip("#").upper()
            if fc and not re.fullmatch(r"[0-9A-F]{6}", fc):
                raise HTTPException(400, "Pick a colour.")
            new["fc"] = fc
        if "va" in st:
            if st["va"] not in BE.VALIGNS:
                raise HTTPException(400, "Pick top, middle or bottom.")
            new["va"] = st["va"]
        if "ind" in st:
            new["ind"] = max(0, min(10, int(st["ind"] or 0)))
        if "wrap" in st:
            new["wrap"] = bool(st["wrap"])
        for a in ("b", "i", "u"):
            if a in st:
                new[a] = bool(st[a])
        if "nf" in st:
            nf = str(st["nf"] or "").strip()
            if not nf or len(nf) > 120 or "\n" in nf:
                raise HTTPException(400, "Pick a number format.")
            new["nf"] = nf
        if "ha" in st:
            if st["ha"] not in BE.ALIGNS:
                raise HTTPException(400, "Pick left, centre, right or decimal.")
            new["ha"] = st["ha"]
        if not new:
            raise HTTPException(400, "Nothing to change.")
        for r, c in cells:
            f[f"{r},{c}"] = dict(f.get(f"{r},{c}") or {}, **new)
    inp["_fmt"] = f
    inp["_rowh"] = rowh
    if not f:
        inp.pop("_fmt")
    if not rowh:
        inp.pop("_rowh")
    if payload.get("reset") and payload.get("whole"):   # the whole sheet back to the consultant's look
        for k_ in BE.FMT_EXTRA:
            inp.pop(k_, None)
    model = _bill_model(fmt, inputs)
    inputs, values = _calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user.id
    _save_totals(b, model, values)
    db.commit()
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    return _bill_out(b, fmt, model, values, inputs, users, _sig_store(db))


# ---------------------------------------------------------------------------------------------------- the chain of approval

@router.post("/store/est/ipa/bill/{bid}/sign")
def sign_bill(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """The person whose turn it is signs: Prepared by first, then Checked by, then Approved by. Only then does their
    signature print. {"key": signer key, "undo": true to take a signing back}."""
    return _sign(bid, payload, db, user)


def _sign(bid, payload, db, user):
    b = _get(db, EstBill, bid)
    fmt = _get(db, EstBillFormat, b.format_id)
    model = _bill_model(fmt, b)
    store = _sig_store(db)
    signers = _signers_out(b, model, store)
    x = next((y for y in signers if y["key"] == payload.get("key")), None)
    if not x:
        raise HTTPException(400, "Pick who is signing.")
    sg = _signs(b)
    cur = dict(sg.get(x["key"]) or {})
    cur.setdefault("name", x["name"]); cur.setdefault("title", x["title"]); cur["step"] = x["step"]
    if payload.get("undo"):
        if not (user.role == "admin" or same_person(cur.get("signed_by_name") or "", user.full_name or "") or can_sign(user, x)):
            raise HTTPException(403, "Only the person who signed (or an admin) can take it back.")
        cur.pop("signed_at", None); cur.pop("signed_ts", None); cur.pop("signed_by", None); cur.pop("signed_by_name", None)
        later = [y for y in signers if y["step"] > x["step"] and y["signed_at"]]
        for y in later:                                   # the ones after them sign again
            c2 = dict(sg.get(y["key"]) or {}); [c2.pop(k_, None) for k_ in ("signed_at", "signed_ts", "signed_by", "signed_by_name")]; sg[y["key"]] = c2
        sg[x["key"]] = cur
        b.signs = json.dumps(sg)
        b.status = "Draft" if not any((sg.get(y["key"]) or {}).get("signed_at") for y in signers if y["step"] > 0) else "Awaiting approval"
        db.commit()
        E.M.log_action(db, user.id, "est_bill_unsign", f"bill #{bid} {b.label}: {x['labels'][0]} {x['name']} taken back")
        return get_bill(bid, db, user)
    if x["signed_at"]:
        raise HTTPException(400, f"{x['name']} has already signed.")
    if not x["turn"]:
        waiting = next((y for y in signers if not y["signed_at"] and not y.get("ext")), None)
        raise HTTPException(400, f"Not yet - {waiting['name']} ({waiting['labels'][0]}) signs first." if waiting else "Nothing to sign.")
    if not (x["name"] or "").strip():
        raise HTTPException(400, f"Pick who signs as {x['labels'][-1]} on Cover & details first.")
    if x.get("ext"):
        raise HTTPException(400, f"{x['name']} signs and stamps the printed copy - not in the app.")
    if not can_sign(user, x):
        raise HTTPException(403, f"Only {x['name']} can sign here (the login's full name must match), or an admin.")
    from datetime import timezone as _tz
    cur.update({"signed_at": E.today().isoformat(), "signed_ts": datetime.now(_tz.utc).isoformat(), "signed_by": user.id, "signed_by_name": user.full_name or user.username})
    for k_ in ("back_note", "back_by", "back_at"):        # sent back before: signing again clears it
        cur.pop(k_, None)
    sg[x["key"]] = cur
    for i, y in enumerate(signers):                       # everyone in the chain kept with the bill, in order (for the bell)
        d = dict(sg.get(y["key"]) or {})
        d.setdefault("name", y["name"]); d.setdefault("title", y["title"]); d["step"] = y["step"]; d["ord"] = i
        sg[y["key"]] = d
    b.signs = json.dumps(sg)
    b.updated_by = user.id
    rest = [y for y in signers if y["key"] != x["key"] and not y["signed_at"] and not y.get("ext")]
    if not rest:
        b.status = "Approved" if b.status in ("Draft", "Awaiting approval", RETURNED) else b.status
    elif b.status in ("Draft", RETURNED):
        if b.status == RETURNED:                          # sent again after a rejection: the round is closed, kept
            rs = _rounds(b)
            if rs:
                rs[-1]["resent_at"] = _dubai_now().isoformat(timespec="seconds")
                b.returns = json.dumps(rs)
        b.status = "Awaiting approval"
    db.commit()
    E.M.log_action(db, user.id, "est_bill_sign", f"bill #{bid} {b.label}: {x['labels'][0]} {x['name']}")
    out = get_bill(bid, db, user)
    nxt = next((y for y in out["signers"] if y["turn"]), None)
    out["next"] = {"name": nxt["name"], "label": nxt["labels"][0], "has_login": bool(_user_for(db, nxt["name"]))} if nxt else None
    out["warn"] = "" if (x["sig"] or x["format_has"]) else f"No signature picture for {x['name']} on file - the name prints without one until {x['name']} uploads it from their own login (Settings > My signature)."
    return out


# ---------------------------------------------------------------------------------------------------- approval page
# The chief accountant checks client bills without Estimation access (10 Nov 2026): QS prepares and signs -> the
# Chief Accountant checks -> the Contracts Manager approves. Each opens the bill on /portal/approve.html?bill=ID
# (the PDF, Approve / Send back) from the bell, or from Accounts > Client bills.

def _in_chain(b, user):
    sg = _signs(b)
    return any(isinstance(v, dict) and v.get("name") and (same_person(user.full_name or "", v["name"]) or same_person(user.username or "", v["name"]))
               for v in sg.values())


def _may_see(db, b, user):
    perms = set(E.M.effective_permissions(user))
    return user.role == "admin" or E.RIGHT in perms or "accounts_bank" in perms or _in_chain(b, user)


@router.get("/store/est/ipa/bill/{bid}/approval")
def bill_approval(bid: int, db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    b = _get(db, EstBill, bid)
    if not _may_see(db, b, user):
        raise HTTPException(403, "This bill is not waiting for you.")
    fmt = _get(db, EstBillFormat, b.format_id)
    model = _bill_model(fmt, b)
    signers = [x for x in _signers_out(b, model, _sig_store(db)) if not x.get("ext")]
    sg = _signs(b)
    p = db.query(E.EstProject).get(b.project_id)
    nxt = next((x for x in signers if x["turn"]), None)
    prep = next((x for x in signers if x["step"] == 0), None)
    back = (sg.get(prep["key"]) or {}) if prep else {}
    word = lambda x: {0: "Prepared", 1: "Checked"}.get(x["step"], "Approved")
    stamps = [{"s": word(x), "by": x["name"], "at": (sg.get(x["key"]) or {}).get("signed_ts") or x["signed_at"]}
              for x in signers if x["signed_at"]]
    others = [r.id for r in db.query(EstBill).filter(EstBill.status == "Awaiting approval", EstBill.id != b.id).order_by(EstBill.id).all()
              if (lambda n: n and (same_person(user.full_name or "", n) or same_person(user.username or "", n)))(_waits(r))]
    return {"id": b.id, "project": p.code if p else "", "project_name": p.name if p else "", "label": b.label or str(b.seq),
            "status": b.status or "Draft", "total": b.total_due or 0, "issue_date": b.issue_date.isoformat() if b.issue_date else "",
            "stamps": stamps, "chain": [{"label": word(x), "name": x["name"], "title": x["title"],
                                          "signed": bool(x["signed_at"]), "turn": x["turn"]} for x in signers],
            "next": {"key": nxt["key"], "label": word(nxt), "name": nxt["name"], "step": nxt["step"]} if nxt else None,
            "can_act": bool(nxt and nxt["step"] > 0 and b.status == "Awaiting approval" and can_sign(user, nxt)),
            "back": {"note": back.get("back_note", ""), "by": back.get("back_by", ""), "at": back.get("back_at", "")} if back.get("back_note") else None,
            "final": bool(nxt and signers and nxt["key"] == signers[-1]["key"]),
            "since_reject": _since_reject(b, model, BE.calculate(model, _inputs(b)), _inputs(b)) if b.returns else None,
            "areas": list(AREAS),
            "me": user.full_name or user.username, "others": others}


@router.post("/store/est/ipa/bill/{bid}/approval")
def bill_approval_act(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """{"ok": true} signs the step that is this person's turn; {"back": true, "note": "..."} sends the bill back to the
    QS who prepared it - every signature comes off and it is a draft again, with the note."""
    b = _get(db, EstBill, bid)
    if not _may_see(db, b, user):
        raise HTTPException(403, "This bill is not waiting for you.")
    fmt = _get(db, EstBillFormat, b.format_id)
    model = _bill_model(fmt, b)
    signers = [x for x in _signers_out(b, model, _sig_store(db)) if not x.get("ext")]
    nxt = next((x for x in signers if x["turn"]), None)
    if b.status != "Awaiting approval" or not nxt or nxt["step"] == 0:
        raise HTTPException(400, f"Nothing to approve - the bill is {b.status or 'Draft'}.")
    if not can_sign(user, nxt):
        raise HTTPException(403, f"Waiting on {nxt['name']} ({nxt['labels'][0].replace('Signature / ', '')}) - not your step.")
    if payload.get("back"):
        if nxt["key"] == signers[-1]["key"]:
            raise HTTPException(400, "The final approver rejects the bill with Reject (reason, where, attachment).")
        note = " ".join(str(payload.get("note") or "").split())[:300]
        if not note:
            raise HTTPException(400, "Say why it goes back (one line).")
        sg = _signs(b)
        for x in signers:
            d = dict(sg.get(x["key"]) or {})
            d.setdefault("name", x["name"]); d.setdefault("title", x["title"]); d["step"] = x["step"]
            for k_ in ("signed_at", "signed_ts", "signed_by", "signed_by_name"):
                d.pop(k_, None)
            if x["step"] == 0:
                d.update(back_note=note, back_by=user.full_name or user.username, back_at=datetime.now().isoformat(timespec="minutes"))
            sg[x["key"]] = d
        b.signs = json.dumps(sg)
        b.status = "Draft"
        b.updated_by = user.id
        db.commit()
        E.M.log_action(db, user.id, "est_bill_back", f"bill #{bid} {b.label}: sent back by {user.full_name or user.username} - {note}")
        return {"ok": True, "back": True}
    out = _sign(bid, {"key": nxt["key"]}, db, user)
    return {"ok": True, "status": out.get("status"), "next": out.get("next")}


@router.get("/store/est/ipa/to-check")
def bills_to_check(db: Session = Depends(get_db), user: models.User = Depends(E.M.require_any_screen("accounts_bank", E.RIGHT))):
    """Accounts > Client bills: every bill on its way through QS -> Chief Accountant -> Contracts Manager, and the
    ones approved or sent back in the last 30 days."""
    from datetime import timedelta
    since = datetime.now() - timedelta(days=30)
    bills = db.query(EstBill).filter((EstBill.status == "Awaiting approval") | (EstBill.updated_at >= since)).order_by(EstBill.updated_at.desc()).limit(200).all()
    projects = {p.id: p for p in db.query(E.EstProject).filter(E.EstProject.id.in_({x.project_id for x in bills} or {0})).all()}
    out = []
    for b in bills:
        sg = _signs(b)
        rows = [v for v in sg.values() if isinstance(v, dict) and v.get("name") and "step" in v and not _COMPANY.search(v["name"])]
        if any("ord" in v for v in rows):                 # the chain as last signed (old picks left over are not in it)
            rows = [v for v in rows if "ord" in v]
        rows.sort(key=lambda v: (v.get("ord", 99), v.get("step", 1)))
        prep = next((v for v in rows if v.get("step") == 0), {})
        if b.status == "Awaiting approval":
            state = "waiting"
        elif b.status == "Draft" and prep.get("back_note"):
            state = "back"
        elif b.status == RETURNED:
            state = "returned"
        elif b.status in ("Approved", "Submitted", "Certified", "Paid") and any(v.get("signed_at") for v in rows if v.get("step", 0) > 0):
            state = "approved"
        else:
            continue
        nxt = next((v for v in rows if not v.get("signed_at")), None) if state == "waiting" else None
        last = max((v for v in rows if v.get("signed_ts") or v.get("signed_at")), key=lambda v: v.get("signed_ts") or v.get("signed_at") or "", default=None)
        p = projects.get(b.project_id)
        waits = (nxt or {}).get("name", "")
        since_ts = (last or {}).get("signed_ts") or (last or {}).get("signed_at") or ""
        out.append({"id": b.id, "project": p.code if p else "", "project_name": p.name if p else "", "label": b.label or str(b.seq),
                    "total": b.total_due or 0, "status": b.status, "state": state, "prepared_by": prep.get("name", ""),
                    "prepared_at": prep.get("signed_ts") or prep.get("signed_at") or "",
                    "waiting_on": waits, "waiting_title": (nxt or {}).get("title", ""), "since": since_ts,
                    "mine": bool(waits and (same_person(user.full_name or "", waits) or same_person(user.username or "", waits))),
                    "steps": [{"name": v.get("name"), "title": v.get("title", ""), "signed": bool(v.get("signed_at")), "at": v.get("signed_ts") or v.get("signed_at") or ""}
                              for v in rows],
                    "back": {"note": prep.get("back_note"), "by": prep.get("back_by"), "at": prep.get("back_at")} if state == "back"
                    else ({"note": rd_.get("reason"), "by": rd_.get("by"), "at": rd_.get("at")} if state == "returned" and (rd_ := (_rounds(b) or [{}])[-1]) else None)})
    return {"rows": out, "me": user.full_name or user.username}


# ---------------------------------------------------------------------------------------------------- reject
# The final approver (Approved by) rejects a bill on his turn (10 Nov 2026): it goes back to the person who prepared
# it ("Returned to Prepared by"), every sign-off on it comes off (the pictures stay with each person), only the
# preparer (or an admin) may change it, and it moves on again when they sign. Every round is kept in est_bills.returns
# with the reason, the areas picked, a file, the sign-offs cleared and a snapshot of the figures - so the checker
# and the approver see what changed since.
RETURNED = "Returned to Prepared by"
AREAS = ("Cover & details", "Work done", "Payments received", "Authority fees", "Sheets")
AREA_STEP = {"Cover & details": "cover", "Work done": "work", "Payments received": "pay", "Authority fees": "fees", "Sheets": "sheets"}


def _rounds(b):
    try:
        x = json.loads(b.returns or "[]")
        return x if isinstance(x, list) else []
    except ValueError:
        return []


def _dubai_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Dubai"))
    except Exception:
        return datetime.now()


def _snapshot(model, values, inputs):
    """The figures a checker looks at: each line's Total % and amount, each payment, each fee, the totals."""
    out = {}
    try:
        for t in _progress(model, values, inputs):
            for l in t["lines"]:
                nm = f"{t['sheet']}: {(l.get('item') or '').strip()} {(l.get('desc') or '')[:60].strip()}".strip()
                out[nm] = round(((l.get("amount") or 0) * (l.get("total") or 0)), 2)
        for p in _payments(model, values, inputs):
            for r in p["rows"]:
                d = (r.get("desc") or {}).get("value")
                if d:
                    a = (r.get("amount") or {}).get("value")
                    out[f"{p['sheet']}: {d}"] = (round(a, 2) if isinstance(a, (int, float)) else a, "Pending" if r.get("pending") else "")
        for t in _fees(model, values, inputs):
            for r in t["rows"]:
                d = (r.get("desc") or {}).get("value")
                if d and not r.get("head"):
                    a = (r.get("amount") or {}).get("value")
                    out[f"{t['sheet']}: {d}"] = round(a, 2) if isinstance(a, (int, float)) else a
        f = _facts(model, values)
        out["Total due this bill"] = round(f["total_due"] or 0, 2)
    except Exception as e:
        out["_error"] = str(e)
    return out


def _changes(old, new):
    """What changed between two snapshots, one line each (amounts as money)."""
    fm = lambda v: (f"{v:,.2f}" if isinstance(v, (int, float)) else ("Pending " + (f"{v[0]:,.2f}" if isinstance(v[0], (int, float)) else "") if isinstance(v, (list, tuple)) and len(v) > 1 and v[1] else fm(v[0]) if isinstance(v, (list, tuple)) else str(v or "")))
    out = []
    for k in list(new.keys()) + [k for k in old if k not in new]:
        if k.startswith("_"):
            continue
        a, b_ = old.get(k), new.get(k)
        if isinstance(a, list):
            a = tuple(a)
        if isinstance(b_, list):
            b_ = tuple(b_)
        if a == b_:
            continue
        if isinstance(a, (int, float)) and isinstance(b_, (int, float)) and abs(a - b_) < 0.005:
            continue
        out.append(f"{k}: {fm(a) if k in old else '(new)'} -> {fm(b_) if k in new else '(taken out)'}")
    return out


def _since_reject(b, model, values, inputs):
    """The last rejection and what has changed on the bill since (for the checker and the approver)."""
    rs = _rounds(b)
    if not rs:
        return None
    last = rs[-1]
    ch = _changes(last.get("snapshot") or {}, _snapshot(model, values, inputs))
    return {"n": len(rs), "at": last.get("at"), "by": last.get("by"), "reason": last.get("reason"), "areas": last.get("areas") or [],
            "where": last.get("where") or "", "to": last.get("to"), "resent_at": last.get("resent_at"),
            "file": last.get("file"), "changes": ch}


def _may_edit(b, user):
    """A bill returned to the person who prepared it: only they (or an admin) change it."""
    if (b.status or "") != RETURNED or user.role == "admin":
        return True
    rs = _rounds(b)
    to = (rs[-1].get("to") if rs else "") or ""
    return same_person(user.full_name or "", to) or same_person(user.username or "", to)


def _guard(b, user):
    if not _may_edit(b, user):
        to = (_rounds(b)[-1].get("to") if _rounds(b) else "") or "the person who prepared it"
        raise HTTPException(403, f"This bill was returned to {to} to correct - only they (or an admin) can change it now.")


def _notify_returned(db, b, rnd):
    """The person who prepared it is told by e-mail (the bell is worked out from the bill)."""
    try:
        import mailer
        to = ""
        for e in db.query(models.Employee).all():
            nm = getattr(e, "name", "") or ""
            if nm and same_person(nm, rnd["to"]):
                to = (getattr(e, "work_email", "") or getattr(e, "personal_email", "") or "").strip()
                if to:
                    break
        if not to:
            return
        p = db.query(E.EstProject).get(b.project_id)
        body = (f"Interim Bill {b.label or b.seq} of {p.code if p else ''} {p.name if p else ''} was rejected and returned to you to correct.\n\n"
                f"Rejected by : {rnd['by']}\nWhen        : {rnd['at_dmy']}\nReason      : {rnd['reason']}\n"
                + (f"Where       : {', '.join(rnd['areas'])}{(' - ' + rnd['where']) if rnd.get('where') else ''}\n" if rnd.get("areas") or rnd.get("where") else "")
                + (f"Attachment  : {rnd['file']['name']} (open the bill in the app)\n" if rnd.get("file") else "")
                + "\nFix it and sign it again (Approve & send) - it then goes to the checker again.\n\nInfinia app")
        sent, why = mailer.send(to, f"Bill {b.label or b.seq} of {p.code if p else ''} returned to you - {rnd['reason'][:60]}", body)
        if not sent:
            E.M.log_action(db, None, "est_bill_return_mail", f"bill #{b.id}: not e-mailed - {why}")
    except Exception as e:
        print("returned bill mail:", e)


@router.post("/store/est/ipa/bill/{bid}/reject")
async def reject_bill(bid: int, request: Request, db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """The final approver rejects: {reason (10+ chars), areas [..], where, file (PDF / picture / Excel)} as a form."""
    b = _get(db, EstBill, bid)
    if not _may_see(db, b, user):
        raise HTTPException(403, "This bill is not waiting for you.")
    form = await request.form()
    reason = " ".join(str(form.get("reason") or "").split())
    if len(reason) < 10:
        raise HTTPException(400, "Give the reason for rejecting (at least 10 characters).")
    try:
        areas = [a for a in json.loads(form.get("areas") or "[]") if a in AREAS]
    except ValueError:
        areas = []
    where = " ".join(str(form.get("where") or "").split())[:300]
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    values = BE.calculate(model, inputs)
    signers = [x for x in _signers_out(b, model, _sig_store(db)) if not x.get("ext")]
    if b.status != "Awaiting approval" or not signers:
        raise HTTPException(400, f"Only a bill waiting for approval can be rejected - this one is {b.status or 'Draft'}.")
    final = signers[-1]
    if not final["turn"] or any(not x["signed_at"] for x in signers[:-1]):
        raise HTTPException(400, "Not yet - it can be rejected once Prepared by and Checked by have signed.")
    if not can_sign(user, final):
        raise HTTPException(403, f"Only {final['name']} (Approved by) or an admin can reject this bill.")
    prep = next((x for x in signers if x["step"] == 0), signers[0])
    up = form.get("file")
    fobj = None
    if up is not None and getattr(up, "filename", ""):
        data = await up.read()
        if len(data) > 15 * 1024 * 1024:
            raise HTTPException(400, "The attachment is over 15 MB.")
        if not re.search(r"\.(pdf|png|jpe?g|webp|heic|xlsx?|csv)$", up.filename, re.I):
            raise HTTPException(400, "Attach a PDF, a picture or an Excel file.")
        f = EstBillFile(bill_id=b.id, name=up.filename[:200], mime=getattr(up, "content_type", "") or "", data=data, created_by=user.id)
        db.add(f); db.flush()
        fobj = {"id": f.id, "name": f.name}
    now = _dubai_now()
    sg = _signs(b)
    cleared = []
    for x in signers:
        d = dict(sg.get(x["key"]) or {})
        if d.get("signed_at"):
            cleared.append({"name": x["name"], "title": x["title"], "label": {0: "Prepared by", 1: "Checked by"}.get(x["step"], "Approved by"),
                            "signed_at": d.get("signed_ts") or d.get("signed_at"), "signed_by": d.get("signed_by_name") or ""})
        for k_ in ("signed_at", "signed_ts", "signed_by", "signed_by_name", "back_note", "back_by", "back_at"):
            d.pop(k_, None)
        d.setdefault("name", x["name"]); d.setdefault("title", x["title"]); d["step"] = x["step"]
        sg[x["key"]] = d
    rnd = {"n": len(_rounds(b)) + 1, "at": now.isoformat(timespec="seconds"), "at_dmy": now.strftime("%d/%m/%Y %H:%M"),
           "by": user.full_name or user.username, "by_id": user.id, "as": final["name"], "reason": reason[:1000], "areas": areas, "where": where,
           "file": fobj, "to": prep["name"], "to_title": prep["title"], "cleared": cleared, "snapshot": _snapshot(model, values, inputs), "resent_at": None}
    b.returns = json.dumps(_rounds(b) + [rnd])
    b.signs = json.dumps(sg)
    b.status = RETURNED
    b.updated_by = user.id
    db.commit()
    E.M.log_action(db, user.id, "est_bill_reject",
                   f"bill #{bid} {b.label}: rejected by {rnd['by']} on {rnd['at_dmy']} - {reason}"
                   + (f" | areas: {', '.join(areas)}" if areas else "") + (f" ({where})" if where else "")
                   + f" | returned to {prep['name']} (Prepared by) | signatures cleared: "
                   + (", ".join(f"{c['label']} {c['name']}" for c in cleared) or "none"))
    _notify_returned(db, b, rnd)
    return {"ok": True, "status": b.status, "to": prep["name"]}


@router.get("/store/est/ipa/bill/{bid}/file/{fid}")
def bill_file(bid: int, fid: int, token: str = "", db: Session = Depends(get_db)):
    u = auth.get_download_user_from_token(token, db)
    b = _get(db, EstBill, bid)
    if not _may_see(db, b, u):
        raise HTTPException(403, "Not your bill.")
    f = db.query(EstBillFile).filter(EstBillFile.id == fid, EstBillFile.bill_id == bid).first()
    if not f:
        raise HTTPException(404, "File not found.")
    from urllib.parse import quote
    return StreamingResponse(io.BytesIO(f.data or b""), media_type=f.mime or "application/octet-stream",
                             headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(f.name)}"})


# ---------------------------------------------------------------------------------------------------- signatures

@router.get("/store/est/ipa/people")
def bill_people(db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Who can sign a bill: the office staff in the staff register, with their designation, and whether they have a
    login (so the bill can reach their bell) and a signature on file."""
    store = _sig_store(db)
    logins = db.query(models.User).filter(models.User.active == True).all()  # noqa: E712
    out = []
    for p in staff_people(db):
        u = next((x for x in logins if same_person(x.full_name or "", p["name"]) or same_person(x.username or "", p["name"])), None)
        out.append(dict(p, login=u.username if u else "", has_sig=bool(_sig_for(store, p["name"]))))
    return {"people": out}


@router.get("/store/est/ipa/signatures")
def list_signatures(db: Session = Depends(get_db), user: models.User = E.VIEW):
    return {"people": [{"id": x.id, "name": x.name, "title": x.title or "", "sig": _png_url(x.png)}
                       for x in db.query(EstSignature).order_by(EstSignature.name).all()]}


def clean_signature(data):
    """A photo or scan of a signature -> a PNG with the paper made see-through, cropped to the ink."""
    from PIL import Image, ImageOps
    try:
        im = Image.open(io.BytesIO(data))
        im = ImageOps.exif_transpose(im).convert("RGBA")
    except Exception:
        raise HTTPException(400, "That is not a picture - upload a photo or scan of the signature (PNG or JPG).")
    im.thumbnail((1400, 1400))
    px = im.load()
    W, H = im.size
    # paper: anything light and grey-ish goes; ink (dark or coloured) stays
    for y in range(H):
        for x in range(W):
            r, g, b_, a = px[x, y]
            light = (r + g + b_) / 3
            sat = max(r, g, b_) - min(r, g, b_)
            if a < 30 or (light > 175 and sat < 60):
                px[x, y] = (255, 255, 255, 0)
    box = im.getbbox()
    if not box:
        raise HTTPException(400, "No signature could be seen in that picture - sign on white paper, dark pen, and try again.")
    im = im.crop(box)
    pad = 6
    out = Image.new("RGBA", (im.width + 2 * pad, im.height + 2 * pad), (255, 255, 255, 0))
    out.paste(im, (pad, pad), im)
    if out.height > 220:
        out = out.resize((int(out.width * 220 / out.height), 220))
    buf = io.BytesIO()
    out.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _is_me(user, name):
    return bool(name) and (same_person(user.full_name or "", name) or same_person(user.username or "", name))


def _my_sig(db, user):
    """This login's signature: the one uploaded by it, else one saved under its name before logins owned them."""
    rows = db.query(EstSignature).all()
    return next((y for y in rows if y.user_id == user.id), None) or \
        next((y for y in rows if not y.user_id and _is_me(user, y.name)), None)


async def _read_sig(file):
    data = await file.read()
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(400, "That picture is over 8 MB.")
    return clean_signature(data)


@router.post("/store/est/ipa/signature")
async def upload_signature(name: str = Form(...), title: str = Form(""), file: UploadFile = File(...),
                           db: Session = Depends(get_db), user: models.User = E.VIEW):
    """From a bill: a person uploads their own signature once - it then belongs to their login, and only they
    change it (Settings > My signature). Nobody uploads a signature for somebody else."""
    name = (name or "").strip()[:80]
    if not name:
        raise HTTPException(400, "Pick who signs first.")
    if not _is_me(user, name):
        raise HTTPException(403, f"Only {name} uploads their own signature - from their login, once (Settings > My signature).")
    x = _my_sig(db, user)
    if x and x.png:
        raise HTTPException(400, "Your signature is already on file - change it in Settings > My signature.")
    png = await _read_sig(file)
    if not x:
        x = EstSignature(name=user.full_name or name)
        db.add(x)
    x.png, x.updated_by, x.user_id = png, user.id, user.id
    if title.strip():
        x.title = title.strip()[:80]
    db.commit()
    E.M.log_action(db, user.id, "est_signature", f"own signature uploaded ({x.name})")
    return {"id": x.id, "name": x.name, "title": x.title or "", "sig": _png_url(png)}


@router.get("/store/est/ipa/my-signature")
def my_signature(db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    x = _my_sig(db, user)
    return {"name": user.full_name or user.username, "sig": _png_url(x.png) if x and x.png else "",
            "updated_at": x.updated_at.isoformat() if x and x.updated_at else None}


@router.post("/store/est/ipa/my-signature")
async def set_my_signature(file: UploadFile = File(...), db: Session = Depends(get_db), user: models.User = Depends(auth.get_current_user)):
    """Settings > My signature: upload or change this login's own signature. Bills already signed keep the
    signature they were signed with; bills signed from now on carry the new one."""
    png = await _read_sig(file)
    x = _my_sig(db, user)
    if not x:
        x = EstSignature(name=user.full_name or user.username)
        db.add(x)
    x.png, x.updated_by, x.user_id = png, user.id, user.id
    db.commit()
    E.M.log_action(db, user.id, "est_signature", f"own signature {'changed' if x.id else 'uploaded'} ({x.name})")
    return {"name": x.name, "sig": _png_url(png)}


@router.delete("/store/est/ipa/signature/{sid}")
def delete_signature(sid: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    x = db.query(EstSignature).get(sid)
    if not x:
        raise HTTPException(404, "Not there any more.")
    if x.user_id != user.id and user.role != "admin":
        raise HTTPException(403, "Only the person themselves changes their signature (Settings > My signature).")
    db.delete(x); db.commit()
    E.M.log_action(db, user.id, "est_signature_removed", f"signature for {x.name}")
    return {"ok": True}


# ---------------------------------------------------------------------------------------------------- out

@router.get("/export/est/ipa/format/{fid}")
def export_format(fid: int, token: str, format: str = "preview", embed: int = 0, db: Session = Depends(get_db)):
    """A previous bill as uploaded: the workbook itself (Excel), printed as a bill (PDF), or the preview."""
    u = auth.get_download_user_from_token(token, db)
    if E.RIGHT not in set(E.M.effective_permissions(u)) and u.role != "admin":
        raise HTTPException(403, "Estimation only.")
    fmt = _get(db, EstBillFormat, fid)
    p = db.query(E.EstProject).get(fmt.project_id)
    no = _fmt_no(None, fmt.filename)
    stem = re.sub(r"\.xls[xm]?$", "", fmt.filename or "", flags=re.I) or f"{p.code if p else ''}_IPA_{no[1] or no[0]}"
    fname = re.sub(r"[^A-Za-z0-9]+", "_", stem).strip("_")
    if format == "excel":
        return StreamingResponse(io.BytesIO(fmt.data or b""), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 headers={"Content-Disposition": f"attachment; filename={fname}.xlsx"})
    model = _model(fmt)
    values = BE.calculate(model, {})
    title = f"{p.code if p else ''} - {stem}"
    if format == "pdf":
        buf = BR.render_pdf(model, values, title, {}, fname=fname + ".xlsx")
        return StreamingResponse(buf, media_type="application/pdf", headers={"Content-Disposition": f"inline; filename={fname}.pdf"})
    base = f"/export/est/ipa/format/{fid}?token={token}"
    return HTMLResponse(BR.preview_html(model, values, title, base + "&format=pdf", base + "&format=excel", {}, embed=bool(embed), fname=fname + ".xlsx"))


@router.get("/export/est/ipa/{bid}")
def export_bill(bid: int, token: str, format: str = "preview", embed: int = 0, db: Session = Depends(get_db)):
    u = auth.get_download_user_from_token(token, db)
    b = _get(db, EstBill, bid)
    if not _may_see(db, b, u):                       # Estimation, Accounts, or someone in the bill's chain of approval
        raise HTTPException(403, "Estimation only.")
    fmt = _get(db, EstBillFormat, b.format_id)
    inputs = _inputs(b)
    model = _bill_model(fmt, inputs)
    inputs = _print_ready(model, inputs, b.status)
    values = BE.calculate(model, inputs)
    p = db.query(E.EstProject).get(b.project_id)
    code = p.code if p else ""
    label = b.label or str(b.seq)
    title = f"{code} - IPA {label}" + (f" - {b.issue_date:%d/%m/%Y}" if b.issue_date else "")
    fname = re.sub(r"[^A-Za-z0-9]+", "_", f"{code}_IPA_{label}").strip("_")
    store = _sig_store(db)
    pn = " ".join(str((p.name if p else "") or "").split())
    if len(pn) > 48:
        pn = pn[:46].rstrip() + "..."
    model = dict(model, _title=title, _bill=" - ".join(x for x in (code, pn, f"Interim Bill {label}") if x))   # the footer of every page
    if b.status == RETURNED:                               # rejected and returned: still printable, never to be issued
        model["_watermark"] = "RETURNED – NOT FOR ISSUE"
    model = stamped(db, model)                             # the INFINIA stamp on every page (Settings > Company stamp)
    if format == "excel":
        # built from the same bill, sheets and pages as the PDF (9 Nov 2026) - and checked before it goes out
        import est_bills_xlsx as BX
        from urllib.parse import quote
        smodel = signed_model(model, _signs(b), store)
        data = BX.render_xlsx(smodel, values, title, inputs, fname + ".xlsx")
        try:
            bad = BX.check(data, smodel, values)
        except Exception as e:                           # the check itself failing never blocks the bill
            print("Excel export check could not run:", repr(e)); bad = []
        if bad:
            print(f"Excel export check failed - bill {bid}:", bad)
            E.M.log_action(db, u.id, "est_bill_excel_check", f"bill {bid}: " + "; ".join(bad[:5]))
            raise HTTPException(409, "Export check failed - " + bad[0])
        nice = f"{code} - Interim Bill {label} - {(b.issue_date or date.today()):%d-%m-%Y}.xlsx"
        return StreamingResponse(io.BytesIO(data), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 headers={"Content-Disposition": f"attachment; filename={fname}.xlsx; filename*=UTF-8''{quote(nice)}"})
    if format == "pdf":
        buf = BR.render_pdf(signed_model(model, _signs(b), store), values, title, inputs, fname=fname + ".xlsx")
        return StreamingResponse(buf, media_type="application/pdf", headers={"Content-Disposition": f"inline; filename={fname}.pdf"})
    base = f"/export/est/ipa/{bid}?token={token}"
    return HTMLResponse(BR.preview_html(signed_model(model, _signs(b), store), values, title, base + "&format=pdf", base + "&format=excel", inputs, embed=bool(embed), fname=fname + ".xlsx"))


import est_vobill  # noqa: E402,F401  - a VO file put in full into the Amendment Log (04/12/2026)
