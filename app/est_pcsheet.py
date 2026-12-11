"""Subcontractor payment certificates made inside the portal - no attachments.

    Item schedule  - set up once per subcontract (pasted from the agreement BOQ):
                     bill (B1 Electrical ...), item no., description, type/ref,
                     qty, unit, rate, amount, and how it is measured:
                       pct  - % done of the line amount (lump sum, MEP)
                       size - W x H measured, a deduction, then % done (aluminium)
                       qty  - quantity done x rate (re-measurable, manpower)
                     Approved variations are lines too (is_var, "Var 01" / LPO no.).
    Monthly sheet  - each certificate holds one line per item with the figures
                     TO DATE; a new certificate starts as a copy of the last one,
                     so only the lines that moved are touched.
    Deductions     - lines (material / manpower / plant / other) entered on the
                     certificate where they arise and counted on every later one
                     (the certificate works on figures to date).
    Sign-off       - prepared (QS), checked, reviewed (Accounts), approved, and
                     "verified at site": a click each, name and date printed.
    Print          - the certificate page, Appendix A (work & variations, the
                     bill summary), B (previous payments), C (deductions) and
                     the subcontractor's bill, made fresh each time - nothing stored.
"""
import io
import json
import re
from datetime import date, datetime

from fastapi import Body, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
from sqlalchemy import Boolean, Column, Date, Float, Integer, String, Text
from sqlalchemy.orm import Session

import auth
import estimation as E
import models
from database import Base, get_db

r2 = E.r2
router = E.router
VIEW = E.VIEW
PAYER = E.PAYER
MEASURES = ("pct", "size", "qty")
DED_CATS = ("Material", "Manpower", "Plant & Equipment", "Other")
INFINIA = ["M/s. INFINIA CONTRACTING LLC", "P.O Box: 85567", "Tel: 043996039", "Dubai, UAE", "TRN No.: 100602393900003"]


class EstSubItem(Base):
    """One line of a subcontract's schedule (Appendix A)."""
    __tablename__ = "est_sub_items"
    id = Column(Integer, primary_key=True)
    sub_id = Column(Integer, nullable=False, index=True)
    sort = Column(Integer, default=0)
    bill = Column(String, default="")           # B1 - kept short; the bill's name is bill_title
    bill_title = Column(String, default="")     # Electrical Works
    section = Column(String, default="")        # a heading inside the bill (SUPERSTRUCTURE WORKS)
    no = Column(String, default="")             # item no. as in the agreement
    description = Column(Text, default="")
    ref = Column(String, default="")            # type / mark: SD1, W3, Sky light
    qty = Column(Float, default=0.0)
    claimed_qty = Column(Float, default=0.0)    # the quantity the subcontractor claims (beside the agreement quantity)
    unit = Column(String, default="")
    rate = Column(Float, default=0.0)
    amount = Column(Float, default=0.0)         # qty x rate, or the lump sum
    measure = Column(String, default="pct")     # pct | size | qty
    is_var = Column(Boolean, default=False)     # a variation / additional scope
    var_ref = Column(String, default="")        # Var 01, IC/LPO/9103374
    # Several items priced as ONE lump sum in the BOQ (a bracket beside them): "head" = the priced line of the group
    # (its lump sum, certified by %); "in" = an item of the group, listed under it, never priced or counted (5 Nov 2026)
    grp = Column(String, default="")
    locals().update(E._audit())


class EstPCLine(Base):
    """An item's figures TO DATE on one certificate."""
    __tablename__ = "est_pc_lines"
    id = Column(Integer, primary_key=True)
    pc_id = Column(Integer, nullable=False, index=True)
    item_id = Column(Integer, nullable=False, index=True)
    pct = Column(Float, default=0.0)            # % done to date (pct, size)
    qty = Column(Float, default=0.0)            # quantity done to date (qty)
    claimed_qty = Column(Float, default=0.0)    # what the subcontractor claimed (qty) - shown, not paid
    w = Column(Float, default=0.0)              # measured width / height (size)
    h = Column(Float, default=0.0)
    deduct = Column(Float, default=0.0)         # taken off the line (short size, damage ...)
    remark = Column(String, default="")


class EstPCDeduct(Base):
    """A deduction line (Appendix C), counted from its certificate onwards."""
    __tablename__ = "est_pc_deducts"
    id = Column(Integer, primary_key=True)
    sub_id = Column(Integer, nullable=False, index=True)
    pc_id = Column(Integer, nullable=False, index=True)
    cat = Column(String, default="Other")
    on_date = Column(Date, nullable=True)
    description = Column(String, default="")
    qty = Column(Float, default=0.0)
    unit = Column(String, default="")
    rate = Column(Float, default=0.0)
    amount = Column(Float, default=0.0)
    counted = Column(Boolean, default=True)     # False: shown on the certificate but not taken (management decision)
    note = Column(String, default="")


E.TABLES += [EstSubItem, EstPCLine, EstPCDeduct]


# ---- money ----------------------------------------------------------------------------------


def _rec_label(s, pc):
    """The % printed against 'Advance payment Recovery': the subcontract's rule; typed on each certificate - the
    share of the work done it comes to; before recovery starts - 0%."""
    rule = E.sub_rec_rule(s)
    if rule["mode"] == "none" or (pc.seq or 1) < rule["from"]:
        return "0%"
    if rule["mode"] == "manual":
        w = (pc.work_cum or 0)
        return f"{round(100.0 * (pc.adv_rec_cum or 0) / w, 2):g}%" if w and pc.adv_rec_cum else "0%"
    return f"{rule['pct']:g}%" if rule["pct"] else "%"

def item_amount(it):
    """The line amount as the agreement prints it; qty x rate only when no amount is given
    (3 x 6,539.45 is 19,618.34 on the 910 agreement - its rate has more decimals)."""
    if (getattr(it, "grp", "") or "") == "in":
        return 0.0                      # an item of a group: its money is the group's line
    if it.amount:
        return r2(it.amount)
    return r2((it.qty or 0) * (it.rate or 0))


def line_amount(it, ln):
    """What a line is worth to date on a certificate."""
    if ln is None or (getattr(it, "grp", "") or "") == "in":
        return 0.0
    ded = ln.deduct or 0
    if it.measure == "qty":            # quantity x rate; a stage % (70% = first coat done) when given
        stage = (ln.pct or 0) / 100.0 if (ln.pct or 0) else 1.0
        return r2((ln.qty or 0) * (it.rate or 0) * stage - ded)
    return r2(((it.amount or 0) - ded) * (ln.pct or 0) / 100.0)


def _f(v, nd=4):
    try:
        return round(float(str(v).replace(",", "").replace("%", "").strip() or 0), nd)
    except (TypeError, ValueError):
        return 0.0


def _d(v):
    if not v:
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _pcs(db, sid):
    return sorted(db.query(E.EstSubPC).filter(E.EstSubPC.sub_id == sid).all(), key=lambda p: (p.seq or 0, p.id))


def _locked_upto(pcs):
    return max([i for i, p in enumerate(pcs) if (p.status or "") in E.LOCKED_STATUS] or [-1])


def refresh_sub(db, sid):
    """Work, variations and deductions to date on every open certificate, from
    their lines; then advance recovery / retention and the chain. A paid
    certificate (and the ones before it) never moves."""
    pcs = _pcs(db, sid)
    items = db.query(EstSubItem).filter(EstSubItem.sub_id == sid).all()
    deds = db.query(EstPCDeduct).filter(EstPCDeduct.sub_id == sid).all()
    if (items or deds) and pcs:
        by_item = {i.id: i for i in items}
        seq_of = {p.id: (p.seq or 0) for p in pcs}
        lines = {}
        for ln in db.query(EstPCLine).filter(EstPCLine.pc_id.in_([p.id for p in pcs])).all():
            lines.setdefault(ln.pc_id, []).append(ln)
        first_ded = min([seq_of.get(d.pc_id, 0) for d in deds] or [10 ** 9])
        for i, pc in enumerate(pcs):
            if i <= _locked_upto(pcs):
                continue
            mine = lines.get(pc.id)
            if mine:          # a certificate typed before the schedule was set up keeps its typed figures
                work = var = 0.0
                for ln in mine:
                    it = by_item.get(ln.item_id)
                    if not it:
                        continue
                    if it.is_var:
                        var += line_amount(it, ln)
                    else:
                        work += line_amount(it, ln)
                pc.work_cum, pc.var_cum = r2(work), r2(var)
            if deds and (pc.seq or 0) >= first_ded:
                pc.other_cum = r2(sum(d.amount or 0 for d in deds if d.counted and seq_of.get(d.pc_id, 10 ** 9) <= (pc.seq or 0)))
                pc.other_note = ""
        db.flush()
    E._refill_sub(db, sid)


def carry_over(db, pc):
    """A new certificate starts with the last one's lines (figures to date)."""
    prev = [p for p in _pcs(db, pc.sub_id) if p.id != pc.id and ((p.seq or 0), p.id) < ((pc.seq or 0), pc.id)]
    if not prev:
        return
    for ln in db.query(EstPCLine).filter(EstPCLine.pc_id == prev[-1].id).all():
        db.add(EstPCLine(pc_id=pc.id, item_id=ln.item_id, pct=ln.pct, qty=ln.qty, claimed_qty=ln.claimed_qty, w=ln.w, h=ln.h,
                         deduct=ln.deduct, remark=ln.remark))
    db.flush()
    refresh_sub(db, pc.sub_id)


def drop_pc(db, pc_id):
    db.query(EstPCLine).filter(EstPCLine.pc_id == pc_id).delete(synchronize_session=False)
    db.query(EstPCDeduct).filter(EstPCDeduct.pc_id == pc_id).delete(synchronize_session=False)


def drop_sub(db, sid):
    ids = [p.id for p in db.query(E.EstSubPC.id).filter(E.EstSubPC.sub_id == sid).all()]
    if ids:
        db.query(EstPCLine).filter(EstPCLine.pc_id.in_(ids)).delete(synchronize_session=False)
    db.query(EstPCDeduct).filter(EstPCDeduct.sub_id == sid).delete(synchronize_session=False)
    db.query(EstSubItem).filter(EstSubItem.sub_id == sid).delete(synchronize_session=False)


# ---- the item schedule -------------------------------------------------------------------------

def _item_out(it, used=False):
    return {"id": it.id, "sort": it.sort, "bill": it.bill or "", "bill_title": it.bill_title or "", "section": it.section or "",
            "no": it.no or "", "description": it.description or "", "ref": it.ref or "", "qty": it.qty or 0, "claimed_qty": it.claimed_qty or 0, "unit": it.unit or "",
            "rate": it.rate or 0, "amount": r2(it.amount), "measure": it.measure or "pct", "is_var": bool(it.is_var),
            "var_ref": it.var_ref or "", "used": used, "grp": it.grp or ""}


def _items(db, sid):
    """The schedule in order, each bill kept together: a line added later to bill 1 sits after bill 1's last line,
    not after bill 2 (lines 8 and 9 of 912's 1-1 came after 2-2 - 2 Nov 2026)."""
    rows = sorted(db.query(EstSubItem).filter(EstSubItem.sub_id == sid).all(), key=lambda i: (bool(i.is_var), i.sort or 0, i.id))
    first = {}
    for n, i in enumerate(rows):
        first.setdefault((bool(i.is_var), "" if i.is_var else (i.bill or "")), n)
    return sorted(rows, key=lambda i: (bool(i.is_var), first[(bool(i.is_var), "" if i.is_var else (i.bill or ""))], i.sort or 0, i.id))


@router.get("/store/est/subs/{sid}/items")
def get_items(sid: int, db: Session = Depends(get_db), user: models.User = VIEW):
    s = E._sub_of(db, sid)
    items = _items(db, sid)
    used = {x.item_id for x in db.query(EstPCLine.item_id).filter(EstPCLine.item_id.in_([i.id for i in items])).all()} if items else set()
    return {"sub": {"id": s.id, "name": s.name, "scope": s.scope, "value": r2(s.value), "contract_type": s.contract_type or ""},
            "items": [_item_out(i, i.id in used) for i in items],
            "total": r2(sum(i.amount or 0 for i in items if not i.is_var)), "var_total": r2(sum(i.amount or 0 for i in items if i.is_var))}


UNITS = {"no", "nos", "no's", "no.", "nr", "m", "lm", "l.m", "rm", "m2", "sqm", "m²", "m3", "cum", "m³", "ls", "l.s", "item", "kg",
         "ton", "tons", "set", "sets", "day", "days", "month", "months", "hr", "hrs", "trip", "trips", "lot", "pcs", "pc", "unit", "units"}


def parse_items(text):
    """Lines copied from the agreement BOQ in Excel (tab-separated). Gives
    [{no, description, ref, qty, unit, rate, amount, section}]. A line with no
    figures in capitals is a heading; one in lower case continues the item above."""
    out, section = [], ""
    for raw in str(text or "").splitlines():
        cells = [c.strip() for c in raw.split("\t")]
        if not any(cells):
            continue
        nums = []
        for c in cells:
            s = c.replace(",", "").replace("AED", "").strip()
            if s.endswith("%"):
                nums.append("pct")
                continue
            try:
                nums.append(float(s) if s not in ("", "-") else None)
            except ValueError:
                nums.append(None)
        texts = [(len(c), i) for i, c in enumerate(cells) if c and nums[i] is None]
        if not texts:
            continue
        di = max(texts)[1]
        desc = cells[di]
        after = [nums[i] for i in range(di + 1, len(cells)) if isinstance(nums[i], float)]
        if not after:
            if desc.upper() == desc and len(desc) < 90:
                section = desc[:120]
            elif out:
                out[-1]["description"] = (out[-1]["description"] + "\n" + desc).strip()
            continue
        shorts = [cells[i] for i in range(di + 1, len(cells)) if cells[i] and nums[i] is None]
        unit = next((x for x in reversed(shorts) if x.lower().rstrip(".") in UNITS or x.lower() in UNITS), "")
        ref = next((x for x in shorts if x != unit), "")
        no = ""
        for i in range(0, di):
            if cells[i]:
                no = cells[i]
                break
        qty = rate = amount = 0.0
        if len(after) >= 3:
            qty, rate, amount = after[0], after[1], after[2]
        elif len(after) == 2:
            qty, rate = after
            amount = qty * rate
        else:
            amount = after[0]
            qty, unit = (1.0, unit or "LS")
            rate = amount
        out.append({"no": no[:20], "description": desc[:2000], "ref": ref[:40], "qty": round(qty, 4), "unit": unit[:12],
                    "rate": round(rate, 4), "amount": r2(amount), "section": section})
    return out


