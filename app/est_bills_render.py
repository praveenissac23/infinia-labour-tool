"""Drawing a bill from its format model: the sheet as the consultant laid it out - column widths, row heights,
merged cells, borders, fills, fonts, number formats, the logo / stamps / signatures - on screen (sheet_html:
the same table for the editor and the preview) and as a PDF (render_pdf, reportlab).
"""
import base64
import datetime as _dt
import io
import os
import math
import re
from html import escape

from est_bills_engine import Err, general, EPOCH, remarks_cols, dmy_text, dmy_nf

EMU_PX = 9525.0


# ---------------------------------------------------------------------------------------------- number formats

def _sections(nf):
    out, cur, q = [], "", False
    for ch in nf:
        if ch == '"':
            q = not q
        if ch == ";" and not q:
            out.append(cur); cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


def _date_text(serial, fmt):
    try:
        d = EPOCH + _dt.timedelta(days=float(serial))
    except Exception:
        return general(serial)
    f = re.sub(r"\[[^\]]*\]", "", fmt)
    f = re.sub(r'"([^"]*)"', lambda m: "\x00" + m.group(1) + "\x01", f).replace("\\", "")
    out, i = "", 0
    names = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    lit = False
    after_h = False
    secs_total = round((float(serial) % 1) * 86400)
    hh, mi, ss = secs_total // 3600, (secs_total % 3600) // 60, secs_total % 60
    while i < len(f):
        ch = f[i]
        if ch == "\x00":
            lit = True; i += 1; continue
        if ch == "\x01":
            lit = False; i += 1; continue
        if lit:
            out += ch; i += 1; continue
        low = f[i:].lower()
        if low.startswith("hh") or low.startswith("h"):
            n = 2 if low.startswith("hh") else 1
            out += f"{hh:02d}" if n == 2 else f"{hh}"; i += n; after_h = True; continue
        if after_h and (low.startswith("mm") or low.startswith("m")):
            n = 2 if low.startswith("mm") else 1
            out += f"{mi:02d}" if n == 2 else f"{mi}"; i += n; after_h = False; continue
        if low.startswith("ss"):
            out += f"{ss:02d}"; i += 2; continue
        for tok, val in (("yyyy", f"{d.year}"), ("yy", f"{d.year % 100:02d}"), ("mmmm", names[d.month - 1]), ("mmm", names[d.month - 1][:3]),
                         ("mm", f"{d.month:02d}"), ("m", f"{d.month}"), ("dddd", days[d.weekday()]), ("ddd", days[d.weekday()][:3]),
                         ("dd", f"{d.day:02d}"), ("d", f"{d.day}")):
            if low.startswith(tok):
                out += val; i += len(tok); break
        else:
            if ch.lower() in "hs" or low.startswith("am/pm"):
                i += 1; continue
            out += ch; i += 1
    return out.strip()


_RAWNUM = re.compile(r"(?<![\w.\-/,])(-?\d{4,}\.\d+|-?\d+\.\d{3,}|(?<=AED )-?\d{4,}|(?<=AED)-?\d{4,}|(?<=Dhs )-?\d{4,})(?![\w.\-/,])")


def tidy_text(t):
    """Text a formula builds from figures (="= AED "&E14) shows them as Excel would print a raw number - 3589674.704.
    On screen and on the PDF they are shown as money: 3,589,674.70. The Excel file keeps the consultant's formula."""
    if not t:
        return t
    return _RAWNUM.sub(lambda m: f"{float(m.group(1)):,.2f}", t)


def _xl_round(x, nd):
    """Excel's rounding for display: to 15 significant digits first, then halves away from zero (Python's round()
    sends halves to the even number: 0.125 -> 0.12, 40.5 -> 40)."""
    from decimal import Decimal, ROUND_HALF_UP
    if x != x or x in (float("inf"), float("-inf")):
        return x
    d = Decimal(f"{x:.15g}").quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP)
    return float(d)


def fmt(v, nf="General"):
    """A value as Excel shows it with that number format."""
    if v is None:
        return ""
    if isinstance(v, Err):
        return v.code
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, str):
        v = dmy_text(v)                                  # dates written in text: DD/MM/YYYY
        secs = _sections(nf or "")
        if len(secs) >= 4 and "@" in secs[3]:
            return _literals(secs[3]).replace("@", v)
        return v
    v = float(v)
    nf = (nf or "General").strip()
    if nf in ("General", "@", ""):
        if v == int(v) and abs(v) < 1e11:
            return str(int(v))
        s = f"{v:.10g}"
        return s if "e" not in s else f"{v:.4E}"
    secs = _sections(nf)
    sec = secs[0]
    neg_own = False
    if v < 0 and len(secs) > 1 and secs[1].strip():
        sec, neg_own = secs[1], True
    elif v == 0 and len(secs) > 2 and secs[2].strip():
        sec = secs[2]
    body = re.sub(r"\[(Red|Black|Blue|Green|Color\d+|White|Yellow|Magenta|Cyan)\]", "", sec, flags=re.I)
    body = re.sub(r"\[\$([^\-\]]*)(?:-[^\]]*)?\]", lambda m: '"' + m.group(1) + '"', body)      # [$AED-409], [$AED] -> AED
    body = re.sub(r"\[[<>=][^\]]*\]", "", body)
    plain = re.sub(r'"[^"]*"', "", body)
    if re.search(r"[dmy]", plain.replace("General", ""), re.I) and not re.search(r"[0#?]", plain):
        return _date_text(v, body)
    x = abs(v) if (neg_own or v >= 0) else abs(v)
    pct = plain.count("%")
    x = x * (100 ** pct)
    m = re.search(r"[#0?,]*\.?[#0?]*(?:[eE][+-][0#]+)?", plain)
    num_pat = ""
    for mm in re.finditer(r"[#0?][#0?,]*(?:\.[#0?]*)?|\.[#0?]+", plain):
        num_pat = mm.group(0); break
    if not num_pat:
        txt = _literals(body)
        return ("-" if v < 0 and not neg_own else "") + txt
    dec = num_pat.split(".")[1] if "." in num_pat else ""
    nd = len(dec)
    mind = dec.count("0")
    comma = "," in num_pat.split(".")[0]
    # trailing commas scale by thousands
    tail = re.search(r"([#0?])(,+)(?:\.|$|[^#0?,])", num_pat + " ")
    if tail and not num_pat.split(".")[0].rstrip(",").count(","):
        pass
    xr = _xl_round(x, nd)                               # as Excel rounds: halves up (40.5% shows 41%, not 40%)
    s = f"{xr:,.{nd}f}" if comma else f"{xr:.{nd}f}"
    if nd > mind and "." in s:
        s = s.rstrip("0")
        if len(s.split(".")[1]) < mind:
            s += "0" * (mind - len(s.split(".")[1]))
        if s.endswith("."):
            s = s[:-1]
    int_pat = num_pat.split(".")[0].replace(",", "")
    if int_pat and not int_pat.count("0") and s.split(".")[0] in ("0", ""):
        # '#' / '?' places show nothing for a leading zero ("-"?? in accounting formats shows just the dash)
        s = s[1:] if s.startswith("0") and (nd and "." in s) else ("" if s == "0" else s)
    # put the number back among the format's literals
    i = body.find(num_pat) if num_pat in body else -1
    if i >= 0:
        pre, post = body[:i], body[i + len(num_pat):]
    else:
        pre, post = "", ""
    txt = _literals(pre) + s + _literals(post)
    if v < 0 and not neg_own and x != 0:
        txt = "-" + txt
    return txt


def num_look(v, nf):
    """How a number is laid out beyond its text: (lead, text, red) - an accounting format ("AED "* #,##0.00) puts its
    currency at the left of the cell and the figure at the right; [Red] colours a negative figure."""
    text = fmt(v, nf)
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return "", text, False
    secs = _sections(nf or "")
    sec = secs[0]
    if v < 0 and len(secs) > 1 and secs[1].strip():
        sec = secs[1]
    elif v == 0 and len(secs) > 2 and secs[2].strip():
        sec = secs[2]
    red = v < 0 and bool(re.search(r"\[red\]", sec, re.I))
    lead = ""
    q, star = False, -1
    for i, ch in enumerate(sec):
        if ch == '"':
            q = not q
        elif ch == "*" and not q:
            star = i; break
    if star > 0:
        lead = _literals(re.sub(r"\[[^\]]*\]", "", sec[:star])).strip()
        if lead and text.lstrip().startswith(lead):
            text = text.lstrip()[len(lead):].strip()
        else:
            lead = ""
    return lead, text, red


def dec_places(text):
    """Digits shown after the decimal point (1,318,577.14 -> 2; 45% -> 0)."""
    m = re.search(r"\.(\d+)", text or "")
    return len(m.group(1)) if m else 0


def dec_columns(s, styles, vals, inp):
    """Per column, the most decimals shown by its decimal-aligned figures."""
    out = {}
    for k, cell in s["cells"].items():
        st = styles[cell.get("s", 0)] if styles else {}
        if st.get("ha") != "dec":
            continue
        v = vals.get(k) if k in vals else (inp.get(k) if k in inp else cell.get("v"))
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            c = int(k.split(",")[1])
            out[c] = max(out.get(c, 0), dec_places(num_look(v, st.get("nf", "General"))[1]))
    return out


def dec_pad(text, most):
    """What a figure with fewer decimals than the column's most needs after it (blank, not zeros): '.00', '0'."""
    d = dec_places(text)
    if most <= d:
        return ""
    return ("." if d == 0 else "") + "0" * (most - d)


