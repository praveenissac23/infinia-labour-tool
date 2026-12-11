"""Submitted this month and Outstanding (11/12/2026) - ONE working for the All projects dashboard, each project's
"Contracts with the client" and the exports, so the figures always agree.

Every bill submitted to the client, per contract, comes from the bills themselves - the QS types nothing new:
  * the latest bill of the contract (any status) has the Payments received table: each earlier bill with a
    "Date of IPA Submission" is a submitted bill; Received on = a date -> Received, Pending (or empty) -> Pending;
  * a bill made in the app counts with its own "Total Amount due for Payment" (est_bills.total_due);
  * a bill from before the app has no amount due in the app: the amount on its line + 5% VAT;
  * a bill of the app not (yet) in a later bill's table counts once Approved, Submitted, Certified or Paid
    (owner 11/12/2026) - submitted on its issue date until the next bill has its own date; Paid = Received.
Outstanding = the amount due of the bills still Pending (a bill marked Received counts nothing, owner 11/12/2026) -
from the submitted bills only, never the contract value."""
import re
from datetime import date, datetime, timedelta

COUNTED = ("Approved", "Submitted", "Certified", "Paid")
VAT = 1.05
_ROWS = {}                      # (bill, format, what is typed) -> the Payments received rows, raw: read again only when it changes


def r2(x):
    return round((x or 0) + 0.0, 2)


def _date(v):
    """A date typed in the table: an Excel day number, 2026-12-04, 04/12/2026, 04.12.2026, 18-Jan-2025 (the first
    date of "27-Sep-2025 & 21-Oct-2025"). None when there is no date."""
    if v in (None, "") or isinstance(v, bool):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)):
        return date(1899, 12, 30) + timedelta(days=int(v)) if 20000 < v < 80000 else None
    s = str(v).strip()
    try:
        f = float(s)
        return _date(f)
    except ValueError:
        pass
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    m = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{2,4})", s)
    if m:
        y = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
        try:
            return date(y, int(m[2]), int(m[1]))
        except ValueError:
            return None
    m = re.search(r"(\d{1,2})[- ]([A-Za-z]{3})[A-Za-z]*[- ,]+(\d{4})", s)
    if m:
        try:
            return datetime.strptime(f"{m[1]} {m[2][:3].title()} {m[3]}", "%d %b %Y").date()
        except ValueError:
            return None
    return None


def _num(v):
    """A number, or a sum typed as a formula of numbers only (=(989148-280)/1.05). None otherwise. Worked out by
    walking the sum - numbers, + - * / and a leading minus only (no eval, no powers: 9**9**9 cannot freeze it)."""
    import ast
    import operator as op
    if isinstance(v, bool) or v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().lstrip("=").replace(",", "")
    if not s or len(s) > 200:
        return None
    ops = {ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul, ast.Div: op.truediv}

    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return float(n.value)
        if isinstance(n, ast.BinOp) and type(n.op) in ops:
            return ops[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd)):
            return -ev(n.operand) if isinstance(n.op, ast.USub) else ev(n.operand)
        raise ValueError
    try:
        return ev(ast.parse(s, mode="eval").body)
    except Exception:
        return None


def label_no(label):
    """A bill's own label: "9-R1" -> 9, "10" -> 10, "IPA 07" -> 7."""
    import est_bills_engine as BE
    s = BE.strip_rev(str(label or "").strip())
    m = re.match(r"^\s*(\d+)", s) or BE.bill_num_match(s)
    return int(m.group(1) if m.re.groups else m.group(0)) if m else None


def bill_no(text):
    """The bill a Payments received line names, the engine's own way: "IPA 08", "IPC-05", "IPA/07", "Payment
    Certificate No.10" (revision taken off: "IPA 08-R1" -> 8). Not a bill: "10% Advance Payment", "Advance
    Payment", "Payment received for Mobilization" -> None."""
    import est_bills_engine as BE
    s = str(text or "").strip()
    if not re.search(r"[A-Za-z]", s) or not re.search(r"(payment|ipa|ipc|\bpa\b|bill|certificate|application)", s, re.I):
        return None
    t = BE.strip_rev(s)
    m = BE.bill_num_match(t)
    if not m or re.match(r"\s*%", t[m.end():]):
        return None
    return int(m.group(0))


def _pay_rows(db, bill):
    """The Payments received rows of a bill, raw as typed: [(bill no, desc, submitted, received, amount, pending)]."""
    import est_bills as EB
    import est_bills_engine as BE
    import hashlib
    key = (bill.id, bill.format_id, hashlib.md5((bill.inputs or "").encode()).hexdigest())   # what is typed, not a time to the second
    if key in _ROWS:
        return _ROWS[key]
    out = []
    try:
        fmt = db.get(EB.EstBillFormat, bill.format_id)
        inputs = EB._inputs(bill)
        model = EB._bill_model(fmt, inputs)
        pend = BE.pending_rows(model, inputs)
        values = None
        for p in (model.get("map") or {}).get("payments", []):
            sh, cols = p["sheet"], p["cols"]
            s = next((x for x in model["sheets"] if x["name"] == sh), None)
            if not s or "submitted" not in cols:
                continue
            inp = inputs.get(sh) or {}

            def raw(r, k):
                c = cols.get(k)
                if not c:
                    return None
                key_ = f"{r},{c}"
                if key_ in inp:
                    return inp[key_]
                cell = s["cells"].get(key_) or {}
                return cell.get("v") if "v" in cell else (("=" + cell["f"]) if "f" in cell else None)
            for r in range(p["head_row"] + 1, p["total_row"]):
                desc = raw(r, "desc")
                amt = raw(r, "amount")
                if isinstance(amt, str) and amt.startswith("=") and _num(amt) is None and cols.get("amount"):
                    if values is None:                  # a formula of cells (=SUM(F20:F22), ='APP A'!C56): its figure
                        values = BE.calculate(model, inputs)
                    v = (values.get(sh) or {}).get(f"{r},{cols['amount']}")
                    amt = v if isinstance(v, (int, float)) else amt
                out.append((bill_no(desc), str(desc or "").strip(), raw(r, "submitted"), raw(r, "received"), amt,
                            r in pend.get(sh, [])))
            break                                       # the first previous-payments table is the bill's
    except Exception:
        return []                                       # not kept: read again next time
    _ROWS[key] = out
    if len(_ROWS) > 300:
        _ROWS.pop(next(iter(_ROWS)))
    return out


