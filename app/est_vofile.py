"""Reads one variation's own Excel file (VO / VOR) for the Amendment Log of a bill (04/12/2026).

The VOR cover sheet gives the heading: VO no., reference (IC/908/VOR-03/26), date, subject, total cost (excl. VAT)
and the extension of time. Each BOQ sheet (VO-03 ...) gives the items - only the columns the client sees: Sl. No. |
Item Description | Qty | Unit | Rate | Amount. The working columns right of Amount (cost, factor, analysis) and the
sheets the QS works in (SD load summary, MS measurement / rate analysis) are never read. Amounts are the sheet's own
worked-out figures, at full precision; an item whose Amount says "Absorbed" is 0.00, its rate kept. The GRAND TOTAL
is not a line: it checks the reading. Nothing is saved here."""
import datetime as _dt
import io
import re

import openpyxl

INTERNAL = re.compile(r"^\s*(sd|ms|load\s*summary|measurement|rate\s*analysis|analysis|working|calc)", re.I)
HEAD = {"sl": re.compile(r"^(sl\.?\s*(no\.?)?|s\.?\s*no\.?|item\s*no\.?|no\.?|ref\.?)$", re.I),
        "desc": re.compile(r"^(item\s*)?description", re.I), "qty": re.compile(r"^(qty|quantity)\.?$", re.I),
        "unit": re.compile(r"^units?\.?$", re.I), "rate": re.compile(r"^(unit\s*)?rate", re.I),
        "amount": re.compile(r"^(total\s*)?amount", re.I)}


class VOError(Exception):
    pass