def _literals(t):
    """The fixed text of a format: quoted text, \\x, spaces for _x, no fills."""
    out, i = "", 0
    while i < len(t):
        ch = t[i]
        if ch == '"':
            j = t.find('"', i + 1); j = len(t) if j < 0 else j
            out += t[i + 1:j]; i = j + 1; continue
        if ch == "\\" and i + 1 < len(t):
            out += t[i + 1]; i += 2; continue
        if ch == "_" and i + 1 < len(t):
            out += " "; i += 2; continue
        if ch == "*" and i + 1 < len(t):
            i += 2; continue
        if ch == "%":
            out += "%"; i += 1; continue
        out += ch; i += 1
    return out


# ---------------------------------------------------------------------------------------------- geometry

def colpx(w):
    return 0 if not w else int(w * 7 + 5)


def rowpx(h):
    return int(round((h if h else 15) * 96 / 72))


def layout(s, area=None, shown=None, hide=None, grow=None):
    """Visible columns and rows of the area with their pixel sizes, and the merged blocks. shown: rows that are
    hidden in the format but filled in this month (a spare payments row) - they show; hide: rows this bill hides."""
    r1, c1, r2, c2 = area or s["print_area"]
    dcw, drh = s.get("dcw", 8.43), s.get("drh", 15.0)
    cols = [c for c in range(c1, c2 + 1) if colpx(s["colw"].get(str(c), s["colw"].get(c, dcw))) > 0]
    hidden = (set(s.get("hidden_rows") or []) | set(hide or ())) - set(shown or ())
    rows = [r for r in range(r1, r2 + 1) if r not in hidden]
    cw = {c: colpx(s["colw"].get(str(c), s["colw"].get(c, dcw))) for c in cols}
    rh = {r: rowpx(s["rowh"].get(str(r), s["rowh"].get(r)) or drh) for r in rows}
    if any(rh[r] == 0 for r in rows):
        rows = [r for r in rows if rh[r] > 0]
    for r, g in (grow or {}).items():                    # a row made taller so its wrapped text shows whole
        if r in rh and g > rh[r]:
            rh[r] = g
    merges = {}
    covered = set()
    for m in s.get("merges", []):
        mr1, mc1, mr2, mc2 = m
        if mr2 < r1 or mr1 > r2 or mc2 < c1 or mc1 > c2:
            continue
        merges[(mr1, mc1)] = (mr2, mc2)
        for r in range(mr1, mr2 + 1):
            for c in range(mc1, mc2 + 1):
                if (r, c) != (mr1, mc1):
                    covered.add((r, c))
    return cols, rows, cw, rh, merges, covered


SERIF = re.compile(r"times|cambria|georgia|garamond|book antiqua|palatino|serif", re.I)


def _family(name):
    n = (name or "").strip()
    if not n:
        return ""
    fb = "'Times New Roman',serif" if SERIF.search(n) else "Calibri,sans-serif"
    return f"font-family:'{n}',{fb} !important"


def _style_css(st, num):
    css = []
    if st.get("font") and st["font"].lower() not in ("calibri",):
        css.append(_family(st["font"]))
    if st.get("b"):
        css.append("font-weight:700")
    if st.get("i"):
        css.append("font-style:italic")
    if st.get("u"):
        css.append("text-decoration:underline")
    sz = st.get("sz") or 11
    if abs(sz - 11) > 0.1:
        css.append(f"font-size:{sz:g}pt")
    if st.get("fc") and st["fc"].upper() not in ("000000",):
        css.append(f"color:#{st['fc']}")
    if st.get("fill"):
        css.append(f"background:#{st['fill']}")
    ha = st.get("ha") or ""
    ha = {"centerContinuous": "center", "general": "", "fill": "left", "justify": "left", "distributed": "center"}.get(ha, ha)
    if not ha:
        ha = "right" if num else "left"
    if ha == "dec":                                      # decimal points under each other: right, every digit one width
        css.append("font-variant-numeric:tabular-nums")
        ha = "right"
    css.append(f"text-align:{ha}")
    va = {"center": "middle", "top": "top", "bottom": "bottom"}.get(st.get("va") or "", "bottom")
    css.append(f"vertical-align:{va}")
    if st.get("wrap") and not num:                       # Excel wraps text at spaces - never a number, never mid-word
        css.append("white-space:pre-wrap;overflow-wrap:normal")
    if st.get("ind"):
        css.append(f"padding-left:{3 + st['ind'] * 9}px")
    return css


def _border_css(bd, st=None):
    """Each side as Excel draws it: thin 1px, medium 2px, thick 3px, dashed, double; in its colour (black)."""
    names = ("left", "right", "top", "bottom")
    bds = (st or {}).get("bds") or [None] * 4
    col = "#" + ((st or {}).get("bdc") or "000")
    out = []
    for n, w, nm in zip(names, bd or [0, 0, 0, 0], bds):
        if not w:
            continue
        if nm == "dashed":
            out.append(f"border-{n}:1px dashed {col}")
        elif nm == "double":
            out.append(f"border-{n}:3px double {col}")
        elif nm == "thick":
            out.append(f"border-{n}:3px solid {col}")
        else:
            out.append(f"border-{n}:{'1px' if w == 1 else ('2px' if w == 2 else '3px')} {'double' if w == 3 else 'solid'} {col}")
    return out


def editable(model, sheet, k, inputs):
    """A cell staff may type in: a typed value in the format, or typed arithmetic (=200000/1.05) - never a formula
    that works something out from other cells."""
    if k in (inputs or {}).get(sheet["name"], {}):
        return True
    cell = sheet["cells"].get(k)
    if not cell:
        return True                                      # an empty cell
    if "f" in cell:
        return not re.search(r"[A-Za-z]{1,3}\$?\d+|!", cell["f"]) or bool(re.match(r"^\s*[-+]?[\d.\s()+\-*/]+$", cell["f"]))
    return True


def _measure_font(st):
    """The look-alike font a cell's text is measured (and drawn in the PDF) with."""
    b, i = st.get("b"), st.get("i")
    n = (st.get("font") or "Calibri").lower()
    fam = "Carlito" if "calibri" in n or not n.strip() else ("Caladea" if "cambria" in n else ("LiberationSerif" if SERIF.search(n) else "LiberationSans"))
    if _pdf_fonts():
        return f"{fam}-" + ("BoldItalic" if b and i else "Bold" if b else "Italic" if i else "Regular")
    if fam in ("Caladea", "LiberationSerif"):
        return "Times-BoldItalic" if b and i else ("Times-Bold" if b else ("Times-Italic" if i else "Times-Roman"))
    return "Helvetica-BoldOblique" if b and i else ("Helvetica-Bold" if b else ("Helvetica-Oblique" if i else "Helvetica"))