def forget_format(fid):
    """A format read again or replaced: its bills' rows are read afresh."""
    for k in [k for k in _ROWS if k[1] == fid]:
        _ROWS.pop(k, None)


def _ref(b_label, n):
    return f"IPA {b_label}" if b_label else f"IPA {n:02d}"


def ledger(db, project_id, bills=None):
    """Every bill submitted to the client of one project: [{contract_id, bill_id, ref, submitted (ISO), status
    ("Received" / "Pending"), due, owed}] - owed is what is still to come in (the amount due while Pending)."""
    import est_bills as EB
    if bills is None:
        bills = db.query(EB.EstBill).filter(EB.EstBill.project_id == project_id).all()
    out = []
    for cid in sorted({b.contract_id for b in bills}, key=lambda x: x or 0):
        kb = sorted([b for b in bills if b.contract_id == cid], key=lambda b: (b.seq or 0, b.id))
        latest = kb[-1]
        by_no = {}
        for b in kb:                                    # a revision (8-R1) stands for its bill - the latest one that
            n = label_no(b.label)                       # counts; a revision still in Draft does not hide the bill
            n = n if n is not None else b.seq
            if b.status in COUNTED or n not in by_no or by_no[n].status not in COUNTED:
                by_no[n] = b
        used = set()
        lines = {}
        for x in _pay_rows(db, latest):                 # one line per bill: "IPA 08" then "IPA 08-R1" -> the revision
            if x[0] is not None:
                lines[x[0]] = x
        for n, desc, sub, rec, amt, pend in lines.values():
            if sub in (None, "") or (isinstance(sub, str) and sub.strip() in ("-", "")):
                continue                                # not submitted (or not a bill: advance, mobilisation)
            d = _date(sub)
            b = by_no.get(n)
            if b is not None and (b.id == latest.id or b.status not in COUNTED):
                continue                                # still a Draft / Returned / Awaiting approval: not submitted
            a = _num(amt)
            if b is not None and b.status == "Paid":
                pending = False
            elif pend:
                pending = True
            elif rec in (None, "") or (isinstance(rec, str) and not rec.strip()):
                pending = not (isinstance(amt, str) and amt.strip() and a is None)   # "Paid against Bill IPA03"
            else:
                pending = False
            if b is not None:
                due, ref = r2(b.total_due), _ref(b.label, n)
                used.add(b.id)
            else:
                due, ref = r2(a * VAT) if a is not None else 0.0, f"IPA {n:02d}"
            out.append({"contract_id": cid, "bill_id": b.id if b is not None else None, "ref": ref,
                        "submitted": d.isoformat() if d else None, "status": "Pending" if pending else "Received",
                        "due": due, "owed": due if pending else 0.0, "latest_id": latest.id})
        for b in kb:                                    # bills of the app no later bill lists yet (the latest one)
            n = label_no(b.label)
            if b.id in used or b.status not in COUNTED or by_no.get(n if n is not None else b.seq) is not b:
                continue
            d = b.issue_date or (b.created_at.date() if b.created_at else None)
            due = r2(b.total_due)
            paid = b.status == "Paid"
            out.append({"contract_id": cid, "bill_id": b.id, "ref": _ref(b.label, n or b.seq),
                        "submitted": d.isoformat() if d else None, "status": "Received" if paid else "Pending",
                        "due": due, "owed": 0.0 if paid else due, "latest_id": latest.id})
    out.sort(key=lambda e: (e["submitted"] or "", e["ref"]))
    return out


def month_of(month):
    """"2026-12" (or "" -> this month in Dubai)."""
    if month and re.match(r"^\d{4}-\d{2}$", month):
        return month
    return (datetime.utcnow() + timedelta(hours=4)).strftime("%Y-%m")


def figures(entries, month):
    """Submitted this month (with the bills' references) and Outstanding, with its breakdown by bill."""
    month = month_of(month)
    sub = [e for e in entries if (e["submitted"] or "")[:7] == month]
    dmy = lambda iso: f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso else ""
    note = (f"{sub[0]['ref']} · {dmy(sub[0]['submitted'])}" if len(sub) == 1 else f"{len(sub)} bills") if sub else ""
    return {"month": month,
            "submitted_month": r2(sum(e["due"] for e in sub)) if sub else None,
            "submitted_note": note,
            "submitted_bills": [{"ref": e["ref"], "submitted": e["submitted"], "due": e["due"]} for e in sub],
            "outstanding": r2(sum(e["owed"] for e in entries)) if entries else None,
            "owed_rows": [{"ref": e["ref"], "submitted": e["submitted"], "status": e["status"], "amount": e["owed"],
                           "bill_id": e["bill_id"], "latest_id": e["latest_id"]} for e in entries]}


def by_contract(entries, month):
    """{contract_id: figures} - the project's own total is figures(entries) (the sum of these)."""
    out = {}
    for cid in {e["contract_id"] for e in entries}:
        out[cid] = figures([e for e in entries if e["contract_id"] == cid], month)
    return out
