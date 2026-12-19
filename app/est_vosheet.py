"""A variation moved out of a log sheet onto a sheet of its own (19/12/2026, 913 Bill 12: VO-05 from the Cost Proposal
Log onto "V05", a copy of V03).

What it does, with the bill's own tools so every step can be undone and the next bill keeps it:
  1. reads the variation's lines and sub-headings under its heading on the log sheet;
  2. takes them (and the heading) off the log sheet - their copies on the Summary go with them;
  3. adds the new sheet as a copy of the model sheet (logo, columns, fonts, borders, print set-up);
  4. puts the variation's lines and sub-headings in under the copy's first row, the model's own lines emptied and
     hidden, its title written, the discount emptied and the discount / grand total rows hidden - the Total row
     stays at the end (SUM of the lines);
  5. adds the variation under the model sheet's line on the Summary, linked to the new sheet's Total, and makes
     the Summary's REVISED CONTRACT VALUE take it in.
Nothing else changes: the bill's total due stays the same until % are typed on the new sheet."""
import json
import re

import est_bills as EB
import est_bills_engine as BE


def _state(db, b):
    fmt = db.get(EB.EstBillFormat, b.format_id)
    inp = EB._inputs(b)
    model = EB._bill_model(fmt, inp)
    inp, vals = EB._calc(model, inp)
    return fmt, model, inp, vals


def read_variation(model, inputs, vals, sheet, heading_re):
    """The heading row and [(row, kind, item, desc, amount, prev, total)] under it, up to the next heading of the
    same level (an item numbered like the heading's) or the end of the table."""
    s = next(x for x in model["sheets"] if x["name"] == sheet)
    t = EB._table(model, sheet)
    v = vals.get(sheet, {})
    heads = EB._heads(model, s, t, v, inputs, {})
    h = next((x for x in heads if re.search(heading_re, x["desc"] or "", re.I)), None)
    if not h:
        return None, []
    # the next heading that starts another variation / cost proposal (a roman item like the heading's) - or the end
    roman = re.compile(r"^[IVXLC]+$")
    nxt = min([x["r"] for x in heads if x["r"] > h["r"] and roman.match(str(x["item"] or "").strip())] + [10 ** 6])
    lines = {ln["r"]: ln for ln in t["lines"]}
    out = []
    for r in sorted(set([x["r"] for x in heads if h["r"] < x["r"] < nxt] + [r for r in lines if h["r"] < r < nxt])):
        if r in lines:
            ac = t["amount_c"]
            num = lambda c: v.get(f"{r},{c}") if isinstance(v.get(f"{r},{c}"), (int, float)) else None
            out.append({"r": r, "kind": "line", "item": BE.general(v.get(f"{r},{t['item_c']}")).strip() if t.get("item_c") else "",
                        "desc": str(v.get(f"{r},{t['desc_c']}") or "").strip(), "amount": num(ac),
                        "prev": num(t["prev_c"]) or 0, "total": num(t["tot_c"]) or 0})
        else:
            hh = next(x for x in heads if x["r"] == r)
            out.append({"r": r, "kind": "head", "item": hh["item"] or "", "desc": hh["desc"] or ""})
    return h, out