@router.post("/store/est/subs/{sid}/items/paste")
def paste_items(sid: int, data: dict = Body(...), db: Session = Depends(get_db), user: models.User = VIEW):
    E._sub_of(db, sid)
    rows = parse_items(data.get("text"))
    if not rows:
        raise HTTPException(400, "Nothing to add - copy the lines from Excel (item, description, qty, unit, rate, amount) and paste them here.")
    measure = data.get("measure") if data.get("measure") in MEASURES else "pct"
    is_var = bool(data.get("is_var"))
    have_ = db.query(EstSubItem).filter(EstSubItem.sub_id == sid).all()
    key = lambda d, a: (re.sub(r"\s+", " ", (d or "").strip().lower())[:200], round(a or 0, 2))
    hk = {key(i.description, i.amount) for i in have_}
    twice = sum(1 for x in rows if key(x["description"], x["amount"]) in hk)
    if twice >= max(3, len(rows) // 2):
        raise HTTPException(400, f"{twice} of these {len(rows)} lines are already in the schedule - pasting them again would count them twice.")
    base = max([i.sort or 0 for i in have_] or [0])
    for n, x in enumerate(rows):
        it = EstSubItem(sub_id=sid, sort=base + n + 1, bill=str(data.get("bill") or "")[:20], bill_title=str(data.get("bill_title") or "")[:120],
                        measure=measure, is_var=is_var, var_ref=str(data.get("var_ref") or "")[:60], created_by=user.id, **x)
        it.amount = item_amount(it)
        db.add(it)
    db.flush()
    refresh_sub(db, sid)
    db.commit()
    return {"added": len(rows), "total": r2(sum(x["amount"] for x in rows))}


@router.post("/store/est/subs/{sid}/items/import")
async def import_items(sid: int, file: UploadFile = File(None), save: int = Form(0), mode: str = Form("replace"),
                       upload_id: str = Form(""), parts: int = Form(0), filename: str = Form(""), force: int = Form(0),
                       db: Session = Depends(get_db), user: models.User = VIEW):
    """The item schedule out of an Excel workbook - the agreement BOQ or any payment certificate
    (Appendix A / Bill sheets). Read in memory, never stored. The first call shows every line and
    checks each sheet against its own total row; save=1 puts the lines in (mode replace | add)."""
    import est_itemimport
    s = E._sub_of(db, sid)
    data, fname = await E.upload_data(file, upload_id, parts, filename, user)
    if len(data) > E.MAX_FILE:
        raise HTTPException(413, "That file is over 25 MB.")
    if data[:4] == b"\xd0\xcf\x11\xe0":                      # an old-format .xls (915 Al Raida) - converted on the server
        import est_bills_engine as BE
        try:
            data = BE.xls_to_xlsx(data)
        except Exception as e:
            raise HTTPException(400, str(e) or "That .xls could not be converted - save it as .xlsx and upload that.")
    if data[:2] != b"PK":
        # a priced BOQ that is only a PDF (or a scan of one): its pages put back into rows and columns, then read
        # exactly like the Excel - page totals, the collection, items priced together as one lump sum (5 Nov 2026)
        import est_pdfboq
        from starlette.concurrency import run_in_threadpool
        try:
            wb = await run_in_threadpool(est_pdfboq.workbook_of, data, fname)
        except est_pdfboq.NotTable as e:
            raise HTTPException(422, str(e))
        if wb is None:
            raise HTTPException(400, "That is not an Excel workbook (.xlsx) or a PDF. Save it as .xlsx or PDF and upload it again.")
        data = wb
    try:
        r = est_itemimport.read_schedule(data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "That workbook could not be read. Upload the agreement BOQ or a payment certificate as .xlsx.")
    have = db.query(EstSubItem).filter(EstSubItem.sub_id == sid).order_by(EstSubItem.sort, EstSubItem.id).all()
    used = {x[0] for x in db.query(EstPCLine.item_id).filter(EstPCLine.item_id.in_([i.id for i in have] or [-1])).all()}
    out = {k: r[k] for k in ("sheets", "notes", "contract", "certified", "all_checked")}
    # the lines are checked before anything is saved: against the subcontract value, and against the lines already in
    # (914 Al Raida went in twice - every line counted two times)
    key = lambda d, a: (re.sub(r"\s+", " ", (d or "").strip().lower())[:200], round(a or 0, 2))
    have_keys = {key(i.description, i.amount) for i in have if not i.is_var}
    out["already_in"] = sum(1 for x in r["items"] if key(x["description"], x["amount"]) in have_keys)
    have_total = sum(i.amount or 0 for i in have if not i.is_var)
    out["value_diff"] = r2(r["contract"] - (s.value or 0)) if s.value else None             # replacing the schedule
    out["value_diff_add"] = r2(have_total + r["contract"] - (s.value or 0)) if s.value else None   # adding to it
    out.update({"lines": len(r["items"]), "existing": len(have), "used": len(used), "value": r2(s.value or 0), "file": fname,
                "items": [{k: x.get(k) for k in ("bill", "bill_title", "section", "no", "description", "qty", "unit", "rate", "amount", "measure",
                                                "words", "done_pct", "done_qty", "certified", "rate_missing", "grp")} for x in r["items"]],
                "review": r.get("review") or [], "groups": sum(1 for x in r["items"] if x.get("grp") == "head"),
                "members": sum(1 for x in r["items"] if x.get("grp") == "in")})
    if not save:
        return out
    if mode not in ("replace", "add"):
        raise HTTPException(400, "Replace or add?")
    if mode == "add" and r["items"] and out["already_in"] >= max(3, len(r["items"]) // 2):
        raise HTTPException(400, f"{out['already_in']} of these {len(r['items'])} lines are already in the schedule - adding them would count "
                                 "them twice. Replace the schedule instead, or add only the new lines.")
    diff = out["value_diff_add"] if mode == "add" else out["value_diff"]
    if diff and abs(diff) >= 0.5 and not force:
        tot = r["contract"] + (have_total if mode == "add" else 0)
        raise HTTPException(400, f"The schedule would add up to {tot:,.2f}, the subcontract value is {s.value:,.2f} "
                                 f"(difference {diff:,.2f}). Check the notes, then tick 'bring in anyway' if the lines are right.")
    if mode == "replace" and have:
        if used:
            raise HTTPException(400, f"{len(used)} line(s) of the present schedule are already on certificates - they can't be replaced. "
                                     "Add these lines instead, or change the schedule on Edit schedule.")
        for i in have:
            db.delete(i)
        db.flush()
        base = 0
    else:
        base = max([i.sort or 0 for i in have] or [0])
    for n, x in enumerate(r["items"], 1):
        it = EstSubItem(sub_id=sid, sort=base + n, bill=x["bill"][:20], bill_title=x["bill_title"][:120], section=x["section"][:200], no=x["no"][:20],
                        description=x["description"], ref=x["words"][:120], qty=x["qty"], unit=x["unit"][:20],
                        rate=0.0 if x.get("grp") == "in" else x["rate"], amount=0.0 if x.get("grp") == "in" else x["amount"],
                        measure=x["measure"], is_var=False, grp=x.get("grp") or "", created_by=user.id)
        db.add(it)
    db.flush()
    refresh_sub(db, sid)
    db.commit()
    out.update({"saved": len(r["items"]), "mode": mode})
    return out


@router.put("/store/est/subs/{sid}/items")
def save_items(sid: int, data: dict = Body(...), db: Session = Depends(get_db), user: models.User = VIEW):
    """The whole schedule as edited on screen: changed lines saved, new ones
    added, the ones left out removed (not when a paid certificate uses them)."""
    E._sub_of(db, sid)
    have = {i.id: i for i in db.query(EstSubItem).filter(EstSubItem.sub_id == sid).all()}
    keep = set()
    pcs = _pcs(db, sid)
    locked_ids = [p.id for i, p in enumerate(pcs) if i <= _locked_upto(pcs)]
    for n, x in enumerate(data.get("items") or []):
        it = have.get(x.get("id")) if x.get("id") else None
        if it is None:
            it = EstSubItem(sub_id=sid, created_by=user.id)
            db.add(it)
        it.sort = n + 1
        for k in ("bill", "bill_title", "section", "no", "description", "ref", "unit", "var_ref"):
            setattr(it, k, str(x.get(k) or "")[:2000 if k == "description" else 120])
        for k in ("qty", "claimed_qty", "rate", "amount"):
            setattr(it, k, _f(x.get(k)))
        it.measure = x.get("measure") if x.get("measure") in MEASURES else "pct"
        it.is_var = bool(x.get("is_var"))
        it.grp = x.get("grp") if x.get("grp") in ("head", "in") else ""
        if it.grp == "in":                      # an item of a group: priced in the group's lump sum, never on its own
            it.rate = it.amount = 0.0
        if not it.description.strip():
            raise HTTPException(400, f"Line {n + 1} has no description.")
        # A paid certificate keeps its stored work figure; a changed rate counts from the next open certificate.
        it.amount = item_amount(it)
        if it.id:
            keep.add(it.id)
    for iid, it in have.items():
        if iid in keep:
            continue
        if locked_ids and db.query(EstPCLine).filter(EstPCLine.item_id == iid, EstPCLine.pc_id.in_(locked_ids)).first() and user.role != "admin":
            raise HTTPException(400, f"'{(it.description or '')[:40]}' is on a paid certificate - it can't be removed.")
        db.query(EstPCLine).filter(EstPCLine.item_id == iid).delete(synchronize_session=False)
        db.delete(it)
    db.flush()
    refresh_sub(db, sid)
    db.commit()
    return get_items(sid, db, user)


# ---- the monthly sheet -------------------------------------------------------------------------

def _is_locked(pcs, pc):
    i = next(n for n, p in enumerate(pcs) if p.id == pc.id)
    return i <= _locked_upto(pcs)


def _who(user):
    return (user.full_name or user.username or "").strip()


def _can(user, role, db=None):
    can = E.pc_roles(user, E._rules(db) if db is not None else E.DEFAULT_RULES)[0]
    return {"site": "site", "prep": "qs", "chk": "cm", "rev": "acc", "app": "md"}.get(role) in can


def _real(v):
    """A detail worth printing: not blank, not a placeholder ("0", "-", "NA")."""
    v = " ".join(str(v or "").split())
    return "" if v.strip(" .-0").lower() in ("", "na", "n/a", "nil", "none") else v


def _sub_details(s, sup):
    """The subcontractor's address, phone, mobile and TRN - his own on the subcontract, else from the supplier list."""
    g = lambda k: _real(getattr(s, k, "")) or (_real(getattr(sup, k, "")) if sup else "")
    return {"address": (getattr(s, "address", "") or "").strip() or ((sup.address or "").strip() if sup else ""),
            "phone": g("phone"), "mobile": _real(getattr(s, "mobile", "")),
            "trn": "".join(ch for ch in g("trn") if ch.isdigit())}


def _project_more(db, p):
    """Client and plot for the paper: the project's own, else the site (Settings) and the project's invoices."""
    client, plot = (p.client or "").strip(), (getattr(p, "plot_no", "") or "").strip()
    if not plot or not client:
        site = db.query(models.Site).filter(models.Site.code == p.code).first()
        if site and not plot:
            plot = (site.plot_no or "").strip()
        if not client:
            try:
                import accounts as AC
                inv = (db.query(AC.Invoice).filter(AC.Invoice.project_no == p.code, AC.Invoice.status != "cancelled", AC.Invoice.client != "")
                         .order_by(AC.Invoice.inv_date.desc()).first())
                client = (inv.client or "").strip() if inv else ""
            except Exception:
                client = ""
    return client, plot


def sheet(db, pc, user=None):
    s = E._sub_of(db, pc.sub_id)
    p = E._project(db, s.project_id)
    pcs = _pcs(db, s.id)
    items = _items(db, s.id)
    idx = next(n for n, x in enumerate(pcs) if x.id == pc.id)
    prev = pcs[idx - 1] if idx else None
    mine = {ln.item_id: ln for ln in db.query(EstPCLine).filter(EstPCLine.pc_id == pc.id).all()}
    before = {ln.item_id: ln for ln in db.query(EstPCLine).filter(EstPCLine.pc_id == prev.id).all()} if prev else {}
    seq_of = {x.id: x.seq for x in pcs}
    deds = [d for d in db.query(EstPCDeduct).filter(EstPCDeduct.sub_id == s.id).all() if (seq_of.get(d.pc_id) or 0) <= (pc.seq or 0)]
    vos = db.query(E.EstSubVO).filter(E.EstSubVO.sub_id == s.id).all()
    calc = {c["id"]: c for c in E.sub_chain(pcs, s)}
    ln_out = lambda it, ln: None if ln is None else {"pct": ln.pct or 0, "qty": ln.qty or 0, "claimed_qty": ln.claimed_qty or 0, "w": ln.w or 0,
                                                       "h": ln.h or 0, "deduct": ln.deduct or 0, "remark": ln.remark or "", "amount": line_amount(it, ln)}
    sup = db.query(models.Supplier).get(s.supplier_id) if s.supplier_id else None
    out = {
        "pc": E._plain(pc, E.KINDS["subpcs"][2]), "calc": calc.get(pc.id), "prev_calc": calc.get(prev.id) if prev else None,
        "pcs": [dict(E._plain(x, E.KINDS["subpcs"][2]), **calc.get(x.id, {})) for x in pcs],
        "sub": dict(E._plain(s, E.KINDS["subs"][2]), revised=E.sub_revised(s, vos), vo_total=r2(sum(v.amount or 0 for v in vos)),
                    adv_nonrec=E.sub_rec_rule(s)["mode"] == "none",
                    sup=_sub_details(s, sup)),
        "project": {"code": p.code, "name": p.name, "client": p.client, "location": p.location},
        "items": [_item_out(i) for i in items],
        "lines": {i.id: ln_out(i, mine.get(i.id)) for i in items if i.id in mine},
        "prev": {i.id: ln_out(i, before.get(i.id)) for i in items if i.id in before},
        "deds": [{"id": d.id, "pc_id": d.pc_id, "pc_seq": seq_of.get(d.pc_id), "mine": d.pc_id == pc.id, "cat": d.cat,
                  "on_date": E._iso(d.on_date), "description": d.description, "qty": d.qty or 0, "unit": d.unit or "", "rate": d.rate or 0,
                  "amount": r2(d.amount), "counted": bool(d.counted), "note": d.note or ""} for d in sorted(deds, key=lambda d: (seq_of.get(d.pc_id) or 0, d.id))],
        "locked": _is_locked(pcs, pc),
    }
    if user is not None:
        out["me"] = {"name": _who(user), "admin": user.role == "admin", "can": {r: _can(user, r, db) for r in ("site", "prep", "chk", "rev", "app")}}
    out["md"] = E.md_sent(pc)
    return out


@router.get("/store/est/subpcs/{rid}/sheet")
def get_sheet(rid: int, db: Session = Depends(get_db), user: models.User = PAYER):
    pc = db.query(E.EstSubPC).get(rid)
    if not pc:
        raise HTTPException(404, "That certificate is not there any more.")
    return sheet(db, pc, user)


PC_FIELDS = {"measured_on": "d", "inv_ref": "s", "inv_date": "d", "inv_amount": "f", "received": "d", "remarks": "s", "cert_note": "s", "mos_cum": "f",
             "adv_amount": "f", "ret_rel_cum": "f", "adv_auto": "b", "ret_auto": "b", "adv_rec_cum": "f", "ret_cum": "f", "pc_type": "s",
             "inv_lines": "j", "work_cum": "f", "var_cum": "f", "other_cum": "f", "other_note": "s"}


@router.put("/store/est/subpcs/{rid}/sheet")
def put_sheet(rid: int, data: dict = Body(...), db: Session = Depends(get_db), user: models.User = VIEW):
    pc = db.query(E.EstSubPC).get(rid)
    if not pc:
        raise HTTPException(404, "That certificate is not there any more.")
    s = E._sub_of(db, pc.sub_id)
    pcs = _pcs(db, s.id)
    if _is_locked(pcs, pc) and user.role != "admin":
        raise HTTPException(400, "This certificate is paid (or a later one is) - its figures are locked. Ask an admin if it must change.")
    items = {i.id: i for i in db.query(EstSubItem).filter(EstSubItem.sub_id == s.id).all()}
    f = dict(data.get("pc") or {})
    if items:                               # worked out from the lines - never typed
        f.pop("work_cum", None)
        f.pop("var_cum", None)
    if "adv_rec_cum" in f and "adv_auto" not in f:
        f["adv_auto"] = False
    if "ret_cum" in f and "ret_auto" not in f:
        f["ret_auto"] = False
    for k, t in PC_FIELDS.items():
        if k not in f:
            continue
        v = f[k]
        if t == "d":
            v = _d(v)
        elif t == "f":
            v = _f(v)
        elif t == "b":
            v = bool(v)
        elif t == "j":
            v = json.dumps([{"d": str(x.get("d") or "")[:300], "a": _f(x.get("a"))} for x in (v or []) if (x.get("d") or x.get("a"))]) if isinstance(v, list) else str(v or "")
        else:
            v = str(v or "")[:2000]
        setattr(pc, k, v)
    if "lines" in data:
        have = {ln.item_id: ln for ln in db.query(EstPCLine).filter(EstPCLine.pc_id == pc.id).all()}
        for x in data.get("lines") or []:
            iid = int(x.get("item_id") or 0)
            it = items.get(iid)
            if not it or (it.grp or "") == "in":    # an item of a group is certified on its group's line
                continue
            ln = have.get(iid)
            if ln is None:
                ln = EstPCLine(pc_id=pc.id, item_id=iid)
                db.add(ln)
            ln.pct = max(0.0, min(_f(x.get("pct"), 6), 1000.0))
            ln.qty = _f(x.get("qty"))
            ln.claimed_qty = _f(x.get("claimed_qty"))
            ln.w, ln.h = _f(x.get("w")), _f(x.get("h"))
            ln.deduct = _f(x.get("deduct"))
            ln.remark = str(x.get("remark") or "")[:300]
            if ln.pct > 100 and it.measure != "qty":
                raise HTTPException(400, f"Item {it.no or ''} '{(it.description or '')[:40]}': more than 100% done.")
    if "deds" in data:
        db.query(EstPCDeduct).filter(EstPCDeduct.pc_id == pc.id).delete(synchronize_session=False)
        for x in data.get("deds") or []:
            desc = str(x.get("description") or "").strip()
            qty, rate, amt = _f(x.get("qty")), _f(x.get("rate")), _f(x.get("amount"))
            if qty and rate:
                amt = r2(qty * rate)
            if not desc and not amt:
                continue
            cat = x.get("cat") if x.get("cat") in DED_CATS else "Other"
            db.add(EstPCDeduct(sub_id=s.id, pc_id=pc.id, cat=cat, on_date=_d(x.get("on_date")), description=desc[:300], qty=qty,
                               unit=str(x.get("unit") or "")[:12], rate=rate, amount=r2(amt), counted=x.get("counted", True) is not False,
                               note=str(x.get("note") or "")[:300]))
    pc.updated_by = user.id
    db.flush()
    refresh_sub(db, s.id)
    E._check_pc(db, pc)
    db.commit()
    return sheet(db, pc, user)


@router.patch("/store/est/subpcs/{rid}/deducts/{did}")
def edit_deduction(rid: int, did: int, data: dict = Body(...), db: Session = Depends(get_db), user: models.User = VIEW):
    """Edit a deduction entered on an EARLIER certificate, from the certificate being worked on (Edit on its row).
    Allowed while the certificate being worked on is open (or for an admin); every change goes in the activity log
    with the old and new figures."""
    x = db.query(EstPCDeduct).get(did)
    if not x:
        raise HTTPException(404, "That deduction is not there any more.")
    on = db.query(E.EstSubPC).get(rid)
    if not on or on.sub_id != x.sub_id:
        raise HTTPException(400, "Open the certificate this is edited from.")
    if _is_locked(_pcs(db, x.sub_id), on) and user.role != "admin":
        raise HTTPException(400, "This certificate is paid (or a later one is) - its figures are locked. Ask an admin if it must change.")
    was = f"PC {(db.query(E.EstSubPC).get(x.pc_id).seq or 0):02d} | {x.cat} | {E._iso(x.on_date) or '-'} | {x.description} | {x.qty or 0:g} {x.unit or ''} x {x.rate or 0:g} = {r2(x.amount):,.2f}{'' if x.counted else ' (not taken)'}"
    desc = str(data.get("description") or "").strip()
    qty, rate, amt = _f(data.get("qty")), _f(data.get("rate")), _f(data.get("amount"))
    if qty and rate:
        amt = r2(qty * rate)
    if not desc and not amt:
        raise HTTPException(400, "Give it a description or an amount.")
    x.cat = data.get("cat") if data.get("cat") in DED_CATS else (x.cat or "Other")
    x.on_date = _d(data.get("on_date"))
    x.description, x.qty, x.unit, x.rate, x.amount = desc[:300], qty, str(data.get("unit") or "")[:12], rate, r2(amt)
    if "counted" in data:
        x.counted = data.get("counted") is not False
    if data.get("pc_id"):                 # moved to another certificate of the same subcontract (not a later one)
        to = db.query(E.EstSubPC).get(int(data.get("pc_id")))
        if not to or to.sub_id != x.sub_id or (to.seq or 0) > (on.seq or 0):
            raise HTTPException(400, f"Pick one of this subcontract's certificates up to PC {(on.seq or 0):02d}.")
        x.pc_id = to.id
    now = f"PC {(db.query(E.EstSubPC).get(x.pc_id).seq or 0):02d} | {x.cat} | {E._iso(x.on_date) or '-'} | {x.description} | {x.qty or 0:g} {x.unit or ''} x {x.rate or 0:g} = {r2(x.amount):,.2f}{'' if x.counted else ' (not taken)'}"
    pc_of = db.query(E.EstSubPC).get(x.pc_id)
    db.flush()
    refresh_sub(db, x.sub_id)
    db.commit()
    E.M.log_action(db, user.id, "pc_deduction_edit", f"Deduction edited from PC {(on.seq or 0):02d}: {was} -> {now}")
    return sheet(db, on, user)


SIGN = {"site": ("verified_by", "verified_on"), "prep": ("prep_by", "prep_on"), "chk": ("chk_by", "chk_on"),
        "rev": ("rev_by", "rev_on"), "app": ("app_by", "app_on")}
SIGN_STEP = {"site": "Certified", "prep": "Prepared", "chk": "CM approved", "rev": "Verified", "app": "MD approved"}


@router.post("/store/est/subpcs/{rid}/sign")
def sign(rid: int, data: dict = Body(...), db: Session = Depends(get_db), user: models.User = PAYER):
    """A sign-off on the certificate sheet is the certificate's step: prepared (QS), approved (contracts manager),
    verified (Accounts), approved (MD) - the same as the button in the invoice tracker."""
    pc = db.query(E.EstSubPC).get(rid)
    if not pc:
        raise HTTPException(404, "That certificate is not there any more.")
    role = data.get("role")
    if role == "sendmd":                                  # Accounts hands the verified certificate to the MD
        E.pc_step(rid, {"step": "Sent to MD", "undo": bool(data.get("undo"))}, db, user)
        db.refresh(pc)
        return sheet(db, pc, user)
    if role not in SIGN:
        raise HTTPException(400, "Unknown sign-off.")
    step = SIGN_STEP[role]
    if data.get("undo"):
        if pc.status == step:
            E.pc_step(rid, {"step": step, "undo": True}, db, user)
        elif role == "site" and user.role == "admin" or (role == "site" and pc.verified_by == _who(user)):
            pc.verified_by, pc.verified_on = "", None
            db.commit()
        else:
            raise HTTPException(400, "It has moved on past that step - undo the later steps first.")
    else:
        if role == "site" and pc.status not in ("Received", "At site"):
            if not pc.verified_by:
                pc.verified_by, pc.verified_on = _who(user), E.today()
                db.commit()
        else:
            E.pc_step(rid, {"step": step}, db, user)
    db.refresh(pc)
    return sheet(db, pc, user)


# ---- the certificate on paper --------------------------------------------------------------------

def _dt(d):
    return d.strftime("%d/%m/%Y") if d else ""


def _m(v, dash=True):
    v = r2(v)
    if not v and dash:
        return "-"
    return f"({abs(v):,.2f})" if v < 0 else f"{v:,.2f}"


def _pc_ref(p, s, pc):
    words = re.findall(r"[A-Za-z]+", s.scope or "") or re.findall(r"[A-Za-z]+", s.trade or "") or ["Works"]
    tag = words[0]                          # IC/910-PC05-Aluminium/26
    yy = (pc.issued or pc.certified_on or E.today()).strftime("%y")
    return f"IC/{p.code}-PC{(pc.seq or 0):02d}-{tag.title() if tag.islower() else tag}/{yy}"


def _pc(v):
    return f"{round(v, 2):g}%"


def terms_with_values(text, adv_pct, adv_amt, ret_pct, ret_amt, ret_rel=0.0):
    """The payment terms as written in the agreement, with the money beside the advance and retention percentages:
    "10% Advance" -> "10% (AED 56,000.00) Advance" (20 Nov 2026, Praveen). Only the clause the % sits in counts
    (between , ; and full stops), and the nearer of "advance" / "retention" in it decides; "advance recovery 10%" and
    any other % (VAT, progress) stay as written."""
    out = []
    for ln in (text or "").splitlines():
        cuts = [0] + [m.end() for m in re.finditer(r"[,;]|\.(?=\s|$)", ln)] + [len(ln) + 1]

        def put(m):
            a = max(c_ for c_ in cuts if c_ <= m.start())
            b = min(c_ for c_ in cuts if c_ >= m.end())
            cl = ln[a:b].lower()
            at = m.start() - a
            v = float(m.group(1))
            best = None
            for word in ("advance", "retention"):
                for w in re.finditer(word, cl):
                    d = abs(w.start() - at)
                    if best is None or d < best[0]:
                        best = (d, word)
            if not best:
                return m.group(0)
            if best[1] == "advance" and adv_pct and abs(v - adv_pct) < 1e-6 and adv_amt and "recover" not in cl:
                return f"{m.group(0)} (AED {_m(adv_amt, False)})"
            if best[1] == "retention" and ret_pct and abs(v - ret_pct) < 1e-6 and ret_amt and "release" not in cl:
                return f"{m.group(0)} (AED {_m(ret_amt, False)} " + (f"to date, AED {_m(ret_rel, False)} released)" if ret_rel else "held to date)")
            return m.group(0)
        ln = re.sub(r"(\d+(?:\.\d+)?)\s?%(?!\s*\(AED)", put, ln)
        if ln.strip():
            out.append(ln.strip())
    return out


def cover_page(s, pc, p, pm, sh, work, var, total_exec, adv_paid, adv_before, rest, prev_net, cats, deds, typed_other, mos, c, n_adv_prev,
               earlier=None):
    """The certificate page as Praveen set it out (20 Nov 2026): the details in ruled tables, then one payment
    summary - numbered lines, the basis of each, the amount - additions shaded green, deductions red. A line that is
    nothing (deductions, variations, material on site, an advance on this certificate) is left off; the numbers
    and the "1 - 2 - 3" references follow what is shown. Works to the same total as the A-E figures."""
    rows = []                       # (kind add/less/sub/plain/total, label, basis, amount)
    cv = r2(s.value or 0)
    basis1 = (f"{_pc(100 * work / cv)} of contract value" if cv else "Measured to date") + (f" · as on {_dt(pc.measured_on)}" if pc.measured_on else "")
    rows.append(("add", "Value of work executed to date", basis1, work))
    if var:
        rows.append(("add", "Add: Approved variations executed to date", "Appendix A", var))
    if mos:
        rows.append(("add", "Add: Material on site", "", mos))
    nonrec = E.sub_rec_rule(s)["mode"] == "none"   # the advance is not recovered: a payment milestone (11/12/2026)
    adv_now = r2(adv_paid - adv_before)            # the advance certified on this certificate (its own advance amount)
    if nonrec:                                     # the advance counts only while the work (after retention and
        ret_, rel_ = r2(pc.ret_cum or 0), r2(pc.ret_rel_cum or 0)          # deductions) has not reached it
        adv_now = r2(max(0.0, adv_paid - (work + var + (mos or 0) - ret_ + rel_ - r2(pc.other_cum or 0))))
    if adv_now:
        rows.append(("add", "Add: Advance payment", (f"{_pc(s.adv_pct)} of contract value" if s.adv_pct else "")
                     if not nonrec or not adv_before else "Advance not yet covered by the work done", adv_now))
    rec = r2(pc.adv_rec_cum or 0)
    if nonrec:
        if adv_paid and not adv_now:
            rows.append(("less", "Less: Advance payment recovery", "Not recovered - advance is part of payment terms", 0.0))
    elif rec:
        lab = _rec_label(s, pc)
        rows.append(("less", "Less: Advance payment recovery", (f"{lab} of work executed" if lab not in ("%", "0%") else "") or "Recovered to date", -rec))
    ret, rel = r2(pc.ret_cum or 0), r2(pc.ret_rel_cum or 0)
    if ret or rel:
        rp = _pc(s.ret_pct or 0)
        if rel:
            relp = f"{_pc(100 * rel / total_exec)} " if total_exec else ""
            basis = f"{rp} held ({_m(ret, False)}) - {relp}released ({_m(rel, False)})"
        else:
            basis = f"{rp} of work executed"
        rows.append(("less", "Less: Retention, net" if rel else "Less: Retention", basis, -r2(ret - rel)))
    dsum = r2(pc.other_cum or 0)       # what the calculation itself takes off (not re-added from the lines: a paid PC keeps its own figure)
    if dsum:
        used = [k for k in DED_CATS if cats.get(k)] if deds else []
        rows.append(("less", "Less: Deductions", "Appendix C" + (f" · {', '.join(used)}" if used else (f" · {pc.other_note}" if pc.other_note else "")), -dsum))
    n_add = len(rows)
    netc = r2(sum(r[3] for r in rows))
    parts = ["1"] + [("+ " if rows[i - 1][0] == "add" else "- ") + str(i) for i in range(2, n_add + 1)]      # 1 + 2 - 3 - 4
    rows.append(("sub", "Net value certified to date", " ".join(parts), netc))
    nv = len(rows)
    prev_paid = r2(prev_net - adv_before)          # the earlier certificates without the advance (the advance is in line 1's group above)
    if nonrec:                                     # not recovered: every earlier certificate, the advance PC too
        prev_paid = r2(prev_net)
        ea = [x for x in (earlier or []) if x[2]]
        if not ea:
            pb = "None before this one" if not prev_net else "Appendix B"
        elif len(ea) <= 4:
            pb = " + ".join(f"PC {sq:02d}{' Advance' if adv else ''} {_m(a, False)}" for sq, adv, a in ea)
        else:
            pb = " + ".join(f"PC {sq:02d}{' Advance' if adv else ''} {_m(a, False)}" for sq, adv, a in ea[:2]) + f" + PC {ea[2][0]:02d} to PC {ea[-1][0]:02d} (Appendix B)"
    elif rest:
        lo, hi = rest[0].seq or 0, rest[-1].seq or 0
        pb = (f"IPC-{lo:02d}" if lo == hi else f"IPC-{lo:02d} to IPC-{hi:02d}") + (" excl. advance" if adv_before else "") + " (Appendix B)"
    else:
        pb = "None before this one" if not prev_net else "Appendix B"
    rows.append(("less", "Less: Previously certified", pb, -prev_paid))
    npp = len(rows)
    rows.append(("sub", "Net amount due for this IPC", f"{nv} - {npp}", r2(netc - prev_paid)))
    nd = len(rows)
    rows.append(("plain", "VAT", f"{_pc(s.vat_pct or 0)} of line {nd}", r2(c["vat"])))
    nva = len(rows)
    rows.append(("total", "TOTAL AMOUNT DUE FOR PAYMENT", f"{nd} + {nva}", r2(c["payable"])))
    # details - pairs side by side, empty pairs left off
    agr = (s.agreement or s.lpo or "")
    pairs = [(("Client", pm[0]), ("Plot No.", pm[1])), (("Scope of Work", s.scope or ""), ("Project Code", p.code or "")),
             (("Agreement Ref.", agr), ("Agreement Date", _dt(s.agreement_date))),
             (("Commencement Date", _dt(s.start_date)), ("Measurement Date", _dt(pc.measured_on))),
             (("Invoice Ref.", pc.inv_ref or ""), ("Invoice Date", _dt(pc.inv_date))),
             (("Invoice Received", _dt(pc.received)), ("IPC Issued Date", _dt(pc.issued or E.today())))]
    grid = [x for x in pairs if x[0][1] or x[1][1]]
    vo = r2(sh["sub"]["vo_total"])
    ctype = s.contract_type or ("Re-measurable" if not cv else "")
    contract = [(("Contract Value", f"AED {_m(cv, False)}" if cv else "Re-measurable"), ("Contract Type", ctype))]
    if vo:
        contract.append((("Approved Variations", f"AED {_m(vo, False)}"), ("Revised Contract Value", f"AED {_m(sh['sub']['revised'], False)}" if cv else "")))
        contract.append((("Certified Amount", f"AED {_m(netc if nonrec else total_exec, False)}"), ("", "")))
    else:
        contract.append((("Approved Variations", "N/A"), ("Certified Amount", f"AED {_m(netc if nonrec else total_exec, False)}")))
    adv_amt = r2((s.adv_pct or 0) * cv / 100) if cv else adv_paid
    terms = terms_with_values(s.pay_terms or "", s.adv_pct or 0, adv_amt or adv_paid, s.ret_pct or 0, ret, rel)
    return {"project": p.name or "", "grid": grid, "contract": contract, "terms": terms, "remarks": pc.remarks or "Nil",
            "rows": rows, "prev_certified": prev_paid, "adv_before": 0.0 if nonrec else r2(adv_before), "prev_line": npp}


def build_doc(db, pc):
    """Everything the certificate prints, worked out once for both the preview and the PDF."""
    sh = sheet(db, pc)
    s = E._sub_of(db, pc.sub_id)
    p = E._project(db, s.project_id)
    c = sh["calc"]
    pcs = _pcs(db, s.id)
    calc = {x["id"]: x for x in sh["pcs"]}
    prev = [x for x in pcs if ((x.seq or 0), x.id) < ((pc.seq or 0), pc.id)]
    adv_prev = r2(sum(calc[x.id]["this"] for x in prev if x.pc_type == "Advance"))
    rest = [x for x in prev if x.pc_type != "Advance"]
    rest_amt = r2(sum(calc[x.id]["this"] for x in rest))
    e_lines = []
    if adv_prev:
        a = next(x for x in prev if x.pc_type == "Advance")
        e_lines.append((f"Advance payment PC {(a.seq or 0):02d}", adv_prev))
    if rest:
        lo, hi = rest[0].seq or 0, rest[-1].seq or 0
        e_lines.append((f"IPC - {lo:02d}" if lo == hi else f"IPC - {lo:02d} to IPC - {hi:02d}", rest_amt))
    deds = [d for d in sh["deds"]]
    cats = {k: r2(sum(d["amount"] for d in deds if d["counted"] and d["cat"] == k)) for k in DED_CATS}
    typed_other = r2(pc.other_cum) if not deds else 0.0
    work, var = r2(c["work"]), r2(c["var"])
    total_exec = r2(work + var)
    adv_paid = r2(c["adv_paid_cum"])
    ded_total = r2((pc.adv_rec_cum or 0) + (pc.ret_cum or 0) + (sum(cats.values()) if deds else typed_other))
    items = sh["items"]
    lines, before = sh["lines"], sh["prev"]

    def rows_for(group):
        out = []
        for it in group:
            ln, pv = lines.get(it["id"]), before.get(it["id"])
            out.append({"it": it, "ln": ln or {}, "amount": (ln or {}).get("amount", 0.0), "prev": (pv or {}).get("amount", 0.0),
                        "chg": line_changes(ln, pv)})
        return out
    bills = []
    for it in items:
        key = (it["is_var"], it["bill"] if not it["is_var"] else "VAR")
        if not bills or bills[-1]["key"] != key:
            bills.append({"key": key, "bill": it["bill"], "title": ("Variations / additional scope of work" if it["is_var"] else it["bill_title"]), "var": it["is_var"], "items": []})
        bills[-1]["items"].append(it)
    for b in bills:
        b["rows"] = rows_for(b["items"])
        b["contract"] = r2(sum(i["amount"] for i in b["items"]))
        b["cum"] = r2(sum(r["amount"] for r in b["rows"]))
        b["prev"] = r2(sum(r["prev"] for r in b["rows"]))
    hist = []
    for x in prev:
        cx = calc[x.id]
        idx = pcs.index(x)
        before_ret = (pcs[idx - 1].ret_cum or 0) if idx else 0
        hist.append({"name": f"PC {(x.seq or 0):02d}" + (" - Advance" if x.pc_type == "Advance" else ""), "period": _dt(x.measured_on or x.inv_date or x.received) or "-",
                     "cert": _dt(x.issued or x.certified_on) or "-", "amount": cx["this"], "paid": r2(x.paid_amount), "vat": cx["vat"],
                     "ret": r2((x.ret_cum or 0) - before_ret)})
    sup = sh["sub"]["sup"]
    _pm = _project_more(db, p)
    inv_lines = []
    try:
        inv_lines = json.loads(pc.inv_lines or "[]") or []
    except ValueError:
        inv_lines = []
    cover = cover_page(s, pc, p, _pm, sh, work, var, total_exec, adv_paid, r2(adv_paid - (pc.adv_amount or 0)), rest, r2(c["prev_net"]), cats, deds, typed_other,
                       r2(pc.mos_cum), c, sum(1 for x in prev if x.pc_type == "Advance"),
                       earlier=[((x.seq or 0), x.pc_type == "Advance", r2(calc[x.id]["this"])) for x in prev])
    return {
        "cover": cover,
        "ref": _pc_ref(p, s, pc), "title": "PAYMENT CERTIFICATE", "kind": pc.pc_type or "Interim",
        "head_l": [("Project Name", p.name or ""), ("Client", _pm[0]), ("Plot No.", _pm[1]), ("Scope of work", s.scope or ""),
                   ("Agreement Ref.", (s.agreement or s.lpo or "") + (f"   Date: {_dt(s.agreement_date)}" if s.agreement_date else "")),
                   ("Commencement Date", _dt(s.start_date)),
                   ("Inv. Ref", (pc.inv_ref or "") + (f"   Date: {_dt(pc.inv_date)}" if pc.inv_date else ""))],
        "head_r": [("Project Code", p.code), ("Measurement Date", _dt(pc.measured_on)), ("IPC No.", f"{(pc.seq or 0):02d}"),
                   ("IPC Issued Date", _dt(pc.issued or E.today())), ("Inv. Received Date", _dt(pc.received))],
        "main": INFINIA,
        "subc": ["M/s. " + re.sub(r"^\s*(m/?s\.?\s*)+", "", s.name or "", flags=re.I)] + [x.strip() for x in (sup["address"] or "").splitlines() if x.strip()] +
                ([f"Tel: {sup['phone']}"] if sup["phone"] else []) + ([f"Mobile: {sup['mobile']}"] if sup.get("mobile") else []) +
                ([f"TRN No.: {sup['trn']}"] if sup["trn"] else []),
        "contract": [("Contract Value", f"AED {_m(s.value, False)}" if s.value else (s.contract_type or "Re-measurable based on actual quantities executed")),
                     ("Approved variation", f"AED {_m(sh['sub']['vo_total'], False)}" if sh["sub"]["vo_total"] else "N/A"),
                     ("Rev. Contract Value", f"AED {_m(sh['sub']['revised'], False)}" if s.value else ""),
                     ("Certified Amount", f"AED {_m(next((r[3] for r in cover['rows'] if r[1] == 'Net value certified to date'), total_exec) if E.sub_rec_rule(s)['mode'] == 'none' else total_exec, False)}"), ("Remarks (if any)", pc.remarks or "Nil")],
        "contract_type": s.contract_type or "", "pay_terms": s.pay_terms or "",
        "A": [("Value of Work Executed to Date", _dt(pc.measured_on), work), ("Value of Variations Executed to Date", _dt(pc.measured_on), var)],
        "A_total": total_exec,
        "B": [("Advance Payment", f"{s.adv_pct:g}%" if s.adv_pct else "%", adv_paid)],
        "C": [("Advance payment Recovery", _rec_label(s, pc), r2(pc.adv_rec_cum)),
              ("Retention", f"{(s.ret_pct or 0):g}%", r2(pc.ret_cum)),
              ("Material Supplied by the Main Contractor", "", cats["Material"]),
              ("Manpower Supplied by the Main Contractor", "", cats["Manpower"]),
              ("Plant & Equipment Supplied by the Main Contractor", "", cats["Plant & Equipment"]),
              ("Other deductions" + (f" - {pc.other_note}" if pc.other_note and not deds else ""), "", cats["Other"] if deds else typed_other)],
        "C_total": ded_total,
        "D": [("Retention Release", "", r2(pc.ret_rel_cum))], "mos": r2(pc.mos_cum),
        "E": e_lines, "E_total": r2(c["prev_net"]),
        "net": c["this"], "vat_pct": s.vat_pct or 0, "vat": c["vat"], "payable": c["payable"],
        "sign": sign_boxes(pc), "paid_line": paid_line(pc), "note": (pc.cert_note or "").strip(),
        "verified": (pc.verified_by, pc.verified_on),
        "changed": sum(1 for b in bills for r in b["rows"] if r["chg"]),
        "changed_note": (lambda n: "" if not n else (f"Shaded: the {n} line{'s' if n > 1 else ''} claimed on this certificate (the first one)." if not prev else
                         f"Shaded: the {n} line{'s' if n > 1 else ''} changed since PC {(prev[-1].seq or 0):02d} - claimed by the subcontractor this time. The figure that moved is a shade deeper."))(
                         sum(1 for b in bills for r in b["rows"] if r["chg"])),
        "bills": bills, "multi_bill": len([b for b in bills if not b["var"]]) > 1,
        "hist": hist, "hist_total": {"amount": r2(sum(h["amount"] for h in hist)), "paid": r2(sum(h["paid"] for h in hist)),
                                     "vat": r2(sum(h["vat"] for h in hist)), "ret": r2(sum(h["ret"] for h in hist))},
        "deds": deds, "inv": {"ref": pc.inv_ref or "", "date": _dt(pc.inv_date), "amount": r2(pc.inv_amount), "received": _dt(pc.received), "lines": inv_lines},
        "sub_name": s.name, "pc_seq": pc.seq or 0, "date": _dt(pc.issued or pc.certified_on or E.today()),
    }


def _stamp_time(pc, step, d):
    """The date and time a step was done (from the certificate's own record), else the day."""
    for x in reversed(E.flow_of(pc)):
        if x.get("s") == step and not x.get("undo") and not x.get("back") and x.get("at"):
            try:
                return datetime.fromisoformat(x["at"]).strftime("%d/%m/%Y %H:%M")
            except ValueError:
                break
    return _dt(d)


def sign_boxes(pc):
    """The boxes at the foot of the certificate: a stamp for each step done - who, as what, when. The Managing
    Director approves digitally (no name, no drawn signature). (title, word, name, role, when)"""
    adv = not pc.verified_by and (pc.pc_type or "Interim") != "Interim" and pc.prep_by
    return [("Certified at site", "CERTIFIED", pc.verified_by or ("In the office" if adv else ""), "Site" if pc.verified_by else "",
             _stamp_time(pc, "Certified", pc.verified_on) if pc.verified_by else ""),
            ("Prepared by", "PREPARED", pc.prep_by, "Quantity Surveyor", _stamp_time(pc, "Prepared", pc.prep_on) if pc.prep_by else ""),
            ("Approved by", "APPROVED", pc.chk_by, "Contracts Manager", _stamp_time(pc, "CM approved", pc.chk_on) if pc.chk_by else ""),
            ("Verified by", "VERIFIED", pc.rev_by, "Accounts", _stamp_time(pc, "Verified", pc.rev_on) if pc.rev_by else ""),
            ("Approved by", "APPROVED", "MD" if pc.app_by else "", "Digitally approved", _stamp_time(pc, "MD approved", pc.app_on) if pc.app_by else ""),
            ("Subcontractor", "", "", "", "")]


def paid_line(pc):
    if (pc.status or "") != "Paid":
        return ""
    bits = [f"Paid on {_dt(pc.paid_on)}"] + ([f"ref. {pc.paid_ref}"] if pc.paid_ref else []) + ([f"by {pc.paid_by}"] if pc.paid_by else []) + \
        [f"AED {_m(pc.paid_amount, False)}"]
    return " · ".join(bits)


def line_changes(ln, pv):
    """What moved on a line since the previous certificate - what the subcontractor claimed this time.
    Empty when the line stands as it did. ("measure", "pct", "deduct", "remark", "amount")"""
    a, b = ln or {}, pv or {}
    g = lambda d, k: float(d.get(k) or 0)
    out = set()
    if any(abs(g(a, k) - g(b, k)) > 1e-9 for k in ("qty", "claimed_qty", "w", "h")):
        out.add("measure")
    if abs(g(a, "pct") - g(b, "pct")) > 1e-9 and abs(g(a, "amount") - g(b, "amount")) > 0.004:
        out.add("pct")                    # a % that moves nothing (a new line at 100%, nothing done yet) is no change
    if abs(g(a, "deduct") - g(b, "deduct")) > 1e-9:
        out.add("deduct")
    if (a.get("remark") or "").strip() != (b.get("remark") or "").strip():
        out.add("remark")
    if abs(g(a, "amount") - g(b, "amount")) > 0.004:
        out.add("amount")
    return out


def _cell_measure(r):
    it, ln = r["it"], r["ln"]
    if it["measure"] == "qty":
        return (f"{ln.get('claimed_qty', 0):g}" if ln.get("claimed_qty") else "", f"{ln.get('qty', 0):g}" if ln else "")
    if it["measure"] == "size":
        w, h = ln.get("w") or 0, ln.get("h") or 0
        if w and not h:                       # a length (handrail, skirting): the measure is the length itself
            return (f"{w:g} m", f"{w:g}")
        return (f"{w:g} x {h:g}" if (w or h) else "", f"{r2(w * h):g}" if (w and h) else "")
    return ("", "")


def _pct_txt(r):
    it, ln = r["it"], r["ln"]
    if it["measure"] == "qty":
        return f"{ln.get('pct'):g}%" if ln and ln.get("pct") else ""
    return f"{ln.get('pct', 0):g}%" if ln else "0%"


# -------------------- PDF --------------------

def _drop_col(data, sty, widths, k):
    """A table without column k: the rows, the styles (columns after k move one left) and the widths -
    the width it had goes to the Description column, so the table stays the page's width."""
    data = [r[:k] + r[k + 1:] for r in data]
    w = widths[k]
    widths = widths[:k] + widths[k + 1:]
    widths[1] += w
    mv = lambda c: c if c < 0 or c < k else (c - 1 if c > k else k)
    out = []
    for st in sty:
        (c1, r1), (c2, r2) = st[1], st[2]
        if c1 == k and c2 == k:
            continue                                   # a style on that column alone goes with it
        n1, n2 = mv(c1), (c2 if c2 < 0 else (c2 - 1 if c2 >= k else c2))
        out.append((st[0], (n1, r1), (n2, r2)) + tuple(st[3:]))
    return data, out, widths


COL_KINDS = {"S": ["Bill", "Description", "Contract", "Previous %", "This %", "To date %", "Previous", "This", "To date"],
             "A": ["No", "Description", "Type", "Int. Qty", "Unit", "Contract amt", "Rate", "Measured", "Area/Qty", "Deduction", "% done",
                   "Previous", "This PC", "Certified to date", "Remarks"],
             "B": ["Sr", "Payment Certificate No.", "Period ending", "Certified on", "Certified", "Paid", "VAT", "Retention"],
             "C": ["Sl", "Deduction", "PC", "Qty", "Unit", "Rate", "Total"]}


def hidden_cols(pc, want=None):
    """The columns left off the printed certificate, per table kind: what was saved on it, else the default -
    nothing left off (7 Nov 2026, Anoop via Praveen: the subcontractor sees the quantity and the contract amount;
    until then Int. Qty and Contract amt were dropped once the Contracts manager approved)."""
    import json as _j
    try:
        h = _j.loads(pc.hide_cols) if (getattr(pc, "hide_cols", "") or "").strip() else None
    except ValueError:
        h = None
    if h is None:
        h = {} if want is None or show_int_qty(pc, want) else {"A": [3, 5]}
    out = {}
    for k, v in (h or {}).items():
        if k in COL_KINDS:
            out[k] = sorted({int(i) for i in v if str(i).lstrip("-").isdigit() and 0 <= int(i) < len(COL_KINDS[k])})
    return out


def _drop_cols(data, sty, widths, idx):
    for k in sorted(set(idx), reverse=True):
        if 0 <= k < len(widths) and len(widths) > 2:
            data, sty, widths = _drop_col(data, sty, widths, k)
    return data, sty, widths


def show_int_qty(pc, want=None):
    """The internal quantity (Int. Qty) on the printed certificate: shown while it is worked on, hidden once the
    Contracts manager has approved it (the copy that goes to the subcontractor) - either way can be asked for."""
    if want in ("1", "show", "true", True):
        return True
    if want in ("0", "hide", "false", False):
        return False
    steps = ["Received", "At site", "Certified", "Prepared", "CM approved", "Verified", "MD approved", "Paid"]
    st = pc.status if pc.status in steps else "Received"
    return steps.index(st) < steps.index("CM approved")


def render_pdf(doc):
    """The certificate PDF, with no page that carries only a few run-over lines: built at full size; if any page
    that is not started on purpose (a new section) holds less than ~4 lines, it is built again a touch tighter
    (96%, 92%, 88%) until those lines fit on the page before - paper is not wasted on a lone line."""
    best = None
    for s_ in (1.0, 0.96, 0.92, 0.88):
        buf, sparse, pages = _render_pdf(doc, s_)
        if not sparse:
            return buf
        if best is None or (sparse, pages) < (best[1], best[2]):
            best = (buf, sparse, pages)
    return best[0]


def _render_pdf(doc, fit=1.0):
    HIDE = doc.get("hide") or {}
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (BaseDocTemplate, CondPageBreak, Frame, KeepTogether, NextPageTemplate, PageBreak, PageTemplate, Paragraph,
                                    Spacer, Table, TableStyle)
    from xml.sax.saxutils import escape as X
    import export_web
    RED = colors.HexColor("#B7322A")
    HEAD = colors.HexColor("#F3F0EC")
    INK2 = colors.HexColor("#2E3238")
    LINE = colors.HexColor("#C9CDD2")
    TINT = colors.HexColor("#F7F2F1")
    MUT = colors.HexColor("#5F656B")
    st = ParagraphStyle("b", fontName="Helvetica", fontSize=7.6, leading=9.2)
    stb = ParagraphStyle("bb", parent=st, fontName="Helvetica-Bold")
    sts = ParagraphStyle("s", parent=st, fontSize=6.8, leading=8.2)
    str_ = ParagraphStyle("r", parent=st, alignment=TA_RIGHT)
    # a table's caption: no keep-with-next (that moved a whole table to the next page and left the page before half empty) -
    # the caption only goes over when less than ~5 lines are left under it; the table itself runs on across the page
    cap_st = ParagraphStyle("cap", parent=stb, fontSize=8.4, leading=10.5)
    P = lambda t, s=st: Paragraph(X(str(t or "")).replace("\n", "<br/>"), s)
    buf = io.BytesIO()
    W, H = A4
    M = 12 * mm

    def deco(c, d):
        c.saveState()
        pw, ph = c._pagesize
        c.setFillColor(RED)
        c.rect(0, ph - 1.2 * mm, pw, 1.2 * mm, stroke=0, fill=1)
        try:
            img = export_web._logo_image(width_mm=34)
            img.drawOn(c, M, ph - 6 * mm - img.drawHeight)
        except Exception:
            pass
        c.setFont("Helvetica-Bold", 8)
        c.setFillColor(colors.HexColor("#22262A"))
        c.drawRightString(pw - M, ph - 9 * mm, doc["ref"])
        c.setFont("Helvetica", 7)
        c.setFillColor(MUT)
        c.drawRightString(pw - M, ph - 13 * mm, f"Payment Certificate No.: {doc['pc_seq']:02d}")
        c.setStrokeColor(LINE)
        c.line(M, 10 * mm, pw - M, 10 * mm)
        c.drawString(M, 6.5 * mm, "INFINIA CONTRACTING LLC  |  P.O Box 85567, Dubai, UAE  |  TRN 100602393900003")
        c.drawRightString(pw - M, 6.5 * mm, f"Page {c.getPageNumber()}")
        c.restoreState()
    top = 22 * mm
    F = fit

    class _Doc(BaseDocTemplate):
        """Notes how much of each page is used, and whether the page was started on purpose (a page break)."""
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.used, self.forced, self._next = {}, {}, True

        def handle_pageBegin(self):
            super().handle_pageBegin()
            self.forced[self.page] = self._next
            self._next = False

        def afterFlowable(self, f):
            if isinstance(f, PageBreak):
                self._next = True
                return
            fr = getattr(self, "frame", None)
            if fr is None:
                return
            u = (fr._y1 + fr._height - fr._y) * F
            self.used[self.page] = max(self.used.get(self.page, 0), u)

    def page_on(c, d_):
        deco(c, d_)
        if F != 1.0:
            c.scale(F, F)                 # the content a touch smaller - the header and footer stay as they are
    d = _Doc(buf, pagesize=A4, leftMargin=M, rightMargin=M, topMargin=top, bottomMargin=14 * mm,
             title=f"{doc['ref']}", author="Infinia Contracting LLC")
    LW, LH = landscape(A4)
    d.addPageTemplates([PageTemplate(id="P", frames=[Frame(M / F, 14 * mm / F, (W - 2 * M) / F, (H - top - 14 * mm) / F, id="fp", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)], onPage=page_on, pagesize=A4),
                        PageTemplate(id="L", frames=[Frame(M / F, 14 * mm / F, (LW - 2 * M) / F, (LH - top - 14 * mm) / F, id="fl", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)], onPage=page_on, pagesize=landscape(A4))])
    tw = (W - 2 * M) / F
    el = []
    title = doc["title"] + ("" if doc["kind"] == "Interim" else f" ({doc['kind'].upper()})")
    el.append(Paragraph(f"<b>{X(title)}</b>", ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=13, alignment=1, spaceAfter=6)))
    # the certificate page (20 Nov 2026): details in ruled tables, one payment summary - additions green, deductions red
    cv_ = doc["cover"]
    DARK = colors.HexColor("#2B2F33")
    LAB = colors.HexColor("#F4F1EC")
    GRID_C = colors.HexColor("#CFC8BF")
    GREEN_BG, GREEN = colors.HexColor("#EAF5EC"), colors.HexColor("#1E7B34")
    RED_BG, REDT = colors.HexColor("#FBEDEC"), colors.HexColor("#B03A2E")
    lab = ParagraphStyle("lab", parent=stb, textColor=colors.HexColor("#3B3F44"))
    hw = ParagraphStyle("hw", parent=stb, textColor=colors.white)
    base_ts = [("GRID", (0, 0), (-1, -1), .5, GRID_C), ("VALIGN", (0, 0), (-1, -1), "TOP"),
               ("TOPPADDING", (0, 0), (-1, -1), 2.6), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.6), ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4)]
    w4 = [tw * .19, tw * .39, tw * .19, tw * .23]
    data = [[P("Project Name", lab), P(cv_["project"], stb), "", ""]]
    ts = base_ts + [("SPAN", (1, 0), (-1, 0)), ("BACKGROUND", (0, 0), (0, -1), LAB)]
    for a, b in cv_["grid"]:
        data.append([P(a[0], lab), P(a[1]), P(b[0], lab), P(b[1])])
    ts.append(("BACKGROUND", (2, 1), (2, -1), LAB))
    t = Table(data, colWidths=w4)
    t.setStyle(TableStyle(ts))
    el += [t, Spacer(1, 2.4 * mm)]
    t = Table([[P("Main Contractor", hw), P("Subcontractor", hw)],
               [P("\n".join(doc["main"])), P("\n".join(doc["subc"]))]], colWidths=[tw / 2, tw / 2])
    t.setStyle(TableStyle(base_ts + [("BACKGROUND", (0, 0), (-1, 0), DARK)]))
    el += [t, Spacer(1, 2.4 * mm)]
    w4c = [tw * .19, tw * .31, tw * .19, tw * .31]
    data, ts = [], base_ts + [("BACKGROUND", (0, 0), (0, -1), LAB)]
    for a, b in cv_["contract"]:
        y = len(data)
        data.append([P(a[0], lab), P(a[1], stb if a[0] in ("Contract Value", "Certified Amount") else st), P(b[0], lab), P(b[1], stb if b[0] in ("Certified Amount", "Revised Contract Value") else st)])
        if b[0]:
            ts.append(("BACKGROUND", (2, y), (2, y), LAB))
    if cv_["terms"]:
        tt = "<br/>".join(re.sub(r"\(AED ([^)]*)\)", r'<font color="#B03A2E"><b>(AED \1)</b></font>', X(x)) for x in cv_["terms"])
        ts.append(("SPAN", (1, len(data)), (-1, len(data))))
        data.append([P("Payment Terms", lab), Paragraph(tt, sts), "", ""])
    ts.append(("SPAN", (1, len(data)), (-1, len(data))))
    data.append([P("Remarks", lab), P(cv_["remarks"]), "", ""])
    t = Table(data, colWidths=w4c)
    t.setStyle(TableStyle(ts))
    el += [t, Spacer(1, 3 * mm)]
    el.append(Paragraph("PAYMENT SUMMARY", ParagraphStyle("ps", fontName="Helvetica-Bold", fontSize=8.6, leading=11, textColor=DARK, spaceAfter=2)))
    srow = [[P("No.", ParagraphStyle("hc", parent=hw, alignment=1)), P("Description", hw), P("Basis", hw), P("Amount (AED)", ParagraphStyle("hr", parent=hw, alignment=TA_RIGHT))]]
    ts = [("GRID", (0, 0), (-1, -1), .5, GRID_C), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("BACKGROUND", (0, 0), (-1, 0), DARK),
          ("TOPPADDING", (0, 0), (-1, -1), 3.4), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.4), ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5)]
    bs = ParagraphStyle("bs", parent=sts, textColor=colors.HexColor("#5B5F64"))
    for i, (kind, label, basis, amt) in enumerate(cv_["rows"], 1):
        y = len(srow)
        bold = kind in ("sub", "total")
        col = {"add": GREEN, "less": REDT}.get(kind, colors.white if kind == "total" else colors.black)
        lst = ParagraphStyle(f"l{i}", parent=stb if bold else st, fontSize=8.6 if kind == "total" else 7.8, textColor=colors.white if kind == "total" else colors.black)
        ast = ParagraphStyle(f"a{i}", parent=lst, alignment=TA_RIGHT, textColor=col, fontName="Helvetica-Bold" if kind in ("add", "sub", "total") else "Helvetica")
        srow.append([P(str(i), ParagraphStyle(f"n{i}", parent=lst, alignment=1)), P(label, lst),
                     P(basis, ParagraphStyle(f"b{i}", parent=bs, textColor=colors.HexColor("#C9C2B8") if kind == "total" else bs.textColor)),
                     P(f"({_m(-amt, False)})" if amt < 0 else _m(amt, False), ast)])
        bg = {"add": GREEN_BG, "less": RED_BG, "sub": LAB, "total": DARK}.get(kind)
        if bg:
            ts.append(("BACKGROUND", (0, y), (-1, y), bg))
    t = Table(srow, colWidths=[tw * .07, tw * .45, tw * .30, tw * .18])
    t.setStyle(TableStyle(ts))
    el += [t, Spacer(1, 3 * mm)]
    stamp_st = ParagraphStyle("stp", fontName="Helvetica", fontSize=7, leading=8.6, textColor=colors.black)      # ink-saving: black
    stamp_md = stamp_st

    def stamp(word, name, role, when, md=False):
        if not name:
            return P("Sign:" if not word else "", sts)
        lines = ([f"<b>{word}</b>"] if word else []) + [f"<b>{X(name.upper())}</b>"] + ([X(role)] if role else []) + ([X(when)] if when else [])
        return Paragraph("<br/>".join(lines), stamp_md if md else stamp_st)
    n = len(doc["sign"])
    sig = [[P(a, stb) for a, *_ in doc["sign"]],
           [stamp(w, nm, r, wh, i == 4) for i, (_, w, nm, r, wh) in enumerate(doc["sign"])]]
    sig[0] = [P(a, ParagraphStyle("sgh", parent=stb, textColor=colors.white, alignment=1)) for a, *_ in doc["sign"]]
    t = Table(sig, colWidths=[tw / n] * n, rowHeights=[None, 17 * mm])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), .5, GRID_C), ("BACKGROUND", (0, 0), (-1, 0), DARK),
                           ("BOTTOMPADDING", (0, 0), (-1, -1), 3), ("TOPPADDING", (0, 0), (-1, -1), 3), ("VALIGN", (0, 1), (-1, 1), "TOP")]))
    parts = [t]
    if doc.get("note"):          # 24/11/2026: a note for the subcontractor, red and centred under the signatures
        parts.append(Paragraph("<b>Note :</b> " + X(doc["note"]).replace("\n", "<br/>"),
                               ParagraphStyle("pcn", fontName="Helvetica-Bold", fontSize=9, leading=11.5, alignment=1, textColor=RED, spaceBefore=5)))
    if doc.get("paid_line"):
        parts.append(Paragraph(X(doc["paid_line"]), ParagraphStyle("pl", fontName="Helvetica-Bold", fontSize=7.5, textColor=colors.black, spaceBefore=3)))
    el.append(KeepTogether(parts))
    # Appendix A
    if doc["bills"]:
        el += [NextPageTemplate("L"), PageBreak()]
        lw = (LW - 2 * M) / F
        el.append(Paragraph("<b>Appendix - A &nbsp; Value of Work done &amp; Variations</b>", ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=10, spaceAfter=4)))
        if doc["changed_note"]:
            el.append(Paragraph(f'<font backColor="#FDF1C7">&nbsp;&nbsp;&nbsp;</font>&nbsp; {X(doc["changed_note"])}',
                                ParagraphStyle("mv", fontName="Helvetica", fontSize=7.5, textColor=colors.HexColor("#6B5A1E"), spaceAfter=4)))
        if doc["multi_bill"]:
            sm = [["Bill", "Description", "Contract (AED)", "Previous %", "This %", "To date %", "Previous (AED)", "This (AED)", "To date (AED)"]]
            for b in [b for b in doc["bills"] if not b["var"]]:
                pc_ = lambda v: f"{(100 * v / b['contract']) if b['contract'] else 0:.2f}%"
                sm.append([b["bill"], P(b["title"]), _m(b["contract"]), pc_(b["prev"]), pc_(b["cum"] - b["prev"]), pc_(b["cum"]),
                           _m(b["prev"]), _m(b["cum"] - b["prev"]), _m(b["cum"])])
            bb = [b for b in doc["bills"] if not b["var"]]
            tc = sum(b["contract"] for b in bb)
            tp, tcum = sum(b["prev"] for b in bb), sum(b["cum"] for b in bb)
            sm.append(["", "TOTAL", _m(tc), f"{100 * tp / tc if tc else 0:.2f}%", f"{100 * (tcum - tp) / tc if tc else 0:.2f}%",
                       f"{100 * tcum / tc if tc else 0:.2f}%", _m(tp), _m(tcum - tp), _m(tcum)])
            sst = [("FONTSIZE", (0, 0), (-1, -1), 7.4), ("BACKGROUND", (0, 0), (-1, 0), HEAD), ("TEXTCOLOR", (0, 0), (-1, 0), INK2), ("LINEBELOW", (0, 0), (-1, 0), 1, RED),
                   ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("GRID", (0, 0), (-1, -1), .3, LINE), ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
                   ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE")]
            sm, sst, sw = _drop_cols(sm, sst, [14 * mm, lw - 14 * mm - 7 * 30 * mm] + [30 * mm] * 7, HIDE.get("S", []))
            t = Table(sm, colWidths=sw, repeatRows=1)
            t.setStyle(TableStyle(sst))
            el += [CondPageBreak(24 * mm), Paragraph("<b>Summary</b>", cap_st), t, Spacer(1, 4 * mm)]
        cols = ["No", "Description", "Type", "Int. Qty", "Unit", "Contract amt", "Rate", "Measured", "Area/Qty", "Deduction", "% done",
                "Previous", "This PC", "Certified to date", "Remarks"]
        # columns left off (Int. Qty and Contract amt by default once approved - the copy sent to the subcontractor)
        cw = [9, 0, 16, 11, 10, 21, 17, 17, 17, 17, 12, 20, 19, 22, 30]
        cw[1] = lw / mm - sum(cw)
        for b in doc["bills"]:
            data = [cols]
            sty = [("FONTSIZE", (0, 0), (-1, -1), 6.9), ("BACKGROUND", (0, 0), (-1, 0), HEAD), ("TEXTCOLOR", (0, 0), (-1, 0), INK2), ("LINEBELOW", (0, 0), (-1, 0), 1, RED),
                   ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("GRID", (0, 0), (-1, -1), .3, LINE), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                   ("ALIGN", (3, 1), (13, -1), "RIGHT"), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5), ("TOPPADDING", (0, 0), (-1, -1), 1.5)]
            sec = None
            for r in b["rows"]:
                it, ln = r["it"], r["ln"]
                if it["section"] and it["section"] != sec:
                    sec = it["section"]
                    sty.append(("SPAN", (1, len(data)), (-1, len(data))))
                    sty.append(("BACKGROUND", (0, len(data)), (-1, len(data)), TINT))
                    data.append(["", P(sec, stb)] + [""] * 13)
                if it.get("grp") == "in":         # an item of a group: listed under its group's line, priced there (incl.)
                    y = len(data)
                    sty.append(("TEXTCOLOR", (0, y), (-1, y), colors.HexColor("#555B61")))
                    data.append([it["no"], P("\u00a0\u00a0\u00a0\u00a0" + it["description"], sts), P(it["ref"] or "", sts), f"{it['qty']:g}" if it["qty"] else "",
                                 it["unit"], "incl.", "", "", "", "", "", "", "", "", ""])
                    continue
                meas, done = _cell_measure(r)
                if r["chg"]:                      # changed since the last certificate: a pale shade, the moved figure a little deeper
                    y = len(data)
                    sty.append(("BACKGROUND", (0, y), (-1, y), colors.HexColor("#FFFBEB")))
                    for f_, cs in (("measure", (7, 8)), ("deduct", (9,)), ("pct", (10,)), ("amount", (12,)), ("remark", (14,))):
                        if f_ in r["chg"]:
                            for c_ in cs:
                                sty.append(("BACKGROUND", (c_, y), (c_, y), colors.HexColor("#FDF1C7")))
                    sty.append(("LINEBEFORE", (0, y), (0, y), 2, colors.HexColor("#E0B84C")))
                data.append([it["no"], P(it["description"], sts), P(it["ref"] or it["var_ref"], sts), f"{it['qty']:g}" if it["qty"] else "", it["unit"],
                             _m(it["amount"]), _m(it["rate"]) if it["rate"] else "", meas, done, _m(-ln["deduct"]) if ln.get("deduct") else "-",
                             _pct_txt(r), _m(r["prev"]), _m(r["amount"] - r["prev"]), _m(r["amount"]), P(ln.get("remark", ""), sts)])
            data.append(["", P("Total", stb), "", "", "", _m(b["contract"]), "", "", "", "", "", _m(b["prev"]), _m(b["cum"] - b["prev"]), _m(b["cum"]), ""])
            sty += [("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FDF0EE"))]
            widths = [x * mm for x in cw]
            data, sty, widths = _drop_cols(data, sty, widths, HIDE.get("A", []))
            t = Table(data, colWidths=widths, repeatRows=1)
            t.setStyle(TableStyle(sty))
            cap = (f"{b['bill']} - " if b["bill"] else "") + (b["title"] or ("Contract works" if not b["var"] else ""))
            el += [CondPageBreak(24 * mm), Paragraph(f"<b>{X(cap)}</b>", cap_st), t, Spacer(1, 4 * mm)]
        tot = sum(b["cum"] for b in doc["bills"])
        el.append(Paragraph(f"<b>Total to date carried over to the Certificate page: AED {_m(tot, False)}</b>", stb))
        el.append(Spacer(1, 6 * mm))
        tw = lw                     # B, C and the invoice carry on on the same wide pages - no half-empty page
    else:
        el += [PageBreak()]
    # Appendix B
    el += [CondPageBreak(24 * mm), Paragraph("<b>Appendix - B &nbsp; Previous Payments</b>", ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=10, spaceAfter=4))]
    hb = [["Sr", "Payment Certificate No.", "Period ending", "Certified on", "Certified (AED)", "Paid (AED)", "VAT (AED)", "Retention (AED)"]]
    for i, h in enumerate(doc["hist"], 1):
        hb.append([str(i), h["name"], h["period"], h["cert"], _m(h["amount"]), _m(h["paid"]), _m(h["vat"]), _m(h["ret"])])
    ht = doc["hist_total"]
    cvb = doc["cover"]
    tot_row = len(hb)
    hb.append(["", "Total certified before this certificate", "", "", _m(ht["amount"]), _m(ht["paid"]), _m(ht["vat"]), _m(ht["ret"])])
    if cvb["adv_before"] and ht["amount"]:            # the advance is counted in its own lines on the certificate page
        hb.append(["", "Less: advance (in the advance lines of the certificate page)", "", "", _m(-cvb["adv_before"]), "", "", ""])
        hb.append(["", f"Carried to the certificate page, line {cvb['prev_line']}", "", "", _m(cvb["prev_certified"]), "", "", ""])
    bst = [("FONTSIZE", (0, 0), (-1, -1), 7.4), ("BACKGROUND", (0, 0), (-1, 0), HEAD), ("TEXTCOLOR", (0, 0), (-1, 0), INK2), ("LINEBELOW", (0, 0), (-1, 0), 1, RED),
           ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("GRID", (0, 0), (-1, -1), .3, LINE), ("ALIGN", (4, 0), (-1, -1), "RIGHT"),
           ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("FONTNAME", (0, tot_row), (-1, tot_row), "Helvetica-Bold")]
    hb, bst, bw = _drop_cols(hb, bst, [8 * mm, tw - 8 * mm - 6 * 22 * mm] + [22 * mm] * 6, HIDE.get("B", []))
    t = Table(hb, colWidths=bw, repeatRows=1)
    t.setStyle(TableStyle(bst))
    el += [t, Spacer(1, 6 * mm)]
    # Appendix C
    if doc["deds"]:
        el += [CondPageBreak(24 * mm), Paragraph("<b>Appendix - C &nbsp; Deductions</b>", ParagraphStyle("h3", fontName="Helvetica-Bold", fontSize=10, spaceAfter=4))]
        for cat in DED_CATS:
            ds = [x for x in doc["deds"] if x["cat"] == cat]
            if not ds:
                continue
            data = [["Sl", f"Deduction for {cat.lower()}", "PC", "Qty", "Unit", "Rate", "Total"]]
            for i, x in enumerate(ds, 1):
                desc = (f"{_dt(_d(x['on_date']))} - " if x["on_date"] else "") + x["description"] + (f"\n*{x['note']}" if x["note"] else "") + ("" if x["counted"] else "\n*Not deducted")
                data.append([str(i), P(desc, sts), f"{x['pc_seq']:02d}", f"{x['qty']:g}" if x["qty"] else "", x["unit"], _m(x["rate"]) if x["rate"] else "",
                             _m(x["amount"]) if x["counted"] else f"({_m(x['amount'], False)})*"])
            data.append(["", "", "", "", "", "Total", _m(sum(x["amount"] for x in ds if x["counted"]))])
            cst = [("FONTSIZE", (0, 0), (-1, -1), 7.4), ("BACKGROUND", (0, 0), (-1, 0), TINT), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                   ("GRID", (0, 0), (-1, -1), .3, LINE), ("ALIGN", (3, 0), (-1, -1), "RIGHT"), ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                   ("VALIGN", (0, 0), (-1, -1), "TOP")]
            data, cst, cw_ = _drop_cols(data, cst, [8 * mm, tw - 96 * mm, 10 * mm, 16 * mm, 14 * mm, 22 * mm, 26 * mm], HIDE.get("C", []))
            t = Table(data, colWidths=cw_, repeatRows=1)
            t.setStyle(TableStyle(cst))
            el += [t, Spacer(1, 3 * mm)]
        el.append(Paragraph(f"<b>Grand total: AED {_m(sum(x['amount'] for x in doc['deds'] if x['counted']), False)}</b>", stb))
        el.append(Spacer(1, 6 * mm))
    # the subcontractor's bill
    inv = doc["inv"]
    vb, vo = doc["verified"]
    if inv["ref"] or inv["lines"] or vb:
        # "Verified at site" sits on the heading's own line (right) - no line of its own that could fall alone onto
        # an extra page; the heading and the invoice table stay together
        vtxt = f"Verified at site: <b>{X(vb)}</b> on {_dt(vo)}" if vb else "Verified at site: not yet"
        hd = Table([[Paragraph("<b>Subcontractor's Invoice</b>", ParagraphStyle("h4", fontName="Helvetica-Bold", fontSize=10)),
                     Paragraph(vtxt, ParagraphStyle("vr", parent=st, alignment=2))]], colWidths=[tw * .5, tw * .5])
        hd.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 0),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 4), ("VALIGN", (0, 0), (-1, -1), "BOTTOM")]))
        data = [["Invoice no.", inv["ref"], "Invoice date", inv["date"], "Received", inv["received"], "Amount (AED)", _m(inv["amount"])]]
        for x in inv["lines"]:
            data.append([P(x.get("d", ""), sts), "", "", "", "", "", "", _m(x.get("a", 0))])
        fr = [.11, .17, .11, .13, .09, .13, .12, .14]
        t = Table(data, colWidths=[tw * f for f in fr])
        sty = [("FONTSIZE", (0, 0), (-1, -1), 7.4), ("GRID", (0, 0), (-1, -1), .3, LINE), ("BACKGROUND", (0, 0), (-1, 0), TINT), ("ALIGN", (-1, 0), (-1, -1), "RIGHT")]
        for i in range(1, len(data)):
            sty.append(("SPAN", (0, i), (-2, i)))
        t.setStyle(TableStyle(sty))
        el.append(KeepTogether([hd, t]))
    d.build(el)
    buf.seek(0)
    # a page that only carries run-over lines (not started on purpose) and holds less than ~4 lines
    sparse = sum(1 for pg, u in d.used.items() if not d.forced.get(pg) and u < 30 * mm)
    return buf, sparse, d.page