def row_fit(model, s, values, inputs=None):
    """Rows the printed bill makes taller so every wrapped description shows whole: the consultant's wording is never
    shrunk, cut off or changed - only the row is given the height its text needs (as Excel's AutoFit does). A merged
    block that needs more room gets it on its last row. {row: height px}."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    styles = model["styles"]
    vals = values.get(s["name"], {}) if values else {}
    inp = (inputs or {}).get(s["name"], {})
    cols, rows, cw, rh, merges, covered = layout(s, None, shown_rows(model, s["name"], inputs), hidden_extra(inputs, s["name"]))
    colset, need = set(cols), {}
    for k, cell in s["cells"].items():
        st = styles[cell.get("s", 0)] if styles else {}
        if not st.get("wrap"):
            continue
        r, c = (int(x) for x in k.split(","))
        if r not in rh or c not in colset or (r, c) in covered:
            continue
        v = vals.get(k) if k in vals else (inp.get(k) if k in inp else cell.get("v"))
        if v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)):
            continue
        text = fmt(v, st.get("nf", "General"))
        if isinstance(v, str) and "f" in cell:
            text = tidy_text(text)
        if not text.strip():
            continue
        mr2, mc2 = merges.get((r, c), (r, c))
        span = [rr for rr in rows if r <= rr <= mr2]
        wpx = sum(cw[cc] for cc in cols if c <= cc <= mc2) - 6 - (st.get("ind") or 0) * 9
        if wpx <= 4 or not span:
            continue
        sz = st.get("sz") or 11
        fn = _measure_font(st)
        lines = len(_wrap(text, fn, sz, wpx * 0.75 - 1.5, stringWidth))
        h = int(round((lines * sz * 1.15 + 2.5) * 4 / 3))
        have = sum(rh[rr] for rr in span)
        if h > have + 1:
            last = span[-1]
            need[last] = max(need.get(last, 0), rh[last] + h - have)
    return need


def sheet_html(model, s, values, inputs=None, edit=False, area=None, mark=None, rows_only=None, img_rows=None, stamp="below", grow=None, circ=None):
    """The sheet as an HTML table at its own sizes, with its pictures. edit=True marks the cells staff can type in.
    rows_only: just these rows, in this order (one printed page: the rows repeated at the top, then the page's own);
    img_rows: the rows whose pictures belong on it."""
    styles = model["styles"]
    vals = values.get(s["name"], {})
    inp = (inputs or {}).get(s["name"], {})
    cols, rows, cw, rh, merges, covered = layout(s, area, shown_rows(model, s["name"], inputs), hidden_extra(inputs, s["name"]), grow)
    cont = {}
    decmax = dec_columns(s, styles, vals, inp)
    rmc = remarks_cols(s, styles) if edit else {}                 # Remarks: every cell of the column can be typed in
    if rows_only is not None:
        rows = [r for r in rows_only if r in rh]
        # a merged block that started on the page before carries on here as a block of its own - its borders and
        # columns drawn, its value left where it was printed
        rset = set(rows)
        for (mr1, mc1), (mr2, mc2) in list(merges.items()):
            if mr1 in rset:
                continue
            here = [r for r in rows if mr1 < r <= mr2]
            if here:
                merges[(here[0], mc1)] = (mr2, mc2)
                covered.discard((here[0], mc1))
                cont[(here[0], mc1)] = mr1
    colx, x = {}, 0
    for c in cols:
        colx[c] = x; x += cw[c]
    width = x
    rowy, y = {}, 0
    for r in rows:
        rowy[r] = y; y += rh[r]
    height = y
    rowset, colset = set(rows), set(cols)
    h = [f'<div class="xs" data-sheet="{escape(s["name"])}" style="width:{width}px;height:{height}px">']
    h.append(f'<table class="xt" style="width:{width}px"><colgroup>' + "".join(f'<col style="width:{cw[c]}px">' for c in cols) + "</colgroup>")
    for r in rows:
        h.append(f'<tr data-r="{r}" style="height:{rh[r]}px">' if edit else f'<tr style="height:{rh[r]}px">')
        for c in cols:
            if (r, c) in covered:
                continue
            k = f"{r},{c}"
            cell = s["cells"].get(k) or {}
            if (r, c) in cont:                              # the carried-on part: the block's look, no value
                cell = {"s": (s["cells"].get(f"{cont[(r, c)]},{c}") or {}).get("s", cell.get("s", 0))}
                k = f"{cont[(r, c)]},{c}#"
            st = styles[cell.get("s", 0)] if styles else {}
            span = ""
            if (r, c) in merges:
                mr2, mc2 = merges[(r, c)]
                cs = sum(1 for cc in cols if c <= cc <= mc2)
                rs = sum(1 for rr in rows if r <= rr <= mr2)
                span = (f' colspan="{cs}"' if cs > 1 else "") + (f' rowspan="{rs}"' if rs > 1 else "")
                # the merged block takes the right / bottom borders of its far cells
                far = s["cells"].get(f"{r},{mc2}") or {}
                low = s["cells"].get(f"{mr2},{c}") or {}
                bd = list(st.get("bd") or [0, 0, 0, 0])
                if far:
                    bd[1] = max(bd[1], (styles[far.get("s", 0)].get("bd") or [0, 0, 0, 0])[1])
                if low:
                    bd[3] = max(bd[3], (styles[low.get("s", 0)].get("bd") or [0, 0, 0, 0])[3])
            else:
                bd = st.get("bd") or [0, 0, 0, 0]
            v = vals.get(k) if k in vals else (inp.get(k) if k in inp else cell.get("v"))
            num = isinstance(v, (int, float)) and not isinstance(v, bool)
            text = fmt(v, st.get("nf", "General")) if v is not None else ""
            if isinstance(v, str) and "f" in cell:
                text = tidy_text(text)
            lead, red, pad_ = "", False, ""
            if num:
                lead, text, red = num_look(v, st.get("nf", "General"))
                if st.get("ha") == "dec":
                    pad_ = dec_pad(text, decmax.get(c, 0))
            css = _style_css(st, num) + _border_css(bd, st)
            if red:
                css.append("color:#C00000")
            cls = []
            if text and not num and not st.get("wrap") and (r, c) not in merges and (st.get("ha") or "left") in ("left", "general", ""):
                nxt = next((cc for cc in cols if cc > c), None)
                if nxt and f"{r},{nxt}" not in vals and (s["cells"].get(f"{r},{nxt}") or {}).get("v") in (None, "") and (r, nxt) not in covered:
                    cls.append("ov")                       # long text runs over the empty cell beside it, as in Excel
            attrs = ""
            # typed in: a cell with something in it, or an empty ruled cell of a table (an empty row to fill); never the
            # blank page around the tables
            rmk = edit and c in rmc and rmc[c][0] <= r <= rmc[c][1] and "#" not in k and "f" not in cell
            if edit and (rmk or v not in (None, "") or (cell and any((st.get("bd") or [0, 0, 0, 0])))) and editable(model, s, k, inputs):
                raw = inp.get(k, cell.get("v") if "v" in cell else (("=" + cell["f"]) if "f" in cell else ""))
                if isinstance(raw, float) and raw.is_integer():
                    raw = int(raw)
                cls.append("ed" + (" ch" if k in inp else "") + (" n" if num else "") + (" rm" if rmk else ""))
                attrs = f' data-k="{k}" data-raw="{escape(str(raw if raw is not None else ""), quote=True)}" data-nf="{escape(st.get("nf", "General"), quote=True)}"'
            elif edit and "#" not in k:
                # every other cell can be changed too, as in Excel - a formula (the consultant's or typed) shows in the
                # formula bar and can be edited; not blue: the blue cells are the ones a bill is filled in by
                raw = inp.get(k, cell.get("v") if "v" in cell else (("=" + cell["f"]) if "f" in cell else ""))
                if isinstance(raw, float) and raw.is_integer():
                    raw = int(raw)
                cls.append("xe" + (" ch" if k in inp else ""))
                attrs = f' data-k="{k}" data-raw="{escape(str(raw if raw is not None else ""), quote=True)}" data-nf="{escape(st.get("nf", "General"), quote=True)}"'
            if isinstance(v, Err) or (circ and k in circ):
                why = {"#DIV/0!": "Divided by zero (or by an empty cell)", "#VALUE!": "Text where a number is needed", "#NAME?": "A function or name that does not exist",
                       "#REF!": "Points at a cell that is no longer there", "#N/A": "Not found", "#NUM!": "A number that cannot be worked out"}
                css.append("color:#C00000")
                attrs += f' title="{escape(why.get(v.code, "Error") if isinstance(v, Err) else "This cell depends on itself (a circular reference)", quote=True)}"'
                cls.append("err")
            if mark and k in mark:
                cls.append(mark[k])
            body_ = f"<span>{escape(text)}</span>" if "ov" in cls else escape(text)
            if pad_:                                      # fewer decimals: blank space after, so the points line up
                body_ += f'<span class="dp" style="visibility:hidden">{pad_}</span>'
            if lead:                                      # accounting: AED at the left, the figure at the right
                body_ = f'<span class="acc" style="display:flex;justify-content:space-between;gap:4px"><span>{escape(lead)}</span><span>{body_}</span></span>'

            if not edit and text and st.get("wrap") and not num:
                # wrapped text stays inside the height the consultant gave the row(s): the page then prints exactly
                # as planned (shrunk a little to fit, as the PDF does, never pushing rows into the footer)
                mr2 = merges[(r, c)][0] if (r, c) in merges else r
                room = sum(rh[rr] for rr in rows if r <= rr <= mr2) - 1
                body_ = f'<div class="cl" style="max-height:{room}px">{body_}</div>'
            if edit:
                attrs += f' data-c="{c}"'                  # the toolbar picks cells by row and column
                if "data-nf" not in attrs:
                    attrs += f' data-nf="{escape(st.get("nf", "General"), quote=True)}"'
                attrs += f' data-ha="{escape(st.get("ha") or "", quote=True)}"' + (' data-num="1"' if num else "")
            h.append(f'<td{span}{attrs}{(" class=" + chr(34) + " ".join(cls) + chr(34)) if cls else ""} style="{";".join(css)}">{body_}</td>')
        h.append("</tr>")
    h.append("</table>")
    # pictures where the consultant put them (logo, signatures); the company stamp at the bottom right - of each
    # printed page (preview_html / render_pdf draw it there), or under the sheet on screen
    from est_bills_engine import is_stamp, STAMP_PT
    st_im = None
    for im in s.get("images", []):
        if is_stamp(im):
            st_im = st_im or im
            continue
        if img_rows is not None and not _img_on(im, img_rows, s):
            continue
        pos = _img_box(im, cols, rows, colx, rowy, cw, rh, s)
        if not pos:
            continue
        x0, y0, w, hh = pos
        mime = "image/png" if im["ext"] == "png" else ("image/jpeg" if im["ext"] in ("jpg", "jpeg") else f"image/{im['ext']}")
        h.append(f'<img class="xi" src="data:{mime};base64,{im["data"]}" style="left:{x0}px;top:{y0}px;width:{w}px;height:{hh}px" alt="">')
    if model.get("_company_stamp") and stamp == "below":   # the INFINIA stamp, under the sheet on screen (Sheets)
        cw_, ch_ = company_stamp_size(model)
        w_, h_ = int(cw_ * 4 / 3), int(ch_ * 4 / 3)
        h.append(f'<img class="xi" src="data:image/png;base64,{model["_company_stamp"]["data"]}" style="left:{max(0, width - w_)}px;top:{height + 8}px;width:{w_}px;height:{h_}px" alt="INFINIA stamp">')
        h[0] = h[0].replace(f"height:{height}px", f"height:{height + h_ + 12}px", 1)
        height += h_ + 12
    elif st_im is not None and stamp == "below":
        sz = int(STAMP_PT * 4 / 3)
        h.append(f'<img class="xi" src="data:{_mime(st_im)};base64,{st_im["data"]}" style="left:{max(0, width - sz)}px;top:{height + 8}px;width:{sz}px;height:{sz}px" alt="">')
        h[0] = h[0].replace(f"height:{height}px", f"height:{height + sz + 12}px", 1)
        height += sz + 12
    h.append("</div>")
    return "".join(h), width, height


def _mime(im):
    return "image/png" if im["ext"] == "png" else ("image/jpeg" if im["ext"] in ("jpg", "jpeg") else f"image/{im['ext']}")


def _pos(idx, off, axis, cols, rows, colx, rowy, cw, rh, s):
    """Pixel position of a 0-based column/row index + EMU offset within the drawn area."""
    if axis == "x":
        c = idx + 1
        if c in colx:
            return colx[c] + min(off / EMU_PX, cw[c])
        before = [cc for cc in cols if cc < c]
        if not before:
            return off / EMU_PX - sum(colpx(s["colw"].get(str(cc), s["colw"].get(cc, s.get("dcw", 8.43)))) for cc in range(c, cols[0])) if cols else 0
        last = before[-1]
        return colx[last] + cw[last]
    r = idx + 1
    if r in rowy:
        return rowy[r] + min(off / EMU_PX, rh[r])
    before = [rr for rr in rows if rr < r]
    if not before:
        return -10 ** 6
    last = before[-1]
    return rowy[last] + rh[last]


def _img_box(im, cols, rows, colx, rowy, cw, rh, s):
    if not cols or not rows:
        return None
    if im["r"] + 1 > rows[-1] or im["c"] + 1 > cols[-1]:
        return None
    x0 = _pos(im["c"], im["dx"], "x", cols, rows, colx, rowy, cw, rh, s)
    y0 = _pos(im["r"], im["dy"], "y", cols, rows, colx, rowy, cw, rh, s)
    if y0 < -1000:
        return None
    if "c2" in im:
        x1 = _pos(im["c2"], max(0, im.get("dx2", 0)), "x", cols, rows, colx, rowy, cw, rh, s)
        y1 = _pos(im["r2"], max(0, im.get("dy2", 0)), "y", cols, rows, colx, rowy, cw, rh, s)
    else:
        x1, y1 = x0 + im.get("cx", 0) / EMU_PX, y0 + im.get("cy", 0) / EMU_PX
    w, hh = max(1, x1 - x0), max(1, y1 - y0)
    # the picture keeps its own shape (a logo is never squashed or stretched), inside the place it was given
    from est_bills_engine import _img_ratio
    if "_ratio" not in im:
        im["_ratio"] = _img_ratio(im)
    ratio = im["_ratio"] or (w / hh)
    nw, nh = (hh * ratio, hh) if w / hh > ratio else (w, w / ratio)
    nx, ny = x0 + (w - nw) / 2, y0 + (hh - nh) / 2
    if not im.get("sig"):
        # a logo sits in the middle of the merged cell it was put in (the heading band), as it should
        for m in s.get("merges") or []:
            r1, c1, r2, c2 = m
            if r1 <= im["r"] + 1 <= r2 and c1 <= im["c"] + 1 <= c2 and c1 in colx and c2 in colx and r1 in rowy and r2 in rowy:
                ax0, ax1 = colx[c1], colx[c2] + cw[c2]
                ay0, ay1 = rowy[r1], rowy[r2] + rh[r2]
                if ax1 - ax0 >= nw and x0 >= ax0 - 4 and x0 + w <= ax1 + 4:
                    nx = ax0 + (ax1 - ax0 - nw) / 2
                    if ay1 - ay0 >= nh and y0 >= ay0 - 4 and y0 + hh <= ay1 + 4:
                        ny = ay0 + (ay1 - ay0 - nh) / 2
                break
    return int(round(nx)), int(round(ny)), int(round(nw)), int(round(nh))


def _faces():
    """The fonts the consultants' sheets use, with free look-alikes of the same widths for computers without them
    (a Mac has no Calibri): text then sits in its cells exactly as in Excel."""
    out = []
    for fam, files in (("Calibri", "Carlito"), ("Cambria", "Caladea"), ("Arial", "LiberationSans"), ("Times New Roman", "LiberationSerif")):
        for w, st_, suf in (("400", "normal", "Regular"), ("700", "normal", "Bold"), ("400", "italic", "Italic"), ("700", "italic", "BoldItalic")):
            loc = fam + ("" if suf == "Regular" else " " + {"Bold": "Bold", "Italic": "Italic", "BoldItalic": "Bold Italic"}[suf])
            out.append(f'@font-face{{font-family:"{fam}";font-weight:{w};font-style:{st_};src:local("{loc}"),url(/portal/fonts/{files}-{suf}.ttf) format("truetype")}}')
    return "\n".join(out)


SHEET_CSS = _faces() + """
.xs{position:relative;-webkit-text-size-adjust:100%;text-size-adjust:100%;font-family:Calibri,sans-serif !important;font-size:11pt;color:#000;background:#fff}
.xs *{font-family:inherit !important}
.xt{border-collapse:collapse;table-layout:fixed}
.xt td{padding:0 3px;overflow:hidden;white-space:nowrap;text-overflow:clip;line-height:1.15}
.xi{position:absolute;pointer-events:none}
.xt td.ov{overflow:visible}
.xt .cl{overflow:hidden}
.xt td.ov>span{position:relative;z-index:1}
"""


# ---------------------------------------------------------------------------------------------- the printed bill (HTML)

def shown_rows(model, sheet, inputs):
    from est_bills_engine import shown_rows as _s
    return _s(model, sheet, inputs)


def hidden_extra(inputs, sheet):
    from est_bills_engine import hidden_extra as _h
    return _h(inputs, sheet)


def _img_on(im, rows, s):
    """A picture belongs on the page that holds the row it is anchored to (or, anchored on a hidden row, the page
    the next shown row is on)."""
    r = im["r"] + 1
    if r in rows:
        return True
    hidden = set(s.get("hidden_rows") or [])
    while r in hidden:
        r += 1
    return r in rows


def printed_sheets(model):
    """The sheets that make up the bill: the visible ones, in the workbook's order."""
    return [s for s in model["sheets"] if s["visible"]]


def autowrap(model, values, inputs=None):
    """A copy of the bill where a description inside a ruled table that is longer than its column wraps inside it
    (its row then grows, as Excel's AutoFit) instead of running across the ruled / shaded cells beside it, where it
    printed over the borders and disappeared under the shading (7 Nov 2026). Text outside the tables - titles,
    the project block - still runs over the empty cells beside it as in Excel. Wording and figures unchanged."""
    import copy
    from reportlab.pdfbase.pdfmetrics import stringWidth
    st0 = model.get("styles") or []
    m = copy.copy(model)
    m["styles"] = list(st0)
    made = {}
    sheets = []
    for s in model["sheets"]:
        vals = (values or {}).get(s["name"], {})
        inp = (inputs or {}).get(s["name"], {})
        cells = None
        dcw = s.get("dcw", 8.43)
        for k, cell in s["cells"].items():
            si = cell.get("s", 0)
            st = st0[si] if si < len(st0) else {}
            if st.get("wrap"):
                continue
            just = (st.get("ha") or "") in ("justify", "distributed")      # Excel wraps these by itself
            if not just and (st.get("ha") or "left") not in ("left", "general", ""):
                continue
            v = vals.get(k) if k in vals else (inp.get(k) if k in inp else cell.get("v"))
            if not isinstance(v, str) or not v.strip():
                continue
            bd = st.get("bd") or [0, 0, 0, 0]
            r, c = (int(x) for x in k.split(","))
            nxt = s["cells"].get(f"{r},{c + 1}") or {}
            nst = st0[nxt.get("s", 0)] if nxt and nxt.get("s", 0) < len(st0) else {}
            ruled = just or bd[0] or bd[1] or any(nst.get("bd") or []) or bool(nst.get("fill"))
            if not ruled:
                continue
            text = tidy_text(fmt(v, st.get("nf", "General"))) if "f" in cell else fmt(v, st.get("nf", "General"))
            wpx = colpx(s["colw"].get(str(c), s["colw"].get(c, dcw)))
            if any(mr1 == r and mc1 == c for mr1, mc1, mr2, mc2 in s.get("merges", [])):
                continue
            fnt, fsz, room_pt = _measure_font(st), st.get("sz") or 11, (wpx - 6) * 0.75
            if wpx <= 8 or stringWidth(max(text.split("\n"), key=len), fnt, fsz) <= room_pt:
                continue
            if max(stringWidth(w_, fnt, fsz) for w_ in text.split()) > room_pt:
                continue                                    # a word wider than the column: wrapping cannot help
            if si not in made:
                made[si] = len(m["styles"]); m["styles"].append(dict(st, wrap=True, va=st.get("va") or "top"))
            if cells is None:
                cells = dict(s["cells"])
            cells[k] = dict(cell, s=made[si])
        sheets.append(dict(s, cells=cells) if cells is not None else s)
    m["sheets"] = sheets
    return m


_XL_JS = '<script>function xlGet(a){var m=document.getElementById("xlmsg");m.textContent="Preparing Excel\\u2026";\nfetch(a.href).then(function(r){if(!r.ok)return r.json().then(function(j){throw new Error(j.detail||"The Excel file could not be made.")});\nvar cd=r.headers.get("content-disposition")||"",n=/filename\\*=UTF-8\'\'([^;]+)/i.exec(cd);return r.blob().then(function(b){var x=document.createElement("a");\nx.href=URL.createObjectURL(b);x.download=n?decodeURIComponent(n[1]):"bill.xlsx";document.body.appendChild(x);x.click();x.remove();m.textContent="Excel downloaded";setTimeout(function(){m.textContent=""},4000)})})\n.catch(function(e){m.textContent=e.message});return false}</script>'


MM = 72 / 25.4


def company_stamp_size(model):
    """(width, height) in points of the company stamp on the page, or None: about 38 mm across (Settings), its own
    proportions kept."""
    st = model.get("_company_stamp")
    if not st:
        return None
    w = float(st.get("size_mm") or 38) * MM
    return w, w * (st.get("h") or 1) / max(1, st.get("w") or 1)


def stamp_spot(model, s, values, inputs, pl, prow):
    """Where the company stamp goes on one printed page -> (left, top) in points from the page's top-left (01/12/2026).
    Bottom-right, next to the signatures, just above the footer, in from the edge as Settings says - but never on a
    figure, a total, any text or a picture: when something is there it goes to the nearest empty space (up, then to
    the left). Worked out from what the page shows, so the PDF, the preview and print put it in the same place."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    sw, sh = company_stamp_size(model)
    st = model["_company_stamp"]
    PW, PH, sc, px = pl["pw"], pl["ph"], pl["sc"], 0.75
    cols, cw, rh, merges, covered = pl["cols"], pl["cw"], pl["rh"], pl["merges"], pl["covered"]
    styles = model.get("styles") or []
    vals = values.get(s["name"], {})
    colx, x = {}, pl["x0"]
    for c in cols:
        colx[c] = x; x += cw[c] * px * sc
    rowy, y = {}, pl["y0"]
    for r in prow:
        rowy[r] = y; y += rh[r] * px * sc
    occ = []                                           # (left, top, right, bottom) from the page's top-left
    for r in prow:
        for c in cols:
            if (r, c) in covered:
                continue
            k = f"{r},{c}"
            cell = s["cells"].get(k) or {}
            v = vals.get(k, cell.get("v"))
            if v in (None, "") or (isinstance(v, str) and not v.strip()):
                continue
            stl = styles[cell.get("s", 0)] if styles else {}
            txt = fmt(v, stl.get("nf") or "General") if not isinstance(v, str) else v
            x0, w, hgt = colx[c], cw[c] * px * sc, rh[r] * px * sc
            if (r, c) in merges:
                mr2, mc2 = merges[(r, c)]
                w = sum(cw[cc] * px * sc for cc in cols if c <= cc <= mc2)
                hgt = sum(rh[rr] * px * sc for rr in prow if r <= rr <= mr2)
            fs = float(stl.get("sz") or 11) * sc
            tw = min(w, max(stringWidth(t_, "Helvetica-Bold", fs) for t_ in str(txt).split("\n")) + 4) if not stl.get("wrap") else w
            ha = stl.get("ha") or ("right" if isinstance(v, (int, float)) else "left")
            if ha == "right":
                l_ = x0 + w - tw
            elif ha in ("center", "centerContinuous", "distributed"):
                l_ = x0 + (w - tw) / 2
            else:
                l_ = x0
            if ha == "left" and not stl.get("wrap") and tw >= w:   # long text runs on over the empty cells to its right
                tw = min(stringWidth(str(txt), "Helvetica-Bold", fs) + 4, PW)
            occ.append((l_, rowy[r], l_ + tw, rowy[r] + hgt))
    for im in s.get("images", []):                     # pictures: the logo, signatures, the consultant's stamp
        if not _img_on(im, set(prow), s):
            continue
        rowy_px = {r: (rowy[r] - pl["y0"]) / (px * sc) for r in prow}
        box = _img_box(im, cols, prow, {c: (colx[c] - pl["x0"]) / (px * sc) for c in cols}, rowy_px, dict(cw), {r: rh[r] for r in prow}, s)
        if box:
            bx, by, bw, bh = box
            occ.append((pl["x0"] + bx * px * sc, pl["y0"] + by * px * sc, pl["x0"] + (bx + bw) * px * sc, pl["y0"] + (by + bh) * px * sc))
    pad = 3
    right = PW - pl["mr"] - float(st.get("right_mm") or 0) * MM
    # just above the footer (the bill, sheet and "Page X of Y" at 7.5 pt over the small print date): never on it
    foot = max((up + fs for k, t_, fs, up in hf_lines(pl, s["name"], 1, 1, "", "x") if k[0] == "f"), default=16)
    bottom = PH - pl["mf"] - foot - 4 - float(st.get("bottom_mm") or 0) * MM
    top_limit = pl["mt"]
    left_limit = pl["ml"]

    def clear(l_, t_):
        r_, b_ = l_ + sw, t_ + sh
        return all(r_ + pad <= o[0] or l_ - pad >= o[2] or b_ + pad <= o[1] or t_ - pad >= o[3] for o in occ)

    best = None
    step = 6.0
    ups = int(max(0, (bottom - sh - top_limit)) // step) + 1
    lefts = int(max(0, (right - sw - left_limit)) // step) + 1
    for d in range(0, ups + lefts + 1):                # nearest first: up and to the left, step by step
        for i in range(0, min(d, ups - 1) + 1):
            j = d - i
            if j >= lefts:
                continue
            l_, t_ = right - sw - j * step, bottom - sh - i * step
            if clear(l_, t_):
                best = (l_, t_)
                break
        if best:
            break
    return best or (right - sw, bottom - sh)            # nowhere empty: its own place (on top, as a stamp would be)


def preview_html(model, values, title, pdf_url, excel_url, inputs=None, embed=False, fname=""):
    """The bill page by page exactly as it prints (and as the PDF comes out): each sheet on its own paper and
    orientation, at its print scale, margins and centring, broken where the consultant broke it, the heading rows
    repeated on every page, his header and footer on each page."""
    PX = 96 / 72
    from est_bills_engine import stamp_sheets, STAMP_PT
    model = autowrap(model, values, inputs)
    sheets = printed_sheets(model)
    plans = [page_plan(model, sh, inputs, values) for sh in sheets]
    total = sum(len(pl["pages"]) for pl in plans)
    stamps = stamp_sheets(model)
    out, pno = [], 0
    for sh, pl in zip(sheets, plans):
        size = "a3" if max(pl["pw"], pl["ph"]) > 1000 else "a4"
        orient = "l" if pl["pw"] > pl["ph"] else "p"
        for prow, own in pl["pages"]:
            pno += 1
            body, w, hgt = sheet_html(model, sh, values, inputs, rows_only=prow, img_rows=set(prow), stamp=None, grow=pl["grow"])
            hf = []
            bill = model.get("_bill") or title
            rgt = pl["mr"] + (STAMP_PT + 6 if sh["name"] in stamps and not model.get("_company_stamp") else 0)
            for k, t, fs, up in hf_lines(pl, sh["name"], pno, total, fname or title, bill):
                txt = escape(t)
                pos = (f"top:{pl['mh'] * PX:.1f}px" if k[0] == "h" else f"bottom:{(pl['mf'] + up) * PX:.1f}px")
                side = {"l": f"left:{pl['ml'] * PX:.1f}px", "r": f"right:{(rgt if k[0] == 'f' else pl['mr']) * PX:.1f}px", "c": "left:0;right:0;text-align:center"}[k[1]]
                hf.append(f'<div class="hf" style="{pos};{side};font-size:{fs}pt">{txt}</div>')
            if model.get("_company_stamp"):            # the INFINIA stamp on every page (Settings > Company stamp)
                im = model["_company_stamp"]
                cw_, ch_ = company_stamp_size(model)
                lx, ty = stamp_spot(model, sh, values, inputs, pl, prow)
                hf.append(f'<img class="stp" src="data:image/png;base64,{im["data"]}" alt="" style="left:{lx * PX:.1f}px;top:{ty * PX:.1f}px;width:{cw_ * PX:.1f}px;height:{ch_ * PX:.1f}px">')
            elif sh["name"] in stamps:                 # the company stamp: bottom right of every page, in the footer
                im = stamps[sh["name"]]
                hf.append(f'<img class="stp" src="data:{_mime(im)};base64,{im["data"]}" alt="" style="right:{pl["mr"] * PX:.1f}px;bottom:{pl["mf"] * PX:.1f}px;width:{STAMP_PT * PX:.1f}px;height:{STAMP_PT * PX:.1f}px">')
            out.append(f'<section class="pg {size}{orient}" style="width:{pl["pw"] * PX:.1f}px;height:{pl["ph"] * PX:.1f}px">'
                       f'<div class="pz" style="left:{pl["x0"] * PX:.1f}px;top:{pl["y0"] * PX:.1f}px"><div style="transform:scale({pl["sc"]:.4f});transform-origin:0 0">{body}</div></div>{"".join(hf)}'
                       f'<div class="pno">{pno} / {total}</div></section>')
    t = escape(title)
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t}</title><style>
body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#E4E2DE;margin:0;color:#22262A}}
.bar{{position:sticky;top:0;z-index:5;background:#22262A;color:#fff;padding:9px 14px;display:flex;gap:8px;align-items:center}}
.bar b{{flex:1;font-size:13px}} .bar a,.bar button{{background:#C0392B;color:#fff;border:0;border-radius:6px;padding:7px 12px;font-weight:600;text-decoration:none;font-size:13px;cursor:pointer}}
.pages{{padding:16px 0 30px}}
.pg{{position:relative;background:#fff;margin:0 auto 18px;box-shadow:0 2px 12px rgba(0,0,0,.12);overflow:hidden;box-sizing:border-box}}
.pz{{position:absolute}}
.hf{{position:absolute;font:9pt Arial,Helvetica,sans-serif;font-family:Arial,Helvetica,sans-serif !important;color:#000;white-space:nowrap}}
.stp{{position:absolute;pointer-events:none}}
.pno{{position:absolute;right:8px;bottom:4px;font:10px Arial;color:#aaa}}
{SHEET_CSS}
@page a4p{{size:A4 portrait;margin:0}} @page a4l{{size:A4 landscape;margin:0}} @page a3p{{size:A3 portrait;margin:0}} @page a3l{{size:A3 landscape;margin:0}}
.a4p{{page:a4p}} .a4l{{page:a4l}} .a3p{{page:a3p}} .a3l{{page:a3l}}
@media print{{.bar,.pno{{display:none}} body{{background:#fff}} .pages{{padding:0}} .pg{{box-shadow:none;margin:0;break-after:page;transform:none!important}} .pgw{{width:auto!important;height:auto!important;margin:0!important}} .xs,.xt td{{-webkit-print-color-adjust:exact;print-color-adjust:exact}}}}
</style></head><body><div class="bar"><b>{t}</b><button onclick="print()">Print</button><a href="{pdf_url}">PDF</a><a href="{excel_url}" onclick="return xlGet(this)">Excel</a><span id="xlmsg" style="font-size:12px;color:#fff;margin-left:6px"></span><button onclick="shr()">Share</button></div>{_XL_JS}
<script>async function shr(){{try{{const r=await fetch("{pdf_url}");const b=await r.blob();const f=new File([b],{repr(re.sub(r'[^A-Za-z0-9]+', '_', title).strip('_') + '.pdf')},{{type:"application/pdf"}});if(navigator.canShare&&navigator.canShare({{files:[f]}}))await navigator.share({{files:[f],title:"{t}"}});else{{const a=document.createElement("a");a.href=URL.createObjectURL(b);a.download=f.name;a.click();}}}}catch(e){{}}}}
function fit(){{var W=document.documentElement.clientWidth-24;document.querySelectorAll(".pg").forEach(function(p){{var w=parseFloat(p.style.width),h=parseFloat(p.style.height),k=w>W?W/w:1,g=p.parentNode;
if(!g.classList.contains("pgw")){{g=document.createElement("div");g.className="pgw";p.parentNode.insertBefore(g,p);g.appendChild(p);}}
p.style.margin="0";p.style.transformOrigin="0 0";p.style.transform=k<1?"scale("+k.toFixed(4)+")":"";g.style.cssText="width:"+(w*k).toFixed(1)+"px;height:"+(h*k).toFixed(1)+"px;margin:0 auto 18px;overflow:hidden";}});}}
function fitcells(){{document.querySelectorAll(".cl").forEach(function(d){{d.style.fontSize="";if(d.scrollHeight<=d.clientHeight+1)return;var f=parseFloat(getComputedStyle(d).fontSize),k=1;while(d.scrollHeight>d.clientHeight+1&&k>0.6){{k-=0.05;d.style.fontSize=(f*k).toFixed(2)+"px";}}}});}}
addEventListener("resize",fit);addEventListener("DOMContentLoaded",function(){{fit();fitcells();}});if(document.fonts)document.fonts.ready.then(fitcells);</script>
{('<style>.pg::after{content:"' + model["_watermark"] + '";position:absolute;left:50%;top:50%;transform:translate(-50%,-50%) rotate(-35deg);font:700 52px Arial,sans-serif;color:rgba(192,57,43,.18);white-space:nowrap;pointer-events:none;z-index:5}</style>') if model.get("_watermark") else ""}<div class="pages">{''.join(out)}</div>{"<style>.bar{display:none}</style>" if embed else ""}</body></html>"""


# ---------------------------------------------------------------------------------------------- PDF

PAPER = {9: (595.28, 841.89), 8: (841.89, 1190.55), 1: (612.0, 792.0), 5: (612.0, 1008.0), 11: (419.53, 595.28)}


def _soft_pages(rows, rh, px, sc, ah, titles, tset, blank):
    """Rows onto pages at scale sc; a page that runs full ends after its last blank row (when that keeps at least
    half the page used), so an item is never split across two pages. [own rows of each page]"""
    th = sum(rh[r] for r in titles) * px * sc
    pages, own, used, first = [], [], 0.0, True
    for r in rows:
        if pages and r in tset:
            continue
        hgt = rh[r] * px * sc
        if own and used + hgt > ah + 0.5:
            cut = max((i for i, x in enumerate(own) if x in blank), default=-1)
            top = th if pages else 0.0
            if cut >= 0 and top + sum(rh[x] for x in own[:cut + 1]) * px * sc >= (ah - top) * 0.5 + top:
                pages.append(own[:cut + 1]); own = own[cut + 1:]
            else:
                pages.append(own); own = []
            used = th + sum(rh[x] for x in own) * px * sc
        own.append(r); used += hgt
    if own:
        pages.append(own)
    return pages


def page_plan(model, s, inputs=None, values=None):
    """The sheet's printed pages as Excel prints them: its paper and orientation, its scale (or fit to page),
    margins and centring, the rows repeated at the top of every page, its manual page breaks, and new pages where
    the rows run past the bottom. pages: [(rows drawn, the page's own rows)]. Sizes in points."""
    pr = s.get("print") or {"paper": 9, "landscape": s.get("landscape"), "fit": s.get("fit"), "fw": 1, "fh": 0, "scale": 100,
                             "m": [.7, .7, .75, .75, .3, .3], "hc": False, "vc": False, "titles": None, "breaks": [], "hf": {}}
    w, h = PAPER.get(pr.get("paper") or 9, PAPER[9])
    pw, ph = (h, w) if pr.get("landscape") else (w, h)
    ml, mr, mt, mb, mh, mf = [float(x) * 72 for x in (pr.get("m") or [.7, .7, .75, .75, .3, .3])]
    grow = row_fit(model, s, values, inputs) if values is not None else {}
    cols, rows, cw, rh, merges, covered = layout(s, None, shown_rows(model, s["name"], inputs), hidden_extra(inputs, s["name"]), grow)
    px = 0.75
    cont_w = sum(cw[c] for c in cols) * px
    cont_h = sum(rh[r] for r in rows) * px
    aw, ah = pw - ml - mr, ph - mt - mb
    FOOT_GAP = 10                                       # a little air above the footer: the rows never touch it
    ah -= FOOT_GAP
    from est_bills_engine import stamp_sheets, STAMP_PT
    if s["name"] in stamp_sheets(model):
        ah = min(ah, ph - mt - mf - STAMP_PT - 4)      # the rows stop above the company stamp, never under it
    if pr.get("fit") and not (pr.get("scale") and pr["scale"] != 100):
        fw = 1 if pr.get("fw") is None else pr["fw"]
        fh = 1 if pr.get("fh") is None else pr["fh"]
        sc = 1.0
        if fw and cont_w:
            sc = min(sc, aw * fw / cont_w)
        if fh and cont_h:
            sc = min(sc, ah * fh / cont_h)
    else:
        # a fit-to-page sheet keeps the scale Excel worked out for it when it was saved - the scale the consultant's
        # own print came out at, so the pages break where his did
        sc = (pr.get("scale") or 100) / 100.0
    if cont_w and cont_w * sc > aw + mr * 0.8:         # never cut columns off: shrink to the page width
        sc = aw / cont_w
    if pr.get("fill") and cont_w and sc >= 1 and cont_w * sc < aw * 0.85 and not pr.get("breaks"):
        # a narrow sheet (a few columns) printed a little bigger so it uses the page width - but a sheet that
        # fits on one page stays on one page
        one = cont_h and cont_h * sc <= ah * 1.25          # (one page, or near enough to be brought onto one)
        sc = min(1.25, aw / cont_w)
        if one:
            sc = min(sc, ah / cont_h)
    if pr.get("minsc") and sc < pr["minsc"] and not pr.get("landscape") and not pr.get("orient_set"):
        # too wide for A4 standing up: the sheet goes landscape (the width then fits at a readable size)
        pr = dict(pr, landscape=True)
        pw, ph = ph, pw
        aw, ah = pw - ml - mr, ph - mt - mb - FOOT_GAP
        if s["name"] in stamp_sheets(model):
            ah = min(ah, ph - mt - mf - STAMP_PT - 4)
        sc = min(1.0, aw / cont_w) if cont_w else 1.0
    sc = max(sc, 0.1)
    t = pr.get("titles")
    titles = [r for r in rows if t and t[0] <= r <= t[1]]
    tset = set(titles)
    breaks = set(pr.get("breaks") or [])
    if breaks and cont_h * sc <= ah:
        breaks = set()                                  # a sheet that fits on one page is printed on one page
    # The consultant set his page breaks (or a short sheet) to fill whole pages. Excel prints a little smaller than
    # the screen sizes suggest, so a block that comes out only slightly too long is brought onto its page by
    # printing the sheet a touch smaller - never a near-empty extra page with one or two rows on it.
    segs, cur_h, first = [], 0.0, True
    for r in rows:
        cur_h += rh[r] * px
        if r in breaks:
            segs.append(cur_h); cur_h = 0.0
    segs.append(cur_h)
    tpt = sum(rh[r] for r in titles) * px
    need = sc
    floor = max(float(pr.get("minsc") or 0.5), 0.3) if breaks else sc * 0.8
    for i, hseg in enumerate(segs):
        full = hseg + (tpt if i and titles else 0)
        if full * sc > ah and ah / full >= floor:
            # with his page breaks, every block between two breaks is one of his pages: printed small enough to
            # stay on one page (down to half size); without them a sheet only a little too long for one page
            need = min(need, ah / full)
    sc = max(need, floor)
    if pr.get("fill") and breaks and cont_w and cont_w * sc < aw * 0.85:
        # a narrow sheet with its own page breaks (919's Percentage breakdown): as wide as the page allows while
        # each of his pages still fits on one A4 page
        cand = min(1.25, aw / cont_w)
        for i, hseg in enumerate(segs):
            full = hseg + (tpt if i and titles else 0)
            if full:
                cand = min(cand, ah / full)
        if cand > sc:
            sc = cand
    # A narrow sheet whose own page breaks keep it small (919's Percentage breakdown printed at 60% of the page
    # width): printed at the full page width instead, as long as it takes no more pages than his breaks did - its
    # pages then end after a blank row (between two items), never in the middle of an item.
    soft = None
    staff_brk = (((inputs or {}).get(s["name"]) or {}).get("_brk") or {}).get("add")   # a break the office put in stays
    if pr.get("fill") and breaks and cont_w and not pr.get("landscape") and not pr.get("carried") and not pr.get("keep") and not staff_brk:
        wsc = min(1.25, aw / cont_w)
        if sc < wsc * 0.92:
            cells = s.get("cells") or {}
            filled = {int(k.split(",")[0]) for k, v in cells.items() if (v.get("v") not in (None, "") or v.get("f"))}
            blank = {r for r in rows if r not in filled and r not in tset}
            cand = wsc
            while cand > sc * 1.08:                     # the biggest print that still takes no more pages than his
                trial = _soft_pages(rows, rh, px, cand, ah, titles, tset, blank)
                if trial and len(trial) <= len(segs):
                    sc, soft, breaks = cand, trial, set()
                    break
                cand -= 0.02
    th = tpt * sc
    if soft:
        pages = [((list(titles) + own) if i else own, own) for i, own in enumerate(soft)]
        cw_pt = cont_w * sc
        x0 = max(0.0, (pw - cw_pt) / 2)
        return {"pw": pw, "ph": ph, "ml": ml, "mr": mr, "mt": mt, "mb": mb, "mh": mh, "mf": mf, "sc": sc, "x0": x0, "y0": mt,
                "cols": cols, "cw": cw, "rh": rh, "merges": merges, "covered": covered, "pages": pages, "hf": pr.get("hf") or {},
                "vc": pr.get("vc"), "grow": grow, "fixed": True, "soft": [own[-1] for own in soft[:-1]]}
    pages, cur, own, used = [], [], [], 0.0
    keep = {}                                           # a block kept together: its first row -> its rows shown
    for k0, k1 in pr.get("keep") or []:
        blk = []
        for r in rows:                                  # a block never runs over one of his page breaks
            if k0 <= r <= k1:
                blk.append(r)
                if r in breaks:
                    break
        if len(blk) > 1:
            keep[blk[0]] = blk
    for r in rows:
        if pages and r in tset:
            continue                                    # repeated rows are already at the top of this page
        hgt = rh[r] * px * sc
        if r in keep and own:                          # totals / signatures: onto the next page whole if they would split
            bh = sum(rh[x] * px * sc for x in keep[r])
            if used + bh > ah + 0.5 and bh <= ah - th:
                pages.append((cur, own)); cur, own, used = list(titles), [], th
        if own and used + hgt > ah + 0.5:
            pages.append((cur, own)); cur, own, used = list(titles), [], th
        cur.append(r); own.append(r); used += hgt
        if r in breaks:
            pages.append((cur, own)); cur, own, used = list(titles), [], th
    if own:
        pages.append((cur, own))
    cw_pt = cont_w * sc
    # every bill sits in the middle of the paper: the same margin left and right, whatever margins the format has
    x0 = max(0.0, (pw - cw_pt) / 2)
    return {"pw": pw, "ph": ph, "ml": ml, "mr": mr, "mt": mt, "mb": mb, "mh": mh, "mf": mf, "sc": sc, "x0": x0, "y0": mt,
            "cols": cols, "cw": cw, "rh": rh, "merges": merges, "covered": covered, "pages": pages, "hf": pr.get("hf") or {},
            "vc": pr.get("vc"), "grow": grow, "fixed": bool(breaks)}


def hf_lines(pl, sheet, page, pages, title, bill):
    """The page's header / footer pieces: [(key, text, font pt, raise pt)]. The consultant's header stays. The
    footer is the app's on every bill: the bill left, the sheet name centre, Page X of Y right, and the print
    date small; when the bill and the sheet name would run into each other (portrait pages, a long name) the sheet
    name goes on a second small line with the date."""
    import datetime as _d
    out = []
    for k, t in (pl.get("hf") or {}).items():
        if k[0] != "h":
            continue
        txt = hf_text(t, page, pages, sheet, title, bill)
        if txt:
            out.append((k, txt, 8, 0))
    left, right = str(bill or title), f"Page {page} of {pages}"
    date = "printed " + _d.date.today().strftime("%d/%m/%Y")
    aw = pl["pw"] - pl["ml"] - pl["mr"]
    w = lambda s_, fs: len(s_) * fs * 0.52
    small = 6.5
    out.append(("fl", left, 7.5, small + 2))
    out.append(("fr", right, 7.5, small + 2))
    if w(left, 7.5) + w(sheet, 7.5) / 2 + 12 < aw / 2 and w(right, 7.5) + w(sheet, 7.5) / 2 + 12 < aw / 2:
        out.append(("fc", sheet, 7.5, small + 2))
        out.append(("fr", date, small, 0))
    else:
        out.append(("fl", sheet, small, 0))
        out.append(("fr", date, small, 0))
    return out


def hf_text(t, page, pages, sheet, title, bill=""):
    """An Excel header/footer section with its codes filled in: &P page, &N pages, &A sheet, &F / &Z file, &D date."""
    import datetime as _d
    t = re.sub(r'&"[^"]*"', "", t)
    t = re.sub(r"&\d+", "", t)
    t = t.replace("&&", "\x00")
    t = t.replace("&B", bill or title)                     # the bill: project and bill no. (the app's own code)
    t = (t.replace("&P", str(page)).replace("&N", str(pages)).replace("&A", sheet).replace("&F", title).replace("&Z", "")
          .replace("&D", _d.date.today().strftime("%d/%m/%Y")).replace("&T", ""))
    t = re.sub(r"&[A-Za-z]", "", t).replace("\x00", "&")
    return " ".join(t.split())


_PDF_FONTS = None


def _pdf_fonts():
    """The same look-alike fonts in the PDF (portal/fonts), so its text has Excel's widths."""
    global _PDF_FONTS
    if _PDF_FONTS is not None:
        return _PDF_FONTS
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    d = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "portal", "fonts")
    ok = True
    try:
        for fam in ("Carlito", "Caladea", "LiberationSans", "LiberationSerif"):
            for suf in ("Regular", "Bold", "Italic", "BoldItalic"):
                pdfmetrics.registerFont(TTFont(f"{fam}-{suf}", os.path.join(d, f"{fam}-{suf}.ttf")))
    except Exception:
        ok = False
    _PDF_FONTS = ok
    return ok


def render_pdf(model, values, title, inputs=None, fname=""):
    """Each printed sheet on A4 (landscape when the sheet is), scaled to the page width as Excel's 'fit to page'
    does, rows carried onto the next page when they run past the bottom."""
    from reportlab.lib.pagesizes import A4, landscape as LS
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=A4)
    cv.setTitle(title)
    model = autowrap(model, values, inputs)
    styles = model["styles"]
    M = 28.0                                         # margin, points

    fams = _pdf_fonts()
    from est_bills_engine import stamp_sheets, STAMP_PT, is_stamp
    stamps = stamp_sheets(model)

    def font(st):
        b, i = st.get("b"), st.get("i")
        n = (st.get("font") or "Calibri").lower()
        fam = "Carlito" if "calibri" in n or not n.strip() else ("Caladea" if "cambria" in n else ("LiberationSerif" if SERIF.search(n) else "LiberationSans"))
        if fams:
            return f"{fam}-" + ("BoldItalic" if b and i else "Bold" if b else "Italic" if i else "Regular")
        if fam in ("Caladea", "LiberationSerif"):
            return "Times-BoldItalic" if b and i else ("Times-Bold" if b else ("Times-Italic" if i else "Times-Roman"))
        return "Helvetica-BoldOblique" if b and i else ("Helvetica-Bold" if b else ("Helvetica-Oblique" if i else "Helvetica"))

    def rgb(hexs):
        try:
            return tuple(int(hexs[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
        except Exception:
            return (0, 0, 0)

    plans = [page_plan(model, sh, inputs, values) for sh in printed_sheets(model)]
    total_pages = sum(len(pl["pages"]) for pl in plans)
    pno = 0
    for s, pl in zip(printed_sheets(model), plans):
        vals = values.get(s["name"], {})
        decmax_pg = dec_columns(s, styles, vals, (inputs or {}).get(s["name"], {}))
        cols, cw, rh, merges, covered = pl["cols"], pl["cw"], pl["rh"], pl["merges"], pl["covered"]
        if not cols or not pl["pages"]:
            continue
        PW, PH = pl["pw"], pl["ph"]
        px, sc = 0.75, pl["sc"]
        colx, x = {}, 0.0
        for c in cols:
            colx[c] = x; x += cw[c] * px * sc
        for pi, (prow, own) in enumerate(pl["pages"]):
            pno += 1
            cv.setPageSize((PW, PH))
            M = pl["x0"]                               # left edge of the sheet on the page (margin, or centred)
            TOP = PH - pl["y0"]
            rowy, y = {}, TOP
            for r in prow:
                rowy[r] = y; y -= rh[r] * px * sc
            pset = set(prow)
            # fills and text
            for r in prow:
                for c in cols:
                    if (r, c) in covered:
                        continue
                    k = f"{r},{c}"
                    cell = s["cells"].get(k) or {}
                    st = styles[cell.get("s", 0)] if styles else {}
                    x0 = M + colx[c]
                    w = cw[c] * px * sc
                    top = rowy[r]
                    hgt = rh[r] * px * sc
                    if (r, c) in merges:
                        mr2, mc2 = merges[(r, c)]
                        w = sum(cw[cc] * px * sc for cc in cols if c <= cc <= mc2)
                        hgt = sum(rh[rr] * px * sc for rr in prow if r <= rr <= mr2)
                    if st.get("fill"):
                        cv.setFillColorRGB(*rgb(st["fill"])); cv.rect(x0, top - hgt, w, hgt, stroke=0, fill=1)
                    v = vals.get(k, cell.get("v"))
                    if v is None or v == "":
                        continue
                    num = isinstance(v, (int, float)) and not isinstance(v, bool)
                    text = fmt(v, st.get("nf", "General"))
                    if isinstance(v, str) and "f" in cell:
                        text = tidy_text(text)
                    lead, red, pad_ = "", False, ""
                    if num:
                        lead, text, red = num_look(v, st.get("nf", "General"))
                        if st.get("ha") == "dec":
                            pad_ = dec_pad(text, decmax_pg.get(c, 0))
                    if not text:
                        continue
                    fs = max(4.0, (st.get("sz") or 11) * sc)
                    fn = font(st)
                    cv.setFillColorRGB(*((0.75, 0, 0) if red else (rgb(st["fc"]) if st.get("fc") else (0, 0, 0))))
                    ha = {"centerContinuous": "center", "general": "", "dec": "right"}.get(st.get("ha") or "", st.get("ha") or "") or ("right" if num else "left")
                    pad = 2.0 * sc + (st.get("ind") or 0) * 6 * sc
                    if st.get("wrap") and not num:
                        lines = _wrap(text, fn, fs, w - 2 * pad, stringWidth)
                    else:
                        lines = text.split("\n")
                    if len(lines) > 1 and fs * 1.15 * len(lines) > hgt - 1:
                        one = " ".join(x.strip() for x in lines)
                        if stringWidth(one, fn, fs) <= w - 2 * pad:
                            lines = [one]                                  # fits on one line: as the screen shows it
                        else:
                            fs = max(3.5, (hgt - 1) / (1.15 * len(lines)))  # wrapped text kept inside its cell
                    lh = fs * 1.15
                    block = lh * len(lines)
                    va = st.get("va") or "bottom"
                    if va == "top":
                        ty = top - fs - 1 * sc
                    elif va == "center":
                        ty = top - (hgt - block) / 2 - fs * 0.95
                    else:
                        ty = top - hgt + block - fs * 0.95 - 0.8 * sc
                        ty = min(ty, top - fs)
                    cv.setFont(fn, fs)
                    # long text that is not wrapped runs over the empty cells to its right, as Excel shows it
                    room = w
                    if not st.get("wrap") and not num and (r, c) not in merges and ha == "left":
                        cc_ = c
                        for nxt in cols[cols.index(c) + 1:]:
                            if f"{r},{nxt}" in vals or (s["cells"].get(f"{r},{nxt}") or {}).get("v") not in (None, "") or (r, nxt) in covered:
                                break
                            room += cw[nxt] * px * sc
                    need = (lambda f_: stringWidth(lines[0], fn, f_) + (stringWidth(lead + "  ", fn, f_) if lead else 0) + (stringWidth(pad_, fn, f_) if pad_ else 0)) if lines else None
                    if num and lines and need(fs) > w - 2 * pad and w > 4:
                        fs = max(3.5, fs * (w - 2 * pad) / need(fs))   # a figure always shows whole (with its AED)
                        cv.setFont(fn, fs)
                    if lead:                                   # accounting: AED at the left of the cell
                        cv.drawString(x0 + pad, ty, lead)
                    for ln in lines:
                        tw = stringWidth(ln, fn, fs) + (stringWidth(pad_, fn, fs) if pad_ else 0)
                        if ha == "right":
                            tx = x0 + w - pad - tw
                        elif ha in ("center", "distributed"):
                            tx = x0 + (w - tw) / 2
                        else:
                            tx = x0 + pad
                        if tw > room - pad and ha == "left":
                            # clip text that would run past its room
                            cv.saveState(); p = cv.beginPath(); p.rect(x0, top - hgt, room, hgt); cv.clipPath(p, stroke=0, fill=0)
                            cv.drawString(tx, ty, ln); cv.restoreState()
                        else:
                            cv.drawString(tx, ty, ln)
                        ty -= lh
            # borders (a merged block shows only its outer edges, as Excel draws it)
            cv.setStrokeColorRGB(0, 0, 0)
            inblock = {}
            for (mr1, mc1), (mr2, mc2) in merges.items():
                for rr in range(mr1, mr2 + 1):
                    for cc in range(mc1, mc2 + 1):
                        inblock[(rr, cc)] = (mr1, mc1, mr2, mc2)
            for r in prow:
                for c in cols:
                    cell = s["cells"].get(f"{r},{c}") or {}
                    bd = (styles[cell.get("s", 0)].get("bd") if styles else None) or [0, 0, 0, 0]
                    if not any(bd):
                        continue
                    blk = inblock.get((r, c))
                    if blk:                                  # a block cut by the page break is closed at the page edge
                        here = [rr for rr in prow if blk[0] <= rr <= blk[2]]
                        side_w = max(bd[0], bd[1]) or 1
                        if r == here[0] and r != blk[0]:
                            bd = list(bd); bd[2] = bd[2] or side_w; blk = (r,) + blk[1:]
                        if r == here[-1] and r != blk[2]:
                            bd = list(bd); bd[3] = bd[3] or side_w; blk = blk[:2] + (r, blk[3])
                    x0 = M + colx[c]; w = cw[c] * px * sc; top = rowy[r]; hgt = rh[r] * px * sc
                    for side, wd in zip(("l", "r", "t", "b"), bd):
                        if not wd:
                            continue
                        if blk and ((side == "l" and c != blk[1]) or (side == "r" and c != blk[3]) or (side == "t" and r != blk[0]) or (side == "b" and r != blk[2])):
                            continue
                        stl = styles[cell.get("s", 0)] if styles else {}
                        nm = (stl.get("bds") or [None] * 4)["lrtb".index(side)]
                        cv.setStrokeColorRGB(*(rgb(stl["bdc"]) if stl.get("bdc") else (0, 0, 0)))
                        cv.setDash(2 * max(sc, 0.6), 2 * max(sc, 0.6)) if nm == "dashed" else cv.setDash()
                        seg = {"l": (x0, top, x0, top - hgt), "r": (x0 + w, top, x0 + w, top - hgt), "t": (x0, top, x0 + w, top), "b": (x0, top - hgt, x0 + w, top - hgt)}[side]
                        if nm == "double":                   # two thin lines
                            cv.setLineWidth(0.45 * max(sc, 0.6)); d = 1.0 * max(sc, 0.6)
                            dx, dy = (d, 0) if side in "lr" else (0, d)
                            cv.line(seg[0] - dx, seg[1] - dy, seg[2] - dx, seg[3] - dy); cv.line(seg[0] + dx, seg[1] + dy, seg[2] + dx, seg[3] + dy)
                        else:
                            cv.setLineWidth({1: 0.5, 2: 1.1, 3: 1.6}.get(wd, 0.5) * max(sc, 0.6))
                            cv.line(*seg)
                        cv.setDash()
            # pictures
            pxcolx = {c: colx[c] / (px * sc) for c in cols}
            for im in s.get("images", []):
                if is_stamp(im) or not _img_on(im, set(prow), s):
                    continue
                rowy_px = {r: (TOP - rowy[r]) / (px * sc) for r in prow}
                cwp = {c: cw[c] for c in cols}
                rhp = {r: rh[r] for r in prow}
                box = _img_box(im, cols, prow, pxcolx, rowy_px, cwp, rhp, s)
                if not box:
                    continue
                bx, by, bw, bh = box
                try:
                    img = ImageReader(io.BytesIO(base64.b64decode(im["data"])))
                    cv.drawImage(img, M + bx * px * sc, TOP - (by + bh) * px * sc, bw * px * sc, bh * px * sc, mask="auto", preserveAspectRatio=False)
                except Exception:
                    pass
            if model.get("_company_stamp"):              # the INFINIA stamp on every page (Settings > Company stamp)
                try:
                    cw_, ch_ = company_stamp_size(model)
                    lx, ty = stamp_spot(model, s, values, inputs, pl, prow)
                    img = ImageReader(io.BytesIO(base64.b64decode(model["_company_stamp"]["data"])))
                    cv.drawImage(img, lx, PH - ty - ch_, cw_, ch_, mask="auto", preserveAspectRatio=True)
                except Exception as e:
                    print("company stamp not drawn:", repr(e))
            elif s["name"] in stamps:                     # the company stamp: bottom right of every page, in the footer
                try:
                    img = ImageReader(io.BytesIO(base64.b64decode(stamps[s["name"]]["data"])))
                    cv.drawImage(img, PW - pl["mr"] - STAMP_PT, pl["mf"], STAMP_PT, STAMP_PT, mask="auto", preserveAspectRatio=True)
                except Exception:
                    pass
            # the header (the consultant's) and the footer: the bill, the sheet, Page X of Y, the print date small
            bill = model.get("_bill") or title
            rgt = pl["mr"] + (STAMP_PT + 6 if s["name"] in stamps and not model.get("_company_stamp") else 0)
            for k, txt, fs, up in hf_lines(pl, s["name"], pno, total_pages, fname or title, bill):
                cv.setFont("Helvetica", fs); cv.setFillColorRGB(0, 0, 0)
                yy = PH - pl["mh"] - 8 if k[0] == "h" else pl["mf"] + up
                if k[1] == "l":
                    cv.drawString(pl["ml"], yy, txt)
                elif k[1] == "r":
                    cv.drawRightString(PW - (rgt if k[0] == "f" else pl["mr"]), yy, txt)
                else:
                    cv.drawCentredString(PW / 2, yy, txt)
            if model.get("_watermark"):                   # a returned bill: not for issue
                cv.saveState(); cv.setFillColorRGB(0.75, 0.22, 0.17); cv.setFillAlpha(0.18) if hasattr(cv, "setFillAlpha") else None
                cv.setFont("Helvetica-Bold", 46 if PW < PH else 56); cv.translate(PW / 2, PH / 2); cv.rotate(35)
                cv.drawCentredString(0, -16, model["_watermark"]); cv.restoreState()
            cv.showPage()
    cv.save()
    buf.seek(0)
    return buf


def _wrap(text, fn, fs, width, sw):
    out = []
    for para in str(text).split("\n"):
        words, cur = para.split(" "), ""
        for w in words:
            t = (cur + " " + w).strip()
            if sw(t, fn, fs) <= width or not cur:
                cur = t
            else:
                out.append(cur); cur = w
        out.append(cur)
    return out