def _t(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _n(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace(",", "").replace("AED", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _date(v):
    if isinstance(v, _dt.datetime):
        return v.date()
    if isinstance(v, _dt.date):
        return v
    m = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})", _t(v))
    if m:
        d, mo, y = (int(x) for x in m.groups())
        try:
            return _dt.date(y + (2000 if y < 100 else 0), mo, d)
        except ValueError:
            return None
    return None


def _formula_value(ws_f, ws_v, r, c):
    """The worked-out value of a cell: Excel's own (kept in the file), else qty x rate for an Amount formula."""
    v = ws_v.cell(r, c).value
    if v is not None:
        return v
    return ws_f.cell(r, c).value


def _cover(ws):
    """The VOR cover: label cells and the value to their right (or under them)."""
    out = {}
    cells = {}
    for row in ws.iter_rows():
        for c in row:
            if c.value not in (None, ""):
                cells[(c.row, c.column)] = c.value

    def right_of(r, c):
        for cc in range(c + 1, c + 8):
            v = cells.get((r, cc))
            if v not in (None, "") and _t(v) not in (":", "-"):
                return v
        return cells.get((r + 1, c))

    for (r, c), v in sorted(cells.items()):
        t = _t(v).lower().rstrip(":").strip()
        if not t or len(t) > 60:
            continue
        key = None
        if re.fullmatch(r"(v\.?o\.?|variation|vor)\s*(no\.?|number|#)?", t):
            key = "vo_no"
        elif re.fullmatch(r"(our\s*)?ref(erence)?\.?\s*(no\.?)?", t):
            key = "ref"
        elif re.fullmatch(r"(date|dated)", t):
            key = "date"
        elif re.fullmatch(r"(subject|title|description of variation|re)", t):
            key = "subject"
        elif re.search(r"total\s*(cost|amount|value)|grand\s*total|variation\s*(cost|amount|value)", t) or re.fullmatch(r"(cost|amount|value)", t):
            key = "total"
        elif re.search(r"\beot\b|extension\s*of\s*time|time\s*(impact|extension)", t):
            key = "eot"
        elif re.fullmatch(r"(project|project\s*name)", t):
            key = "project"
        elif re.search(r"plot", t):
            key = "plot"
        if key and key not in out:
            v2 = right_of(r, c)
            if v2 not in (None, ""):
                out[key] = v2
        # "Ref: IC/908/VOR-03/26" in one cell
        m = re.search(r"\b([A-Z]{1,4}/\d{3,4}/VOR?-?\s*\d+[A-Z]?(?:/\d{2,4})?)", _t(v), re.I)
        if m and "ref" not in out:
            out["ref"] = m.group(1)
    res = {"vo_no": None, "ref": _t(out.get("ref")), "date": _date(out.get("date")), "subject": _t(out.get("subject")),
           "total": _n(out.get("total")), "eot": _t(out.get("eot")), "project": _t(out.get("project")), "plot": _t(out.get("plot"))}
    vo = _t(out.get("vo_no")) or res["ref"]
    m = re.search(r"VOR?\s*-?\s*0*(\d+)", vo, re.I) or re.search(r"0*(\d+)", vo)
    res["vo_no"] = int(m.group(1)) if m else None
    d = re.search(r"(\d+)\s*(calendar\s*)?days?", res["eot"], re.I)
    res["eot_days"] = int(d.group(1)) if d else (int(_n(out.get("eot"))) if _n(out.get("eot")) else None)
    return res


def _header(ws):
    """The row with the column headings and where each of Sl. No | Description | Qty | Unit | Rate | Amount is."""
    for r in range(1, min(ws.max_row, 40) + 1):
        cols = {}
        for c in range(1, min(ws.max_column, 30) + 1):
            t = re.sub(r"\s+", " ", _t(ws.cell(r, c).value).replace("\n", " ")).strip()
            t = re.sub(r"\(.*?\)", "", t).strip()
            for k, pat in HEAD.items():
                if k not in cols and t and pat.match(t):
                    cols[k] = c
                    break
        if "desc" in cols and "amount" in cols:
            return r, cols
    return None, None


def _boq_sheet(ws_f, ws_v):
    hr, cols = _header(ws_v)
    if not hr:
        return None
    title = ""
    label = re.compile(r"\b(bill\s*of\s*quantit|boq|project|client|ref|reference|date|plot|consultant|contractor)\b|variation\s+order\s+request", re.I)
    for r in range(hr - 1, 0, -1):                       # the sheet's own title above the headings ("ADDITIONAL WORKS")
        row = [_t(ws_v.cell(r, c).value) for c in range(1, cols["amount"] + 1)]
        if any(t and label.search(t) for t in row):
            continue                                      # "Client: | Mr. ..." - a label row, not the title
        for t in row:
            if t and len(t) < 100:
                title = title or t
        if title:
            break
    nxt = min([c for k, c in cols.items() if c > cols["desc"]] or [cols["desc"] + 1])
    d0 = min(cols["desc"], (cols["sl"] + 1) if cols.get("sl") and cols["sl"] < cols["desc"] else cols["desc"])
    dcols = list(range(d0, nxt))                          # Sl. No | Item Description over B:C (merged) - the text sits in B

    def desc_at(r):
        return "\n".join(x for x in (_t(ws_v.cell(r, c).value) for c in dcols) if x)
    groups = [{"title": title or ws_v.title, "lines": [], "sheet": ws_v.title}]
    grand = None
    last = None
    for r in range(hr + 1, ws_v.max_row + 1):
        g = lambda k: _formula_value(ws_f, ws_v, r, cols[k]) if k in cols else None
        sl, desc = _t(g("sl")), desc_at(r)
        qty, unit, rate, amt = g("qty"), _t(g("unit")), g("rate"), g("amount")
        if not (sl or desc or _t(amt) or _t(qty) or _t(rate)):
            continue
        low = desc.lower()
        if re.search(r"\bgrand\s*total\b", low) or (not desc and re.search(r"grand\s*total", sl, re.I)):
            grand = _n(amt)
            break
        if re.search(r"^(sub\s*-?\s*)?total\b|carried\s+(forward|to)|brought\s+forward", low):
            last = None
            continue
        absorbed = isinstance(amt, str) and re.search(r"absorb", amt, re.I)
        a = _n(amt)
        qn, rn = _n(qty), _n(rate)
        if a is None and not absorbed and qn is not None and rn is not None and isinstance(amt, str) and amt.startswith("="):
            a = qn * rn                                   # no figure kept in the file: Qty x Rate, as the sheet does
        is_item = a is not None or absorbed
        if not is_item:
            if not sl and last is not None and desc:
                last["desc"] += "\n" + desc               # the description goes on ("Location: Ground floor")
                continue
            if desc:                                      # a group heading ("15 Staff")
                groups.append({"title": desc, "sl": sl, "lines": [], "sheet": ws_v.title})
                last = None
            continue
        sub = bool(re.fullmatch(r"[a-zA-Z][.)]?|\(?[ivx]+\)?", sl)) and len(groups) > 1
        if not sub and sl and groups[-1].get("sl") and any(x["sub"] for x in groups[-1]["lines"]):
            # a numbered item after a group's a / b / c: back under the sheet's own heading
            groups.append({"title": groups[0]["title"], "lines": [], "sheet": ws_v.title})
        line = {"sl": sl.rstrip(".)").lstrip("("), "desc": desc, "qty": qn, "unit": unit, "rate": rn,
                "amount": 0.0 if absorbed else a, "absorbed": bool(absorbed), "sub": sub, "row": r}
        groups[-1]["lines"].append(line)
        last = line
    groups = [gp for gp in groups if gp["lines"]]
    return {"groups": groups, "grand": grand}


def read_vo(data, name=""):
    """-> {"cover": {...}, "groups": [{"title", "sl", "lines": [...]}], "grand", "count", "sum", "absorbed"}."""
    try:
        wb_v = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
        wb_f = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
    except Exception:
        raise VOError("That file cannot be read - upload the VO / VOR Excel file (.xlsx).")
    cover = None
    groups, grand = [], None
    boq_named = [ws.title for ws in wb_v.worksheets if ws.sheet_state == "visible" and re.match(r"\s*(v\.?o\.?r?\s*-?\s*\d|boq|bill\s*of\s*quant)", ws.title, re.I)]
    for ws in wb_v.worksheets:
        if INTERNAL.match(ws.title) or ws.sheet_state != "visible" or re.match(r"\s*(summary|abstract|collection)", ws.title, re.I):
            continue                                      # a summary of the BOQ would count every item twice
        if boq_named and ws.title not in boq_named and not re.search(r"\bVOR\b|VOR-?\d|cover", ws.title, re.I):
            continue                                      # the file names its BOQ sheets (VO-03): only those
        if re.search(r"\bVOR\b|VOR-?\d|cover", ws.title, re.I) and cover is None:
            cover = _cover(ws)
            continue
        got = _boq_sheet(wb_f[ws.title], ws)
        if got:
            groups += got["groups"]
            if got["grand"] is not None:
                grand = (grand or 0) + got["grand"]
    if not groups:
        raise VOError("No BOQ sheet found in that file (Sl. No | Item Description | Qty | Unit | Rate | Amount).")
    cover = cover or {"vo_no": None, "ref": "", "date": None, "subject": "", "total": None, "eot": "", "eot_days": None, "project": "", "plot": ""}
    if cover["vo_no"] is None:
        m = re.search(r"V(?:O|OR)?\s*-?\s*0*(\d+)", name or "", re.I) or next((re.search(r"VO-?\s*0*(\d+)", g["sheet"], re.I) for g in groups if re.search(r"VO-?\s*\d", g["sheet"], re.I)), None)
        cover["vo_no"] = int(m.group(1)) if m else None
    items = [ln for g in groups for ln in g["lines"]]
    return {"cover": cover, "groups": groups, "grand": grand, "count": len(items),
            "sum": round(sum(ln["amount"] or 0 for ln in items), 6),
            "absorbed": round(sum((1 if ln["qty"] is None else ln["qty"]) * (ln["rate"] or 0) for ln in items if ln["absorbed"]), 2)}


def project_of(ref):
    """The project no. in a VO reference: IC/908/VOR-03/26 -> "908"."""
    m = re.search(r"/(\d{3,4})/", ref or "")
    return m.group(1) if m else None
