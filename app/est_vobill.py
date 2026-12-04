"""A variation's own Excel file (VO / VOR) put in full into the bill's Amendment Log (04/12/2026).

One block per VO, in VO order, after the sheet's own blocks: the heading "VO-03 – VARIATION FOR ADDITIONAL WORK
(IC/908/VOR-03/26)", a sub-heading per sheet / group of the file, every item as a normal Work done line (Ref 03.1,
03.2 ... 03.15a; Previous / This month / Total %), then the block's TOTAL. The Summary (APP A-Summary) gets one
lettered line reading that TOTAL, so the variations reach the cover and TOTAL DUE as the sheet's own blocks do.

Only the project's own variations: the reference's project no. (IC/908/VOR-03/26 -> 908) must be this project's.
Approved in the register -> billable lines. Waiting (Identified / Submitted / Claimed) -> the lines at 0.00, marked
"Awaiting approval", no % until the register says Approved (then the file's amounts go in when the bill is opened).
An item the file marks Absorbed -> 0.00, rate kept. A new revision of the file (R5 -> R6): changed lines updated, new
lines added, lines no longer in the file "Omitted" at 0.00, the % already claimed kept.

Read first (preview with the checks: sum of lines = GRAND TOTAL, the item count), saved only on Confirm - one undo
step, one line in the activity log. The file itself is never kept."""
import datetime as _dt
import json
import re
import secrets
import time

from fastapi import Body, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session

import models
from database import get_db
import estimation as E
import est_bills as EB
import est_bills_engine as BE
import est_vofile as VF

router = E.router
SHEET_RE = re.compile(r"amendment|variation|\bvo\b|cost\s*proposal", re.I)
BILLABLE = {"Approved"}
REFUSED = {"Rejected", "Cancelled"}
_TOKENS = {}                       # read, waiting for Confirm: {token: {...}} - small, 30 minutes


def _q(sh):
    return "'" + sh.replace("'", "''") + "'"


def _txt(v):
    if v in (None, ""):
        return ""
    return BE.general(v).strip() if not isinstance(v, str) else v.strip()


def _vo_num(text):
    m = re.search(r"V(?:O|OR)?\s*-?\s*0*(\d+)", str(text or ""), re.I)
    return int(m.group(1)) if m else None


def _money(x):
    return f"{x:,.2f}"


def _ddmmyyyy(d):
    return d.strftime("%d/%m/%Y") if d else ""


# ---- where things are on the sheet --------------------------------------------------------------------------------
def amend_table(model, want=""):
    """The Amendment Log's table of lines (or the sheet asked for)."""
    tabs = model.get("map", {}).get("progress", [])
    if want:
        t = next((x for x in tabs if x["sheet"] == want), None)
        if t:
            return t
    for pat in (r"amendment", r"variation", r"\bvo\b|vor\b", r"cost\s*proposal"):   # the Amendment Log before a Cost Proposal Log
        hit = next((x for x in tabs if re.search(pat, x["sheet"], re.I)), None)
        if hit:
            return hit
    return None


def _cols(s, t):
    """Qty and Rate columns of the table, from its column headings."""
    out = {}
    for r in range(max(1, t["head_row"] - 1), t["head_row"] + 2):
        for c in range(1, (t.get("last_c") or s["maxc"]) + 1):
            v = (s["cells"].get(f"{r},{c}") or {}).get("v")
            if not isinstance(v, str):
                continue
            w = re.sub(r"\s+", " ", v).strip().lower()
            if "qty" not in out and re.fullmatch(r"(qty|quantity)\.?", w):
                out["qty"] = c
            if "rate" not in out and re.fullmatch(r"(unit\s*)?rate.*", w) and c != t.get("amount_c"):
                out["rate"] = c
    return out


def _row_words(vals, s, r, upto):
    return " ".join(_txt(vals.get(f"{r},{c}", (s["cells"].get(f"{r},{c}") or {}).get("v"))) for c in range(1, upto + 1))


def _metas(inputs, sh):
    return [dict(m) for m in ((inputs.get(sh) or {}).get("_vos") or [])]


def _rows_of(model, vals, s, t, meta):
    """Where a VO block is now: {"head": r, "total": r, "lines": {ref: r}, "subs": {key: r}} (None if not found)."""
    ic, dc = t.get("item_c"), t.get("desc_c")
    head = None
    for r in range(t["head_row"] + 1, s["maxr"] + 1):
        if meta["head"] in (_txt(vals.get(f"{r},{ic}")) if ic else "", _txt(vals.get(f"{r},{dc}")) if dc else ""):
            head = r
            break
    if head is None:
        return None
    lines, subs, total = {}, {}, None
    for r in range(head + 1, min(s["maxr"], head + 2000) + 1):
        it = _txt(vals.get(f"{r},{ic}")) if ic else ""
        ds = _txt(vals.get(f"{r},{dc}")) if dc else ""
        if ds.upper() == "TOTAL" or it.upper() == "TOTAL":
            total = r
            break
        if it in meta["lines"]:
            lines[it] = r
        elif r in set(meta.get("_subrows") or []) or any(k == (it or ds) for k in meta.get("subs") or []):
            subs[it or ds] = r
    return {"head": head, "total": total, "lines": lines, "subs": subs}


def _end_of_table(model, vals, s, t):
    """The last row of the table: the TOTAL after its last line (not a GRAND TOTAL)."""
    rows = [ln["r"] for ln in t["lines"]]
    last = max(rows) if rows else t["head_row"] + 1
    end = last
    upto = (t.get("amount_c") or 3) - 1 or 1
    for r in range(last + 1, min(s["maxr"], last + 20) + 1):
        w = _row_words(vals, s, r, upto)
        if re.search(r"grand\s*total|net\s*total", w, re.I):
            break
        if re.search(r"\btotal\b", w, re.I):
            end = r
    return end