def move(db, b, user, *, log_sheet, heading_re, model_sheet, new_sheet, title, project_row_text=None, summary_head=None,
         summary_desc=None):
    """Steps 1-5 above. Returns a dict of what was done; raises ValueError (nothing to roll back here - the caller
    commits only when it is happy) when the bill is not as expected."""
    fmt, model, inp, vals = _state(db, b)
    if any(x["name"].lower() == new_sheet.lower() for x in model["sheets"]):
        raise ValueError(f"There is a sheet called {new_sheet} already.")
    h, rows = read_variation(model, inp, vals, log_sheet, heading_re)
    if not h or not rows:
        raise ValueError(f"No '{heading_re}' with lines under it on {log_sheet}.")
    if any(x["kind"] == "line" and (x["prev"] or x["total"]) for x in rows):
        raise ValueError("A line of the variation has a % already - move it by hand.")
    lines = [x for x in rows if x["kind"] == "line"]
    # 2) off the log sheet, bottom up (their Summary copies go too)
    for r in sorted([x["r"] for x in rows] + [h["r"]], reverse=True):
        EB.remove_line(b.id, {"sheet": log_sheet, "r": r, "page": "work"}, db, user)
    # 3) the copy of the model sheet
    EB.bill_pages(b.id, {"from": model_sheet, "name": new_sheet}, db, user)
    fmt, model, inp, vals = _state(db, b)
    t = EB._table(model, new_sheet)
    s = next(x for x in model["sheets"] if x["name"] == new_sheet)
    v = vals.get(new_sheet, {})
    dc, ac, ic = t["desc_c"], t["amount_c"], t.get("item_c") or 1
    old_lines = [ln["r"] for ln in t["lines"]]
    first = min(old_lines)
    words = lambda r: " ".join(str(v.get(f"{r},{c}") or "") for c in range(1, ac)).strip()
    tot_r = next(r for r in range(max(old_lines) + 1, s["maxr"] + 1) if re.match(r"^\s*total\b", words(r), re.I))
    disc_r = next((r for r in range(tot_r + 1, tot_r + 4) if re.search(r"discount", words(r), re.I)), None)
    grand_r = next((r for r in range(tot_r + 1, tot_r + 5) if re.search(r"grand\s*total", words(r), re.I)), None)
    start = t["start"]                                   # the first row under the column headings (V03: row 6)
    old_heads = [x["r"] for x in EB._heads(model, s, t, v, inp, {})]
    like_head = next((r for r in old_heads if r > start and r < first), None) or next((r for r in old_heads if r > start), None)
    # 4) the variation's rows put in under row `start` (inside the Total's SUM), each modelled on the copy's own
    after = start
    put_rows = []
    for x in rows:
        if x["kind"] == "line":
            # modelled on the line above it - the copy's first line for the first one (its row formulas and look)
            o = EB.add_line(b.id, {"sheet": new_sheet, "after": after, "kind": "line",
                                   "values": {"item": x["item"], "desc": x["desc"]}, "page": "work"}, db, user)
        else:
            # a sub-heading like the copy's own ("Blinding Works : C20": bold, underlined) - moved down by the rows put in
            o = EB.add_line(b.id, {"sheet": new_sheet, "after": after, "kind": "head",
                                   "like": (like_head + len(put_rows)) if like_head else None,
                                   "values": {"item": "", "desc": x["desc"]}, "page": "work"}, db, user)
        after = o["added_row"]
        put_rows.append((after, x))
    n = len(put_rows)
    fmt, model, inp, vals = _state(db, b)
    t = EB._table(model, new_sheet)
    put = inp.setdefault(new_sheet, {})
    shift = lambda r: r + n if r > start else r
    tot_r, disc_r, grand_r = shift(tot_r), disc_r and shift(disc_r), grand_r and shift(grand_r)
    for r, x in put_rows:
        if x["kind"] == "line":
            # Qty 1 | Item | LS | the amount, as typed on the log sheet (the copy's amount is qty x rate: typed over)
            put[f"{r},{ic}"] = int(x["item"]) if str(x["item"]).isdigit() else x["item"]
            put[f"{r},{ac - 3}"], put[f"{r},{ac - 2}"], put[f"{r},{ac - 1}"] = 1, "Item", "LS"
            put[f"{r},{ac}"] = float(x["amount"] or 0)
            put[f"{r},{t['prev_c']}"], put[f"{r},{t['tot_c']}"] = 0, 0
    # the model's own rows: emptied and hidden (row `start` - its heading - and every row below the new ones)
    gone = [start] + [shift(r) for r in range(start + 1, tot_r - n)]
    last_c = t.get("last_c") or s["maxc"]
    for r in gone:
        for c in range(1, last_c + 1):
            put[f"{r},{c}"] = ""
    hide = set(int(x) for x in put.get("_hide") or []) | set(gone)
    if disc_r:
        for c in range(ac, last_c + 1):
            put[f"{disc_r},{c}"] = ""
        hide.add(disc_r)
    if grand_r:
        hide.add(grand_r)
    put["_hide"] = sorted(hide)
    # its title, and the project row as asked
    for r in range(1, start):
        txt = str(BE.general(vals.get(new_sheet, {}).get(f"{r},1")) or "")
        if re.match(r"^\s*V\d+\s*:", txt) or re.match(re.escape(model_sheet) + r"\s*:", txt, re.I):
            put[f"{r},1"] = title
        elif project_row_text and txt.upper().startswith("PROJECT NAME"):
            put[f"{r},1"] = project_row_text
    b.inputs = json.dumps(inp)
    db.flush()
    # 5) the Summary: a heading and a line under the model sheet's, linked to the new sheet's Total
    fmt, model, inp, vals = _state(db, b)
    sm = next((x for x in model["sheets"] if x["name"].strip().lower() == "summary"), None)
    summary = None
    if sm:
        smv = vals.get(sm["name"], {})
        q = "'" + model_sheet + "'!"
        link_r = next((r for r in range(1, sm["maxr"] + 1)
                       if any(isinstance(cell.get("f"), str) and (q in cell["f"] or (model_sheet + "!") in cell["f"])
                              for k, cell in sm["cells"].items() if k.split(",")[0] == str(r))
                       or any(isinstance(vv, str) and vv.startswith("=") and (q in vv or (model_sheet + "!") in vv)
                              for k, vv in (inp.get(sm["name"]) or {}).items() if not k.startswith("_") and k.split(",")[0] == str(r))), None)
        if not link_r:
            raise ValueError(f"The Summary has no line linked to {model_sheet}.")
        head_r = link_r - 1
        EB.add_rows(b.id, {"sheet": sm["name"], "at": link_r + 1, "n": 2, "like": [head_r, link_r]}, db, user)
        fmt, model, inp, vals = _state(db, b)
        sm = next(x for x in model["sheets"] if x["name"] == sm["name"])
        smi = inp.setdefault(sm["name"], {})
        eff = lambda r, c: BE._eff(sm, smi, r, c)
        roman = str(BE.general(vals.get(sm["name"], {}).get(f"{head_r},1")) or "").strip()
        nr = _next_roman(roman)
        smi[f"{link_r + 1},1"], smi[f"{link_r + 1},2"] = nr or "", summary_head or ""
        smi[f"{link_r + 2},1"], smi[f"{link_r + 2},2"] = str(BE.general(vals.get(sm["name"], {}).get(f"{link_r},1")) or "A"), summary_desc or title
        for c in range(3, sm["maxc"] + 1):
            f = eff(link_r, c)
            if isinstance(f, str) and f.startswith("=") and (q in f or (model_sheet + "!") in f):
                m = re.search(r"!\$?([A-Z]{1,3})\$?(\d+)", f)
                smi[f"{link_r + 2},{c}"] = f"='{new_sheet}'!{m.group(1)}{tot_r}" if m else ""
            else:
                smi[f"{link_r + 2},{c}"] = ""
            smi[f"{link_r + 1},{c}"] = ""
        # REVISED CONTRACT VALUE (any SUM ending on the model sheet's line) takes the two new rows in
        for k, cell in list(sm["cells"].items()) + [(k, {"f": vv[1:]}) for k, vv in smi.items() if not k.startswith("_") and isinstance(vv, str) and vv.startswith("=")]:
            f = smi.get(k) if k in smi else ("=" + cell["f"] if cell.get("f") else None)
            if not isinstance(f, str):
                continue
            g = re.sub(r"(SUM\(\s*\$?[A-Z]{1,3}\$?\d+\s*:\s*\$?[A-Z]{1,3}\$?)(%d)(\s*\))" % link_r, lambda mm: mm.group(1) + str(link_r + 2) + mm.group(3), f)
            if g != f:
                smi[k] = g
        b.inputs = json.dumps(inp)
        db.flush()
        summary = {"line_row": link_r + 2}
        renumber_summary(db, b)
    fmt, model, inp, vals = _state(db, b)
    b.inputs = json.dumps(inp)
    EB._save_totals(b, model, vals)
    db.flush()
    return {"moved": len(lines), "heads": len(rows) - len(lines), "total_row": tot_r, "summary": summary}