# -------------------- preview (HTML) --------------------

def render_html(doc, pdf_url, toggle_url=""):
    from html import escape as X
    import json as _json
    hide_json = _json.dumps(doc.get("hide") or {})
    # the internal quantity: one click shows / hides it; the PDF and Share follow what is on screen
    # Hide columns: pressing it puts a tick box in every column heading; untick = left off the screen, the PDF and Share.
    # Saved on the certificate. Done puts the boxes away.
    nh = sum(len(v) for v in (doc.get("hide") or {}).values())
    iq_btn = (f'<button id="colbtn" type="button" title="Choose the columns to leave off this certificate">'
              f'{"Hide columns" + (f" ({nh} hidden)" if nh else "")}</button>') if toggle_url else ""
    import export_web
    e = lambda v: X(str(v or ""))
    ae = ""

    cv_ = doc["cover"]
    cg = "".join(f"<tr><th>{e(a[0])}</th><td>{e(a[1])}</td><th>{e(b[0])}</th><td>{e(b[1])}</td></tr>" for a, b in cv_["grid"])
    cc = "".join(f"<tr><th>{e(a[0])}</th><td{' class=bv' if a[0] in ('Contract Value', 'Certified Amount') else ''}>{e(a[1])}</td>"
                 f"<th>{e(b[0])}</th><td{' class=bv' if b[0] in ('Certified Amount', 'Revised Contract Value') else ''}>{e(b[1])}</td></tr>" for a, b in cv_["contract"])
    tt = "<br>".join(re.sub(r"\(AED ([^)]*)\)", r"<b class=val>(AED \1)</b>", e(x)) for x in cv_["terms"])
    if tt:
        cc += f"<tr><th>Payment Terms</th><td colspan=3 class=terms>{tt}</td></tr>"
    cc += f"<tr><th>Remarks</th><td colspan=3>{e(cv_['remarks'])}</td></tr>"
    am = lambda v: f"({_m(-v, False)})" if v < 0 else _m(v, False)
    cert = "".join(f"<tr class={k}><td class=c>{i}</td><td>{e(lb)}</td><td class=bs>{e(bs_)}</td><td class=r>{am(v)}</td></tr>"
                   for i, (k, lb, bs_, v) in enumerate(cv_["rows"], 1))
    sig = ("<tr>" + "".join(f"<th>{e(a)}</th>" for a, *_ in doc["sign"]) + "</tr><tr>" +
           "".join("<td>" + (f"<span class='stp{' md' if i == 4 else ''}'>{('<b>&#10003; ' + e(w) + '</b><br>') if w else ''}<b>{e(nm.upper())}</b><br>{e(r)}{('<br>' + e(wh)) if wh else ''}</span>" if nm else
                   ("<span class=m>Sign:</span>" if not w else "<span class=m>-</span>")) + "</td>" for i, (a, w, nm, r, wh) in enumerate(doc["sign"])) + "</tr>")
    if doc.get("paid_line"):
        sig_after = f"<p class=paidl>{e(doc['paid_line'])}</p>"
    else:
        sig_after = ""
    if doc.get("note"):
        sig_after = f"<p class=pcnote><b>Note :</b> {e(doc['note'])}</p>" + sig_after
    if doc["bills"]:
        ae = "<section class='pg wide'><h2>Appendix - A &nbsp; Value of Work done &amp; Variations</h2>"
        if doc["changed_note"]:
            ae += f"<div class=mvkey><i></i>{e(doc['changed_note'])}</div>"
        if doc["multi_bill"]:
            bb = [b for b in doc["bills"] if not b["var"]]
            pct = lambda v, c: f"{(100 * v / c) if c else 0:.2f}%"
            ae += "<h3>Summary</h3><table class=t data-k=S><tr><th>Bill</th><th>Description</th><th>Contract</th><th>Previous %</th><th>This %</th><th>To date %</th><th>Previous</th><th>This</th><th>To date</th></tr>"
            for b in bb:
                ae += f"<tr><td>{e(b['bill'])}</td><td>{e(b['title'])}</td><td class=r>{_m(b['contract'])}</td><td class=r>{pct(b['prev'], b['contract'])}</td><td class=r>{pct(b['cum'] - b['prev'], b['contract'])}</td><td class=r>{pct(b['cum'], b['contract'])}</td><td class=r>{_m(b['prev'])}</td><td class=r>{_m(b['cum'] - b['prev'])}</td><td class=r>{_m(b['cum'])}</td></tr>"
            tc, tp, tcum = sum(b["contract"] for b in bb), sum(b["prev"] for b in bb), sum(b["cum"] for b in bb)
            ae += f"<tr class=b><td></td><td>TOTAL</td><td class=r>{_m(tc)}</td><td class=r>{pct(tp, tc)}</td><td class=r>{pct(tcum - tp, tc)}</td><td class=r>{pct(tcum, tc)}</td><td class=r>{_m(tp)}</td><td class=r>{_m(tcum - tp)}</td><td class=r>{_m(tcum)}</td></tr></table>"
        for b in doc["bills"]:
            cap = (f"{b['bill']} - " if b["bill"] else "") + (b["title"] or ("Contract works" if not b["var"] else ""))
            ae += f"<h3>{e(cap)}</h3><div class=tw><table class=t data-k=A><tr><th>No</th><th>Description</th><th>Type</th><th>Int. Qty</th><th>Unit</th><th>Contract amt</th><th>Rate</th><th>Measured</th><th>Area/Qty</th><th>Deduction</th><th>% done</th><th>Previous</th><th>This PC</th><th>Certified to date</th><th>Remarks</th></tr>"
            sec_ = None
            for r in b["rows"]:
                it, ln = r["it"], r["ln"]
                if it["section"] and it["section"] != sec_:
                    sec_ = it["section"]
                    ae += f"<tr class=sh><td></td><td colspan=14>{e(sec_)}</td></tr>"
                if it.get("grp") == "in":         # an item of a group: under its group's line, priced there
                    ae += (f"<tr class=gin><td>{e(it['no'])}</td><td class=d style='padding-left:18px;color:#555B61'>{e(it['description'])}</td><td>{e(it['ref'] or '')}</td>"
                           f"<td class=r>{(format(it['qty'], 'g')) if it['qty'] else ''}</td><td>{e(it['unit'])}</td><td class=r style='color:#8A8F94'>incl.</td>" + "<td></td>" * 9 + "</tr>")
                    continue
                meas, done = _cell_measure(r)
                ch = r["chg"]
                k = lambda *f: " chg" if ch & set(f) else ""          # the figure that moved, a shade deeper
                ae += (f"<tr{' class=mv' if ch else ''}><td>{e(it['no'])}</td><td class=d>{e(it['description'])}</td><td>{e(it['ref'] or it['var_ref'])}</td><td class=r>{it['qty']:g}</td><td>{e(it['unit'])}</td>"
                       f"<td class=r>{_m(it['amount'])}</td><td class=r>{_m(it['rate']) if it['rate'] else ''}</td><td class='c{k('measure')}'>{meas}</td><td class='r{k('measure')}'>{done}</td>"
                       f"<td class='r{k('deduct')}'>{_m(-ln['deduct']) if ln.get('deduct') else '-'}</td><td class='r{k('pct')}'>{_pct_txt(r)}</td><td class=r>{_m(r['prev'])}</td>"
                       f"<td class='r{k('amount')}'>{_m(r['amount'] - r['prev'])}</td><td class=r><b>{_m(r['amount'])}</b></td><td class='s{k('remark')}'>{e(ln.get('remark', ''))}</td></tr>")
            ae += f"<tr class=b><td></td><td>Total</td><td></td><td></td><td></td><td class=r>{_m(b['contract'])}</td><td></td><td></td><td></td><td></td><td></td><td class=r>{_m(b['prev'])}</td><td class=r>{_m(b['cum'] - b['prev'])}</td><td class=r>{_m(b['cum'])}</td><td></td></tr></table></div>"
        ae += f"<p class=b>Total to date carried over to the Certificate page: AED {_m(sum(b['cum'] for b in doc['bills']), False)}</p>"
    hb = "".join(f"<tr><td>{i}</td><td>{e(h['name'])}</td><td>{e(h['period'])}</td><td>{e(h['cert'])}</td><td class=r>{_m(h['amount'])}</td><td class=r>{_m(h['paid'])}</td><td class=r>{_m(h['vat'])}</td><td class=r>{_m(h['ret'])}</td></tr>" for i, h in enumerate(doc["hist"], 1))
    ht = doc["hist_total"]
    appb = (f"<h2>Appendix - B &nbsp; Previous Payments</h2><table class=t data-k=B><tr><th>Sr</th><th>Payment Certificate No.</th><th>Period ending</th><th>Certified on</th><th>Certified</th><th>Paid</th><th>VAT</th><th>Retention</th></tr>{hb}"
            f"<tr class=b><td></td><td>Total certified before this certificate</td><td></td><td></td><td class=r>{_m(ht['amount'])}</td><td class=r>{_m(ht['paid'])}</td><td class=r>{_m(ht['vat'])}</td><td class=r>{_m(ht['ret'])}</td></tr>"
            + ((f"<tr><td></td><td>Less: advance (in the advance lines of the certificate page)</td><td></td><td></td><td class=r>{_m(-doc['cover']['adv_before'])}</td><td></td><td></td><td></td></tr>"
                f"<tr class=b><td></td><td>Carried to the certificate page, line {doc['cover']['prev_line']}</td><td></td><td></td><td class=r>{_m(doc['cover']['prev_certified'])}</td><td></td><td></td><td></td></tr>")
               if doc["cover"]["adv_before"] and ht["amount"] else "") + "</table>")
    appc = ""
    if doc["deds"]:
        appc = "<h2>Appendix - C &nbsp; Deductions</h2>"
        for cat in DED_CATS:
            ds = [x for x in doc["deds"] if x["cat"] == cat]
            if not ds:
                continue
            appc += f"<table class=t data-k=C><tr><th>Sl</th><th>Deduction for {e(cat.lower())}</th><th>PC</th><th>Qty</th><th>Unit</th><th>Rate</th><th>Total</th></tr>"
            for i, x in enumerate(ds, 1):
                desc = (f"{_dt(_d(x['on_date']))} - " if x["on_date"] else "") + x["description"]
                note = (f"<div class=m>*{e(x['note'])}</div>" if x["note"] else "") + ("" if x["counted"] else "<div class=m>*Not deducted</div>")
                appc += f"<tr><td>{i}</td><td>{e(desc)}{note}</td><td>{x['pc_seq']:02d}</td><td class=r>{x['qty']:g}</td><td>{e(x['unit'])}</td><td class=r>{_m(x['rate']) if x['rate'] else ''}</td><td class=r>{_m(x['amount']) if x['counted'] else '(' + _m(x['amount'], False) + ')*'}</td></tr>"
            appc += f"<tr class=b><td colspan=6 class=r>Total</td><td class=r>{_m(sum(x['amount'] for x in ds if x['counted']))}</td></tr></table>"
        appc += f"<p class=b>Grand total: AED {_m(sum(x['amount'] for x in doc['deds'] if x['counted']), False)}</p>"
    inv = doc["inv"]
    vb, vo = doc["verified"]
    appd = ""
    if inv["ref"] or inv["lines"] or vb:
        il = "".join(f"<tr><td colspan=7>{e(x.get('d'))}</td><td class=r>{_m(x.get('a', 0))}</td></tr>" for x in inv["lines"])
        appd = (f"<h2 style='display:flex;justify-content:space-between;align-items:baseline;gap:12px'>Subcontractor's Invoice<span style='font-size:11px;font-weight:400'>Verified at site: {('<b>' + e(vb) + '</b> on ' + _dt(vo)) if vb else 'not yet'}</span></h2><table class=kvt><tr><th>Invoice no.</th><td>{e(inv['ref'])}</td><th>Invoice date</th><td>{e(inv['date'])}</td><th>Received</th><td>{e(inv['received'])}</td><th>Amount</th><td class=r>{_m(inv['amount'])}</td></tr>{il}</table>"
                "")
    logo = export_web.logo_data_uri()
    title = doc["title"] + ("" if doc["kind"] == "Interim" else f" ({doc['kind'].upper()})")
    fname = re.sub(r"[^A-Za-z0-9]+", "_", doc["ref"])
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(doc['ref'])}</title><style>
body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#ECEAE6;margin:0;color:#22262A;font-size:12px}}
.bar{{position:sticky;top:0;z-index:5;background:#fff;color:#1d1d1d;border-bottom:1px solid #E2E0DC;padding:10px 16px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}}
.bar b{{flex:1;font-size:16px;font-weight:700;min-width:0}}
.bar a,.bar button{{background:#FDF4F3;color:#8C2F26;border:1px solid #D9B8B3;border-radius:6px;padding:7px 14px;font:600 13px -apple-system,Segoe UI,Roboto,Arial,sans-serif;text-decoration:none;cursor:pointer}}
.bar a.pdf{{background:#C0392B;border-color:#C0392B;color:#fff}} .bar button.wa{{background:#25D366;border-color:#25D366;color:#fff}}
.pg{{background:#fff;max-width:800px;margin:14px auto;padding:22px 26px;box-shadow:0 2px 10px rgba(0,0,0,.08);border-top:3px solid #B7322A}}
.kvt{{border:1px solid #DDE0E3;margin-bottom:6px}} .kvt th{{background:#F7F5F3;text-align:left;padding:5px 8px;font-size:11px;color:#3E434A;white-space:nowrap}} .kvt td{{padding:5px 8px;border-left:1px solid #EEE}}
.pg.wide{{max-width:1180px}} .top{{display:flex;justify-content:space-between;align-items:flex-start}} .top img{{height:44px}}
.ref{{text-align:right;font-weight:700}} .ref span{{display:block;color:#6B7178;font-weight:400;font-size:11px}}
h1{{text-align:center;font-size:17px;margin:8px 0 10px;letter-spacing:.5px}} h2{{font-size:14px;margin:6px 0 8px}} h3{{font-size:12.5px;margin:12px 0 5px}}
table{{border-collapse:collapse;width:100%}} .hd{{border:1px solid #C9CDD2;margin-bottom:8px}} .hd th{{text-align:left;font-weight:700;padding:2px 6px;white-space:nowrap;width:1%}} .hd td{{padding:2px 6px}}
.two{{display:grid;grid-template-columns:1fr 1fr;border:1px solid #C9CDD2;margin-bottom:8px}} .two>div{{padding:6px 8px}} .two>div+div{{border-left:1px solid #C9CDD2}} .two b{{display:block;background:#F7F2F1;margin:-6px -8px 4px;padding:4px 8px}}
.ctr{{display:grid;grid-template-columns:300px 1fr;border:1px solid #C9CDD2;margin-bottom:8px}} .ctr>div{{padding:6px 8px}} .ctr>div+div{{border-left:1px solid #C9CDD2;font-size:11px}}
.ctr th{{text-align:left;padding:2px 8px 2px 0;white-space:nowrap}} .ctr td{{padding:2px 0}}
.cg,.cp,.ce,.sig{{border-collapse:collapse;width:100%;table-layout:fixed;margin-bottom:8px}} .cg th,.cg td,.cp th,.cp td,.ce td,.sig th,.sig td{{border:1px solid #CFC8BF;padding:5px 7px;vertical-align:top;text-align:left;line-height:1.4}}
.cg th{{background:#F4F1EC;color:#3B3F44;font-weight:700}} .cg td.bv{{font-weight:700}} .cg td.terms{{font-size:11px}} .val{{color:#B03A2E}}
.cp th,.sig th,.ce tr.th td{{background:#2B2F33;color:#fff;font-weight:700;font-size:11px}} .sig th{{text-align:center}} .sig td{{height:58px;font-size:10.5px}}
.cap{{font-weight:700;font-size:12px;letter-spacing:1.5px;margin:10px 0 4px;color:#2B2F33}}
.ce td{{vertical-align:middle;padding:6px 8px}} .ce td.r{{text-align:right}} .ce td.c{{text-align:center}} .ce td.bs{{color:#5B5F64;font-size:11px}}
.ce tr.add td{{background:#EAF5EC}} .ce tr.add td.r{{color:#1E7B34;font-weight:700}} .ce tr.less td{{background:#FBEDEC}} .ce tr.less td.r{{color:#B03A2E}}
.ce tr.sub td{{background:#F4F1EC;font-weight:700}} .ce tr.sub td.bs{{font-weight:400}} .ce tr.total td{{background:#2B2F33;color:#fff;font-weight:700;font-size:13px}} .ce tr.total td.bs{{color:#C9C2B8;font-weight:400}}
.leg{{font-size:10px;color:#777;text-align:right}} .leg i{{display:inline-block;width:10px;height:10px;border:1px solid #ccc;vertical-align:-1px;margin:0 3px 0 10px}} .leg .g{{background:#EAF5EC}} .leg .rd{{background:#FBEDEC}}
@media print{{.ce tr td,.cp th,.sig th,.cg th{{-webkit-print-color-adjust:exact;print-color-adjust:exact}}}}
.r{{text-align:right;white-space:nowrap}} .c{{text-align:center;white-space:nowrap}}
.stp{{display:block;margin-top:4px;color:#22262A;font-size:10.5px;line-height:1.4}} .stp b{{font-weight:700}} .paidl{{font-weight:700;margin:6px 0 0}} .pcnote{{color:#C0392B;font-weight:700;text-align:center;margin:10px 0 0;font-size:13px;white-space:pre-line}}

.m{{color:#6B7178;font-size:10.5px}} .tw{{overflow-x:auto}}
.t tr.mv td{{background:#FFFBEB}} .t tr.mv td.chg{{background:#FDF1C7}} .t tr.mv td:first-child{{box-shadow:inset 3px 0 0 #E0B84C}} .mvkey{{font-size:10.5px;color:#6B5A1E;margin:-2px 0 6px}} .mvkey i{{display:inline-block;width:11px;height:11px;background:#FDF1C7;border:1px solid #E0B84C;vertical-align:-1px;margin-right:4px}}
@media print{{.t tr.mv td{{-webkit-print-color-adjust:exact;print-color-adjust:exact}}}}
.t{{font-size:11px;margin-bottom:6px}} .t th{{background:#F7F5F3;color:#3E434A;padding:5px 6px;font-weight:700;font-size:10px;letter-spacing:.04em;text-transform:uppercase;text-align:left;white-space:nowrap;border-bottom:1.5px solid #B7322A}} .t td{{border:1px solid #DDE0E3;padding:3px 5px;vertical-align:top}}
.t .sh td{{background:#F7F2F1;font-weight:700}} .t .b td,p.b{{font-weight:700}} .t td.d{{min-width:220px}} .t td.s{{font-size:10px;color:#555;min-width:90px}}
@media print{{.bar{{display:none}} body{{background:#fff}} .pg{{box-shadow:none;margin:0;max-width:none;break-after:page}}}}
@page{{size:A4 portrait;margin:10mm}} @page wide{{size:A4 landscape;margin:10mm}} @media print{{.pg.wide{{page:wide}}}}
@media (max-width:700px){{.pg{{padding:12px;margin:8px}} .two,.ctr{{grid-template-columns:1fr}} .two>div+div,.ctr>div+div{{border-left:0;border-top:1px solid #C9CDD2}} .cg th,.cg td{{display:block;width:auto!important;border-top:0}} .cg colgroup{{display:none}} .cg tr{{display:block;border-top:1px solid #CFC8BF}} .cg td{{overflow-wrap:anywhere}}
  .ce{{table-layout:auto}} .ce col{{width:auto!important}} .ce td.bs{{font-size:10px}} .sig th,.sig td{{font-size:9px;padding:4px 3px;overflow-wrap:anywhere}}
  .top img{{height:34px}} .ref{{font-size:11px;max-width:48%;overflow-wrap:anywhere}} h1{{font-size:15px}} .bar b{{font-size:14px;flex:1 1 100%;overflow-wrap:anywhere}}
  .hd>tbody>tr>td,.hd>tr>td{{display:block;width:auto!important}} .hd>tbody>tr>td+td,.hd>tr>td+td{{border-top:1px solid #E3E5E8}} .hd th{{width:40%;white-space:normal}} .hd td{{overflow-wrap:anywhere}}
  .kvt{{display:block;overflow-x:auto}}}}
body{{overflow-x:hidden}} .pg{{overflow-x:auto}}
@media (min-width:701px){{.t th{{white-space:normal;vertical-align:bottom;line-height:1.25}} .t td.d{{min-width:160px}} .t td.s{{min-width:70px}} .pg.wide .tw{{overflow-x:visible}}}}
.t .gone{{display:none}} body.cedit .t .gone{{display:table-cell;background:repeating-linear-gradient(135deg,#F7F7F7 0 6px,#F0F0F0 6px 12px)!important;color:#B0B4B8!important}}
.t th .tk{{display:none}} body.cedit .t th .tk{{display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px;margin-right:5px;vertical-align:-2px;border-radius:3px;border:1.5px solid #C0392B;background:#C0392B;color:#fff;font-size:9px;cursor:pointer}}
body.cedit .t th.gone .tk{{background:#fff;border-color:#B0B4B8;color:transparent}} body.cedit .t th{{cursor:pointer;padding-left:3px;padding-right:3px}}
.cnote{{display:none;position:sticky;top:58px;z-index:5;background:#FFF8E6;border:1px solid #F0D58A;color:#6B5A1E;border-radius:8px;padding:8px 12px;margin:8px auto;max-width:1100px;font-size:13px}} body.cedit .cnote{{display:block}}
@media print{{.cnote,.t th .tk{{display:none!important}}}}
</style></head><body><div class="bar"><b>{e(doc['ref'])}</b>{iq_btn}<a class="pdf" href="{pdf_url}">Download PDF</a><button onclick="print()">Print</button><button class="wa" onclick="shr()">Share</button></div>
<div class="cnote">Untick a column heading to leave that column off - on screen, the PDF and Share. Saved on this certificate. Press <b>Done</b> when finished.</div>
<script>window.PC_HIDE={hide_json};window.PC_SAVE="{toggle_url}";</script>
<script>async function shr(){{try{{const r=await fetch("{pdf_url}");const b=await r.blob();const f=new File([b],"{fname}.pdf",{{type:"application/pdf"}});if(navigator.canShare&&navigator.canShare({{files:[f]}}))await navigator.share({{files:[f],title:"{e(doc['ref'])}"}});else{{const a=document.createElement("a");a.href=URL.createObjectURL(b);a.download=f.name;a.click();}}}}catch(e){{}}}}</script>
<section class="pg"><div class="top"><img src="{logo}"><div class="ref">{e(doc['ref'])}<span>Payment Certificate No.: {doc['pc_seq']:02d}</span></div></div>
<h1>{e(title)}</h1>
<table class="cg"><colgroup><col style="width:19%"><col style="width:39%"><col style="width:19%"><col style="width:23%"></colgroup><tr><th>Project Name</th><td colspan=3><b>{e(cv_['project'])}</b></td></tr>{cg}</table>
<table class="cp"><tr><th>Main Contractor</th><th>Subcontractor</th></tr><tr><td>{'<br>'.join(e(x) for x in doc['main'])}</td><td>{'<br>'.join(e(x) for x in doc['subc'])}</td></tr></table>
<table class="cg"><colgroup><col style="width:19%"><col style="width:31%"><col style="width:19%"><col style="width:31%"></colgroup>{cc}</table>
<div class="cap">PAYMENT SUMMARY</div>
<table class="ce"><colgroup><col style="width:7%"><col style="width:45%"><col style="width:30%"><col style="width:18%"></colgroup><tr class=th><td class=c>No.</td><td>Description</td><td>Basis</td><td class=r>Amount (AED)</td></tr>{cert}</table>
<table class="sig">{sig}</table>{sig_after}<div class=leg><i class=g></i>Addition <i class=rd></i>Deduction</div></section>
{(ae + '<div style="height:14px"></div>' + appb + appc + appd + '</section>') if ae else ('<section class="pg">' + appb + appc + appd + '</section>')}</body></html>"""


@router.get("/export/est/pc/{pc_id}")
def pc_print(pc_id: int, token: str, format: str = "preview", intqty: str = "", db: Session = Depends(get_db)):
    u = auth.get_download_user_from_token(token, db)
    if not ({E.RIGHT, "accounts_bank"} & set(E.M.effective_permissions(u))):
        raise HTTPException(status_code=403, detail="Estimation only.")
    pc = db.query(E.EstSubPC).get(pc_id)
    if not pc:
        raise HTTPException(404, "That certificate is not there any more.")
    doc = build_doc(db, pc)
    doc["hide"] = hidden_cols(pc, intqty or None)
    if format == "pdf":
        buf = render_pdf(doc)
        name = re.sub(r"[^A-Za-z0-9]+", "_", doc["ref"]).strip("_")
        return StreamingResponse(buf, media_type="application/pdf", headers={"Content-Disposition": f"inline; filename={name}.pdf"})
    html = render_html(doc, f"/export/est/pc/{pc_id}?token={token}&format=pdf", f"/export/est/pc/{pc_id}/cols?token={token}")
    return HTMLResponse(html.replace("</body></html>", COL_JS + "</body></html>"))


@router.post("/export/est/pc/{pc_id}/cols")
def pc_cols(pc_id: int, token: str, data: dict = Body(...), db: Session = Depends(get_db)):
    """The columns left off this certificate's print, from the preview's Hide columns: {hide: {kind: [col index]}}."""
    import json as _j
    u = auth.get_download_user_from_token(token, db)
    if not ({E.RIGHT, "accounts_bank"} & set(E.M.effective_permissions(u))):
        raise HTTPException(status_code=403, detail="Estimation only.")
    pc = db.query(E.EstSubPC).get(pc_id)
    if not pc:
        raise HTTPException(404, "That certificate is not there any more.")
    h = {}
    for k, v in (data.get("hide") or {}).items():
        if k in COL_KINDS and isinstance(v, list):
            h[k] = sorted({int(i) for i in v if str(i).isdigit() and int(i) < len(COL_KINDS[k])})
    pc.hide_cols = _j.dumps(h)
    db.commit()
    return {"ok": True, "hide": h}


# the preview's Hide columns: tick boxes in the headings while choosing; the choice saved straight away
COL_JS = """<script>(function(){
var H=window.PC_HIDE||{},btn=document.getElementById('colbtn');if(!btn)return;
function cells(t){var out=[];t.querySelectorAll('tr').forEach(function(tr){var c=0;[].forEach.call(tr.children,function(td){var sp=+td.getAttribute('colspan')||1;out.push([td,c,sp]);c+=sp;});});return out;}
function apply(){var n=0;document.querySelectorAll('table.t[data-k]').forEach(function(t){var k=t.dataset.k,h=H[k]||[];
 cells(t).forEach(function(x){var on=x[2]===1&&h.indexOf(x[1])>=0;x[0].classList.toggle('gone',on);});});
 for(var k in H)n+=H[k].length;btn.textContent=document.body.classList.contains('cedit')?'Done':('Hide columns'+(n?' ('+n+' hidden)':''));}
document.querySelectorAll('table.t[data-k]').forEach(function(t){var k=t.dataset.k,hr=t.querySelector('tr');
 [].forEach.call(hr.children,function(th,i){if(th.tagName!=='TH')return;var b=document.createElement('span');b.className='tk';b.innerHTML='&#10003;';th.insertBefore(b,th.firstChild);
  th.addEventListener('click',function(){if(!document.body.classList.contains('cedit'))return;var h=H[k]=H[k]||[],j=h.indexOf(i);if(j>=0)h.splice(j,1);else h.push(i);apply();save();});});});
var tm;function save(){clearTimeout(tm);tm=setTimeout(function(){fetch(window.PC_SAVE,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hide:H})});},250);}
btn.addEventListener('click',function(){document.body.classList.toggle('cedit');apply();});apply();})();</script>"""