# ---- reading the file and checking it against the project and the register ------------------------------------------
def _ref(vo, sl, n, used):
    base = f"{vo:02d}.{sl}" if sl else f"{vo:02d}.{n}"
    out, k = base, 1
    while out in used:
        k += 1
        out = f"{base}-{k}"
    used.add(out)
    return out


def _items(parsed, vo):
    """The file's groups with each line's Ref (03.1 ... 03.15a)."""
    used, groups, n = set(), [], 0
    for g in parsed["groups"]:
        gsl = (g.get("sl") or "").rstrip(".")
        gr = {"title": g["title"], "ref": f"{vo:02d}.{gsl}" if gsl else "", "sheet": g.get("sheet") or "", "lines": []}
        for ln in g["lines"]:
            n += 1
            sl = ln["sl"]
            if ln.get("sub") and gsl:
                sl = f"{gsl}{sl}"
            x = dict(ln)
            x["ref"] = _ref(vo, sl, n, used)
            gr["lines"].append(x)
        groups.append(gr)
    return groups


def read(db, b, fmt, inputs, data, filename, var_id, sheet="", parsed=None):
    """The file read and checked, nothing saved: the preview, or HTTPException(400) saying why it cannot go in.
    parsed: the file already read (a one-time import from the figures read out of it)."""
    if parsed is None:
        try:
            parsed = VF.read_vo(data, filename)
        except VF.VOError as e:
            raise HTTPException(400, str(e))
    p = db.get(E.EstProject, b.project_id)
    v = db.get(E.EstVariation, int(var_id)) if var_id else None
    if not v or v.project_id != b.project_id:
        raise HTTPException(400, "Pick the variation of this project the file is for.")
    if v.status in REFUSED:
        raise HTTPException(400, f"{v.ref or 'This variation'} is {v.status} in the register - it does not go on the bill.")
    cov = parsed["cover"]
    code = str(p.code or "").strip()
    pj = VF.project_of(cov.get("ref"))
    if pj and code and pj != code:
        raise HTTPException(400, f"This VO belongs to project {pj}, not {code}.")
    plot_f = re.search(r"\b(\d{6,8})\b", " ".join([cov.get("plot") or "", cov.get("project") or ""]))
    plot_p = re.sub(r"\D", "", p.plot_no or "")
    if plot_f and plot_p and plot_f.group(1) not in plot_p and plot_p not in plot_f.group(1):
        raise HTTPException(400, f"This VO is for plot {plot_f.group(1)}, not {p.plot_no} (project {code}).")
    vo = cov.get("vo_no") or _vo_num(v.ref)
    if not vo:
        raise HTTPException(400, "The VO number cannot be read from the file - its cover should say VO No. 03 (or Ref IC/908/VOR-03/26).")
    reg_no = _vo_num(v.ref)
    if reg_no and reg_no != vo:
        raise HTTPException(400, f"The file is VO-{vo:02d}, but {v.ref} was picked - pick V{vo:02d} (or the right file).")
    warns = []
    if not pj:
        warns.append("The file's reference names no project number - checked by the variation picked only.")
    grand = parsed["grand"]
    total = round(parsed["sum"], 2)
    if grand is None:
        raise HTTPException(400, f"No GRAND TOTAL found in the file - the {parsed['count']} items add up to {_money(total)}; nothing to check them against.")
    if abs(parsed["sum"] - grand) > 0.01:
        raise HTTPException(400, f"The items add up to {_money(parsed['sum'])}, the file's GRAND TOTAL is {_money(grand)} - "
                                 f"a difference of {_money(parsed['sum'] - grand)}. Nothing was imported; check the file.")
    if cov.get("total") is not None and abs(cov["total"] - grand) > 0.01:
        raise HTTPException(400, f"The cover says {_money(cov['total'])}, the BOQ's GRAND TOTAL is {_money(grand)} - a difference of "
                                 f"{_money(grand - cov['total'])}. Nothing was imported; check the file.")
    model = EB._bill_model(fmt, inputs)
    t = amend_table(model, sheet)
    if not t:
        raise HTTPException(400, "This bill has no Amendment Log (variations) sheet with lines - upload a bill format that has one.")
    sh = t["sheet"]
    groups = _items(parsed, vo)
    state = "approved" if v.status in BILLABLE else ("absorbed" if v.status == "Absorbed" else "awaiting")
    metas = _metas(inputs, sh)
    old = next((m for m in metas if m["vo"] == vo), None)
    diff = None
    if old:
        new_lines = {ln["ref"]: ln for g in groups for ln in g["lines"]}
        vals = BE.calculate(model, inputs).get(sh, {})
        s = next(x for x in model["sheets"] if x["name"] == sh)
        where = _rows_of(model, vals, s, t, old) or {"lines": {}}
        cols = _cols(s, t)
        changed, claimed = [], []
        for ref, ln in new_lines.items():
            r = where["lines"].get(ref)
            if r is None:
                continue
            was = old["lines"].get(ref) or {}
            what = []
            if _txt(vals.get(f"{r},{t['desc_c']}")) != ln["desc"].strip():
                what.append("description")
            for k, c in (("qty", cols.get("qty")), ("rate", cols.get("rate"))):
                ov = vals.get(f"{r},{c}") if c else None
                if (isinstance(ov, (int, float)) or ln[k] is not None) and abs((ov or 0) - (ln[k] or 0)) > 1e-9:
                    what.append(f"{k} {ov if ov is not None else '-'} -> {ln[k] if ln[k] is not None else '-'}")
            if abs((was.get("amount") or 0) - (ln["amount"] or 0)) > 0.005 or bool(was.get("absorbed")) != ln["absorbed"] or was.get("omitted"):
                what.append(f"amount {_money(was.get('amount') or 0)} -> {_money(ln['amount'] or 0)}")
            if what:
                pv = vals.get(f"{r},{t['prev_c']}")
                changed.append({"ref": ref, "what": ", ".join(what)})
                if isinstance(pv, (int, float)) and pv and any(w.startswith("amount") for w in what):
                    claimed.append(f"{ref}: {pv * 100:g}% already claimed - its previous amount moves with the new amount")
        added = [ref for ref in new_lines if ref not in old["lines"]]
        gone = [ref for ref in old["lines"] if ref not in new_lines and not old["lines"][ref].get("omitted")]
        for ref in gone:                                  # a line billed before that the new revision drops
            r = where["lines"].get(ref)
            pv_ = vals.get(f"{r},{t['prev_c']}") if r else None
            if isinstance(pv_, (int, float)) and pv_:
                amt = (old["lines"][ref].get("amount") or 0) * pv_
                claimed.append(f"{ref} was claimed {pv_ * 100:g}% ({_money(amt)}) in earlier bills - omitting it takes {_money(amt)} back on this bill")
        diff = {"changed": changed, "added": added, "omitted": gone, "same": len(new_lines) - len(changed) - len(added)}
        if old.get("state") == "approved" and state != "approved":
            billed = [ref for ref, r in where["lines"].items() if isinstance(vals.get(f"{r},{t['prev_c']}"), (int, float)) and vals.get(f"{r},{t['prev_c']}")]
            if billed:
                raise HTTPException(400, f"VO-{vo:02d} was billed as approved ({len(billed)} lines claimed in earlier bills), but {v.ref} now says "
                                         f"{v.status} in the register - set it back to Approved before importing this revision. Nothing was imported.")
        warns += claimed
        if not (changed or added or gone) and state == old.get("state"):
            warns.append(f"VO-{vo:02d} is already on this bill exactly as in this file - nothing would change.")
    reg = []
    absorbed = round(sum((1 if ln["qty"] is None else ln["qty"]) * (ln["rate"] or 0) for g in groups for ln in g["lines"] if ln["absorbed"]), 2)
    if state == "awaiting" and abs((v.submitted_amount or 0) - grand) > 0.005:
        reg.append({"field": "submitted_amount", "label": "Submitted", "from": v.submitted_amount or 0, "to": round(grand, 2)})
    if state != "absorbed" and abs((v.absorbed_amount or 0) - absorbed) > 0.005:
        reg.append({"field": "absorbed_amount", "label": "Absorbed", "from": v.absorbed_amount or 0, "to": absorbed})
    if state == "approved" and v.approved_amount and abs(v.approved_amount - grand) > 0.01:
        raise HTTPException(400, f"{v.ref} is approved at {_money(v.approved_amount)} in the register, the file comes to {_money(grand)} - "
                                 "import the approved revision of the file, or correct the register first. Nothing was imported.")
    if reg:
        warns.append("Undo puts the bill back; the register figures below stay as changed (correct them under Variations if needed).")
    head = f"VO-{vo:02d} – {(cov.get('subject') or v.title or '').strip().upper()}" + (f" ({cov['ref']})" if cov.get("ref") else "")
    return {"sheet": sh, "vo": vo, "head": head, "var_id": v.id, "var_ref": v.ref, "var_status": v.status, "state": state,
            "file": filename, "cover": {**cov, "date": _ddmmyyyy(cov.get("date"))}, "groups": groups, "count": parsed["count"],
            "total": round(grand, 2), "sum": parsed["sum"], "absorbed": absorbed, "billable": round(grand, 2) if state == "approved" else 0.0,
            "mode": "revision" if old else "new", "diff": diff, "register": reg, "warnings": warns,
            "checks": [{"ok": True, "text": f"Project {code}" + (f" (reference {cov['ref']})" if cov.get("ref") else "")},
                       {"ok": True, "text": f"{parsed['count']} items add up to {_money(parsed['sum'])} = GRAND TOTAL {_money(grand)}"},
                       {"ok": True, "text": f"{v.ref} in the register: {v.status}" + ("" if state == "approved" else
                        " - the lines go in at 0.00, marked Awaiting approval, no % until it is approved" if state == "awaiting" else
                        " - every line at 0.00, marked Absorbed")}]}