_R = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def _next_roman(s):
    m = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    s = (s or "").strip().upper()
    if not s or any(ch not in m for ch in s):
        return ""
    n = 0
    for i, ch in enumerate(s):
        n += -m[ch] if i + 1 < len(s) and m[s[i + 1]] > m[ch] else m[ch]
    n += 1
    out = ""
    for v, t in _R:
        while n >= v:
            out += t; n -= v
    return out


ROMAN_RE = re.compile(r"^(?=[IVXLC]+$)C{0,3}(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")


def renumber_summary(db, b):
    """The Summary's sections numbered I, II, III ... again in order (a section taken off - VO-05 and its sub-headings
    copied there when they went on the Cost Proposal Log - leaves a gap otherwise). Returns [(row, was, now)]."""
    fmt, model, inp, vals = _state(db, b)
    sm = next((x for x in model["sheets"] if x["name"].strip().lower() == "summary"), None)
    if not sm:
        return []
    v = vals.get(sm["name"], {})
    rows = sorted(int(k.split(",")[0]) for k, x in v.items() if k.endswith(",1") and isinstance(x, str) and x.strip() and ROMAN_RE.match(x.strip()))
    smi = inp.setdefault(sm["name"], {})
    changed = []
    for n, r in enumerate(rows, 1):
        want = _roman(n)
        was = v.get(f"{r},1").strip()
        if was != want:
            smi[f"{r},1"] = want
            changed.append((r, was, want))
    if changed:
        b.inputs = json.dumps(inp)
        db.flush()
    return changed


def _roman(n):
    out = ""
    for v, t in _R:
        while n >= v:
            out += t; n -= v
    return out