# ---- putting a block in ----------------------------------------------------------------------------------------------
def _shift_all(inputs, sh, at, n, grow=False):
    """Typed cells after n rows are put in on `sh` before row `at`: that sheet's keys move down, formulas typed on
    every sheet follow (and with grow, a total ending just above takes the rows in)."""
    inputs.setdefault(sh, {})
    for osh, inp in list(inputs.items()):
        if osh.startswith("_") or not isinstance(inp, dict):
            continue
        if osh == sh:
            inp = BE.shift_inputs(inp, sh, at, n)
        else:
            inp = dict(inp)
            for k, v in list(inp.items()):
                if not k.startswith("_") and isinstance(v, str) and v.startswith("="):
                    inp[k] = "=" + BE.shift_formula(v[1:], osh, sh, at, n)
        if grow:
            for k, v in list(inp.items()):
                if not k.startswith("_") and isinstance(v, str) and v.startswith("="):
                    inp[k] = "=" + BE.grow_ranges(v[1:], osh, sh, at, n)
        inputs[osh] = inp
    return inputs


def _put_rows(inputs, sh, at, specs):
    """specs: [(like row, opts)], put in one under the other from `at`."""
    inputs = _shift_all(inputs, sh, at, len(specs), grow=any((o or {}).get("kind") == "line" for _, o in specs[:1]))
    inp = inputs[sh]
    for i, (like, opts) in enumerate(specs):
        inp.setdefault("_rows", []).append([at + i, 1, [like], opts])
    inputs[sh] = inp
    return inputs


def _retarget(f, sh_own, frm, to, a=None, b=None):
    """A TOTAL row's formula made for another block: SUM over the block's rows a:b, refs to row `frm` -> `to`."""
    if a is not None:
        f = re.sub(r"SUM\(\s*(\$?[A-Z]{1,3})\$?\d+\s*:\s*(\$?[A-Z]{1,3})\$?\d+\s*\)",
                   lambda m: f"SUM({m.group(1).replace('$', '')}{a}:{m.group(2).replace('$', '')}{b})", f, flags=re.I)

    def one(m):
        if m.group(1) and m.group(1).strip("'").replace("''", "'").lower() != sh_own.lower():
            return m.group(0)
        if int(m.group(5)) != frm:
            return m.group(0)
        return m.group(0)[:m.start(5) - m.start(0)] + str(to)
    return BE.REF_RE.sub(one, f)


def _head_col(vals, t, like):
    ic, dc = t.get("item_c"), t.get("desc_c")
    if ic and _txt(vals.get(f"{like},{ic}")) and not (dc and _txt(vals.get(f"{like},{dc}"))):
        return ic
    return dc or ic


def _letter(v):
    t = _txt(v)
    return t if re.fullmatch(r"[A-Z]", t) else None


def _link_summary(fmt, inputs, sh, total_r, above_total, label, vo):
    """One lettered line on the sheet that reads the blocks' TOTALs (APP A-Summary), after the line reading the block
    above, its figures linked to this block's TOTAL. Returns (inputs, where) - where None when no such sheet."""
    model = EB._bill_model(fmt, inputs)
    vals_all = BE.calculate(model, inputs)
    s_am = next(x for x in model["sheets"] if x["name"] == sh)
    t = amend_table(model, sh)
    totals = [r for r in range(t["head_row"] + 1, s_am["maxr"] + 1)
              if re.search(r"^\s*total\s*$", _row_words(vals_all.get(sh, {}), s_am, r, (t.get("amount_c") or 3) - 1).strip(), re.I)]
    pat = re.compile(r"(?:'%s'|%s)!\$?([A-Z]{1,3})\$?(\d+)" % (re.escape(sh.replace("'", "''")), re.escape(sh) if re.fullmatch(r"\w+", sh) else "(?!x)x"))
    best = None
    for s in model["sheets"]:
        if s["name"] == sh:
            continue
        typed = (inputs.get(s["name"]) or {})
        rows = {}
        for k in set(s["cells"]) | {k for k in typed if not k.startswith("_")}:
            f = typed.get(k) if k in typed else ("=" + s["cells"][k]["f"] if "f" in s["cells"][k] else None)
            if not isinstance(f, str) or not f.startswith("="):
                continue
            for m in pat.finditer(f):
                if t["head_row"] < int(m.group(2)) <= above_total:
                    r = int(k.split(",")[0])
                    rows.setdefault(r, set()).add(int(m.group(2)))
        if not any(refs & set(totals) for refs in rows.values()):
            continue                                      # a sheet that reads the blocks' TOTALs (the Summary) - not any cell
        # after the last line reading the blocks above (908 live: D reads 'Amendment Log'!F38, the line of its block)
        src = max(rows)
        if best is None or (above_total in rows.get(src, set()) and not best[2]):
            best = (s, src, above_total in rows.get(src, set()))
    if not best:
        return inputs, None
    s, src, _ = best
    osh = s["name"]
    vals = vals_all.get(osh, {})
    blank = all(_txt(vals.get(f"{src + 1},{c}")) == "" for c in range(1, s["maxc"] + 1))
    at = src + 1
    specs = ([(src + 1, {"vo": vo, "spacer": True})] if blank else []) + [(src, {"kind": "line", "last_c": s["maxc"], "zero": [], "vo": vo})]
    inputs = _shift_all(inputs, osh, at, len(specs), grow=True)
    inp = inputs[osh]
    for i, (like, opts) in enumerate(specs):
        inp.setdefault("_rows", []).append([at + i, 1, [like], opts])
    pos = at + len(specs) - 1
    typed_src = inp
    q = _q(sh)
    letter_c, desc_c = None, None
    for c in range(1, s["maxc"] + 1):
        k = f"{src},{c}"
        raw = typed_src.get(k) if k in typed_src else ((s["cells"].get(k) or {}).get("v") if "f" not in (s["cells"].get(k) or {}) else "=" + s["cells"][k]["f"])
        if isinstance(raw, str) and raw.startswith("="):
            m = pat.search(raw)
            if m:
                inp[f"{pos},{c}"] = f"={q}!{m.group(1)}{total_r}"
            continue
        if letter_c is None and _letter(vals.get(k)):
            letter_c = c
        elif desc_c is None and isinstance(vals.get(k), str) and len(vals.get(k).strip()) > 2:
            desc_c = c
    if desc_c:
        inp[f"{pos},{desc_c}"] = label
    if letter_c:
        n0 = ord(_letter(vals.get(f"{src},{letter_c}"))) + 1
        if n0 <= ord("Z"):
            inp[f"{pos},{letter_c}"] = chr(n0)
            # the lines after it move on by one letter (E -> F), up to the total
            for r in range(src + 1, s["maxr"] + 1):
                w = " ".join(_txt(vals.get(f"{r},{c}")) for c in range(1, s["maxc"] + 1))
                if re.search(r"\btotal\b", w, re.I):
                    break
                cur = _letter(vals.get(f"{r},{letter_c}"))
                if cur and ord(cur) >= n0 and ord(cur) < ord("Z"):
                    inp[f"{r + len(specs)},{letter_c}"] = chr(ord(cur) + 1)
    inputs[osh] = inp
    return inputs, (osh, pos)


def _write_line(put, r, t, cols, ln, state):
    cell = lambda c: f"{r},{c}"
    if t.get("item_c"):
        put[cell(t["item_c"])] = ln["ref"]
    if t.get("desc_c"):
        put[cell(t["desc_c"])] = ln["desc"]
    if t.get("unit_c") and ln.get("unit"):
        put[cell(t["unit_c"])] = ln["unit"]
    if cols.get("qty") and ln.get("qty") is not None:
        put[cell(cols["qty"])] = ln["qty"]
    if cols.get("rate") and ln.get("rate") is not None:
        put[cell(cols["rate"])] = ln["rate"]
    if t.get("amount_c"):
        put[cell(t["amount_c"])] = 0.0 if (state != "approved" or ln["absorbed"] or ln.get("omitted")) else float(ln["amount"] or 0)


def _line_meta(ln):
    return {"amount": ln["amount"] or 0.0, "absorbed": bool(ln["absorbed"]), "rate": ln.get("rate"), "qty": ln.get("qty")}


def insert_block(fmt, inputs, pv):
    """The VO's block put in at the end of the Amendment Log (in VO order), and its line on the Summary."""
    sh, vo = pv["sheet"], pv["vo"]
    model = EB._bill_model(fmt, inputs)
    s = next(x for x in model["sheets"] if x["name"] == sh)
    t = amend_table(model, sh)
    vals = BE.calculate(model, inputs).get(sh, {})
    cols = _cols(s, t)
    end = _end_of_table(model, vals, s, t)
    at = end + 1
    above_total = end
    later = []
    for m in _metas(inputs, sh):                      # a block of a higher VO already in: this one goes before it
        if m["vo"] > vo:
            w = _rows_of(model, vals, s, t, m)
            if w:
                later.append(w["head"])
    if later:
        at = min(later)
        above_total = at - 1
    hs = [h["r"] for h in EB._heads(model, s, t, vals, inputs, BE.added_rows(inputs, sh)) if h["r"] < at]
    lines = sorted(ln["r"] for ln in t["lines"] if ln["r"] < at) or sorted(ln["r"] for ln in t["lines"])
    if not lines:
        raise HTTPException(400, f"{sh} has no line to model the new lines on.")
    line_like = lines[-1]
    head_like = hs[-1] if hs else line_like
    is_tot = lambda r: r > t["head_row"] and re.search(r"\btotal\b", _row_words(vals, s, r, (t.get("amount_c") or 3) - 1), re.I)
    tot_like = (at - 1) if is_tot(at - 1) else (end if is_tot(end) else None)   # the TOTAL just above the new block
    zero = [c for c in (t["prev_c"], t.get("cur_c"), t["tot_c"]) if c]
    lopts = {"kind": "line", "last_c": t.get("last_c") or s["maxc"], "zero": zero, "vo": vo}
    specs, plan = [(head_like, {"kind": "head", "vo": vo})], [("head", pv["head"])]
    for g in pv["groups"]:
        specs.append((head_like, {"kind": "head", "vo": vo})); plan.append(("sub", g))
        for ln in g["lines"]:
            specs.append((line_like, dict(lopts))); plan.append(("line", ln))
    specs.append((tot_like or line_like, {"vo": vo, "total": True})); plan.append(("total", None))
    inputs = _put_rows(inputs, sh, at, specs)
    put = inputs[sh]
    hcol = _head_col(vals, t, head_like)
    heads = set(put.get("_heads") or [])
    first_line = last_line = None
    for i, (kind, x) in enumerate(plan):
        r = at + i
        if kind == "head":
            put[f"{r},{hcol}"] = x
            heads.add(r)
        elif kind == "sub":
            if x["ref"] and t.get("item_c") and t.get("desc_c") and hcol != t["item_c"]:
                put[f"{r},{t['item_c']}"] = x["ref"]
                put[f"{r},{t['desc_c']}"] = x["title"]
            else:
                put[f"{r},{hcol}"] = (x["ref"] + " " + x["title"]).strip()
            heads.add(r)
        elif kind == "line":
            _write_line(put, r, t, cols, x, pv["state"])
            first_line = first_line or r
            last_line = r
        else:
            T = r
            tc = t.get("desc_c") or t.get("item_c")
            if tot_like:
                txt_c = next((c for c in range(1, (t.get("amount_c") or 3)) if re.search(r"\btotal\b", _txt(vals.get(f"{tot_like},{c}")), re.I)), tc)
                put[f"{r},{txt_c}"] = "TOTAL"
                for c in range(1, (t.get("last_c") or s["maxc"]) + 1):
                    cl = s["cells"].get(f"{tot_like},{c}") or {}          # the format's cell: where it was before the rows went in
                    tot_now = tot_like + len(specs) if tot_like >= at else tot_like
                    typed = inputs[sh].get(f"{tot_now},{c}")              # a typed cell: already moved with the rows
                    if isinstance(typed, str) and typed.startswith("="):
                        f, frm = typed, tot_now
                    elif "f" in cl:
                        f, frm = "=" + cl["f"], tot_like
                    else:
                        continue
                    nf = "=" + _retarget(f[1:], sh, frm, r, first_line, last_line)
                    if "/" in nf:
                        nf = f"=IFERROR({nf[1:]},0)"        # 0 % of an amount still 0.00 (awaiting approval) - not #DIV/0!
                    put[f"{r},{c}"] = nf
            else:
                put[f"{r},{tc}"] = "TOTAL"
            ac = BE.get_column_letter(t["amount_c"])
            put[f"{r},{t['amount_c']}"] = f"=SUM({ac}{first_line}:{ac}{last_line})"
    put["_heads"] = sorted(heads)
    inputs[sh] = put
    label = re.sub(r"\s*\([^)]*\)\s*$", "", pv["head"])
    # the sheet's own GRAND TOTAL (=F9+F14+F17) takes the block's TOTAL in too
    n = len(specs)
    g_old = next((r for r in range(end + 1, s["maxr"] + 1) if re.search(r"grand\s*total|net\s*total", _row_words(vals, s, r, (t.get("amount_c") or 3) - 1), re.I)), None)
    grand_done, g_now = False, None
    if g_old is not None:
        g_now = g_old + n if g_old >= at else g_old
        for c in range(1, (t.get("last_c") or s["maxc"]) + 1):
            typed = inputs[sh].get(f"{g_now},{c}")
            cl = s["cells"].get(f"{g_old},{c}") or {}
            if isinstance(typed, str) and typed.startswith("="):
                f = typed[1:]
            elif "f" in cl:
                f = BE.shift_formula(cl["f"], sh, sh, at, n)
            else:
                continue
            if "/" in f or not re.search(r"\b%s\$?\d+" % BE.get_column_letter(c), f):
                continue                                  # a % (=J/F) works itself out; only the column's own amounts are added
            inputs[sh][f"{g_now},{c}"] = f"={f}+{BE.get_column_letter(c)}{T}"
            grand_done = True
    inputs, where = _link_summary(fmt, inputs, sh, T, above_total, label, vo)
    if not where and not grand_done:
        raise HTTPException(400, f"On this bill's format nothing reads the {sh}'s block totals (no summary line, no GRAND TOTAL) - "
                                 "the VO would not reach the cover or TOTAL DUE. Nothing was imported.")
    return inputs, where or (sh, g_now), at


def revise_block(fmt, inputs, pv, meta):
    """A new revision of a VO already on the bill: lines changed / added, those gone Omitted at 0.00, % kept."""
    sh, vo = pv["sheet"], pv["vo"]
    new = [(g, ln) for g in pv["groups"] for ln in g["lines"]]
    order = [ln["ref"] for _, ln in new]
    for i, (g, ln) in enumerate(new):
        model = EB._bill_model(fmt, inputs)
        s = next(x for x in model["sheets"] if x["name"] == sh)
        t = amend_table(model, sh)
        vals = BE.calculate(model, inputs).get(sh, {})
        cols = _cols(s, t)
        w = _rows_of(model, vals, s, t, meta)
        if not w or not w["total"]:
            raise HTTPException(400, f"VO-{vo:02d}'s block cannot be found on {sh} (its heading was changed?) - nothing was changed.")
        r = w["lines"].get(ln["ref"])
        if r is None:                                     # a new line: after the line before it in the file
            prev = next((w["lines"][x] for x in reversed(order[:i]) if x in w["lines"]), None)
            at = (prev + 1) if prev else (w["head"] + 1)
            like = prev or min(w["lines"].values() or [w["total"] - 1])
            zero = [c for c in (t["prev_c"], t.get("cur_c"), t["tot_c"]) if c]
            inputs = _put_rows(inputs, sh, at, [(like, {"kind": "line", "last_c": t.get("last_c") or s["maxc"], "zero": zero, "vo": vo})])
            if at == w["total"]:                          # put in just above the TOTAL: its SUM takes it in
                k = f"{at + 1},{t['amount_c']}"
                v = inputs[sh].get(k)
                if isinstance(v, str) and v.startswith("="):
                    inputs[sh][k] = "=" + BE.grow_ranges(v[1:], sh, sh, at, 1)
            r = at
            meta["lines"][ln["ref"]] = _line_meta(ln)
        put = inputs[sh]
        _write_line(put, r, t, cols, ln, pv["state"])
        meta["lines"][ln["ref"]] = _line_meta(ln)
    model = EB._bill_model(fmt, inputs)
    s = next(x for x in model["sheets"] if x["name"] == sh)
    t = amend_table(model, sh)
    vals = BE.calculate(model, inputs).get(sh, {})
    w = _rows_of(model, vals, s, t, meta)
    for ref in (pv["diff"] or {}).get("omitted") or []:
        r = w["lines"].get(ref)
        if r and t.get("amount_c"):
            inputs[sh][f"{r},{t['amount_c']}"] = 0.0
        meta["lines"][ref] = dict(meta["lines"].get(ref) or {}, omitted=True)
    if w["head"] and pv["head"] != meta["head"]:
        hcol = _head_col(vals, t, w["head"])
        inputs[sh][f"{w['head']},{hcol}"] = pv["head"]
    return inputs


def _save_meta(inputs, sh, meta):
    ms = [m for m in _metas(inputs, sh) if m["vo"] != meta["vo"]] + [meta]
    inputs.setdefault(sh, {})["_vos"] = sorted(ms, key=lambda m: m["vo"])
    return inputs


def check_block(fmt, inputs, pv, meta):
    """After the change: the block's lines are all there and its TOTAL is what it should be."""
    model = EB._bill_model(fmt, inputs)
    sh = pv["sheet"]
    s = next(x for x in model["sheets"] if x["name"] == sh)
    t = amend_table(model, sh)
    values = BE.calculate(model, inputs)
    vals = values.get(sh, {})
    w = _rows_of(model, vals, s, t, meta)
    if not w or not w["total"]:
        return "the block's heading or TOTAL row cannot be found after putting it in"
    live = [ref for ref, x in meta["lines"].items() if not x.get("omitted")]
    miss = [ref for ref in live if ref not in w["lines"]]
    if miss:
        return f"lines {', '.join(miss[:5])} missing after putting them in"
    as_lines = {ln["r"] for ln in t["lines"]}
    if any(r not in as_lines for r in w["lines"].values()):
        return "some of the new rows are not read as Work done lines"
    want = round(sum(x["amount"] for x in meta["lines"].values() if not x.get("absorbed") and not x.get("omitted")), 2) if meta["state"] == "approved" else 0.0
    got = vals.get(f"{w['total']},{t['amount_c']}")
    if not isinstance(got, (int, float)) or abs(got - want) > 0.01:
        return f"the block's TOTAL came to {got} instead of {_money(want)}"
    return None


def approve_refresh(db, b, fmt, inputs):
    """A bill being made is opened: a VO put in while awaiting approval that the register now says Approved (at the
    file's amount) gets its amounts; one now Absorbed / Rejected / Cancelled is marked so. Returns (inputs, notes)."""
    notes = []
    for sh, inp in list(inputs.items()):
        if sh.startswith("_") or not isinstance(inp, dict) or not inp.get("_vos"):
            continue
        for meta in _metas(inputs, sh):
            if meta.get("state") != "awaiting":
                continue
            v = db.get(E.EstVariation, meta.get("var_id") or 0)
            if not v or v.status not in BILLABLE | {"Absorbed"}:
                continue
            if v.status == "Approved":
                billable = round(sum(x["amount"] for x in meta["lines"].values() if not x.get("omitted")), 2)
                if v.approved_amount and abs(v.approved_amount - meta["total"]) > 0.01:
                    if meta.get("note") != "approved_other":
                        meta["note"] = "approved_other"
                        inputs = _save_meta(inputs, sh, meta)
                        notes.append(f"VO-{meta['vo']:02d} approved at {_money(v.approved_amount)}, the file came to {_money(meta['total'])} - import the approved revision")
                    continue
                model = EB._bill_model(fmt, inputs)
                s = next(x for x in model["sheets"] if x["name"] == sh)
                t = amend_table(model, sh)
                if not t:
                    continue
                vals = BE.calculate(model, inputs).get(sh, {})
                w = _rows_of(model, vals, s, t, meta)
                if not w:
                    continue
                for ref, r in w["lines"].items():
                    x = meta["lines"].get(ref) or {}
                    inputs[sh][f"{r},{t['amount_c']}"] = 0.0 if (x.get("absorbed") or x.get("omitted")) else float(x.get("amount") or 0)
                meta["state"] = "approved"
                meta.pop("note", None)
                notes.append(f"VO-{meta['vo']:02d} approved in the register - its {len(w['lines'])} lines now count ({_money(billable)})")
            else:
                meta["state"] = "absorbed"
                notes.append(f"VO-{meta['vo']:02d} absorbed in the register - its lines stay at 0.00")
            inputs = _save_meta(inputs, sh, meta)
    return inputs, notes


def flags(inputs, sh, lines, t):
    """Each line of an imported VO marked for the screen: {"state": approved|awaiting|absorbed|omitted, "vo"}; % locked
    while awaiting approval."""
    metas = _metas(inputs, sh)
    if not metas:
        return
    by = {}
    for m in metas:
        for ref, x in m["lines"].items():
            st = "omitted" if x.get("omitted") else ("absorbed" if x.get("absorbed") or m["state"] == "absorbed" else m["state"])
            by[ref] = {"vo": m["vo"], "state": st, "file_amount": x.get("amount")}
    for ln in lines:
        f = by.get(str(ln.get("item") or "").strip())
        if f:
            ln["vo"] = f
            if f["state"] in ("awaiting", "absorbed", "omitted"):
                ln["locked"] = True


def locked(model, inputs, sh, key):
    """A % / amount typed on a line of a VO still awaiting approval (or Absorbed / Omitted): refused."""
    metas = _metas(inputs, sh)
    if not metas:
        return None
    t = amend_table(model, sh)
    if not t or t["sheet"] != sh:
        return None
    r, c = (int(x) for x in key.split(","))
    if c not in {t["prev_c"], t.get("cur_c"), t["tot_c"], t.get("amount_c")}:
        return None
    ref = _txt((inputs.get(sh) or {}).get(f"{r},{t['item_c']}")) if t.get("item_c") else ""   # the Ref typed by the import
    for m in metas:
        x = m["lines"].get(ref)
        if x is None:
            continue
        if x.get("omitted"):
            return f"{ref} was omitted in the latest revision of VO-{m['vo']:02d} - nothing to claim on it."
        if x.get("absorbed") or m["state"] == "absorbed":
            return f"{ref} is absorbed (0.00) - nothing to claim on it."
        if m["state"] == "awaiting":
            return f"VO-{m['vo']:02d} is awaiting approval - no % on its lines until the register says Approved."
    return None


# ---- the screens' calls -------------------------------------------------------------------------------------------
def _bill_for_change(db, bid, user):
    b = EB._get(db, EB.EstBill, bid)
    if b.status not in EB.OPEN_STATUS:
        raise HTTPException(400, "Variations go in on a bill still being made (Draft) - this one is " + (b.status or "") + ".")
    EB._guard(b, user)
    return b


@router.get("/store/est/ipa/bill/{bid}/vo/options")
def vo_options(bid: int, db: Session = Depends(get_db), user: models.User = E.VIEW):
    """The project's own variations (the register) to pick from, and which are on this bill already."""
    b = EB._get(db, EB.EstBill, bid)
    fmt = EB._get(db, EB.EstBillFormat, b.format_id)
    inputs = EB._inputs(b)
    model = EB._bill_model(fmt, inputs)
    t = amend_table(model)
    on = {m["var_id"]: m for m in (_metas(inputs, t["sheet"]) if t else [])}
    vs = db.query(E.EstVariation).filter(E.EstVariation.project_id == b.project_id).order_by(E.EstVariation.seq).all()
    return {"sheet": t["sheet"] if t else None,
            "variations": [{"id": v.id, "ref": v.ref, "title": v.title, "status": v.status, "submitted": v.submitted_amount or 0,
                            "approved": v.approved_amount or 0, "on_bill": bool(on.get(v.id)),
                            "rev": (on.get(v.id) or {}).get("file", ""), "allowed": v.status not in REFUSED and v.kind != "Coordination"}
                           for v in vs]}


@router.post("/store/est/ipa/bill/{bid}/vo/read")
async def vo_read(bid: int, var_id: int = Form(...), file: UploadFile = File(...), sheet: str = Form(""),
                  db: Session = Depends(get_db), user: models.User = E.VIEW):
    """The VO file read and checked - nothing saved. Gives the preview and a token for Confirm."""
    b = _bill_for_change(db, bid, user)
    fmt = EB._get(db, EB.EstBillFormat, b.format_id)
    data = await file.read()
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(400, "That file is too big for a VO (over 8 MB) - save it without pictures and try again.")
    from starlette.concurrency import run_in_threadpool      # not on the server's main loop: others keep working
    pv = await run_in_threadpool(read, db, b, fmt, EB._inputs(b), data, file.filename or "", var_id, sheet)
    now = time.time()
    for k in [k for k, x in _TOKENS.items() if now - x["at"] > 1800]:
        _TOKENS.pop(k, None)
    while len(_TOKENS) > 30:
        _TOKENS.pop(next(iter(_TOKENS)))
    tok = secrets.token_urlsafe(16)
    _TOKENS[tok] = {"at": now, "bid": bid, "user": user.id, "pv": pv, "inputs_was": b.inputs}
    return {**pv, "token": tok}


@router.post("/store/est/ipa/bill/{bid}/vo/import")
def vo_import(bid: int, payload: dict = Body(...), db: Session = Depends(get_db), user: models.User = E.VIEW):
    """Confirm: the VO read before goes on the bill as shown - one undo step, one line in the activity log."""
    hit = _TOKENS.get(str(payload.get("token") or ""))
    if not hit or hit["bid"] != bid or hit["user"] != user.id:
        raise HTTPException(400, "Read the file again - the preview has expired.")
    b = _bill_for_change(db, bid, user)
    if b.inputs != hit["inputs_was"]:
        raise HTTPException(409, "The bill was changed since the file was read - read the file again.")
    pv = hit["pv"]
    fmt = EB._get(db, EB.EstBillFormat, b.format_id)
    out, model, values, inputs, where, old = apply(db, b, fmt, pv, user.id, user.full_name or user.username)
    _TOKENS.pop(str(payload.get("token")), None)
    users = {u.id: (u.full_name or u.username) for u in db.query(models.User).all()}
    out = EB._bill_out(b, fmt, model, values, inputs, users, EB._sig_store(db))
    out["vo_done"] = {"vo": pv["vo"], "lines": pv["count"], "total": pv["total"], "summary": bool(where) or bool(old), "mode": "revision" if old else "new"}
    return out


def apply(db, b, fmt, pv, user_id, by):
    """The VO read before put on the bill as shown: one undo step, one line in the activity log, register figures."""
    bid = b.id
    inputs = EB._inputs(b)
    sh, vo = pv["sheet"], pv["vo"]
    old = next((m for m in _metas(inputs, sh) if m["vo"] == vo), None)
    EB._why(f"VO-{vo:02d} {'revised' if old else 'imported'} ({pv['count']} lines)", "work", sh)
    when = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=4)))      # Dubai
    meta = {"vo": vo, "var_id": pv["var_id"], "ref": pv["cover"].get("ref") or "", "head": pv["head"], "file": pv["file"][:120],
            "state": pv["state"], "total": pv["total"], "count": pv["count"], "absorbed": pv["absorbed"],
            "by": by, "on": when.strftime("%d/%m/%Y %H:%M"),
            "subs": [((g["ref"] + " " + g["title"]).strip() if not (g["ref"]) else g["ref"]) for g in pv["groups"]],
            "lines": {ln["ref"]: _line_meta(ln) for g in pv["groups"] for ln in g["lines"]}}
    where = None
    try:
        if old:
            meta["lines"] = {**{k: dict(v, omitted=True) for k, v in old["lines"].items()}, **meta["lines"]}
            keep_head = old["head"]
            m2 = dict(meta, head=keep_head)
            inputs = revise_block(fmt, inputs, pv, m2)
            meta["lines"] = m2["lines"]
        else:
            inputs, where, _at = insert_block(fmt, inputs, pv)
    except HTTPException:
        raise
    except Exception:
        import logging
        logging.getLogger("est_bills").exception("bill %s: VO import", bid)
        raise HTTPException(400, "The VO could not be put on this bill - nothing was changed.")
    inputs = _save_meta(inputs, sh, meta)
    bad = check_block(fmt, inputs, pv, meta)
    if bad:
        db.rollback()
        raise HTTPException(400, f"Not imported - {bad}. Nothing was changed.")
    v = db.get(E.EstVariation, pv["var_id"])
    reg_done = []
    for x in pv["register"]:
        setattr(v, x["field"], x["to"])
        reg_done.append(f"{x['label']} {_money(x['from'])} -> {_money(x['to'])}")
    model = EB._bill_model(fmt, inputs)
    inputs, values = EB._calc(model, inputs)
    b.inputs = json.dumps(inputs); b.updated_by = user_id or b.updated_by
    EB._save_totals(b, model, values)
    db.commit()
    p = db.get(E.EstProject, b.project_id)
    E.M.log_action(db, user_id, "est_bill_vo",
                   f"project {p.code if p else b.project_id}, bill #{bid} {b.label}: VO-{vo:02d} {'revised' if old else 'imported'} "
                   f"into {sh} from {pv['file']} - {pv['count']} lines, total {_money(pv['total'])} ({pv['state']})"
                   + (f"; register {', '.join(reg_done)}" if reg_done else "") + f" - {meta['by']} {meta['on']}")
    return None, model, values, inputs, where, old
